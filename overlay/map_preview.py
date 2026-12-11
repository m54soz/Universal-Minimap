"""Large map preview and route editor."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import chain
import math
from threading import Event
from time import monotonic
import tkinter as tk

from relay_catalog import map_label
from windows import ZoomKeys
import ui_theme as theme


def fitted_view(points):
    points = iter(points)
    first = next(points, None)
    if first is None:
        return None
    west = east = first[0]
    south = north = first[1]
    for x, y, *_ in points:
        west, east = min(west, x), max(east, x)
        south, north = min(south, y), max(north, y)
    return ((west + east) / 2, (south + north) / 2), max(20, max(east - west, north - south) * 0.62)


@dataclass(frozen=True)
class MapViewport:
    size: tuple[int, int]
    center: tuple[float, float]
    zoom: float

    @property
    def scale(self):
        return min(self.size) / (2 * self.zoom)

    @property
    def padding(self):
        return min(192, max(56, round(max(self.size) * 0.13)))


ZOOM_STEP = 1.22
ZOOM_MARGIN = 56


def zoom_distance(zoom, direction):
    return min(2_000_000, max(12, zoom * (1 / ZOOM_STEP if direction > 0 else ZOOM_STEP)))


def padded_zoom(frame, source, viewport):
    from PIL import Image
    from render import resize_visible

    ratio = viewport.scale / source.scale
    size = tuple(span + 2 * ZOOM_MARGIN for span in viewport.size)
    left = (size[0] - frame.width * ratio) / 2 + (source.center[0] - viewport.center[0]) * viewport.scale
    top = (size[1] - frame.height * ratio) / 2 + (viewport.center[1] - source.center[1]) * viewport.scale
    visible = resize_visible(frame, size, left, top, ratio, Image.Resampling.NEAREST)
    if visible is not None and visible[0].size == size:
        return visible[0]
    image = Image.new("RGB", size, theme.MAP_BG)
    if visible is not None:
        patch, position = visible
        image.paste(patch, position)
    return image


@dataclass
class ZoomFrame:
    viewport: MapViewport
    pixels: object
    photo: object = None


class PreviewRoadCache:
    def __init__(self):
        self.scene = None
        self.rasters = deque(maxlen=3)

    def roads(self, scene, center, scale, radius):
        if scene is not self.scene:
            self.scene = scene
            self.rasters.clear()
        reusable = (raster for raster in self.rasters
                    if 0.76 <= scale / raster.scale <= 1.33 and raster.contains(*center, radius))
        found = min(reusable, key=lambda raster: abs(math.log(scale / raster.scale)), default=None)
        if found is not None:
            return found
        raster = scene.roads(*center, scale, radius * 1.10)
        self.rasters.append(raster)
        return raster


def draw_preview(draw_map, size, scene, route, saved, center, zoom, *, selected_waypoint=None, drift_guide=False,
                 padding=0, road_cache=None):
    scale = min(size) / (2 * zoom)
    if padding:
        size = tuple(span + 2 * padding for span in size)
        zoom = min(size) / (2 * scale)
    roads = None
    if scene and scene.segments:
        radius = math.hypot(*size) / (2 * scale)
        roads = road_cache.roads(scene, center, scale, radius) if road_cache else scene.roads(*center, scale, radius)
    return draw_map(size, None, 0, zoom, scene, roads, (), center=center, route=route,
                    saved_route=saved, selected_waypoint=selected_waypoint, drift_guide=drift_guide,
                    map_preview=True, navigation=not padding, opaque=road_cache is not None)


class MapPreview:
    def __init__(self, overlay, route, title, saved, *, map_id=None, map_name=None, map_fingerprint=None,
                 load_scene=None, scene=None, library=None):
        self.view, self.route, self.saved = overlay, route, saved
        self.editor = None
        self.relay_origin = None
        self.route_generation = 0
        self.job = self.rendered = self.photo = self.drag_start = None
        self.frame = self.frame_photo = self.presented = None
        self.recent_frames = deque(maxlen=1)
        self.zoom_frames = deque(maxlen=2)
        self.zoom_job = None
        self.zoom_worker = None if library else ThreadPoolExecutor(max_workers=1, thread_name_prefix="preview-zoom")
        self.last_zoom_direction = 1
        self.last_zoom = self.last_input = float("-inf")
        self.requested = None
        self.pan_lead = (0, 0)
        self.road_cache = PreviewRoadCache()
        self.navigation_view = None
        self.external_map = load_scene is not None or scene is not None
        self.map_id = map_id or overlay.level
        self.map_fingerprint = map_fingerprint
        self.preview_scene = scene
        self.library = library
        self.cancelled = Event()
        self.worker = ThreadPoolExecutor(max_workers=2 if self.external_map else 1, thread_name_prefix="map-preview")
        self.scene_job = self.worker.submit(load_scene, self.cancelled) if load_scene else None
        self.center, self.range = (0, 0), overlay.range
        self.awaiting_map = False
        self.window = tk.Toplevel(overlay.root)
        self.window.withdraw()
        self.window.title("Universal Minimap Preview")
        self.window.overrideredirect(True)
        passive = overlay.keys.user32 is not None and overlay.keys.game_only
        if passive:
            self.window.attributes("-toolwindow", True, "-disabled", True)
        left, top, right, bottom = overlay.keys.work_area() or (
            0, 0, self.window.winfo_screenwidth(), self.window.winfo_screenheight())
        width, height = round((right - left) * 0.9), round((bottom - top) * 0.88)
        x, y = left + (right - left - width) // 2, top + (bottom - top - height) // 2
        self.window.geometry(f"{width}x{height}+{x}+{y}")
        self.window.configure(bg=theme.EDGE, padx=1, pady=1)

        header = tk.Frame(self.window, bg=theme.SURFACE, padx=18, pady=10)
        header.pack(fill="x")
        self.map_name = map_label(self.map_id, map_name or (overlay.scene.level.name if overlay.scene else None))
        self.heading = tk.Label(header, width=1, bg=theme.SURFACE, fg=theme.TEXT, anchor="w",
                                font=(theme.FONT, 14, "bold"))
        self.heading.pack(side="left", fill="x", expand=True)
        self.replace_route(route, title)
        overlay.button(header, "Close maps" if library else "Close preview", overlay.close_preview).pack(side="right")
        self.fit_button = overlay.button(header, "Fit route" if route else "Fit map", self.fit)
        self.fit_button.pack(side="right", padx=8)
        self.edit_button = overlay.button(header, "Edit route", overlay.open_route_editor, role="primary")
        tk.Frame(self.window, height=1, bg=theme.DIVIDER).pack(fill="x")
        self.canvas = tk.Canvas(self.window, bg=theme.MAP_BG, borderwidth=0, highlightthickness=0, cursor="fleur")
        self.canvas.pack(fill="both", expand=True)
        self.image = self.canvas.create_image(0, 0, anchor="nw")
        self.player_marker = self.canvas.create_polygon(0, 0, 0, 0, 0, 0, 0, 0, state="hidden",
                                                        fill=theme.ACCENT, outline=theme.BG, width=2)
        self.last_player_points = None
        self.compass = self.canvas.create_oval(0, 0, 0, 0, fill=theme.BG, outline=theme.EDGE)
        self.north = self.canvas.create_text(0, 0, text="N", fill=theme.TEXT, font=(theme.FONT, 8))
        self.scale_chip = self.canvas.create_rectangle(0, 0, 0, 0, fill=theme.BG, outline=theme.DIVIDER)
        self.scale_text = self.canvas.create_text(0, 0, fill=theme.TEXT, font=(theme.FONT, 8), anchor="nw")
        self.scale_line = self.canvas.create_line(0, 0, 0, 0, fill=theme.MUTED, width=2)
        self.footer = tk.Frame(self.window, bg=theme.SURFACE)
        self.footer.pack(fill="x")
        tk.Frame(self.footer, height=1, bg=theme.DIVIDER).pack(fill="x")
        self.status = tk.Label(self.footer, text="Preparing map…", bg=theme.SURFACE, fg=theme.MUTED,
                               anchor="w", padx=18, pady=5, font=(theme.FONT, 9))
        self.status.pack(fill="x")
        self.canvas.bind("<MouseWheel>", lambda event: self.zoom(1 if event.delta > 0 else -1) if event.delta else None)
        self.canvas.bind("<ButtonPress-1>", self.start_pan)
        self.canvas.bind("<B1-Motion>", self.pan)
        self.canvas.bind("<ButtonRelease-1>", self.end_pan)
        self.window.protocol("WM_DELETE_WINDOW", overlay.close_preview)
        for key in ("<Escape>", "<Alt-F4>"):
            self.window.bind(key, self.close_from_key)
        self.fit()
        self.window.update_idletasks()
        self.keys = ZoomKeys(self.window.winfo_id(), None, game_only=passive)
        self.window.deiconify()
        self.window.update_idletasks()
        if passive:
            self.keys.refresh_window()
            self.keys.set_activation(False)
            self.keys.set_menu_open(overlay.keys.menu_open)
            self.keys.poll()
            self.window.attributes("-disabled", False)
        self.timer = None
        if library:
            self.fit_button.pack_forget()
            self.canvas.pack_forget()
            self.footer.pack_forget()
            library.attach(self)
        else:
            self.timer = self.window.after(0, self.update)

    def replace_route(self, route, title):
        self.route = route
        self.route_generation += 1
        heading = f"{title or 'Route preview'} · {self.map_name}" if route else self.map_name
        self.heading.configure(text=heading)

    def offer_edit(self, action, label="Edit route"):
        self.edit_button.configure(command=action, text=label)
        self.edit_button.pack(side="right")

    def edit_route(self, editor, name, state):
        self.edit_button.pack_forget()
        self.heading.configure(text=f"Edit drift route · {self.map_name}")
        editor.mount(self, name, state)

    def editor_changed(self):
        self.route_generation += 1
        plan = self.editor.preview
        self.fit_button.configure(text="Fit route" if plan and plan.waypoints else "Fit map")

    def fit_editor(self):
        if self.editor.preview and self.editor.preview.waypoints:
            self.fit()
        elif not self.external_map and self.view.pose:
            self.center = self.view.pose.x, self.view.pose.y
            self.range = self.view.range

    def scene(self):
        return self.preview_scene if self.external_map else self.view.scene

    @property
    def tracks_player(self):
        return self.library is None and bool(self.map_id) and self.map_id == self.view.level

    def fit(self):
        scene = self.scene()
        route = self.editor.preview if self.editor else self.route
        if route and (route.line or route.waypoints):
            viewport = fitted_view(route.line or route.waypoints)
        elif scene:
            level = scene.level
            terrain = ((bound[index], bound[index + 1]) for bound, *_ in level.terrain for index in (0, 2))
            viewport = fitted_view(chain(terrain, level.points, (node for nodes, _ in level.roads for node in nodes)))
        else:
            viewport = None
        self.awaiting_map = not scene and not route
        if viewport:
            self.center, self.range = viewport
        elif not self.external_map and self.view.pose:
            self.center = self.view.pose.x, self.view.pose.y

    def zoom(self, direction):
        self.awaiting_map = False
        target = zoom_distance(self.range, direction)
        if self.range != target:
            self.range = target
            self.last_zoom = monotonic()
            self.last_zoom_direction = direction

    def start_pan(self, event):
        span = min(self.canvas.winfo_width(), self.canvas.winfo_height())
        self.drag_start = event.x, event.y, self.center, 2 * self.range / max(span, 1)

    def pan(self, event):
        if not self.drag_start:
            return
        self.awaiting_map = False
        x, y, center, scale = self.drag_start
        self.center = center[0] - (event.x - x) * scale, center[1] + (event.y - y) * scale

    def end_pan(self, event):
        self.drag_start = None

    def zoom_frame(self, viewport):
        return next((frame for frame in reversed(self.zoom_frames)
                     if frame.viewport.size == viewport.size
                     and math.isclose(frame.viewport.zoom, viewport.zoom, rel_tol=1e-10)
                     and max(abs(a - b) for a, b in zip(frame.viewport.center, viewport.center))
                     * viewport.scale <= ZOOM_MARGIN), None)

    def prepare_zoom(self, viewport, now):
        if self.zoom_job is not None:
            source_frame, requested, future = self.zoom_job
            if not future.done():
                return
            self.zoom_job = None
            if source_frame is self.frame:
                try:
                    self.zoom_frames.append(ZoomFrame(requested, future.result()))
                except (ValueError, OSError):
                    pass
        if self.rendered is None:
            return
        source = self.rendered[0]
        if not math.isclose(viewport.zoom, source.zoom, rel_tol=1e-10):
            options = (viewport,)
        elif (not self.job and now - self.last_input >= 0.20
              and viewport.size[0] * viewport.size[1] <= 3_000_000):
            options = (MapViewport(viewport.size, viewport.center, zoom_distance(viewport.zoom, direction))
                       for direction in (self.last_zoom_direction, -self.last_zoom_direction))
        else:
            return
        for requested in options:
            if requested.zoom != source.zoom and self.zoom_frame(requested) is None:
                self.zoom_job = self.frame, requested, self.zoom_worker.submit(padded_zoom, self.frame, source, requested)
                return

    def present(self, viewport):
        if self.rendered is None or self.presented == (viewport, self.rendered):
            return
        source, _, _ = self.rendered
        width, height = viewport.size
        if math.isclose(viewport.scale, source.scale, rel_tol=1e-10):
            if self.frame_photo is None:
                self.frame_photo = self.view.photo_type(self.frame, master=self.window)
            photo = self.frame_photo
            left = (width - self.frame.width) / 2 + (source.center[0] - viewport.center[0]) * viewport.scale
            top = (height - self.frame.height) / 2 + (viewport.center[1] - source.center[1]) * viewport.scale
        else:
            cached = self.zoom_frame(viewport)
            if cached is None:
                if self.presented and self.presented[0].center != viewport.center:
                    shown, render_key = self.presented
                    self.canvas.move(self.image, (shown.center[0] - viewport.center[0]) * shown.scale,
                                     (viewport.center[1] - shown.center[1]) * shown.scale)
                    self.presented = MapViewport(shown.size, viewport.center, shown.zoom), render_key
                return
            if cached.photo is None:
                cached.photo = self.view.photo_type(cached.pixels, master=self.window)
            photo = cached.photo
            left = (cached.viewport.center[0] - viewport.center[0]) * viewport.scale - ZOOM_MARGIN
            top = (viewport.center[1] - cached.viewport.center[1]) * viewport.scale - ZOOM_MARGIN
        self.canvas.coords(self.image, round(left), round(top))
        if self.photo is not photo:
            self.canvas.itemconfigure(self.image, image=photo)
        self.photo = photo
        self.presented = viewport, self.rendered
        if self.navigation_view != (viewport.size, viewport.zoom):
            self.navigation_view = viewport.size, viewport.zoom
            self.draw_navigation(width, height, viewport.scale)

    def pointer_scale(self):
        if self.presented:
            return self.presented[0].scale
        return min(self.canvas.winfo_width(), self.canvas.winfo_height()) / (2 * self.range)

    def draw_player_marker(self):
        points = None
        pose = self.view.pose if self.tracks_player else None
        if pose and self.presented:
            from render import vehicle_arrow

            viewport = self.presented[0]
            width, height = viewport.size
            scale = viewport.scale
            x = width / 2 + (pose.x - viewport.center[0]) * scale
            y = height / 2 + (viewport.center[1] - pose.y) * scale
            if -16 <= x <= width + 16 and -16 <= y <= height + 16:
                points = tuple(round(value, 1) for point in vehicle_arrow(x, y, pose.heading) for value in point)
        previous = self.last_player_points
        if points != previous:
            if points is not None:
                self.canvas.coords(self.player_marker, *points)
            if (points is None) != (previous is None):
                self.canvas.itemconfigure(self.player_marker, state="hidden" if points is None else "normal")
            self.last_player_points = points

    def use_frame(self, key, pixels, photo=None):
        if self.rendered is not None and self.frame.width * self.frame.height <= 3_500_000:
            self.recent_frames.append((self.rendered, self.frame, self.frame_photo))
        self.rendered, self.frame, self.frame_photo = key, pixels, photo
        self.zoom_frames.clear()

    def reuse_frame(self, key):
        viewport = key[0]
        for index in range(len(self.recent_frames) - 1, -1, -1):
            previous, pixels, photo = self.recent_frames[index]
            source = previous[0]
            movement = max(abs(a - b) for a, b in zip(viewport.center, source.center)) * viewport.scale
            if (previous[1:] == key[1:] and source.size == viewport.size and source.zoom == viewport.zoom
                    and movement <= source.padding / 2):
                del self.recent_frames[index]
                self.use_frame(previous, pixels, photo)
                return

    def draw_navigation(self, width, height, scale):
        from render import map_scale_bar

        center = width / 2
        self.canvas.coords(self.compass, center - 9, 11, center + 9, 29)
        self.canvas.coords(self.north, center, 20)
        label, bar = map_scale_bar(width, scale)
        self.canvas.itemconfigure(self.scale_text, text=label)
        self.canvas.coords(self.scale_text, 15, height - 33)
        left, _, right, _ = self.canvas.bbox(self.scale_text)
        self.canvas.coords(self.scale_chip, 8, height - 36, max(right - left, bar) + 22, height - 8)
        self.canvas.coords(self.scale_line, 15, height - 14, 15 + bar, height - 14)

    def needs_frame(self, viewport, scene, revision):
        if self.rendered is None:
            return True
        source, rendered_scene, rendered_revision = self.rendered
        if scene is not rendered_scene or revision != rendered_revision or viewport.size != source.size:
            return True
        # Keep the ready-to-display margins ahead of a continuous drag.
        movement = max(abs(x - y) for x, y in zip(viewport.center, source.center)) * viewport.scale
        if viewport.zoom != source.zoom:
            if monotonic() - self.last_zoom >= 0.10:
                return True
            # Wait for wheel bursts to settle unless the current bitmap can no longer cover most of the view.
            ratio = viewport.scale / source.scale
            spare = min((span + 2 * source.padding) * ratio - span for span in viewport.size) / 2
            return spare - movement < -0.12 * min(viewport.size)
        return movement > source.padding / 2

    def update(self):
        visible = self.keys.visible is not False
        self.timer = self.window.after(10 if visible else 50, self.update)
        if self.scene_job and self.scene_job.done():
            finished, self.scene_job = self.scene_job, None
            try:
                self.preview_scene = finished.result()
            except (OSError, RuntimeError, ValueError):
                self.preview_scene = None
            if self.editor and self.external_map:
                self.editor.set_off_map_scene(self.preview_scene)
            self.status.configure(text=self.map_status(self.preview_scene))
        scene = self.scene()
        if self.awaiting_map and scene:
            self.fit()
        if not visible:
            return
        size = self.canvas.winfo_width(), self.canvas.winfo_height()
        if min(size) <= 2:
            return
        viewport = MapViewport(size, self.center, self.range)
        now = monotonic()
        if self.requested != viewport:
            previous = self.requested
            if previous is not None and previous.zoom == viewport.zoom:
                lead = viewport.padding * 0.4 / viewport.scale
                self.pan_lead = tuple(max(-lead, min(lead, (a - b) * 3))
                                      for a, b in zip(viewport.center, previous.center))
            else:
                self.pan_lead = (0, 0)
            self.requested, self.last_input = viewport, now
        key = viewport, scene, self.route_generation
        if self.job and self.job[1].done():
            rendered, future = self.job
            self.job = None
            new_content = self.rendered is None or self.rendered[1:] != key[1:]
            closer_zoom = (not new_content and self.needs_frame(*key)
                           and abs(math.log(rendered[0].zoom / viewport.zoom))
                           < abs(math.log(self.rendered[0].zoom / viewport.zoom)))
            if rendered[1:] == key[1:] and (new_content or rendered[0].zoom == viewport.zoom or closer_zoom):
                try:
                    pixels = future.result()
                except (ValueError, OSError, tk.TclError):
                    self.status.configure(text="Could not draw this map preview.")
                    return
                self.use_frame(rendered, pixels)
                self.status.configure(text=self.map_status(scene))
        if self.needs_frame(*key):
            self.reuse_frame(key)
        self.prepare_zoom(viewport, now)
        self.present(viewport)
        self.draw_player_marker()
        if not self.job and self.needs_frame(*key):
            editor = self.editor
            route = editor.preview if editor else self.route
            dragging = self.drag_start is not None or (editor and editor.pointer is not None)
            if dragging and now - self.last_input < 0.065:
                center = tuple(a + b for a, b in zip(viewport.center, self.pan_lead))
                key = MapViewport(size, center, viewport.zoom), scene, self.route_generation
            self.job = key, self.worker.submit(draw_preview, self.view.draw_map, size, scene, route,
                                               not editor and self.saved, key[0].center, viewport.zoom,
                                               selected_waypoint=editor.move_index if editor else None,
                                               drift_guide=bool(editor and not editor.off_map and self.view.drift_guidance),
                                               padding=viewport.padding, road_cache=self.road_cache)

    def map_status(self, scene):
        if scene and (scene.terrain or scene.segments):
            return "North up · Scroll to zoom · Drag to pan"
        loading = self.scene_job if self.external_map else self.view.level_job
        if loading:
            return "Loading map geometry…"
        return "Map geometry unavailable · Route only" if self.route else "Map geometry unavailable"

    def close_from_key(self, event):
        self.view.close_preview()
        return "break"

    def close(self):
        if self.library:
            self.library.detach()
        if self.timer is not None:
            self.window.after_cancel(self.timer)
        self.cancelled.set()
        self.worker.shutdown(wait=False, cancel_futures=True)
        if self.zoom_worker:
            self.zoom_worker.shutdown(wait=False, cancel_futures=True)
        self.keys.close()
        self.window.destroy()
