"""Large map preview and route editor."""

from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from itertools import chain, pairwise
import math
import sys
from threading import Event
from time import perf_counter
import tkinter as tk
from PIL import Image, ImageColor, ImageDraw, ImageTk

from drift import MAX_WAYPOINT_SNAP, TeleportStore
from native_raster import pack_pixels
from relay_catalog import map_label
from tooltips import tooltip
from windows import MapMarkerLayer, PresentationTimer, ZoomKeys, set_worker_background
from preview_composition import RetainedPreviewTarget
import ui_theme as theme


def fitted_view(points):
    points = iter(points)
    first = next(points, None)
    if first is None:
        return None
    west = east = first[0]
    south = north = first[1]
    for point in points:
        x, y = point[0], point[1]
        if x < west:
            west = x
        elif x > east:
            east = x
        if y < south:
            south = y
        elif y > north:
            north = y
    return ((west + east) / 2, (south + north) / 2), max(20, max(east - west, north - south) * 0.62)


class MarkerBoxes:
    def __init__(self):
        self.cells = {}

    @staticmethod
    def cells_for(box):
        left, top, right, bottom = box
        for x in range(left // 16, (right - 1) // 16 + 1):
            for y in range(top // 16, (bottom - 1) // 16 + 1):
                yield x, y

    def add(self, box):
        for cell in self.cells_for(box):
            self.cells.setdefault(cell, []).append(box)

    def free(self, box):
        left, top, right, bottom = box
        return not any(a < right and c > left and b < bottom and d > top
                       for cell in self.cells_for(box) for a, b, c, d in self.cells.get(cell, ()))


@lru_cache(maxsize=6)
def marker_color(color, native=False):
    return (*reversed(ImageColor.getrgb(color)), 255) if native else color


@lru_cache(maxsize=640)
def marker_name_image(name, native=False):
    from render import map_font

    text = name if len(name) <= 20 else name[:19] + "…"
    font = map_font()
    height = 16
    width = min(182, math.ceil(font.getlength(text)) + 8)
    image = Image.new("RGBA", (width, height), marker_color(theme.BG, native))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width - 1, height - 1), outline=marker_color(theme.DIVIDER, native))
    draw.text((4, height // 2), text, anchor="lm", font=font, fill=marker_color(theme.ACCENT, native))
    return image


@lru_cache(maxsize=1)
def marker_dot_image():
    image = Image.new("RGBA", (9, 9), theme.BG)
    ImageDraw.Draw(image).ellipse((2, 2, 6, 6), fill=theme.ACCENT)
    return image


def player_layout(points, size, own=None):
    """Reserve every dot before finding a place for any nickname."""
    width, height = size
    dots = tuple((key, name, x, y) for key, name, x, y in points if 4 <= x < width - 4 and 4 <= y < height - 4)
    boxes = MarkerBoxes()
    if own:
        x, y = own
        boxes.add((x - 10, y - 12, x + 11, y + 13))
    for _, _, x, y in dots:
        boxes.add((x - 4, y - 4, x + 5, y + 5))
    labels = []
    for key, name, x, y in dots:
        label_width, label_height = marker_name_image(name).size
        locations = ((x + 6, y - label_height // 2), (x - 5 - label_width, y - label_height // 2),
                     (x - label_width // 2, y + 6), (x - label_width // 2, y - 5 - label_height))
        for left, top in locations:
            right, bottom = left + label_width, top + label_height
            box = left, top, right, bottom
            if 0 <= left and right <= width and 0 <= top and bottom <= height and boxes.free(box):
                boxes.add(box)
                labels.append((key, name, box))
                break
    return dots, tuple(labels)


class PlayerPins:
    """Batch all screen markers above the canvas without activating a window."""

    def __init__(self, canvas):
        self.canvas = canvas
        self.layer = None
        self.use_native = sys.platform == "win32"
        self.layout = (), ()
        self.projection = None
        self.labels = {}
        self.fallback = {}

    def draw(self, points, size, center, scale, rotation=0.0, *, own=None):
        if not self.layout[0] and not points:
            return
        from render import map_projection

        project = map_projection(size, *center, scale, rotation)
        dots = tuple((key, name, *map(round, project(x, y))) for key, name, x, y in points)
        own_pixel = tuple(map(round, project(*own))) if own is not None else None
        projection = dots, size, own_pixel
        if projection == self.projection:
            return
        self.projection = projection
        layout = player_layout(dots, size, own_pixel)
        if layout == self.layout:
            return
        self.layout = layout
        dots, names = layout
        self.labels = {key: (x, y) for key, _, x, y in dots}
        if self.use_native:
            try:
                self.draw_native(dots, names)
                return
            except (OSError, AttributeError, TypeError, ValueError):
                if self.layer:
                    self.layer.close()
                    self.layer = None
                self.use_native = False
        self.draw_fallback(dots, names)

    def draw_native(self, dots, names):
        if not dots:
            if self.layer:
                self.layer.hide()
            return
        if self.layer is None:
            self.layer = MapMarkerLayer(self.canvas)
        boxes = [(x - 4, y - 4, x + 5, y + 5) for _, _, x, y in dots]
        boxes.extend(box for _, _, box in names)
        left, top, _, _ = boxes[0]
        right, bottom = left, top
        for a, b, c, d in boxes:
            left, top = min(left, a), min(top, b)
            right, bottom = max(right, c), max(bottom, d)
        # Reuse the DIB while the marker bounds move within the same 16-pixel cells.
        left, top = left // 16 * 16, top // 16 * 16
        right, bottom = (right + 15) // 16 * 16, (bottom + 15) // 16 * 16
        image = self.layer.backing((right - left, bottom - top))
        draw = ImageDraw.Draw(image)
        for _, name, (x, y, _, _) in names:
            image.paste(marker_name_image(name, True), (x - left, y - top))
        background, accent = marker_color(theme.BG, True), marker_color(theme.ACCENT, True)
        for _, _, x, y in dots:
            x, y = x - left, y - top
            draw.ellipse((x - 4, y - 4, x + 4, y + 4), fill=background)
            draw.ellipse((x - 2, y - 2, x + 2, y + 2), fill=accent)
        self.layer.present((left, top))

    def draw_fallback(self, dots, names):
        items = {("dot", key): (marker_dot_image(), x - 4, y - 4) for key, _, x, y in dots}
        items.update({("name", key): (marker_name_image(name), box[0], box[1]) for key, name, box in names})
        for key in self.fallback.keys() - items.keys():
            self.fallback.pop(key)[0].destroy()
        for key, (image, x, y) in items.items():
            previous = self.fallback.get(key)
            if previous is None:
                label = tk.Label(self.canvas.master, padx=0, pady=0, bg=theme.BG, borderwidth=0, highlightthickness=0)
                drawn, position = None, None
            else:
                label, drawn, position, _ = previous
            if image is not drawn:
                photo = ImageTk.PhotoImage(image, master=label)
                label.configure(image=photo)
            else:
                photo = previous[3]
            if position != (x, y):
                label.place(in_=self.canvas, x=x, y=y, anchor="nw")
            self.fallback[key] = label, image, (x, y), photo

    def close(self):
        if self.layer:
            self.layer.close()
            self.layer = None
        for widget, *_ in self.fallback.values():
            widget.destroy()
        self.fallback.clear()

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
# Keep one alternate view. Larger zooms retain only the uploaded bitmap.
PREVIEW_TEXTURE_CACHE_PIXELS = 4_500_000
PREVIEW_LARGE_ZOOM_TEXTURE_PIXELS = 8_500_000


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


@dataclass(frozen=True)
class PreviewTexturePatch:
    source: object
    pixels: tuple


@dataclass(frozen=True)
class PreviewTextureRef:
    size: tuple[int, int]


def intersects(first, second):
    return (first[0] < second[2] and second[0] < first[2]
            and first[1] < second[3] and second[1] < first[3])


def enclosing_rect(areas):
    x0, y0, x1, y1 = zip(*areas)
    return min(x0), min(y0), max(x1), max(y1)


def rect_area(rect):
    return (rect[2] - rect[0]) * (rect[3] - rect[1])


def marker_rect(marker):
    x, y, _ = marker
    return x - 21, y - 21, x + 21, y + 21


class WaypointFrame:
    def __init__(self, image, backdrop, positions, selection, guides=(), *, cache_labels=False):
        self.image, self.backdrop = image, backdrop
        self.positions, self.selection = positions, selection
        self.guides = guides
        self.cache_labels = cache_labels
        self.texture_patch = None
        self.reuse_source = None
        self.upload_regions = ()
        width, height = image.size
        # Include the circle, outline, and the full two-digit label.
        self.bounds = {i: (max(0, math.floor(x - 12)), max(0, math.floor(y - 12)),
                           min(width, math.ceil(x + 12)), min(height, math.ceil(y + 12)))
                       for i, x, y in positions}

    def select(self, selection):
        changed = tuple(self.bounds[i] for i in (self.selection, selection) if i in self.bounds)
        self.selection = selection
        if not changed:
            return ()
        self.cache_labels = True
        # Restore the unmarked raster before drawing, so overlapping labels use
        # the same paint order and antialiasing as a newly rendered frame.
        self.restore(self.bounds.values())
        self.paint()
        return self.pixels_for(changed)

    def restore(self, areas):
        for bounds in areas:
            self.image.paste(self.backdrop.crop(bounds), bounds[:2])

    def paint(self):
        from PIL import ImageDraw
        from render import draw_guides, draw_waypoints, map_font

        draw = ImageDraw.Draw(self.image)
        draw_guides(draw, self.guides)
        draw_waypoints(draw, self.positions, map_font(), self.selection, cache_labels=self.cache_labels)

    def pixels_for(self, regions):
        return tuple((bounds, pack_pixels(self.image.crop(bounds), "BGRX")) for bounds in regions)

    def changed_regions(self, previous):
        old = {i: (x, y) for i, x, y in previous.positions}
        new = {i: (x, y) for i, x, y in self.positions}
        changed = {i for i in old.keys() | new.keys() if old.get(i) != new.get(i)}
        if previous.selection != self.selection:
            changed.update((previous.selection, self.selection))
        return {frame.bounds[i] for frame in (previous, self) for i in changed if i in frame.bounds}


def shared_route_ends(old, new):
    """Find unchanged neighbours without walking the whole route in Python."""
    limit = min(len(old), len(new))
    step = 256
    for start in range(0, limit, step):
        stop = min(limit, start + step)
        if old[start:stop] != new[start:stop]:
            first = next(i for i in range(start, stop) if old[i] != new[i])
            break
    else:
        first = limit
    for start in range(0, limit - first, step):
        stop = min(limit - first, start + step)
        if old[len(old) - stop:len(old) - start] != new[len(new) - stop:len(new) - start]:
            tail = next(i for i in range(start + 1, stop + 1) if old[-i] != new[-i]) - 1
            break
    else:
        tail = limit - first
    return first, tail


def editor_route_repair(previous, route, size, center, zoom):
    """Find affected pixels when the visible route draws as one continuous stroke."""
    from render import map_projection

    if not all(plan.legs and len(plan.line) > 65 and all(leg.road for leg in plan.legs)
               for plan in (previous, route)):
        return None
    width, height = size
    x, y = center
    scale = min(size) / (zoom * 2)
    radius = (math.hypot(width, height) / 2 + 8) / scale
    bounds = x - radius, y - radius, x + radius, y + radius
    old, new = previous.line, route.line
    first, tail = shared_route_ends(old, new)
    route.centerline.preserve_sections(previous.centerline, first, tail)
    # Separate visible strokes paint in a different order at crossings.
    if any(len(tuple(plan.centerline.visible_ranges(bounds))) > 1 for plan in (previous, route)):
        return None
    if first == len(old) == len(new):
        return (), ()
    tail = max(0, tail - 1)
    # Include the neighbouring vertices whose segment or curved join changed.
    start = max(0, first - 1)
    changed = chain(old[start:len(old) - tail], new[start:len(new) - tail])
    project = map_projection(size, x, y, scale, 0)
    xs, ys, *_ = zip(*changed)
    west, north = project(min(xs), max(ys))
    east, south = project(max(xs), min(ys))
    left = max(0, math.floor(west - 8))
    top = max(0, math.floor(north - 8))
    right = min(width, math.ceil(east + 8))
    bottom = min(height, math.ceil(south + 8))
    if left >= right or top >= bottom:
        return (), ()
    if (right - left) * (bottom - top) > width * height / 2:
        return None
    # Include complete joins at the repair edges. Coordinates for rasterizing
    # remain relative to the entire preview, including its offscreen padding.
    cx, cy = width / 2, height / 2
    repair = (x + (left - cx - 8) / scale, y + (cy - bottom - 8) / scale,
              x + (right - cx + 8) / scale, y + (cy - top + 8) / scale)
    return (left, top, right, bottom), repair


def editor_guide_paths(route, size, center, scale, project):
    width, height = size
    x, y = center
    dx, dy = (width / 2 + 8) / scale, (height / 2 + 8) / scale
    bounds = x - dx, y - dy, x + dx, y + dy
    return tuple(tuple(project(point[0], point[1]) for point in run)
                 for leg in route.legs for run in leg.visible_guides(bounds))


def visible_guide_edges(paths, size):
    width, height = size
    edges = set()
    for path in paths:
        pixels = ((int(x), int(y)) for x, y in path)
        for a, b in pairwise(pixels):
            if (min(a[0], b[0]) <= width + 8 and max(a[0], b[0]) >= -8
                    and min(a[1], b[1]) <= height + 8 and max(a[1], b[1]) >= -8):
                edges.add((a, b))
    return edges


def guide_damage(edges, size):
    if edges:
        width, height = size
        xs, ys = zip(*chain.from_iterable(edges))
        rect = (max(0, min(xs) - 8), max(0, min(ys) - 8),
                min(width, max(xs) + 8), min(height, max(ys) + 8))
        if rect[0] < rect[2] and rect[1] < rect[3]:
            return rect
    return None


class PreviewRoadCache:
    def __init__(self):
        self.scene = None
        self.rasters = deque(maxlen=3)
        self.backdrop_key = self.backdrop_image = self.backdrop_roads = None
        self.editor_route = self.editor_base = self.editor_guide = self.editor_frame = None
        self.editor_guide_edges = set()
        self.editor_guides = ()
        self.editor_embedded_guide = False

    def roads(self, scene, center, scale, radius, size=None):
        if scene is not self.scene:
            self.scene = scene
            self.rasters.clear()
        reusable = (raster for raster in self.rasters
                    if 0.76 <= scale / raster.scale <= 1.33 and raster.contains(*center, radius)
                    and raster.covers_preview(size, *center, scale))
        found = min(reusable, key=lambda raster: abs(math.log(scale / raster.scale)), default=None)
        if found is not None:
            return found
        raster = scene.roads(*center, scale, radius * 1.10, preview_size=None if self.rasters else size)
        self.rasters.append(raster)
        return raster

    def backdrop(self, size, center, zoom, scene, roads):
        from render import draw_backdrop, shift_preview_backdrop

        key = size, center, zoom, scene
        if key != self.backdrop_key or roads is not self.backdrop_roads:
            self.editor_base = self.editor_frame = None
            image = None
            if self.backdrop_key is not None and roads is self.backdrop_roads:
                old_size, old_center, old_zoom, old_scene = self.backdrop_key
                if size == old_size and zoom == old_zoom and scene is old_scene:
                    image = shift_preview_backdrop(self.backdrop_image, old_center, center, zoom, scene, roads)
            self.backdrop_image = image if image is not None else draw_backdrop(size, *center, 0, zoom, scene, roads,
                                                                               True, True)
            self.backdrop_key = key
            self.backdrop_roads = roads
        return self.backdrop_image

    def editor_image(self, draw_map, size, scene, route, center, zoom, roads, drift_guide, selection, backdrop,
                     reuse_source=None):
        from render import map_projection, waypoint_positions

        change = None
        guide_area = None
        previous = self.editor_frame
        scale = min(size) / (zoom * 2)
        project = map_projection(size, *center, scale, 0)
        if self.editor_base is None or self.editor_route is not route or self.editor_guide != drift_guide:
            # Continuous road strokes draw the guide on top. Keep it separate
            # from the base so resampling the guide can never force a road repaint.
            separate_guide = drift_guide and bool(route.line and route.legs) and all(leg.road for leg in route.legs)
            embedded_guide = drift_guide and not separate_guide
            guides = editor_guide_paths(route, size, center, scale, project) if separate_guide else ()
            edges = visible_guide_edges(guides, size)
            if self.editor_base is not None and not (self.editor_embedded_guide or embedded_guide):
                change = editor_route_repair(self.editor_route, route, size, center, zoom)
                guide_area = guide_damage(self.editor_guide_edges ^ edges, size)
            if change is None or change[0]:
                updated = draw_map(size, None, 0, zoom, scene, roads, (), center=center, route=route,
                                   drift_guide=embedded_guide, map_preview=True, navigation=False, opaque=True,
                                   backdrop=backdrop, paint_waypoints=False, route_repair=change)
                if change is None:
                    self.editor_base = updated
                else:
                    area = change[0]
                    self.editor_base.paste(updated, area[:2])
            self.editor_route, self.editor_guide = route, drift_guide
            self.editor_guides, self.editor_guide_edges, self.editor_embedded_guide = guides, edges, embedded_guide
        partial = change is not None and previous is not None
        reuse = reuse_source is not None and partial
        image = previous.image if reuse else self.editor_base.copy()
        positions = tuple(waypoint_positions(route.waypoints, project, *size))
        frame = WaypointFrame(image, self.editor_base, positions, selection, self.editor_guides,
                              cache_labels=previous is not None)
        self.editor_frame = frame
        if partial:
            regions = frame.changed_regions(previous)
            if change[0]:
                regions.add(change[0])
            if guide_area is not None:
                regions.add(guide_area)
            if reuse:
                frame.restore(regions.union(previous.bounds.values(), frame.bounds.values()))
                # The native bitmap may never have received the preceding edit.
                if previous.reuse_source is reuse_source:
                    regions.update(previous.upload_regions)
                frame.reuse_source, frame.upload_regions = reuse_source, regions
            frame.paint()
            source = reuse_source if reuse else previous.image
            frame.texture_patch = PreviewTexturePatch(source, frame.pixels_for(regions))
        else:
            frame.paint()
        return image


def draw_preview(draw_map, size, scene, route, saved, center, zoom, *, selected_waypoint=None, drift_guide=False,
                 padding=0, road_cache=None, edit=False, reuse_source=None, cancelled=None):
    if cancelled is not None and cancelled.is_set():
        return None
    scale = min(size) / (2 * zoom)
    if padding:
        size = tuple(span + 2 * padding for span in size)
        zoom = min(size) / (2 * scale)
    roads = None
    if scene and scene.segments:
        radius = math.hypot(*size) / (2 * scale)
        roads = (road_cache.roads(scene, center, scale, radius, size) if road_cache
                 else scene.roads(*center, scale, radius))
    if cancelled is not None and cancelled.is_set():
        return None
    backdrop = road_cache.backdrop(size, center, zoom, scene, roads) if road_cache is not None else None
    if cancelled is not None and cancelled.is_set():
        return None
    if edit and route is not None and road_cache is not None and padding:
        return road_cache.editor_image(draw_map, size, scene, route, center, zoom, roads, drift_guide,
                                       selected_waypoint, backdrop, reuse_source)
    return draw_map(size, None, 0, zoom, scene, roads, (), center=center, route=route,
                    saved_route=saved, selected_waypoint=selected_waypoint, drift_guide=drift_guide,
                    map_preview=True, navigation=not padding, opaque=road_cache is not None, backdrop=backdrop)


def draw_preview_frame(*args, native, background=False, **kwargs):
    if background:
        set_worker_background(True)
    try:
        image = draw_preview(*args, **kwargs)
        cancelled = kwargs.get("cancelled")
        if image is None or (cancelled is not None and cancelled.is_set()):
            return None
        cache = kwargs.get("road_cache")
        if cache is not None and kwargs.get("edit"):
            frame = cache.editor_frame
            if frame is not None and frame.image is image and frame.texture_patch is not None:
                patch, frame.texture_patch = frame.texture_patch, None
                if native:
                    return image, patch
        return preview_pixels(image, native)
    finally:
        if background:
            set_worker_background(False)


def preview_pixels(image, native=True):
    return image, pack_pixels(image, "BGRX") if native else None


def draw_native_map(draw, *args, **kwargs):
    return preview_pixels(draw(*args, **kwargs))


class PreviewOverviewWork:
    def __init__(self):
        self.cancelled = Event()
        self.ready = Event()
        self.ready.set()

    def cancel(self):
        self.cancelled.set()
        self.ready.set()


def prepare_preview_atlas(scene, *, opaque=False, smooth=None):
    lower_priority = opaque and smooth is None
    if lower_priority:
        set_worker_background(True)
    try:
        if smooth is None:
            scene.prepare_driving()
            layer = scene.driving_layer
        else:
            layer = scene.smooth_overview(smooth.cancelled, ready=smooth.ready)
            smooth.ready.wait()
            if smooth.cancelled.is_set():
                return None
        if layer is None:
            return None
        if not opaque:
            return layer, pack_pixels(layer.image, "BGRa"), False
        from PIL import Image

        image = Image.new("RGB", layer.image.size, theme.MAP_BG)
        foreground = layer.image.convert("RGBA")
        image.paste(foreground, (0, 0), foreground)
        return layer, pack_pixels(image, "BGRX"), True
    finally:
        if lower_priority:
            set_worker_background(False)


class NativePreview:
    def __init__(self, canvas, *, software=False, retain_previous=False, retained=False):
        from PIL import ImageColor

        self.widget = tk.Frame(canvas, borderwidth=0, highlightthickness=0, takefocus=False)
        # The child covers the canvas, so run its preview/editor mouse bindings
        # with the same local coordinates, including Tk's implicit drag grab.
        own, *tags = self.widget.bindtags()
        self.widget.bindtags((own, str(canvas), *tags))
        self.widget.bind("<Expose>", self.invalidate)
        self.target = self.bitmap = self.source = self.last_draw = None
        self.retain_previous = retain_previous
        self.retained = retained
        self.previous = None
        self.atlas = self.atlas_bitmap = None
        self.atlas_opaque = False
        self.pending_damage = []
        self.scaled_surface = self.scaled_key = None
        self.scaled_supported = True
        self.software = software
        self.visible = False
        self.sprites = OrderedDict()
        self.background = tuple(channel / 255 for channel in ImageColor.getcolor(theme.MAP_BG, "RGBA"))

    def invalidate(self, event=None):
        self.last_draw = None
        self.scaled_key = None

    def show(self):
        if not self.visible:
            self.widget.place(x=0, y=0, relwidth=1, relheight=1)
            self.widget.lower()
            self.visible = True

    def hide(self):
        if self.visible:
            self.widget.place_forget()
            self.visible = False
            self.invalidate()
            self.close_scaled_view()

    def set_atlas(self, atlas):
        layer, bitmap, opaque = None, None, False
        if atlas is not None:
            layer, pixels, opaque = atlas
            bitmap = self.target.bitmap(layer.image.size, pixels, alpha=not opaque)
        if self.atlas_bitmap is not None:
            self.target.drop(self.atlas_bitmap)
        self.atlas, self.atlas_bitmap, self.atlas_opaque = layer, bitmap, opaque
        self.invalidate()

    def warm(self, size, cursor):
        from windows import HardwareMapTarget

        self.show()
        self.widget.configure(cursor=cursor)
        window = self.widget.winfo_id()
        if self.retained:
            try:
                self.target = RetainedPreviewTarget(window, size, self.background, software=self.software)
            except (OSError, AttributeError):
                self.retained = False
            else:
                return
        try:
            self.target = HardwareMapTarget(window, size, software=self.software, retain_contents=True)
        except OSError:
            if self.software:
                raise
            self.target = HardwareMapTarget(window, size, software=True, retain_contents=True)
            self.software = True
        self.target.begin(size, self.background)
        self.target.end()

    def can_present(self, image):
        return self.source is image or (self.previous is not None and self.previous[0] is image)

    def retainable(self, image):
        return (self.retain_previous and image is not None
                and (isinstance(image, PreviewTextureRef) or math.prod(image.size) <= PREVIEW_TEXTURE_CACHE_PIXELS))

    def update_bitmap(self, image, pixels):
        if self.source is image:
            return
        if self.previous is not None and self.previous[0] is image:
            _, bitmap = self.previous
            self.previous = self.source, self.bitmap
            self.source, self.bitmap = image, bitmap
            self.pending_damage.clear()
            return
        target = self.target
        if isinstance(pixels, PreviewTexturePatch) and self.source is pixels.source:
            self.patch_bitmap(pixels.pixels)
        else:
            if isinstance(pixels, PreviewTexturePatch):
                pixels = pack_pixels(image, "BGRX")
            bitmap = None
            if self.software and self.previous is not None and self.previous[0].size == image.size:
                # Refill the spare without touching the currently displayed texture.
                _, spare = self.previous
                self.previous = None
                try:
                    target.write_bitmap(spare, (0, 0, *image.size), pixels)
                except OSError:
                    target.drop(spare)
                else:
                    bitmap = spare
            if bitmap is None:
                bitmap = target.bitmap(image.size, pixels, alpha=False)
                if self.previous is not None:
                    target.drop(self.previous[1])
            if self.retainable(self.source) and self.source.size == image.size:
                self.previous = self.source, self.bitmap
            else:
                target.drop(self.bitmap)
                self.previous = None
            self.bitmap = bitmap
            self.pending_damage.clear()
        self.source = image

    def patch_bitmap(self, patches):
        for bounds, data in patches:
            self.target.write_bitmap(self.bitmap, bounds, data)
            self.pending_damage.append(bounds)

    def damage_regions(self, size, left, top, ratio, marker):
        # A bilinear sample can reach one source pixel beyond a changed rect.
        edge = ratio + 1
        patches = self.pending_damage
        # Distant selections can stay separate. Coalesce edits with many
        # patches to keep the number of draw calls bounded.
        if len(patches) > 2:
            patches = (enclosing_rect(patches),)
        areas = [(left + x0 * ratio - edge, top + y0 * ratio - edge,
                  left + x1 * ratio + edge, top + y1 * ratio + edge)
                 for x0, y0, x1, y1 in patches]
        previous_marker = self.last_draw[1]
        if previous_marker != marker:
            # Restore both positions of the 28-pixel rotating player sprite.
            areas.extend(map(marker_rect, filter(None, (previous_marker, marker))))
        width, height = size
        regions = []
        for x0, y0, x1, y1 in areas:
            clipped = (max(0, math.floor(x0)), max(0, math.floor(y0)),
                       min(width, math.ceil(x1)), min(height, math.ceil(y1)))
            if clipped[0] >= clipped[2] or clipped[1] >= clipped[3]:
                continue
            # Nearby regions cost less as one clip. A distant marker should
            # not cause the draw to cover the entire area between them.
            for i in range(len(regions) - 1, -1, -1):
                other = regions[i]
                union = enclosing_rect((clipped, other))
                if rect_area(union) <= 2 * (rect_area(clipped) + rect_area(other)):
                    clipped = union
                    regions.pop(i)
            regions.append(clipped)
        return regions

    def present(self, source, viewport, image, pixels, pose, cursor):
        width, height = viewport.size
        scale = viewport.scale
        x, y = viewport.center
        marker = None
        if pose is not None:
            px, py = width / 2 + (pose.x - x) * scale, height / 2 + (y - pose.y) * scale
            if -16 <= px <= width + 16 and -16 <= py <= height + 16:
                marker = px, py, pose.heading
        stamp = viewport, marker, source
        same_source = self.source is image
        if same_source and self.last_draw == stamp and not self.pending_damage:
            return
        if self.target is None:
            self.warm(viewport.size, cursor)
        self.show()
        target = self.target
        self.update_bitmap(image, pixels)
        ratio = scale / source.scale
        image_width, image_height = image.size
        left = (width - image_width * ratio) / 2 + (source.center[0] - x) * scale
        top = (height - image_height * ratio) / 2 + (y - source.center[1]) * scale
        right = left + image_width * ratio
        bottom = top + image_height * ratio
        exposed = left > 0 or top > 0 or right < width or bottom < height
        overview = None
        clear = exposed
        if self.atlas is not None and exposed:
            atlas = self.atlas
            atlas_scale = scale / atlas.pixels_per_metre
            atlas_left = width / 2 + (atlas.left - x) * scale
            atlas_top = height / 2 + (y - atlas.top) * scale
            overview = atlas_scale, 0, 0, atlas_scale, atlas_left, atlas_top
            # The opaque overview and detailed texture will overwrite the
            # whole surface. Require a pixel of extra coverage on every edge.
            if (self.software and self.atlas_opaque and atlas_left <= -1 and atlas_top <= -1
                    and atlas_left + atlas.image.width * atlas_scale >= width + 1
                    and atlas_top + atlas.image.height * atlas_scale >= height + 1):
                clear = False
        projection = ratio, 0, 0, ratio, left, top
        if isinstance(target, RetainedPreviewTarget):
            self.present_retained(viewport, projection, marker, overview)
            self.finish_present(stamp, cursor)
            return
        detail_bounds = left, top, right, bottom
        stable = (self.last_draw is not None and self.last_draw[0] == viewport and self.last_draw[2] == source)
        prepared = None
        newly_prepared = False
        can_cache = (target.software and target.retain_contents and ratio != 1
                     and width * height <= PREVIEW_LARGE_ZOOM_TEXTURE_PIXELS)
        if can_cache and stable and same_source and not self.pending_damage:
            key = viewport, source, self.bitmap, self.atlas_bitmap
            newly_prepared = key != self.scaled_key
            prepared = self.prepare_scaled_view(key, projection, clear, overview, detail_bounds)
        else:
            self.scaled_key = None
            if self.scaled_surface is not None and (not can_cache or self.scaled_surface.surface_size != viewport.size):
                self.close_scaled_view()
        regions = (None,)
        # Keep the same sampling as a full paint when a texture patch is
        # shown during a scaled or fractional viewport transition.
        patch_aligned = not self.pending_damage or (ratio == 1 and left.is_integer() and top.is_integer())
        if prepared:
            # A covered view can patch the marker using the backing on its first draw.
            can_repair = not exposed or not newly_prepared
        else:
            can_repair = not exposed and (ratio == 1 or not target.software)
        if target.retain_contents and stable and can_repair and (same_source or self.pending_damage) and patch_aligned:
            regions = self.damage_regions(viewport.size, left, top, ratio, marker)
        if prepared:
            overview = None
            clear = False
            projection = 1, 0, 0, 1, 0, 0
        if regions:
            target.begin(viewport.size, self.background, clear=clear)
            try:
                if overview is not None:
                    target.transform(*overview)
                    if self.software:
                        target.draw_around(self.atlas_bitmap, detail_bounds)
                    else:
                        target.draw(self.atlas_bitmap)
                for damage in regions:
                    if damage:
                        target.transform()
                        target.push_clip(damage)
                    try:
                        self.draw_detail(viewport, projection, marker, damage, prepared or self.bitmap)
                    finally:
                        if damage:
                            target.pop_clip()
            finally:
                target.end()
        self.finish_present(stamp, cursor)

    def finish_present(self, stamp, cursor):
        self.last_draw = stamp
        self.pending_damage.clear()
        if self.widget.cget("cursor") != cursor:
            self.widget.configure(cursor=cursor)

    def present_retained(self, viewport, projection, marker, overview):
        from render import compass_sprite, hardware_sprite, map_scale_bar, player_sprite, scale_sprite

        target, sprites = self.target, self.sprites
        width, height = viewport.size
        player = (None, None)
        if marker is not None:
            x, y, heading = marker
            cosine, sine = math.cos(heading), math.sin(heading)
            bitmap, _ = hardware_sprite(target, sprites, "player", player_sprite)
            player = bitmap, (cosine, sine, -sine, cosine, x - 14 * cosine + 14 * sine,
                              y - 14 * sine - 14 * cosine)
        compass, _ = hardware_sprite(target, sprites, "north", compass_sprite)
        label, length = map_scale_bar(width, viewport.scale)
        scale_label, _ = hardware_sprite(target, sprites, (label, length), lambda: scale_sprite(label, length))
        target.present(viewport.size, self.atlas_bitmap if overview is not None else None, overview,
                       self.bitmap, projection, player, (compass, (1, 0, 0, 1, width / 2 - 10, 10)),
                       (scale_label, (1, 0, 0, 1, 8, height - 36)))

    def prepare_scaled_view(self, key, projection, clear, overview, detail_bounds):
        from windows import CompatibleMapSurface

        if not self.scaled_supported:
            return None
        try:
            if self.scaled_surface is None or self.scaled_surface.surface_size != key[0].size:
                self.close_scaled_view()
                self.scaled_surface = CompatibleMapSurface(self.target, key[0].size)
            if self.scaled_key != key:
                self.scaled_surface.compose(self.bitmap, projection, self.background, clear,
                                            self.atlas_bitmap, overview, detail_bounds)
                self.scaled_key = key
            return self.scaled_surface.bitmap.value
        except OSError:
            self.close_scaled_view()
            self.scaled_supported = False
            return None

    def close_scaled_view(self):
        if self.scaled_surface is not None:
            self.scaled_surface.close()
        self.scaled_surface = self.scaled_key = None

    def draw_detail(self, viewport, projection, marker, damage, bitmap):
        from render import compass_sprite, draw_hardware_sprite, map_scale_bar, player_sprite, scale_sprite

        target = self.target
        target.transform(*projection)
        target.draw(bitmap)
        if marker is not None and (damage is None or intersects(marker_rect(marker), damage)):
            px, py, heading = marker
            c, s = math.cos(heading), math.sin(heading)
            target.transform(c, s, -s, c, px, py)
            draw_hardware_sprite(target, self.sprites, "player", player_sprite, -14, -14)
        width, height = viewport.size
        compass_x, scale_y = width / 2 - 10, height - 36
        compass = damage is None or intersects(damage, (compass_x, 10, compass_x + 20, 30))
        scale = damage is None or damage[3] > scale_y
        if compass or scale:
            target.transform()
        if compass:
            draw_hardware_sprite(target, self.sprites, "north", compass_sprite, compass_x, 10)
        if scale:
            label, length = map_scale_bar(width, viewport.scale)
            draw_hardware_sprite(target, self.sprites, (label, length), lambda: scale_sprite(label, length),
                                 8, scale_y)

    def release_target(self):
        self.hide()
        self.close_scaled_view()
        if self.target is not None:
            self.target.close()
        self.target = self.bitmap = self.source = self.previous = None
        self.atlas = self.atlas_bitmap = None
        self.atlas_opaque = False
        self.sprites.clear()
        self.pending_damage.clear()
        self.invalidate()

    def close(self):
        self.release_target()
        self.widget.destroy()


class SoftwareDrivingSurface(NativePreview):
    """Present a pre-rotated software raster with independent navigation."""

    def __init__(self, canvas):
        super().__init__(canvas, software=True)
        self.last_presented = self.smooth_since = None
        self.zoom_texture = None
        self.composition_allowed = True
        self.composited = False
        self.pending_bitmap = False
        self.compositor_busy_since = None

    def warm(self, size, cursor):
        from windows import CompositedMapTarget

        if self.composition_allowed:
            self.show()
            self.widget.configure(cursor=cursor)
            try:
                self.target = CompositedMapTarget(self.widget.winfo_id(), size)
            except OSError:
                self.composition_allowed = False
            else:
                self.composited = True
                return
        super().warm(size, cursor)

    def hide(self):
        super().hide()
        self.compositor_busy_since = None

    def compositor_busy(self):
        now = perf_counter()
        if self.compositor_busy_since is None:
            self.compositor_busy_since = now
        elif now - self.compositor_busy_since > 0.75:
            raise OSError("Minimap compositor stopped accepting frames")

    def clear_zoom_texture(self):
        if self.zoom_texture is not None:
            _, bitmap = self.zoom_texture
            if bitmap != self.bitmap:
                self.target.drop(bitmap)
            self.zoom_texture = None

    def keep_zoom_texture(self, image):
        if self.source is not image or self.bitmap is None or image.width * image.height > 1_000_000:
            return False
        self.clear_zoom_texture()
        self.zoom_texture = image, self.bitmap
        return True

    def restore_zoom_texture(self, image):
        held = self.zoom_texture
        if held is None or held[0] is not image:
            return False
        self.zoom_texture = self.source, self.bitmap
        self.source, self.bitmap = held
        self.invalidate()
        return True

    def update_bitmap(self, image, pixels):
        if self.source is image:
            return
        held = self.zoom_texture[1] if self.zoom_texture is not None else None
        if self.bitmap is not None and self.bitmap != held and self.source.size == image.size:
            try:
                self.target.write_bitmap(self.bitmap, (0, 0, *image.size), pixels)
            except OSError:
                pass  # A target that cannot refill the bitmap can still replace it.
            else:
                self.source = image
                return
        bitmap = self.target.bitmap(image.size, pixels, alpha=False)
        if self.bitmap != held:
            self.target.drop(self.bitmap)
        self.source, self.bitmap = image, bitmap

    def has_rotation_headroom(self):
        return self.smooth_since is not None and self.last_presented - self.smooth_since >= 0.40

    def present_driving(self, view, image, pixels, position, player, pose, bitmap_scale=1):
        try:
            self.draw_driving(view, image, pixels, position, player, pose, bitmap_scale)
        except OSError:
            if not self.composited:
                raise
            # Textures belong to their target. Recreate them from the same map image.
            self.target.close()
            self.target = self.source = self.bitmap = self.zoom_texture = None
            self.composition_allowed = self.composited = False
            self.compositor_busy_since = self.last_presented = self.smooth_since = None
            self.sprites.clear()
            self.invalidate()
            if pixels is None:
                pixels = pack_pixels(image, "BGRX")
            self.draw_driving(view, image, pixels, position, player, pose, bitmap_scale)

    def draw_driving(self, view, image, pixels, position, player, pose, bitmap_scale):
        from render import draw_native_navigation

        heading = pose.heading - view.rotation
        speed = round(pose.speed * 2.236936)
        projection = view.size, position, view.scale, view.rotation, bitmap_scale
        marker = *player, heading
        stamp = projection, marker, speed
        previous = self.last_draw
        same_source = self.source is image
        if same_source and previous == stamp and not self.pending_bitmap:
            return
        if self.target is None:
            self.warm(view.size, "")
        self.show()
        target = self.target
        if self.composited and not target.ready():
            self.compositor_busy()
            return
        self.update_bitmap(image, pixels)
        if self.composited:
            self.pending_bitmap |= not same_source
        regions = (None,)
        if (same_source and previous and previous[0] == projection and target.retain_contents
                and bitmap_scale == 1 and all(value == int(value) for value in position)
                and self.has_rotation_headroom()):
            width, height = view.size
            left, top = position
            if (left <= 0 and top <= 0 and left + image.width * bitmap_scale >= width
                    and top + image.height * bitmap_scale >= height):
                # Keep unchanged map pixels and restore the old marker
                # position from the same opaque texture before drawing it again.
                regions = self.damage_regions(view.size, left, top, bitmap_scale, marker)
                if previous[2] != speed:
                    regions.append((max(0, width - 78), max(0, height - 36), width, height))
        if not regions:
            self.last_draw = stamp
            return
        target.begin(view.size, self.background, clear=self.composited)
        try:
            for region in regions:
                if region is not None:
                    target.transform()
                    target.push_clip(region)
                try:
                    target.transform(bitmap_scale, 0, 0, bitmap_scale, *position)
                    target.draw(self.bitmap)
                    draw_native_navigation(target, self.sprites, view, player, heading, speed)
                finally:
                    if region is not None:
                        target.pop_clip()
        finally:
            submitted = target.end()
        if self.composited and not submitted:
            self.compositor_busy()
            return
        self.pending_bitmap = False
        self.compositor_busy_since = None
        self.last_draw = stamp
        presented = perf_counter()
        # Give the display loop time to recover from a missed 60 Hz interval.
        if self.last_presented is None or presented - self.last_presented > 0.017:
            self.smooth_since = presented
        self.last_presented = presented


class PreviewTeleports:
    def __init__(self, preview):
        self.preview, self.view = preview, preview.view
        self.store = TeleportStore(preview.view.data_folder / "teleports")
        self.pending = self.job = None
        self.placing = False
        self.panel = tk.Frame(preview.window, bg=theme.PANEL, padx=18, pady=8)
        self.panel.pack(fill="x", before=preview.canvas)
        self.saved = theme.menu_button(self.panel, "Saved teleports ▾")
        self.menu = theme.menu(self.saved, postcommand=self.fill_menu)
        self.saved.configure(menu=self.menu)
        self.saved.pack(side="left")
        new = self.view.button(self.panel, "New teleport", self.place)
        new.pack(side="left", padx=5)
        tooltip(new, "Click a road on this map to place a named teleport.")
        self.name = theme.entry(self.panel, width=20)
        self.name.pack(side="left", padx=5)
        self.name.bind("<ButtonPress-1>", self.focus_name)
        self.name.bind("<FocusOut>", lambda _event: preview.keys.end_text_input())
        self.name.bind("<Return>", lambda _event: self.save())
        self.save_button = self.view.button(self.panel, "Save", self.save, role="primary")
        self.save_button.configure(state="disabled")
        self.save_button.pack(side="left")
        self.message = tk.Label(self.panel, text="Go to a saved location in single-player.", bg=theme.PANEL,
                                fg=theme.MUTED, anchor="w", wraplength=300)
        self.message.pack(side="left", padx=8, fill="x", expand=True)
        self.pin = tk.Label(preview.window, text="◆", bg=theme.BG, fg=theme.ACCENT, padx=2)

    def focus_name(self, _event=None):
        if self.preview.keys.begin_text_input():
            self.name.focus_set()
            return None
        return "break"

    def place(self):
        self.placing = True
        self.message.configure(text="Click a road for the new teleport.")

    def pick(self, x, y, scale):
        if not self.placing or self.preview.map_id != self.view.level:
            return
        graph = self.view.drift.graph_for_scene()
        pose = self.view.pose
        if graph is None:
            self.message.configure(text="Preparing the road data…")
            return
        height = pose.z if pose else 0.0
        hit = graph.snap((x, y, height), max(2, min(MAX_WAYPOINT_SNAP, 8 / scale)))
        if hit is None:
            self.message.configure(text="Click closer to a road.")
            return
        _, point = hit
        self.pending = point[:3], math.remainder(pose.heading, math.tau) if pose else 0.0
        self.placing = False
        self.message.configure(text="Name this teleport, then save it.")
        self.save_button.configure(state="normal")
        self.focus_name()

    def save(self):
        if self.pending is None or self.preview.map_id != self.view.level:
            return
        try:
            point = self.store.add(self.preview.map_id, self.name.get().strip(), *self.pending)
        except (OSError, ValueError) as error:
            self.message.configure(text=str(error) if isinstance(error, ValueError) else "Could not save this teleport.")
            return
        self.pending = None
        self.pin.place_forget()
        self.preview.keys.end_text_input()
        self.name.delete(0, "end")
        self.save_button.configure(state="disabled")
        self.message.configure(text=f"Saved {point.name}.")

    def fill_menu(self):
        self.menu.delete(0, "end")
        try:
            points = self.store.load(self.preview.map_id)
        except (OSError, ValueError):
            self.menu.add_command(label="Saved teleports unavailable", state="disabled")
            return
        if not points:
            self.menu.add_command(label="No saved teleports", state="disabled")
        can_go = self.view.teleport_allowed(self.preview.map_id)
        for point in points:
            self.menu.add_command(label=point.name, command=lambda point=point: self.go(point),
                                  state="normal" if can_go else "disabled")
        if points and not can_go:
            self.message.configure(text="Enable BeamNG MCP in single-player to teleport.")

    def go(self, point):
        if self.job is not None or not self.view.teleport_allowed(self.preview.map_id):
            return
        self.job = self.view.teleport_to_saved(self.preview.map_id, point, self.preview)
        self.message.configure(text=f"Teleporting to {point.name}…")
        self.preview.window.after(25, self.finish)

    def finish(self):
        if self.preview.teleports is not self:
            return
        if self.job.done():
            try:
                message = self.job.result()
            except (OSError, ValueError):
                message = "BeamNG did not confirm the teleport."
            self.message.configure(text=message)
            self.job = None
        else:
            self.preview.window.after(25, self.finish)

    def draw(self, viewport):
        if self.pending is None:
            return
        x, y, _ = self.pending[0]
        width, height = viewport.size
        xp = width / 2 + (x - viewport.center[0]) * viewport.scale
        yp = height / 2 + (viewport.center[1] - y) * viewport.scale
        if 0 <= xp < width and 0 <= yp < height:
            self.pin.place(in_=self.preview.canvas, x=round(xp), y=round(yp), anchor="center")
            self.pin.lift()
        else:
            self.pin.place_forget()


class MapPreview:
    def __init__(self, overlay, route, title, saved, *, map_id=None, map_name=None, map_fingerprint=None,
                 load_scene=None, scene=None, library=None):
        self.view, self.route, self.saved = overlay, route, saved
        self.editor = None
        self.relay_origin = None
        self.route_generation = 0
        self.timer = None
        self.job = self.job_cancel = self.rendered = self.photo = self.drag_start = None
        self.deferred_job = None
        self.frame = self.frame_photo = self.presented = None
        self.frame_pixels = None
        self.texture_job = None
        self.atlas_job = self.atlas_scene = None
        self.atlas_smoothed = False
        self.first_presented_at = None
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
        self.teleports = None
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
        self.teleport_button = overlay.button(header, "Teleports", self.open_teleports)
        if not self.external_map and not self.library and not overlay.args.demo:
            self.teleport_button.pack(side="right", padx=(0, 3))
        self.live_review = None
        if not self.library and not self.external_map and overlay.relay_live:
            self.live_review = overlay.button(header, "Review Online", overlay.review_online)
            if overlay.relay_live.review_uri:
                self.live_review.pack(side="right", padx=3)
        self.edit_button = overlay.button(header, "Edit route", overlay.open_route_editor, role="primary")
        tk.Frame(self.window, height=1, bg=theme.DIVIDER).pack(fill="x")
        self.canvas = tk.Canvas(self.window, bg=theme.MAP_BG, borderwidth=0, highlightthickness=0, cursor="fleur")
        self.canvas.pack(fill="both", expand=True)
        self.player_pins = PlayerPins(self.canvas)
        hud = getattr(overlay, "hardware_map", None)
        self.native = (NativePreview(self.canvas, software=hud is None or hud.disabled, retain_previous=True,
                                     retained=True)
                       if not library and sys.platform == "win32" else None)
        self.presentation_timer = PresentationTimer()
        self.input_update = False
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
        if self.teleports is not None:
            self.teleports.panel.destroy()
            self.teleports.pin.destroy()
            self.teleports = None
        self.teleport_button.pack_forget()
        self.disable_retained_preview()
        self.edit_button.pack_forget()
        self.heading.configure(text=f"Edit drift route · {self.map_name}")
        editor.mount(self, name, state)

    def open_teleports(self):
        if self.teleports is None and not self.library and self.map_id == self.view.level:
            self.teleports = PreviewTeleports(self)

    def editor_changed(self):
        plan = self.editor.preview
        if not self.update_waypoint_selection(plan):
            self.route_generation += 1
        self.fit_button.configure(text="Fit route" if plan and plan.waypoints else "Fit map")
        self.request_view_update()

    def update_waypoint_selection(self, plan):
        frame = self.road_cache.editor_frame
        surface = self.native
        if (frame is None or surface is None or surface.source is not frame.image or self.frame is not frame.image
                or self.job is not None or not self.rendered or self.rendered[2] != self.route_generation
                or self.road_cache.editor_route is not plan
                or self.road_cache.editor_guide != (not self.editor.off_map and self.view.drift_guidance)):
            return False
        selection = self.editor.move_index
        if selection != frame.selection:
            # Selection can change without increasing the route revision.
            self.recent_frames.clear()
            try:
                patches = frame.select(selection)
                surface.patch_bitmap(patches)
            except (OSError, ValueError, MemoryError):
                self.use_tk()
                return False
        return True

    def fit_editor(self):
        if self.editor.preview and self.editor.preview.waypoints:
            self.fit()
        elif not self.external_map and self.view.pose:
            self.center = self.view.pose.x, self.view.pose.y
            self.range = self.view.range
            self.request_view_update()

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
            bounds = scene.road_bounds
            roads = (bounds[0:2], bounds[2:4]) if bounds else (node for nodes, _ in level.roads for node in nodes)
            viewport = fitted_view(chain(terrain, level.points, roads))
        else:
            viewport = None
        self.awaiting_map = not scene and not route
        if viewport:
            self.center, self.range = viewport
        elif not self.external_map and self.view.pose:
            self.center = self.view.pose.x, self.view.pose.y
        self.request_view_update()

    def zoom(self, direction):
        self.awaiting_map = False
        target = zoom_distance(self.range, direction)
        if self.range != target:
            self.range = target
            self.last_zoom = perf_counter()
            self.last_zoom_direction = direction
            self.request_view_update()

    def start_pan(self, event):
        span = min(self.canvas.winfo_width(), self.canvas.winfo_height())
        self.drag_start = event.x, event.y, self.center, 2 * self.range / max(span, 1)

    def pan(self, event):
        if not self.drag_start:
            return
        self.awaiting_map = False
        x, y, center, scale = self.drag_start
        self.center = center[0] - (event.x - x) * scale, center[1] + (event.y - y) * scale
        self.request_view_update()

    def end_pan(self, event):
        drag = self.drag_start
        self.drag_start = None
        if self.teleports and drag and math.hypot(event.x - drag[0], event.y - drag[1]) < 5:
            _, _, center, metres_per_pixel = drag
            x = center[0] + (event.x - self.canvas.winfo_width() / 2) * metres_per_pixel
            y = center[1] - (event.y - self.canvas.winfo_height() / 2) * metres_per_pixel
            self.teleports.pick(x, y, 1 / metres_per_pixel)

    def request_view_update(self):
        if self.timer is not None and not self.input_update and self.keys.visible is not False:
            self.input_update = True
            self.window.after_cancel(self.timer)
            self.timer = self.window.after(0, self.update)

    def disable_retained_preview(self):
        if self.native is None or not self.native.retained:
            return
        self.native.retained = False
        if not isinstance(self.native.target, RetainedPreviewTarget):
            return
        self.native.release_target()
        self.cancel_atlas()
        self.atlas_scene = self.presented = self.frame_pixels = None
        self.atlas_smoothed = False

    def use_tk(self):
        self.cancel_atlas()
        self.native.close()
        self.native = self.presented = self.frame_pixels = None
        if isinstance(self.frame, PreviewTextureRef):
            self.rendered = self.frame = self.frame_photo = None
        if any(isinstance(frame, PreviewTextureRef) for _, frame, _ in self.recent_frames):
            self.recent_frames.clear()
        if self.texture_job:
            self.texture_job[1].cancel()
            self.texture_job = None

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

    def prepare_atlas(self, scene, now):
        if self.atlas_scene is not scene:
            if self.native.atlas is not None:
                self.native.set_atlas(None)
            self.atlas_scene = None
            self.atlas_smoothed = False
        if self.atlas_job is not None and self.atlas_job[0] is not scene:
            self.cancel_atlas()
        if self.atlas_job is not None and (smooth := self.atlas_job[2]) is not None:
            if now - self.last_input < 0.25:
                smooth.ready.clear()
            elif not smooth.ready.is_set():
                smooth.ready.set()
        if self.atlas_job is not None and self.atlas_job[1].done() and now - self.last_input >= 0.25:
            finished, future, smooth = self.atlas_job
            self.atlas_job = None
            self.atlas_scene = finished
            self.atlas_smoothed = smooth is not None
            try:
                atlas = future.result()
            except (OSError, ValueError, MemoryError):
                atlas = None
            try:
                if atlas is not None:
                    self.native.set_atlas(atlas)
                    if finished.driving_overview_smooth and atlas[0] is finished.driving_layer:
                        self.atlas_smoothed = True
            except OSError as error:
                if error.errno == 0x8899000C:
                    raise
        if (scene is None or self.atlas_job is not None or self.job is not None
                or now - self.last_input < 0.25 or self.rendered[1] is not scene):
            return
        if self.atlas_scene is not scene:
            self.atlas_job = scene, self.worker.submit(prepare_preview_atlas, scene, opaque=self.native.software), None
            return
        worker = getattr(self.view, "raster_cache_worker", None)
        if (worker is not None and self.first_presented_at is not None and scene.segments and not self.atlas_smoothed
                and now - max(self.first_presented_at, self.last_input) >= 0.65):
            smooth = PreviewOverviewWork()
            future = worker.submit(prepare_preview_atlas, scene, opaque=self.native.software, smooth=smooth)
            self.atlas_job = scene, future, smooth

    def cancel_atlas(self):
        if self.atlas_job is not None:
            _, future, smooth = self.atlas_job
            self.atlas_job = None
            if smooth is not None:
                smooth.cancel()
            future.cancel()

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

    def player_pose(self):
        pose = self.view.pose if self.tracks_player else None
        received = getattr(self.view, "pose_received_at", None)
        if pose is not None and received is not None:
            return pose.for_display(perf_counter() - received, self.view.pose_heading_rate,
                                    self.view.pose_sample_interval)
        return pose

    def draw_player_marker(self):
        points = None
        pose = self.player_pose()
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

    def use_frame(self, key, pixels, photo=None, texture=None):
        if self.rendered is not None:
            previous = self.frame
            if self.native is None:
                retain = math.prod(previous.size) <= 3_500_000
            else:
                retain = (self.native.source is previous and previous.size == pixels.size
                          and self.rendered[1:] == key[1:])
                if retain and not self.native.retainable(previous):
                    before, after = self.rendered[0], key[0]
                    retain = (self.native.retain_previous and before.center == after.center
                              and before.zoom != after.zoom
                              and math.prod(previous.size) <= PREVIEW_LARGE_ZOOM_TEXTURE_PIXELS)
                    if retain:
                        # The native texture already owns the pixels. Its spare
                        # zoom view does not need to hold a second CPU image.
                        previous = self.native.source = PreviewTextureRef(previous.size)
            if retain:
                cached_photo = None if isinstance(previous, PreviewTextureRef) else self.frame_photo
                self.recent_frames.append((self.rendered, previous, cached_photo))
        self.rendered, self.frame, self.frame_photo = key, pixels, photo
        self.frame_pixels = texture
        self.zoom_frames.clear()

    def prepare_native_pixels(self):
        if self.texture_job is not None and self.texture_job[1].done():
            source, job = self.texture_job
            self.texture_job = None
            if source is self.frame:
                try:
                    self.frame_pixels = job.result()
                except (ValueError, OSError, MemoryError):
                    self.use_tk()
                    return
        if self.frame_pixels is None and not self.native.can_present(self.frame) and self.texture_job is None:
            if isinstance(self.frame, PreviewTextureRef):
                self.rendered = self.frame = self.frame_photo = None
                self.recent_frames.clear()
                return
            self.texture_job = self.frame, self.worker.submit(pack_pixels, self.frame, "BGRX")

    def reuse_frame(self, key):
        viewport = key[0]
        for index in range(len(self.recent_frames) - 1, -1, -1):
            previous, pixels, photo = self.recent_frames[index]
            source = previous[0]
            if self.native is None:
                movement = max(abs(a - b) for a, b in zip(viewport.center, source.center)) * viewport.scale
                usable = movement <= source.padding / 2
            else:
                usable = source.center == viewport.center and self.native.can_present(pixels)
            if (previous[1:] == key[1:] and source.size == viewport.size and source.zoom == viewport.zoom
                    and usable):
                del self.recent_frames[index]
                self.use_frame(previous, pixels, photo)
                return True
        return False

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
            if perf_counter() - self.last_zoom >= 0.10:
                return True
            # Wait for wheel bursts to settle unless the current bitmap can no longer cover most of the view.
            ratio = viewport.scale / source.scale
            spare = min((span + 2 * source.padding) * ratio - span for span in viewport.size) / 2
            return spare - movement < -0.12 * min(viewport.size)
        return movement > source.padding / 2

    def hand_off_editor_image(self, key):
        previous = self.road_cache.editor_frame
        native = self.native
        if (previous is None or native is None or native.target is None or native.source is not self.frame
                or self.rendered is None
                or self.rendered[:2] != key[:2] or self.rendered[2] == key[2]
                or self.texture_job is not None or (self.zoom_job is not None and not self.zoom_job[2].done())):
            return None
        if previous.reuse_source is self.frame:
            return self.frame
        if previous.image is not self.frame or math.prod(self.frame.size) < 2_000_000:
            return None
        if any(image is self.frame for _, image, _ in self.recent_frames):
            self.recent_frames.clear()
        # The bitmap remains visible while the worker exclusively owns the CPU image.
        source = PreviewTextureRef(self.frame.size)
        self.frame = native.source = source
        return source

    def update(self):
        input_update = self.input_update
        self.input_update = False
        visible = self.keys.visible is not False
        now = perf_counter()
        moving = visible and (self.drag_start is not None or now - self.last_zoom <= 0.16
                              or (self.tracks_player and self.view.pose and self.view.pose.speed >= 0.25))
        self.presentation_timer.set_active(bool(moving))
        pending = input_update or any(job is not None for job in (self.job, self.scene_job, self.atlas_job, self.texture_job))
        self.timer = self.window.after(8 if visible and (moving or pending) else 45, self.update)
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
            if self.atlas_job is not None and self.atlas_job[2] is not None and not self.atlas_job[1].done():
                self.cancel_atlas()
            return
        size = self.canvas.winfo_width(), self.canvas.winfo_height()
        if min(size) <= 2:
            return
        viewport = MapViewport(size, self.center, self.range)
        viewport_changed = self.requested != viewport
        if viewport_changed:
            previous = self.requested
            if previous is not None and previous.zoom == viewport.zoom:
                lead = viewport.padding * 0.4 / viewport.scale
                self.pan_lead = tuple(max(-lead, min(lead, (a - b) * 3))
                                      for a, b in zip(viewport.center, previous.center))
            else:
                self.pan_lead = (0, 0)
            self.requested, self.last_input = viewport, now
        key = viewport, scene, self.route_generation
        if self.rendered is None and self.job is None and self.editor is None and not self.external_map:
            cached = getattr(self.view, "preview_opening_frame", None)
            if cached is not None:
                cached_view, cached_scene, cached_route, cached_saved, image = cached
                if (cached_view == viewport and cached_scene is scene
                        and cached_route is self.route and cached_saved == self.saved):
                    self.use_frame(key, image)
        # Restore an exact previous view before a finished render can replace it.
        restored_view = (self.native is not None and self.rendered is not None
                         and self.rendered[0] != viewport
                         and (viewport_changed or self.rendered[0].zoom != viewport.zoom)
                         and self.reuse_frame(key))
        # Give new pointer input one draw with the existing texture before a
        # full-size upload. Commit on the next update even in a continuous drag.
        frame_ready = self.job is not None and self.job[1].done()
        if self.job_cancel is not None and not frame_ready:
            current = self.rendered
            # A reversal can leave a complete texture for the current zoom
            # on screen. Skip the other zoom's remaining work in that case.
            if (current is not None and current[0].zoom == viewport.zoom
                    and self.job[0][0].zoom != viewport.zoom
                    and self.native is not None and self.native.can_present(self.frame)
                    and not self.needs_frame(*key)):
                self.job_cancel.set()
            else:
                self.job_cancel.clear()
        if frame_ready and restored_view:
            self.job = self.job_cancel = self.deferred_job = None
        elif (frame_ready and viewport_changed and self.native is not None and self.native.target is not None
                and self.deferred_job is not self.job and self.rendered[1:] == key[1:]):
            self.deferred_job = self.job
        elif frame_ready:
            rendered, future = self.job
            self.job = self.job_cancel = None
            self.deferred_job = None
            new_content = self.rendered is None or self.rendered[1:] != key[1:]
            needs_detail = not new_content and self.needs_frame(*key)
            closer_zoom = (needs_detail
                           and abs(math.log(rendered[0].zoom / viewport.zoom))
                           < abs(math.log(self.rendered[0].zoom / viewport.zoom)))
            # Ignore a same-scale pan result that would use up margins still
            # available in the detail texture already on screen.
            stale_pan = (not new_content and not needs_detail and self.native is not None
                         and rendered[0].size == self.rendered[0].size == viewport.size
                         and rendered[0].zoom == self.rendered[0].zoom == viewport.zoom
                         and max(abs(a - b) for a, b in zip(rendered[0].center, viewport.center))
                         * viewport.scale > viewport.padding / 2)
            if rendered[1:] == key[1:] and not stale_pan and (
                    new_content or rendered[0].zoom == viewport.zoom or closer_zoom):
                try:
                    frame = future.result()
                except (ValueError, OSError, MemoryError, tk.TclError):
                    self.status.configure(text="Could not draw this map preview.")
                    return
                if frame is not None:
                    pixels, texture = frame
                    if (self.first_presented_at is None and self.editor is None and not self.external_map
                            and scene is not None and rendered[0] == viewport
                            and math.prod(pixels.size) <= PREVIEW_TEXTURE_CACHE_PIXELS):
                        self.view.preview_opening_frame = viewport, scene, self.route, self.saved, pixels
                    self.use_frame(rendered, pixels, texture=texture if self.native else None)
                    self.status.configure(text=self.map_status(scene))
        native_ready = self.native is not None and (self.native.target is not None or
                       (self.first_presented_at is not None and now - max(self.first_presented_at, self.last_input) >= 0.12))
        if self.native is not None and self.rendered and self.first_presented_at is not None:
            self.prepare_native_pixels()
            native_ready = native_ready and self.native is not None and (
                self.native.can_present(self.frame) or self.frame_pixels is not None)
        if native_ready and self.rendered:
            try:
                pose = self.player_pose()
                self.native.present(self.rendered[0], viewport, self.frame, self.frame_pixels, pose,
                                    self.canvas.cget("cursor"))
                self.prepare_atlas(scene, now)
                if self.photo is not None:
                    self.canvas.itemconfigure(self.image, image="")
                    self.photo = self.frame_photo = None
                self.frame_pixels = None
                self.presented = viewport, self.rendered
            except (OSError, ValueError, MemoryError, tk.TclError):
                if self.native.retained:
                    self.disable_retained_preview()
                    native_ready = False
                else:
                    self.use_tk()
        if self.native is None or not native_ready:
            if self.needs_frame(*key):
                self.reuse_frame(key)
            self.prepare_zoom(viewport, now)
            self.present(viewport)
            if self.presented and self.first_presented_at is None:
                self.first_presented_at = perf_counter()
            self.draw_player_marker()
        if self.presented:
            visible = self.presented[0]
            if self.teleports:
                self.teleports.draw(visible)
            points = self.view.player_locations(self.map_id) if not self.external_map else ()
            pose = self.player_pose() if points else None
            self.player_pins.draw(points, visible.size, visible.center, visible.scale,
                                  own=(pose.x, pose.y) if pose else None)
        if not self.job and self.needs_frame(*key):
            editor = self.editor
            route = editor.preview if editor else self.route
            dragging = self.drag_start is not None or (editor and editor.pointer is not None)
            if dragging and now - self.last_input < 0.065:
                center = tuple(a + b for a, b in zip(viewport.center, self.pan_lead))
                if (self.native is not None and self.rendered is not None and self.rendered[1] is scene
                        and self.rendered[0].size == size and self.rendered[0].zoom == viewport.zoom):
                    scale = viewport.scale
                    center = tuple(old + round((new - old) * scale) / scale
                                   for old, new in zip(self.rendered[0].center, center))
                key = MapViewport(size, center, viewport.zoom), scene, self.route_generation
            reuse_source = self.hand_off_editor_image(key) if editor and route is not None else None
            background = (self.native is not None and self.native.target is not None
                          and self.rendered[1:] == key[1:])
            self.job_cancel = Event() if background and editor is None else None
            self.job = key, self.worker.submit(draw_preview_frame, self.view.draw_map, size, scene, route,
                                               not editor and self.saved, key[0].center, viewport.zoom,
                                               native=self.native is not None and self.first_presented_at is not None,
                                               background=background,
                                               selected_waypoint=editor.move_index if editor else None,
                                               drift_guide=bool(editor and not editor.off_map and self.view.drift_guidance),
                                               padding=viewport.padding, road_cache=self.road_cache, edit=editor is not None,
                                               reuse_source=reuse_source, cancelled=self.job_cancel)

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
        self.player_pins.close()
        if self.timer is not None:
            self.window.after_cancel(self.timer)
        self.presentation_timer.set_active(False)
        self.cancelled.set()
        self.cancel_atlas()
        if self.job_cancel is not None:
            self.job_cancel.set()
        self.worker.shutdown(wait=False, cancel_futures=True)
        if self.zoom_worker:
            self.zoom_worker.shutdown(wait=False, cancel_futures=True)
        if self.native:
            self.native.close()
        self.keys.close()
        self.window.destroy()
