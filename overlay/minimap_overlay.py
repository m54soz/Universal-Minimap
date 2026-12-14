"""Universal Minimap as a standalone Windows overlay."""

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser, Error as ConfigError
from copy import copy
from dataclasses import replace
from functools import partial
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import re
import sys
from threading import Event, Thread
import time
import tkinter as tk
from tkinter import messagebox
from traceback import format_exception
import webbrowser
from zipfile import BadZipFile

from app_updates import LATEST_RELEASE, download_update, find_update, read_build
from beamng_data import (CameraReader, LevelData, LevelLog, MotionPortError, MotionReceiver, Pose, load_level,
                         read_motion_settings, safe_level)
from drift import RouteStore
from drift_arrows import ARROW_MODES, RoadArrows
from drift_editor import DriftEditor
from install_overlay import SYNC_FOLDER, documents_install
from live_reload import APP_ICON, RELOAD_EXIT, ReloadSession
from map_cache import read_portable, write_bytes
from map_library import MapLibrary, map_page
from map_preview import PlayerPins, MapPreview, MapViewport, NativePreview, SoftwareDrivingSurface, draw_native_map
from native_raster import DrivingTrail, available as raster_available
from relay_browser import RelayRouteBrowser
from relay_catalog import MAP_CATALOG, CatalogError, CatalogRoute, map_label, request
from relay_link import LIVE_NOTICE, LinkError, LinkWindow, RelayAccess, RelayLive, inspect_account
from relay_maps import cache_fingerprint, import_map_cache
from relay_sync import RelaySync
from relay_upload import read_linked_account, read_sync_key, set_offline_mode
from tooltips import tooltip
import ui_theme as theme
from windows import (OVERLAY_TITLE, PresentationTimer, WindowPlacement, ZoomKeys, lower_worker_priority, overlay_running,
                     valid_geometry)


BG = theme.MAP_BG
HEADER = theme.SURFACE
TEXT = theme.TEXT
SUBTLE = theme.MUTED
APP_UPDATE_INTERVAL = 5 * 60
DRIVING_PRESENT_POLL_MS = 6
CATALOG_ZOOM_MARGIN = 0.175  # Room for one 1.35x zoom-out step.
CAMERA_DISPLAY_LEAD = 0.085
DRIVING_FRAME_INTERVAL = 1 / 36
DRIVING_LAYOUT_SETTLE_SECONDS = 1.0
DRIVING_DETAIL_LEAD_SECONDS = 0.18
ROAD_PREFETCH_INTERVAL = 0.075
ROAD_PREFETCH_MIN_SPEED = 15
OVERVIEW_IDLE_SECONDS = 2.0
DRIVING_LARGE_FRAME_INTERVAL = 1 / 24
DRIVING_PIXELS_PER_SECOND = 10_500_000


def find_game():
    local_ini = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "BeamNG" / "BeamNG.drive.ini"
    try:
        for line in local_ini.read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.partition("=")
            if key.strip().casefold() == "installpath":
                path = Path(value.strip().strip('"'))
                if path.is_absolute() and (path / "content" / "levels").is_dir():
                    return path
                break
    except (OSError, ValueError):
        pass
    steam = Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Steam"
    steam_roots = [steam]
    if sys.platform == "win32":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                location, _ = winreg.QueryValueEx(key, "SteamPath")
            if isinstance(location, str) and Path(location).is_absolute():
                steam_roots.insert(0, Path(location))
        except OSError:
            pass
    libraries = list(steam_roots)
    for root in dict.fromkeys(steam_roots):
        try:
            with (root / "steamapps" / "libraryfolders.vdf").open(encoding="utf-8-sig", errors="replace") as stream:
                text = stream.read(1024 * 1024)
        except OSError:
            continue
        for saved in re.findall(r'^\s*"path"\s*"((?:[^"\\]|\\.)*)"', text, re.MULTILINE):
            library = Path(saved.replace("\\\\", "\\"))
            if library.is_absolute():
                libraries.append(library)
    candidates = [library / "steamapps" / "common" / "BeamNG.drive" for library in libraries]
    for drive in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        candidates.append(Path(f"{drive}:/SteamLibrary/steamapps/common/BeamNG.drive"))
    return next((path for path in candidates if (path / "content" / "levels").is_dir()), candidates[0])


def default_profile(game):
    startup = ConfigParser(interpolation=None)
    try:
        startup.read(game / "startup.ini", encoding="utf-8-sig")
        user_path = startup.get("filesystem", "UserPath", fallback="").strip().strip('"')
        if user_path:
            folder = (game / user_path).resolve()
            current = folder / "current"
            if (folder / "beamng.log").is_file() and not (current / "beamng.log").is_file():
                return folder
            return current if current.is_dir() else folder
    except (OSError, ValueError, ConfigError):
        pass
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "BeamNG/BeamNG.drive/current"


def relay_sync_folder(installation=None):
    return (installation or documents_install()) / SYNC_FOLDER


def configured_installation(path):
    try:
        with path.open("rb") as source:
            options = json.loads(source.read(4096))
        saved = options.get("installation") if isinstance(options, dict) else None
        if isinstance(saved, str) and Path(saved).is_absolute():
            return Path(saved)
    except (OSError, ValueError):
        pass
    return documents_install()


def detect_sync_folder(args, data_folder, scripts_folder):
    if args.relay_sync_folder is not None:
        return args.relay_sync_folder.resolve()
    installation = args.install_folder
    if installation is None:
        installation = (scripts_folder if (scripts_folder / "Start Universal Minimap.cmd").is_file()
                        else configured_installation(data_folder / "relay-sync-location.json"))
    return relay_sync_folder(installation.resolve())


def read_arrow_mode(path):
    if path is not None:
        try:
            with path.open("rb") as stream:
                settings = json.loads(stream.read(2048))
            mode = settings.get("mode") if isinstance(settings, dict) else None
            if isinstance(mode, str) and mode in ARROW_MODES:
                return mode
        except (OSError, ValueError):
            pass
    return "both"


def map_layers(game, profile, level, cache_folder=None, shared_folder=None, relay_inbox=None, *, prepare_driving=False):
    from render import MapLayers
    scene = MapLayers(load_level(game, profile, level, cache_folder, shared_folder, relay_inbox,
                                 identify_raster=cache_folder is not None))
    if prepare_driving:
        scene.prepare_driving()
    return scene


def scan_level_log(snapshot):
    snapshot.read()
    return snapshot


def runtime_layers(api, level, existing):
    from render import MapLayers
    roads = api.navgraph(level)
    if not roads:
        return None
    data = LevelData(existing.name, roads, existing.points, existing.terrain, True, existing.cache_entry,
                     source_fingerprint=existing.source_fingerprint)
    data.save_cache(identify_raster=True)
    scene = MapLayers(data)
    scene.prepare_driving()
    return scene


def prepare_app_update(build, session):
    asset = find_update(build)
    if asset is None:
        return False
    if asset.build.core != build.core:
        return True
    attempted = session.directory / "app-update-attempt"
    if session.update_error.is_file():
        try:
            if int(attempted.read_text(encoding="ascii")) == asset.build.version:
                return False  # A failed build should not restart the overlay again in this session.
        except (OSError, ValueError):
            pass
        session.update_error.unlink(missing_ok=True)
    attempted.write_text(str(asset.build.version), encoding="ascii")
    download_update(asset, build, session.app_update)
    return False


def show_overlay_window(root, keys, passive):
    root.deiconify()
    root.update_idletasks()
    if passive:
        # Tk can replace the native wrapper while mapping it. Keep it disabled
        # until the final wrapper has the passive style and stacking is settled.
        keys.refresh_window()
        keys.set_activation(False)
    keys.poll()
    if passive:
        root.attributes("-disabled", False)


def show_startup_notice(root, keys, dismiss):
    notice = tk.Toplevel(root)
    notice.withdraw()
    notice.title("Universal Minimap startup")
    notice.overrideredirect(True)
    notice.attributes("-toolwindow", True, "-disabled", True)
    notice.configure(bg=theme.EDGE, padx=1, pady=1)
    panel = tk.Frame(notice, bg=HEADER, padx=12, pady=8)
    panel.pack(fill="both", expand=True)
    tk.Label(panel, text="Universal Minimap", bg=HEADER, fg=TEXT,
             font=(theme.FONT, 10, "bold"), anchor="w").grid(row=0, column=0, sticky="w")
    theme.button(panel, "×", dismiss, width=2).grid(row=0, column=1, padx=(8, 0), sticky="e")
    tk.Label(panel, text="Waiting for BeamNG to come into focus", bg=HEADER, fg=SUBTLE,
             font=(theme.FONT, 9), anchor="w").grid(row=1, column=0, columnspan=2, sticky="w")
    notice.update_idletasks()
    area = keys.work_area() or (0, 0, root.winfo_screenwidth(), root.winfo_screenheight())
    x = max(area[0], area[2] - notice.winfo_reqwidth() - 18)
    y = max(area[1], area[3] - notice.winfo_reqheight() - 18)
    notice.geometry(f"+{x}+{y}")
    notice.deiconify()
    notice.update_idletasks()
    keys.show_passive_notice(notice.winfo_id())
    notice.attributes("-disabled", False)
    return notice


class Overlay:
    def __init__(self, root, args, state=None, *, relay_access=None, update_session=None):
        from PIL import ImageTk
        from present_lane import ThreadedDrivingMap
        from render import DrivingNavigation, draw_map, driving_route_texture, paint_compact_route

        self.root = root
        self.args = args
        self.update_session = update_session
        try:
            self.app_build = read_build(update_session.build) if update_session and not args.demo else None
        except (OSError, ValueError):
            self.app_build = None
        self.update_job = self.update_worker = None
        self.next_update_check = 0.0
        self.manual_update_check = self.setup_required = False
        self.update_feedback_until = 0.0
        state = state or {}
        editor = state.get("editor")
        self.pending_editor_state = editor if isinstance(editor, dict) else None
        drafts = state.get("off_map_drafts")
        self.off_map_drafts = {level: draft for level, draft in drafts.items()
                               if safe_level(level) and isinstance(draft, dict) and draft.get("level") == level} if isinstance(drafts, dict) else {}
        self.photo_type = ImageTk.PhotoImage
        self.route_worker = None
        if sys.platform == "win32":
            from route_worker import RouteWorker

            self.route_worker = RouteWorker(driving_route_texture, Path(__file__).resolve().parent, paint_compact_route)
        self.draw_map = partial(draw_map, route_worker=self.route_worker)
        self.log = LevelLog(args.profile / "beamng.log")
        self.log_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="beamng-log")
        self.log_job = None
        self.receiver = MotionReceiver(args.udp_port) if not args.demo else None
        self.camera = CameraReader(args.camera_port or 29292) if args.camera_port != 0 and not args.demo else None
        self.data_folder = args.profile / "settings" / "universalMinimapOverlay"
        self.arrow_settings = None if args.demo else self.data_folder / "arrow-display.json"
        self.arrow_mode = read_arrow_mode(self.arrow_settings)
        self.last_ui_error = ""
        if not args.demo:
            root.report_callback_exception = self.record_ui_error
        self.placement = WindowPlacement(root, None if args.demo else self.data_folder / "window-placement.json")
        folder = detect_sync_folder(args, self.data_folder, Path(__file__).resolve().parent)
        self.relay = RelaySync(args.game, args.profile, self.data_folder, folder, account_only=True) if not args.demo else None
        access = relay_access or RelayAccess()
        self.relay_account = access.account
        self.relay_online = access.online
        self.relay_admin = access.can_remove_routes
        self.relay_live = RelayLive() if self.relay else None
        if self.relay_live:
            self.relay_live.account_changed(self.relay_account, self.relay_online)
        self.live_timer = None
        self.live_map = self.live_map_job = None
        self.relay_auth_job = None
        self.next_relay_auth = 0.0
        self.account_window = None
        self.map_preview = self.preview_opening_frame = None
        self.map_library = None
        self.relay_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="relay-sync") if self.relay else None
        self.relay_job = None
        self.relay_joined = {}
        self.next_relay_check = 0.0
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="map", initializer=lower_worker_priority)
        self.raster_cache_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="map-cache",
                                                       initializer=lower_worker_priority)
        self.raster_cache_job = None
        self.raster_cache_after = None
        self.overview_job = self.overview_idle_since = self.overview_failed_scene = None
        self.hud_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="map-frame")
        self.camera_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="camera")
        self.menu_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="menu") if self.camera else None
        self.arrow_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="road-arrows")
        self.arrow_publisher = RoadArrows(self.camera) if self.camera else None
        self.arrow_job = None
        self.last_arrow_update = 0.0
        self.arrow_status = None
        self.drift_guidance = False
        self.closed = False
        self.reload_timer = None
        self.level_job = self.road_job = self.camera_job = self.graph_job = self.level_probe = None
        self.preloaded_level = ""
        self.level = ""
        self.scene = self.roads = self.pose = None
        self.road_layout, self.road_density_until = None, 0.0
        self.camera_available = False
        self.camera_yaw = None
        self.camera_received_at = None
        self.camera_heading_rate = 0.0
        self.camera_online_block = False
        self.menu_scope = self.menu_job = self.live_menu_open = None
        self.next_menu_check = self.last_menu_reply = 0.0
        self.last_vehicle_reset = None
        self.vehicle_reset_pending = False
        self.orientation = "vehicle"
        self.range = 350
        self.overview_range = None
        zoom = state.get("zoom")
        if type(zoom) in (float, int) and 60 <= zoom <= 4000:
            self.range = zoom
        if state.get("orientation") in ("vehicle", "camera", "north"):
            self.orientation = state["orientation"]
        self.trail = DrivingTrail(400)
        self.last_pose = self.last_log = self.last_camera = self.last_render = 0.0
        self.pose_received_at = None
        self.pose_heading_history = deque(maxlen=12)
        self.pose_sample_interval = 1 / 60
        self.pose_heading_rate = 0.0
        self.next_render = 0.0
        self.last_camera_pose = 0.0
        self.last_settings_check = 0.0
        self.motion_settings = read_motion_settings(args.profile)
        self.last_graph_try = self.last_level_probe = 0.0
        self.runtime_roads = False
        self.redraw = True
        self.frame_key = None
        self.frame_job = self.hud_chrome = None
        self.catalog_surface = self.catalog_frame = None
        self.catalog_native_failed = False
        self.catalog_native_after = 0.0
        self.driving_frame = None
        self.software_surface = self.software_frame = None
        self.software_zoom_frame = None
        self.software_frame_is_detailed = False
        self.software_presentation = raster_available()
        self.image_position = (0, 0)
        self.photos = self.back_photo = None
        self.next_road_request = 0.0
        self.road_prefetch = None
        self.next_road_prefetch = 0.0
        self.hidden_since = None
        self.start = time.monotonic()
        self.failure = ""

        root.title(OVERLAY_TITLE)
        root.overrideredirect(True)
        passive_window = sys.platform == "win32" and not args.demo
        if passive_window:
            root.attributes("-toolwindow", True, "-disabled", True)
        root.geometry(f"350x356+28+{max(40, root.winfo_screenheight()-445)}")
        geometry = state.get("geometry")
        if not valid_geometry(geometry):
            geometry = self.placement.saved
        if geometry is not None:
            try:
                root.geometry(geometry)
            except tk.TclError:
                pass
        root.configure(bg=theme.EDGE, padx=1, pady=1)

        header = tk.Frame(root, bg=HEADER, pady=4)
        header.pack(side="top", fill="x")
        header.grid_columnconfigure(1, weight=1)
        self.dot = tk.Label(header, text="●", bg=HEADER, fg=SUBTLE, font=(theme.FONT, 8))
        self.dot.grid(row=0, column=0, padx=(9, 5))
        self.title = tk.Label(header, bg=HEADER, fg=TEXT, text="Universal Minimap", width=1,
                              font=(theme.FONT, 10, "bold"), anchor="w")
        self.title.grid(row=0, column=1, sticky="ew", padx=(0, 6))
        self.direction = self.button(header, "VEHICLE UP", self.change_orientation, width=11, role="mode")
        self.direction.grid(row=0, column=2)
        self.button(header, "×", self.close, width=2).grid(row=0, column=3, padx=(4, 5))
        tk.Frame(root, height=1, bg=theme.DIVIDER).pack(side="top", fill="x")

        footer = tk.Frame(root, bg=HEADER, pady=2)
        footer.pack(side="bottom", fill="x")
        self.status = tk.Label(footer, text="Waiting for BeamNG", bg=HEADER, fg=SUBTLE, width=1,
                               anchor="w", font=(theme.FONT, 9))
        self.status.pack(side="left", fill="x", expand=True, padx=9, pady=3)
        resize = tk.Label(footer, text="◢", cursor="size_nw_se", fg=SUBTLE, bg=HEADER)
        resize.pack(side="right", padx=6)
        if self.app_build:
            self.update_button = self.button(footer, "Updates", self.check_for_updates)
            self.update_button.pack(side="right", padx=3)
            tooltip(self.update_button, "Check for updates now. If Get new Setup appears, open the new installer download.")
        if self.relay_live:
            self.live_review = self.button(footer, "Review Online", self.review_online)
            tooltip(self.live_review, "Review the updated Online connection on Relay once to enable live player markers.")
            self.live_badge = tk.Label(footer, text="● Live players", bg=HEADER, fg=theme.ACCENT, font=(theme.FONT, 8))
            tooltip(self.live_badge, LIVE_NOTICE)
        tk.Frame(root, height=1, bg=theme.DIVIDER).pack(side="bottom", fill="x")

        self.canvas = tk.Canvas(root, bg=BG, highlightthickness=0, borderwidth=0)
        self.canvas.pack(side="top", fill="both", expand=True)
        self.player_pins = PlayerPins(self.canvas)
        self.hardware_map = (ThreadedDrivingMap(self.canvas, self.hud_worker, self.route_worker)
                             if sys.platform == "win32" and getattr(args, "hardware_hud", False) else None)
        self.image = self.canvas.create_image(0, 0, anchor="nw")
        self.navigation = DrivingNavigation(self.canvas)
        self.message = self.canvas.create_text(180, 140, fill=theme.MUTED, justify="center", font=(theme.FONT, 10))
        actions = tk.Frame(self.canvas, bg=theme.BG, padx=2, pady=2)
        if self.relay:
            self.button(actions, "Maps", self.open_map_library).pack(side="left", padx=(0, 2))
        self.button(actions, "Preview", self.open_preview).pack(side="left")
        if self.relay:
            relay_button = self.button(actions, "Relay", self.open_relay_account)
            tooltip(relay_button, "Fetch your upload key, check your linked account, or switch to offline mode.")
            relay_button.pack(side="left", padx=(2, 0))
        actions.place(x=8, y=8)
        zoom_controls = tk.Frame(self.canvas, bg=theme.BG, padx=2, pady=2)
        self.button(zoom_controls, "−", lambda: self.zoom(-1), width=2).pack(side="left", padx=(0, 2))
        self.button(zoom_controls, "+", lambda: self.zoom(1), width=2).pack(side="left")
        zoom_controls.place(relx=1, x=-8, y=8, anchor="ne")
        self.canvas.bind("<Configure>", lambda event: self.invalidate())
        self.drift = DriftEditor(self, footer, RouteStore(self.data_folder / "routes"))
        self.catalog = RelayRouteBrowser(self) if self.relay else None
        root.bind("<MouseWheel>", lambda event: self.zoom(1 if event.delta > 0 else -1) if event.delta else None)
        root.bind("<KeyPress-bracketleft>", lambda event: self.zoom(-1) if not isinstance(event.widget, tk.Entry) else None)
        root.bind("<KeyPress-bracketright>", lambda event: self.zoom(1) if not isinstance(event.widget, tk.Entry) else None)
        root.bind("<Alt-F4>", lambda event: self.close())
        for widget in (header, self.title, self.dot):
            widget.bind("<Button-1>", self.start_drag)
            widget.bind("<B1-Motion>", self.drag)
            widget.bind("<ButtonRelease-1>", self.placement.save)
        resize.bind("<Button-1>", self.start_resize)
        resize.bind("<B1-Motion>", self.resize)
        resize.bind("<ButtonRelease-1>", self.placement.save)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.update_idletasks()
        self.startup_notice = None
        self.keys = ZoomKeys(root.winfo_id(), self.zoom, game_only=not args.demo)
        show_overlay_window(root, self.keys, passive_window)
        if passive_window and not state and not self.keys.game_active:
            self.startup_notice = show_startup_notice(root, self.keys, self.dismiss_startup_notice)
        if self.hardware_map is not None:
            self.hardware_map.warm_target((self.canvas.winfo_width(), self.canvas.winfo_height()))
        self.placement.start()
        self.presentation_timer = PresentationTimer()
        self.key_timer = root.after(12, self.keys_tick)
        self.tick_timer = root.after(0, self.tick)
        self.start_app_update()
        if self.relay_live:
            self.live_timer = root.after(0, self.tick_live_relay)

    @staticmethod
    def button(parent, label, command, width=None, *, role="default"):
        return theme.button(parent, label, command, width, role=role)

    def start_drag(self, event):
        self.drag_origin = event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y()

    def drag(self, event):
        x, y = event.x_root - self.drag_origin[0], event.y_root - self.drag_origin[1]
        self.root.geometry(f"{x:+d}{y:+d}")

    def start_resize(self, event):
        self.resize_origin = (event.x_root, event.y_root, self.root.winfo_width(), self.root.winfo_height())

    def resize(self, event):
        x, y, w, h = self.resize_origin
        width = min(850, max(265, w + event.x_root - x))
        height = min(780, max(240, h + event.y_root - y))
        self.root.geometry(f"{width}x{height}")

    def invalidate(self):
        self.redraw = True
        surface = getattr(self, "hardware_map", None)
        if surface is not None:
            surface.invalidate()
        software = getattr(self, "software_surface", None)
        if software is not None:
            software.invalidate()

    def record_ui_error(self, kind, error, trace):
        details = "".join(format_exception(kind, error, trace))[-8192:]
        if details == self.last_ui_error:
            return
        self.last_ui_error = details
        try:
            write_bytes(self.data_folder / "last-ui-error.log", details.encode("utf-8"))
        except OSError:
            pass

    def zoom(self, direction):
        if self.map_preview:
            self.map_preview.zoom(direction)
            return
        if self.catalog and self.catalog.visible:
            self.catalog.zoom(direction)
            self.wake_tick()
        else:
            center, current_range = self.map_viewport()
            overview = self.pose is None and center is not None
            zoom = min(2_000_000 if overview else 4000,
                       max(60, current_range * (1 / 1.35 if direction > 0 else 1.35)))
            if zoom == current_range:
                return
            if overview:
                self.overview_range = zoom
            else:
                self.range = zoom
            self.next_render = 0.0
            if self.frame_job is not None and self.frame_job[1].cancel():
                self.frame_job = None
            self.wake_tick()
        self.invalidate()

    def wake_tick(self):
        if self.tick_timer is not None:
            self.root.after_cancel(self.tick_timer)
            self.tick_timer = self.root.after(0, self.tick)

    def map_viewport(self):
        if self.catalog and self.catalog.current_map_plan is not None:
            return self.catalog.center, self.catalog.zoom_range
        if self.pose is None and self.scene and self.scene.driving_layer is not None:
            layer = self.scene.driving_layer
            width = layer.image.width / layer.pixels_per_metre
            height = layer.image.height / layer.pixels_per_metre
            center = layer.left + width / 2, layer.top - height / 2
            return center, self.overview_range or max(60, max(width, height) * 0.55)
        return None, self.range

    def open_preview(self):
        if self.map_preview or not self.level:
            return
        shared = None
        options = {}
        edit_action = None
        edit_label = "Edit route"
        if self.catalog and self.catalog.visible:
            if self.catalog.job and self.catalog.job[0] == "preview":
                return
            route = self.catalog.plan
            shared = self.catalog.route
            title = shared.title if shared else ""
            saved = True
            row = self.catalog.preview_row
            if row and row.map_id != self.level:
                options = {"map_id": row.map_id, "map_name": row.map_name, "map_fingerprint": row.map_fingerprint,
                           "load_scene": partial(self.preview_map, row)}
            if row and (row.map_id != self.level or self.drift.allowed):
                edit_action = self.catalog.edit_route
                edit_label = "Edit route" if shared and shared.relay_id else "Edit local copy"
        else:
            route = self.drift.plan
            shared = self.drift.saved.get(self.drift.active)
            title = (shared.title or self.drift.active) if shared else ""
            saved = True
            if self.drift.allowed:
                edit_action = self.open_route_editor
        self.keys.end_text_input()
        self.map_preview = MapPreview(self, route, title, saved, **options)
        self.map_preview.relay_origin = getattr(shared, "relay_origin", None) or getattr(shared, "relay_id", None)
        if edit_action:
            self.map_preview.offer_edit(edit_action, edit_label)
        self.keys_tick_visibility()

    def open_route_editor(self, name=None, *, state=None):
        if not self.level or not self.drift.allowed:
            return
        if self.map_preview and (self.map_preview.external_map or getattr(self.map_preview, "library", None)):
            self.close_preview()
        if self.map_preview is None:
            self.keys.end_text_input()
            self.map_preview = MapPreview(self, None, "", True)
        self.map_preview.edit_route(self.drift, name, state)
        self.keys_tick_visibility()

    def open_map_library(self):
        if not self.relay or (self.map_preview and self.map_preview.library):
            return
        self.close_preview()
        self.keys.end_text_input()
        if self.map_library is None:
            self.map_library = MapLibrary(self)
        self.map_preview = MapPreview(self, None, "", True, map_name="Map library", library=self.map_library)
        self.keys_tick_visibility()

    def open_relay_account(self):
        if self.account_window and not self.account_window.closed:
            return
        self.keys.end_text_input()
        parent = self.map_preview.window if self.map_preview else self.root
        window = tk.Toplevel(parent)
        self.account_window = LinkWindow(window, self.relay, self.set_relay_access, account=self.relay_account)

    def set_relay_access(self, access):
        self.relay_account, self.relay_online = access.account, access.online
        if self.relay_live:
            self.relay_live.account_changed(access.account, access.online)
        self.update_relay_admin(access.can_remove_routes)
        self.next_relay_check = 0.0
        self.next_relay_auth = 0.0
        for name in ("relay_job", "relay_auth_job"):
            job = getattr(self, name)
            if job:
                job.cancel()
                setattr(self, name, None)
        if self.catalog:
            self.catalog.close()
            self.catalog.reset_follow()
        self.drift.refresh_relay_controls()
        if self.map_preview and self.map_preview.library:
            self.map_library.access_changed()
        if self.map_preview and self.map_preview.editor and self.map_preview.editor is not self.drift:
            self.map_preview.editor.refresh_relay_controls()

    def review_online(self):
        uri = self.relay_live.review_uri
        if uri:
            webbrowser.open(uri)

    def tick_live_relay(self):
        now = time.monotonic()
        live = self.relay_live
        scope = None
        if (live.token and self.scene and self.level and self.level == self.log.level and self.log.known
                and (not self.log.beammp or self.log.beammp_map == self.level)):
            scope = self.resolve_live_map()
        pose = self.pose if scope and now - self.last_pose <= 2 else None
        before = live.locations
        live.set_map(scope, pose)
        live.tick(now)
        self.update_live_indicators()
        if before != live.locations or (not scope and self.player_pins.labels):
            self.invalidate()
        self.live_timer = self.root.after(500, self.tick_live_relay)

    def update_live_indicators(self):
        live = self.relay_live
        preview_review = self.map_preview.live_review if self.map_preview else None
        for widget, visible in ((self.live_review, bool(live.review_uri)),
                                (self.live_badge, live.published),
                                (preview_review, bool(live.review_uri))):
            if widget is not None and bool(widget.winfo_manager()) != visible:
                if visible:
                    widget.pack(side="right", padx=3)
                else:
                    widget.pack_forget()

    def resolve_live_map(self):
        map_data = self.scene.level
        if map_data.source_fingerprint or not map_data.cache_entry:
            return self.level, map_data.source_fingerprint
        identity = self.level, map_data.cache_entry
        if self.live_map and self.live_map[0] == identity:
            return (self.level, self.live_map[1]) if self.live_map[1] else None
        if self.live_map_job is not None:
            requested, future = self.live_map_job
            if not future.done():
                return None
            self.live_map_job = None
            if requested == identity:
                try:
                    fingerprint = future.result()
                except (BadZipFile, OSError, ValueError, KeyError):
                    fingerprint = None
                self.live_map = identity, fingerprint
                return (self.level, fingerprint) if fingerprint else None
        future = self.raster_cache_worker.submit(cache_fingerprint, self.args.game, self.args.profile, self.level)
        self.live_map_job = identity, future
        return None

    def player_locations(self, level):
        live = self.relay_live
        return live.locations if live and live.scope and live.scope[0] == level else ()

    def update_relay_admin(self, allowed):
        allowed = bool(self.relay_online and allowed)
        if allowed == self.relay_admin:
            return
        self.relay_admin = allowed
        if self.catalog and self.catalog.visible:
            self.catalog.update_remove_visibility()

    def start_library_route(self, entry, scene, graph):
        self.close_preview()
        row = CatalogRoute("", "", "", 0, 0, map_id=entry.map_id, map_name=entry.map_name,
                           map_fingerprint=entry.map_fingerprint)
        self.open_off_map_editor(row, name="", scene=scene, graph=graph)

    def open_saved_routes(self, level):
        if level == self.level and self.drift.allowed:
            self.open_route_editor()
            return
        _, routes = self.drift.store.load(level)
        if routes:
            draft = self.off_map_drafts.get(level, {})
            name = draft.get("selected")
            if name not in routes:
                name = next(iter(routes))
            route = routes[name]
            row = CatalogRoute(route.relay_origin or "", route.title or name, "", 0, len(route.points),
                               route_revision=route.relay_published_revision, map_id=level, map_name=map_label(level, route.map_name),
                               map_fingerprint=route.map_fingerprint)
            self.open_off_map_editor(row, name=name)

    def open_off_map_editor(self, row, *, route=None, name=None, scene=None, graph=None):
        preview = self.map_preview
        if (preview is None or not preview.external_map or preview.map_id != row.map_id
                or preview.map_fingerprint != row.map_fingerprint):
            self.close_preview()
            self.keys.end_text_input()
            preview = self.map_preview = MapPreview(self, None, row.title, True, map_id=row.map_id, map_name=row.map_name,
                                                    map_fingerprint=row.map_fingerprint,
                                                    load_scene=partial(self.preview_map, row) if scene is None else None,
                                                    scene=scene)
        editor = preview.editor
        if editor is None:
            editor = DriftEditor(self, None, self.drift.store, level=row.map_id, map_name=row.map_name,
                                 map_fingerprint=row.map_fingerprint)
            editor.suspended_editor = self.off_map_drafts.pop(row.map_id, None)
            draft = (editor.suspended_editor or {}).get("draft")
            if editor.suspended_editor and (scene is not None or (isinstance(draft, dict) and
                    draft.get("map_fingerprint") not in (None, row.map_fingerprint))):
                self.off_map_drafts[row.map_id] = editor.suspended_editor
                editor.suspended_editor = None
            editor.relay_result = self.drift.relay_result
            editor.set_off_map_scene(preview.scene())
            editor.graph = graph
        if route is not None:
            name = editor.import_shared_route(row.map_id, route)
        preview.edit_route(editor, name, None)
        self.keys_tick_visibility()

    def preview_map(self, row, cancelled):
        from render import preview_backdrop

        scene = None
        try:
            if not row.map_fingerprint or cache_fingerprint(self.args.game, self.args.profile, row.map_id) == row.map_fingerprint:
                scene = map_layers(self.args.game, self.args.profile, row.map_id, self.data_folder / "maps",
                                   self.args.shared_maps, self.relay.inbox if self.relay else None)
                if scene.segments:
                    return scene
        except (OSError, ValueError):
            pass  # Use the prepared Relay backdrop if the local map cannot be read.
        if row.map_fingerprint:
            cached = self.preview_cache_scene(row.map_id, row.map_fingerprint, cancelled)
            if cached and cached.segments:
                return cached
            scene = scene or cached
        if not self.catalog or not self.relay_online or not row.id or not row.route_revision or cancelled.is_set():
            return scene
        try:
            result = self.catalog.fetch_backdrop(row, cancelled)
        except (OSError, ValueError):
            return scene
        if result is None:
            return scene
        if row.map_fingerprint and result.cache_fingerprint != row.map_fingerprint:
            return scene
        if result.cache_fingerprint and result.cache_fingerprint != row.map_fingerprint:
            cached = self.preview_cache_scene(row.map_id, result.cache_fingerprint, cancelled)
            if cached and cached.segments:
                return cached
            scene = scene or cached
        if not result.roads and not result.terrain:
            return scene
        segments = [([(x, y, 0, 6) for x, y in road], 1) for road in result.roads]
        return preview_backdrop(LevelData(row.map_name, segments, [], []), result.terrain)

    def preview_cache_scene(self, level, fingerprint, cancelled):
        from render import MapLayers

        if not self.relay or cancelled.is_set():
            return None
        path = self.relay.inbox / f"map-{fingerprint}.relay-map.json"
        try:
            if not path.is_file() and self.relay_online:
                code = self.relay.connection_code()
                path = self.relay.fetch_compatible_map(code, level, fingerprint) if code else None
            return MapLayers(LevelData(**read_portable(path, level, fingerprint))) if path else None
        except (OSError, ValueError):
            return None

    def refresh_route_preview(self, route, plan):
        if (self.map_preview and not self.map_preview.editor and self.map_preview.relay_origin
                and self.map_preview.relay_origin in (route.relay_origin, route.relay_id)):
            self.map_preview.relay_origin = route.relay_origin or route.relay_id
            self.map_preview.replace_route(plan, route.title)

    def close_preview(self):
        if self.map_preview:
            preview, self.map_preview = self.map_preview, None
            if preview.editor:
                editor = preview.editor
                editor.detach()
                if editor.off_map and editor.suspended_editor:
                    self.off_map_drafts[editor.level] = editor.suspended_editor
            preview.close()
            if not self.closed:
                self.keys_tick_visibility()
            self.invalidate()

    def change_orientation(self):
        choices = ("camera", "north", "vehicle") if self.camera or self.args.demo else ("vehicle", "north")
        index = choices.index(self.orientation) if self.orientation in choices else -1
        self.orientation = choices[(index + 1) % len(choices)]
        if self.orientation == "camera":
            self.last_camera = 0.0
        self.invalidate()

    def keys_tick(self):
        self.key_timer = self.root.after(12, self.keys_tick)
        self.refresh_menu(time.monotonic())
        self.keys_tick_visibility()

    def refresh_log(self, now):
        if self.log_job is not None and self.log_job.done():
            job, self.log_job = self.log_job, None
            previous = self.log
            self.log = job.result()
            if self.camera and self.args.camera_port is None and self.log.camera_port:
                self.camera.port = self.log.camera_port
            if (previous.level, previous.loading_level, previous.known) != (
                    self.log.level, self.log.loading_level, self.log.known):
                self.wake_tick()
        poll_interval = 0.15 if self.keys.game_active or self.drift.allowed else 0.5
        if self.keys.game_active and self.log.loading_level:
            poll_interval = 0.05
        if self.log_job is None and now - self.last_log >= poll_interval:
            self.last_log = now
            # LevelLog contains immutable values. Publish the new state together after the scan.
            self.log_job = self.log_worker.submit(scan_level_log, copy(self.log))

    def refresh_menu(self, now):
        self.refresh_log(now)

        scope = None
        if self.camera and self.keys.game_active and self.log.level and not self.log.beammp:
            scope = self.log.identity, self.log.level, self.log.ui_route, self.camera.port
        if scope != self.menu_scope:
            if self.menu_job:
                self.menu_job.cancel()
            if scope is None or self.menu_scope is None or scope[0:2] != self.menu_scope[0:2]:
                self.last_vehicle_reset = None
            self.menu_scope, self.menu_job, self.live_menu_open = scope, None, None
            self.next_menu_check = now
        if scope is not None:
            if self.menu_job and self.menu_job.done():
                live, reset = self.menu_job.result()
                self.menu_job = None
                if type(reset) in (int, float):
                    if reset and self.last_vehicle_reset is not None and reset != self.last_vehicle_reset:
                        self.vehicle_reset_pending = True
                    self.last_vehicle_reset = reset
                if live is not None:
                    self.live_menu_open, self.last_menu_reply = live, now
                self.next_menu_check = now + (2 if live is None and self.live_menu_open is None else 0.25)
            if self.menu_job is None and now >= self.next_menu_check:
                self.menu_job = self.menu_worker.submit(self.camera.menu_and_respawn, self.log.level)
            if now - self.last_menu_reply > 1.5:
                self.live_menu_open = None
        menu_open = self.log.menu_open if self.live_menu_open is None else self.live_menu_open
        self.keys.set_menu_open(not self.args.demo and menu_open)

    def keys_tick_visibility(self):
        was_visible = self.keys.visible
        self.keys.poll(suppressed=self.map_preview is not None)
        if self.startup_notice is not None and self.keys.game_active:
            self.dismiss_startup_notice()
        if self.map_preview:
            self.map_preview.keys.set_menu_open(self.keys.menu_open)
            self.map_preview.keys.poll()
        if self.software_surface and (self.keys.visible is False or self.map_preview):
            self.software_surface.hide()
        hardware = getattr(self, "hardware_map", None)
        if hardware is not None and (self.keys.visible is False or self.map_preview):
            hardware.set_motion_source(None)
        if self.keys.visible and not was_visible:
            self.last_camera = 0.0
            self.invalidate()
            self.wake_tick()
        if self.keys.visible is False and not self.map_preview:
            if self.hidden_since is None:
                self.hidden_since = time.monotonic()
        else:
            self.hidden_since = None

    def prepare_hidden_hud(self, width, height, scale, pose, now):
        hardware = self.hardware_map
        hidden_since = self.hidden_since
        if (hardware is None or self.scene is None or pose is None or hidden_since is None
                or now - hidden_since < 0.15 or self.map_preview
                or (self.catalog is not None and self.catalog.visible)):
            return
        vx, vy = pose.velocity
        speed = math.hypot(vx, vy)
        if not 1 <= speed <= 5000:
            return

        from render import DrivingViewport

        # Center the staged region a short distance ahead while the car moves.
        lead = min(0.28, 100 / (scale * speed))
        view = DrivingViewport((width, height), (pose.x + vx * lead, pose.y + vy * lead), scale, 0.0)
        route = self.drift.plan if self.drift.allowed else None
        texture_scope = self.level, id(self.scene), scale, id(route), self.drift_guidance
        hardware.prepare_resume(texture_scope, view, self.scene, route, self.drift_guidance, now)

    def change_level(self, level):
        if level == self.level:
            return
        self.close_preview()
        if self.catalog:
            self.catalog.close()
            self.catalog.reset_follow()
        self.level = level
        if self.relay_live:
            self.relay_live.set_map(None, None)
        if level and self.relay_online:
            self.relay_joined[level] = self.observed_beammp_server(level, time.monotonic())
        self.scene = self.roads = None
        self.road_layout, self.road_density_until = None, 0.0
        self.preview_opening_frame = None
        self.raster_cache_after = None
        self.overview_idle_since = None
        self.overview_range = None
        self.clear_software_zoom()
        self.failure = ""
        self.runtime_roads = False
        self.last_graph_try = 0.0
        self.trail.clear()
        self.vehicle_reset_pending = False
        if self.graph_job:
            self.graph_job[1].cancel()
            self.graph_job = None
        self.queue_level_assets(level)
        self.invalidate()

    def observed_beammp_server(self, level, now):
        # MotionSim confirms the recorded join still belongs to an active game process.
        if self.pose and now - self.last_pose <= 2:
            return self.log.joined_server(level)
        return ""

    def reload_assets(self):
        self.queue_level_assets("")
        self.queue_level_assets(self.level)

    def queue_level_assets(self, level, *, preload=False):
        if self.level_job and self.level_job[0] == level:
            return
        if self.level_job:
            self.level_job[1].cancel()
        self.level_job = None
        self.preloaded_level = level if preload else ""
        if level:
            shared_folder = getattr(self.args, "shared_maps", None)
            job = self.worker.submit(map_layers, self.args.game, self.args.profile,
                                     level, self.data_folder / "maps", shared_folder,
                                     self.relay.inbox if self.relay else None, prepare_driving=True)
            self.level_job = level, job

    def refresh_camera(self, now):
        if not self.camera or self.pose is None:
            return
        if self.camera_online_block:
            if self.log.beammp:
                return
            self.camera_online_block = False
            self.last_camera = 0.0
        if self.camera_job and self.camera_job.done():
            heading, available = self.camera_job.result()
            self.camera_job = None
            self.camera_available = available
            if available and heading is not None:
                self.accept_camera_heading(heading)
                self.last_camera_pose = now
            elif self.log.beammp and self.camera.camera_issue == "Camera server timed out":
                # BeamMP versions that pause MCP leave the listening socket open.
                # Give the endpoint a chance to respond, then stop waiting until
                # the session ends rather than queuing more requests.
                self.camera_online_block = True
                self.camera_yaw = None
                return
        # Only camera-up drawing needs a continuous game-side camera feed.
        live_heading = self.orientation == "camera" and self.keys.visible is not False and not self.map_preview
        interval = (0.05 if live_heading else 1.0) if self.camera_available else 2.0
        if self.camera_job is None and now - self.last_camera >= interval:
            self.last_camera = now
            self.camera_job = self.camera_worker.submit(self.camera.read)
        if not self.camera_available and now - self.last_camera_pose > 1.5:
            self.camera_yaw = None

    def accept_camera_heading(self, heading):
        measured_at = time.perf_counter()
        previous_at = self.camera_received_at
        self.camera_heading_rate = 0.0
        if self.camera_yaw is not None and previous_at is not None:
            elapsed = measured_at - previous_at
            if 0.02 <= elapsed <= 0.15:
                rate = math.remainder(heading - self.camera_yaw, math.tau) / elapsed
                if abs(rate) <= math.tau:
                    self.camera_heading_rate = rate
        self.camera_yaw, self.camera_received_at = heading, measured_at

    def accept_pose(self, pose, now, received_at=None):
        if pose is None:
            if now - self.last_pose > 2.0:
                self.pose = None
                self.pose_received_at = None
                self.pose_heading_history.clear()
                self.pose_sample_interval = 1 / 60
                self.pose_heading_rate = 0.0
                self.camera_available = False
                self.camera_yaw = None
            return
        previous_pose = self.pose
        received = time.perf_counter() if received_at is None else received_at
        if previous_pose is not None:
            interval = max(1 / 60, now - self.last_pose)
            expected = max(previous_pose.speed, pose.speed) * interval
            moved = math.dist((previous_pose.x, previous_pose.y, previous_pose.z), (pose.x, pose.y, pose.z))
            relocated = moved > max(5, expected * 2.5 + 3)
        else:
            relocated = bool(self.trail and math.hypot(pose.x - self.trail[-1][0], pose.y - self.trail[-1][1])
                             > max(45, pose.speed * 1.5))
        reset_view = relocated or self.vehicle_reset_pending
        if reset_view:
            self.vehicle_reset_pending = False
            if self.map_preview and self.map_preview.editor:
                if not self.map_preview.editor.off_map:
                    self.map_preview.center = pose.x, pose.y
                    self.drift.pointer = None
            else:
                self.close_preview()
                if self.catalog and self.catalog.visible:
                    self.catalog.close()
            self.trail.clear()
            self.clear_software_zoom()
            self.roads = None
            self.invalidate()
        previous_time = self.pose_received_at
        self.pose_heading_rate = 0.0
        if previous_pose is not None and previous_time is not None and not reset_view:
            elapsed = received - previous_time
            anchor = None
            if elapsed < .014:
                anchor = next(((past, received - stamp) for stamp, past in reversed(self.pose_heading_history)
                               if stamp <= received - .014), None)
            self.pose_heading_rate = pose.heading_rate_since(previous_pose, elapsed, anchor)
            if 0.005 <= elapsed <= 0.12:
                # A single delayed or coalesced UDP read should have little effect on the estimate.
                self.pose_sample_interval += (elapsed - self.pose_sample_interval) * 0.25
            elif elapsed > 0.12:
                self.pose_sample_interval = 1 / 60
        else:
            self.pose_sample_interval = 1 / 60
            self.pose_heading_history.clear()
        self.pose, self.last_pose = pose, now
        self.pose_received_at = None if reset_view else received
        if not reset_view:
            self.pose_heading_history.append((received, pose))
        if not self.trail:
            self.trail.append((pose.x, pose.y, True))
            return
        previous = self.trail[-1]
        distance = math.hypot(pose.x - previous[0], pose.y - previous[1])
        if distance > 3:
            self.trail.append((pose.x, pose.y, distance > max(200, pose.speed * 1.5)))

    def update_assets(self, now, scale, width, height):
        if self.level_job and self.level_job[0] == self.level and self.level_job[1].done():
            level, job = self.level_job
            self.level_job = None
            preloaded = self.preloaded_level == level
            self.preloaded_level = ""
            try:
                self.scene = job.result()
                self.roads = None
                self.overview_idle_since = None
                self.preview_opening_frame = None
                self.runtime_roads = self.scene.level.runtime_roads
                self.raster_cache_after = now + 1.5 if self.scene.pending_driving_cache else None
                if preloaded and not (self.scene.segments or self.scene.terrain):
                    self.reload_assets()
            except (OSError, ValueError, MemoryError) as exc:
                if preloaded:
                    self.reload_assets()
                else:
                    self.failure = f"Could not read level assets ({type(exc).__name__})"
            self.invalidate()
        if self.graph_job and self.graph_job[1].done():
            level, job = self.graph_job
            self.graph_job = None
            result = job.result()
            if level == self.level and result:
                self.scene, self.roads = result, None
                self.overview_idle_since = None
                self.preview_opening_frame = None
                self.runtime_roads = True
                self.raster_cache_after = now + 1.5 if result.pending_driving_cache else None
                self.invalidate()
        if (self.camera_available and self.scene and not self.scene.segments and self.pose
                and not self.graph_job and now - self.last_graph_try >= 5):
            self.last_graph_try = now
            job = self.worker.submit(runtime_layers, self.camera, self.level, self.scene.level)
            self.graph_job = self.level, job
        if self.road_job and self.road_job[1].done():
            scene, job = self.road_job
            self.road_job = None
            if scene is self.scene:
                try:
                    result = job.result()
                except (OSError, MemoryError, ValueError):
                    self.next_road_request = now + 1.0
                else:
                    self.roads = result
                    if result.grid_spacing is None:
                        self.invalidate()
        if self.map_preview or self.keys.visible is False:
            return  # Reuse the current HUD raster when the window becomes visible again.
        center, _ = self.map_viewport()
        if not self.pose and center is not None and not (self.catalog and self.catalog.current_map_plan):
            return  # The full-map overview already contains roads at this scale.
        if (not self.scene or not self.scene.segments or (not self.pose and center is None) or self.road_job
                or now < self.next_road_request):
            return
        driving = center is None
        atlas = self.scene.driving_layer
        if driving and atlas is not None and atlas.pixels_per_metre >= scale:
            return
        from render import DRIVING_PADDING, grid_spacing_for

        x, y = center or (self.pose.x, self.pose.y)
        margin = 2 * DRIVING_PADDING if driving else 2 * math.ceil(max(width, height) * CATALOG_ZOOM_MARGIN)
        radius = math.hypot(width + margin, height + margin) / (2 * scale)
        grid = grid_spacing_for((min(width, height) + margin) / (2 * scale)) if driving else None
        matching = self.roads and self.roads.grid_spacing == grid and (
            self.roads.layer.pixels_per_metre >= scale * 0.999 if driving else self.roads.scale == scale)
        if (matching
                and max(abs(self.roads.x - x), abs(self.roads.y - y)) < self.roads.allowed_movement
                and self.roads.contains(x, y, radius)):
            if (driving and self.level_job is None and self.pose.speed >= ROAD_PREFETCH_MIN_SPEED
                    and self.roads.scale == scale and now >= self.next_road_prefetch
                    and (self.road_prefetch is None or self.road_prefetch.done())):
                failed = (self.road_prefetch is not None and not self.road_prefetch.cancelled()
                          and self.road_prefetch.exception() is not None)
                self.next_road_prefetch = now + (1.0 if failed else ROAD_PREFETCH_INTERVAL)
                self.road_prefetch = None if failed else self.worker.submit(
                    self.scene.prepare_next_road_tile, self.roads, x, y, *self.pose.velocity)
            return
        if self.road_prefetch is not None:
            self.road_prefetch.cancel()
        layout = id(self.scene), width, height, scale
        previous = self.road_layout
        if previous is None or previous[0] != layout[0]:
            self.road_density_until = 0.0
        elif previous != layout:
            self.road_density_until = now + DRIVING_LAYOUT_SETTLE_SECONDS
        self.road_layout = layout
        urgent = False
        if driving:
            vx, vy = self.pose.velocity
            ahead_x = x + vx * DRIVING_DETAIL_LEAD_SECONDS
            ahead_y = y + vy * DRIVING_DETAIL_LEAD_SECONDS
            # Give visible road work normal priority before the current bitmap runs out.
            urgent = not matching or not self.roads.contains(ahead_x, ahead_y, radius)
        self.road_job = self.scene, self.worker.submit(self.scene.roads, x, y, scale, radius,
                                                       include_terrain=True, grid_spacing=grid,
                                                       reuse_density=driving and now < self.road_density_until,
                                                       urgent=urgent, previous=self.roads if driving else None)

    def save_idle_map_raster(self, now):
        if (self.scene is None or (self.raster_cache_after is not None and now < self.raster_cache_after) or self.map_preview
                or (self.catalog and self.catalog.visible) or self.road_job or self.frame_job
                or (self.raster_cache_job is not None and not self.raster_cache_job.done())):
            return
        if self.scene.retired_driving_tiles:
            self.raster_cache_job = self.raster_cache_worker.submit(self.scene.compress_retired_driving_tile)
            return
        if self.pose and self.pose.speed >= 0.25:
            return
        if self.raster_cache_after is not None:
            self.raster_cache_after = None
            self.raster_cache_job = self.raster_cache_worker.submit(self.scene.save_prepared_driving)
        elif self.scene.pending_driving_tiles or self.scene.pending_compressed_driving_tiles:
            self.raster_cache_job = self.raster_cache_worker.submit(self.scene.save_prepared_driving_tiles)

    def prepare_idle_overview(self, now):
        scene = self.scene
        browsing = self.catalog is not None and self.catalog.visible
        if self.overview_failed_scene is not scene:
            self.overview_failed_scene = None
        idle = (scene is not None and self.keys.visible is not False and not self.map_preview and not browsing
                and (self.pose is None or self.pose.speed < 0.25))
        if not idle:
            self.overview_idle_since = None
        if self.overview_job is not None:
            owner, cancelled, future = self.overview_job
            if (not idle or owner is not scene) and not cancelled.is_set():
                cancelled.set()
                future.cancel()
            if not future.done():
                return
            self.overview_job = None
            if self.raster_cache_job is future:
                self.raster_cache_job = None
            if not cancelled.is_set():
                try:
                    layer = future.result()
                except (OSError, ValueError, MemoryError):
                    layer = None
                if layer is None:
                    self.overview_failed_scene = scene
                else:
                    scene.driving_layer = layer
                    scene.driving_overview_smooth = True
                    self.clear_software_zoom()
                    self.invalidate()
        if (not idle or scene.driving_overview_smooth or scene.driving_layer is None
                or self.overview_failed_scene is scene or not scene.segments
                or not scene.level.cache_entry or not scene.level.raster_digest):
            return
        if self.overview_idle_since is None:
            self.overview_idle_since = now
        if (now - self.overview_idle_since < OVERVIEW_IDLE_SECONDS or self.road_job or self.frame_job
                or (self.raster_cache_job is not None and not self.raster_cache_job.done())):
            return
        cancelled = Event()
        future = self.raster_cache_worker.submit(scene.smooth_overview, cancelled)
        self.raster_cache_job = future
        self.overview_job = scene, cancelled, future

    def tick(self):
        if self.closed:
            return
        self.tick_timer = None
        now = time.monotonic()
        preview = self.map_preview
        live_preview = preview and preview.tracks_player and preview.keys.visible is not False
        delay = 16 if self.keys.visible is not False or live_preview else 50
        if live_preview and self.pose and self.pose.speed >= 0.25:
            delay = 12
        remaining = self.next_render - now
        if delay == 16 and not preview:
            if self.pose:
                delay = 12
            if 0 < remaining < delay / 1000:
                delay = max(8, math.ceil(remaining * 1000))
        camera_moving = (self.hardware_map is not None and not self.hardware_map.disabled and
                         self.orientation == "camera" and self.camera_available and self.camera_heading_rate and
                         time.perf_counter() - self.camera_received_at <= CAMERA_DISPLAY_LEAD)
        vehicle_turning = self.orientation == "vehicle" and abs(self.pose_heading_rate) >= .1
        moving = bool(not preview and self.pose and (self.pose.speed >= 0.25 or camera_moving or vehicle_turning)
                      and self.keys.visible is not False)
        if self.hardware_map is not None:
            follow = moving and self.orientation != "camera" and not (self.catalog and self.catalog.visible)
            self.hardware_map.set_motion_source(self.receiver if follow else None)
        self.presentation_timer.set_active(moving)
        # Leave room for uploads and competing game work before the display refresh.
        if self.presentation_timer.active:
            delay = DRIVING_PRESENT_POLL_MS
        self.tick_timer = self.root.after(delay, self.tick)
        level = self.args.level or self.log.level
        if self.args.demo and not level:
            level = "jungle_rock_island"
        if level or self.log.known:
            self.change_level(level)
        if not self.level and not self.args.demo and not self.args.level:
            self.queue_level_assets(self.log.loading_level, preload=True)
        if not self.level and not self.log.known and self.camera_available:
            if self.level_probe and self.level_probe.done():
                self.change_level(self.level_probe.result())
                self.level_probe = None
            if self.level_probe is None and not self.level and now - self.last_level_probe >= 2:
                self.last_level_probe = now
                self.level_probe = self.worker.submit(self.camera.current_level)
        if self.args.demo:
            t = now - self.start
            pose = Pose(-402 + t * 3, -161 + math.sin(t * 0.2) * 50, 154, 16, math.radians(24))
            self.camera_yaw, self.camera_available = t * 0.12, True
            self.accept_pose(pose, now)
        else:
            sample = self.receiver.latest()
            pose = sample.pose if sample is not None else None
            self.accept_pose(pose, now, sample.received_at if sample is not None else None)
        self.refresh_relay(now)
        if self.update_worker is not None:
            self.refresh_app_update(now)
        if self.pose is None and not self.args.demo and now - self.last_settings_check >= 2:
            self.last_settings_check = now
            self.motion_settings = read_motion_settings(self.args.profile)
        self.refresh_camera(now)

        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        if width > 2 and height > 2:
            _, zoom_range = self.map_viewport()
            scale = min(width, height) / (zoom_range * 2)
            self.update_assets(now, scale, width, height)
            can_edit = bool(self.pose and self.level and self.scene and not self.level_job and
                            (self.args.demo or self.args.level or self.log.level == self.level))
            self.drift_guidance = can_edit and (self.args.demo or
                                               (self.log.level == self.level and not self.log.beammp))
            self.drift.sync(self.level, self.scene, can_edit, solo=self.drift_guidance and not self.args.demo)
            if self.pending_editor_state and self.level:
                editor = self.pending_editor_state
                if self.level != editor.get("level"):
                    self.pending_editor_state = None
                elif can_edit:
                    self.drift.restore(editor)
                    self.pending_editor_state = None
            self.update_arrows(now)
            self.prepare_idle_overview(now)
            self.save_idle_map_raster(now)
            if not self.map_preview and self.keys.visible is not False:
                self.render(width, height, now)
            elif self.keys.visible is False:
                self.prepare_hidden_hud(width, height, scale, pose, now)

    def start_app_update(self):
        if self.app_build is None or self.update_worker is not None:
            return
        now = time.monotonic()
        self.update_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="app-updates")
        try:
            # Keep normal launches immediate and avoid checking again right after a live reload.
            with (self.update_session.directory / "startup-update-checked").open("x"):
                pass
        except OSError:
            self.next_update_check = now + APP_UPDATE_INTERVAL
            return
        self.refresh_app_update(now)

    def check_for_updates(self):
        if self.setup_required:
            webbrowser.open(LATEST_RELEASE)
            return
        now = time.monotonic()
        if self.update_session.app_update.is_file():
            self.update_button.configure(text="Updating…")
            self.update_feedback_until = now + 3
            return
        self.manual_update_check = True
        self.update_feedback_until = 0.0
        self.update_button.configure(text="Checking…")
        if self.update_job is None:
            self.next_update_check = now
        self.refresh_app_update(now)

    def refresh_app_update(self, now):
        if self.update_feedback_until and now >= self.update_feedback_until:
            self.update_feedback_until = 0.0
            self.update_button.configure(text="Get new Setup" if self.setup_required else "Updates")
        if self.update_job is not None:
            if not self.update_job.done():
                return
            job, self.update_job = self.update_job, None
            try:
                needs_setup = job.result()
            except (OSError, ValueError, HTTPException):
                if self.manual_update_check:
                    self.update_button.configure(text="Check failed")
                    self.update_feedback_until = now + 3
            else:
                self.setup_required = needs_setup
                if needs_setup:
                    self.update_button.configure(text="Get new Setup")
                    self.update_feedback_until = 0.0
                elif self.manual_update_check:
                    label = "Up to date"
                    if self.update_session.app_update.is_file():
                        label = "Updating…"
                    elif self.update_session.update_error.is_file():
                        label = "Update failed"
                    self.update_button.configure(text=label)
                    self.update_feedback_until = now + 3
                else:
                    self.update_button.configure(text="Updates")
            self.manual_update_check = False
        if now >= self.next_update_check:
            self.next_update_check = now + APP_UPDATE_INTERVAL
            if not self.update_session.app_update.is_file():
                self.update_job = self.update_worker.submit(prepare_app_update, self.app_build, self.update_session)

    def refresh_relay(self, now):
        if not self.relay_online:
            return
        if self.relay_auth_job and self.relay_auth_job.done():
            job, self.relay_auth_job = self.relay_auth_job, None
            self.next_relay_auth = now + 60
            try:
                status = job.result()
                self.relay_account = status.account
                if status.nickname_required or not self.relay.connection_code():
                    self.set_relay_access(RelayAccess(status.account))
                    return
                self.update_relay_admin(status.can_remove_routes)
            except (OSError, ValueError) as error:
                self.update_relay_admin(False)
                if isinstance(error, LinkError) and error.status == 401:
                    self.set_relay_access(RelayAccess(self.relay_account))
                    return
        if self.relay_auth_job is None and self.relay_account and now >= self.next_relay_auth:
            self.relay_auth_job = self.relay_worker.submit(inspect_account, self.relay.code_path, self.relay_account)
        self.catalog.refresh_followed_routes(now)
        if self.relay_job and self.relay_job.done():
            job, self.relay_job = self.relay_job, None
            self.next_relay_check = now + 3.0
            try:
                result = job.result()
                for path, stamp, level, route in result.imports:
                    self.drift.import_shared_route(level, route)
                    stat = path.stat()
                    if (stat.st_mtime_ns, stat.st_size) == stamp:
                        path.unlink(missing_ok=True)
                if (result.downloaded_map == self.level and self.scene and not self.level_job
                        and (self.scene.level.runtime_roads or not (self.scene.segments or self.scene.terrain))):
                    self.reload_assets()
            except OSError:
                result = None
            except MemoryError:
                result = None
                self.next_relay_check = now + 30.0
            self.drift.relay_status(result)
            if self.map_preview and self.map_preview.external_map and self.map_preview.editor:
                self.map_preview.editor.relay_status(result)
        if self.relay_job is None and now >= self.next_relay_check:
            joined = tuple(self.relay_joined.items())
            self.relay_joined.clear()
            self.relay_job = self.relay_worker.submit(self.relay.step, self.level, joined=joined,
                                                       address=self.observed_beammp_server(self.level, now))

    def update_arrows(self, now):
        if self.arrow_job and self.arrow_job[2].done():
            revision, mode, job = self.arrow_job
            self.arrow_job = None
            if revision == self.drift.revision and mode == self.arrow_mode and self.drift_guidance:
                self.arrow_status = job.result()
        if not self.drift_guidance or not self.drift.markers:
            self.arrow_status = None
        if (not self.arrow_publisher or not self.drift_guidance or self.arrow_job
                or self.drift.start_job is not None or not self.keys.visible):
            return
        if not self.drift.markers and not self.arrow_publisher.visible:
            return
        if now - self.last_arrow_update < 0.34:
            return
        self.last_arrow_update = now
        level, revision, mode = self.level, self.drift.revision, self.arrow_mode

        def still_allowed():
            return (not self.closed and self.drift_guidance and self.keys.visible and
                    not self.log.beammp and self.level == level == self.log.level and self.drift.revision == revision
                    and self.arrow_mode == mode)

        job = self.arrow_worker.submit(self.arrow_publisher.update, level, revision,
                                       self.drift.markers, self.pose, still_allowed, mode=mode)
        self.arrow_job = revision, mode, job

    def cycle_arrow_mode(self):
        modes = tuple(ARROW_MODES)
        mode = modes[(modes.index(self.arrow_mode) + 1) % len(modes)]
        if self.arrow_settings is not None:
            try:
                write_bytes(self.arrow_settings, json.dumps({"mode": mode}).encode("utf-8"))
            except OSError:
                self.drift.details.configure(text="Could not save the arrow setting.")
                return self.arrow_mode
        self.arrow_mode = mode
        self.arrow_status = None
        self.last_arrow_update = 0.0
        return mode

    def teleport_to_route_start(self, level, position, heading):
        session_log = LevelLog(self.log.path)

        def still_allowed():
            preview = self.map_preview
            visible = self.keys.visible or (preview and preview.editor and preview.keys.visible)
            return (not self.closed and self.drift_guidance and visible and self.level == level
                    and not self.log.beammp and session_log.read() == level and not session_log.beammp)

        return self.arrow_worker.submit(self.camera.teleport_to_start, level, position, heading, still_allowed)

    def teleport_allowed(self, level):
        return bool(not self.closed and self.camera and self.pose and self.log.known and not self.log.beammp
                    and self.level == self.log.level == level)

    def teleport_to_saved(self, level, point, preview):
        session_log = LevelLog(self.log.path)

        def still_allowed():
            return (self.teleport_allowed(level) and self.map_preview is preview
                    and preview.teleports is not None and preview.keys.visible
                    and session_log.read() == level and not session_log.beammp)

        x, y, z = point.position
        return self.arrow_worker.submit(self.camera.teleport_vehicle, level, (x, y, z + .35), point.heading,
                                        still_allowed, f"Teleported to {point.name}.")

    def render(self, width, height, now):
        orientation = self.orientation
        if orientation == "camera" and self.camera is None and not self.args.demo:
            orientation = "vehicle"
        camera_linked = self.camera_available and self.camera_yaw is not None
        rotation = 0.0
        if orientation == "camera" and self.camera_yaw is not None:
            rotation = self.camera_yaw
        elif orientation == "vehicle" and self.pose:
            rotation = self.pose.heading
        center, zoom_range = self.map_viewport()
        if center is not None:
            orientation, rotation = "north", 0.0
        browsing = bool(self.catalog and self.catalog.visible)
        route = self.catalog.current_map_plan if browsing else None
        if not browsing and self.drift.allowed:
            route = self.drift.plan
        saved_route = route is not None
        previewing = browsing and route is not None
        backdrop_status = ""
        roads = self.roads
        if previewing:
            scale = min(width, height) / (zoom_range * 2)
            x, y = center
            radius = math.hypot(width, height) / (2 * scale)
            if roads and (roads.grid_spacing is not None or roads.scale != scale or not roads.contains(x, y, radius)):
                roads = None
            half_width, half_height = width / (2 * scale), height / (2 * scale)
            terrain = self.scene.terrain if self.scene else ()
            layers = (*terrain, roads.layer) if roads else terrain
            if not any(layer.covers_view(x, y, half_width, half_height) for layer in layers):
                backdrop_status = ("Loading map around the route…" if self.level_job or (self.road_job and roads is None)
                                   else "Map backdrop unavailable in this area")
        camera_issue = self.camera.camera_issue if self.camera else ""
        pose = None if previewing else self.pose
        received = getattr(self, "pose_received_at", None)
        hardware = getattr(self, "hardware_map", None)
        native_turns = hardware is not None and not hardware.disabled
        pose_sample = time.perf_counter() if native_turns or (pose and received is not None) else None
        if pose and center is None and received is not None:
            heading_rate = self.pose_heading_rate if native_turns else 0.0
            pose = pose.for_display(pose_sample - received, heading_rate, self.pose_sample_interval)
            if heading_rate and orientation == "vehicle":
                rotation = pose.heading
        if native_turns and orientation == "camera" and camera_linked and self.camera_heading_rate:
            age = min(CAMERA_DISPLAY_LEAD, pose_sample - self.camera_received_at)
            rotation = math.remainder(rotation + self.camera_heading_rate * age, math.tau)
        scale = min(width, height) / (zoom_range * 2)
        if self.relay_live:
            locations = self.player_locations(self.level)
            if self.player_pins.labels or locations:
                view_center = center or ((pose.x, pose.y) if pose else None)
                self.player_pins.draw(locations if view_center else (), (width, height),
                                      view_center or (0, 0), scale, rotation, own=(pose.x, pose.y) if pose else None)
        driving = pose is not None and center is None
        software_driving = (driving and not browsing and self.software_presentation
                            and (hardware is None or hardware.disabled))
        if self.software_surface is not None and not software_driving:
            self.software_surface.hide()
        drawing_route = None if backdrop_status == "Loading map around the route…" else route
        # A replacement driving region supplies the same world coordinates.
        # Keep panning the last frame while the worker draws with the new tiles.
        content = (self.level, id(self.scene), width, height, orientation, center,
                   id(drawing_route), self.drift_guidance, browsing, pose is not None)
        scope = (*content, zoom_range)
        reuse_at_rest = software_driving and pose.speed < 0.25
        if not reuse_at_rest and self.software_zoom_frame is not None:
            self.clear_software_zoom()
        reused_zoom = reuse_at_rest and self.restore_software_zoom(scope, pose, rotation)
        if reused_zoom:
            self.last_render = now
            self.update_hud_chrome((width, height), orientation, camera_linked, camera_issue, route,
                                   browsing, previewing, backdrop_status)
        if not previewing and getattr(self, "catalog_surface", None) is not None:
            self.catalog_surface.close()
            self.catalog_surface = self.catalog_frame = None
        if hardware is not None:
            if driving and not browsing:
                from render import AnimatedDrivingMap, DrivingViewport

                view = DrivingViewport((width, height), (pose.x, pose.y), scale, rotation)
                if native_turns and isinstance(hardware, AnimatedDrivingMap):
                    age = max(0.0, pose_sample - received) if received is not None else 1.0
                    camera_age = camera_stamp = None
                    rate = self.pose_heading_rate if orientation == "vehicle" else 0.0
                    if orientation == "camera" and camera_linked:
                        rate = self.camera_heading_rate
                        camera_stamp = self.camera_received_at
                        camera_age = max(0.0, pose_sample - camera_stamp)
                    hardware.set_motion(pose_sample, age, self.pose_sample_interval, self.pose, rate, camera_age,
                                        (received, orientation, camera_stamp))
                compatible_roads = (roads if roads is not None and roads.grid_spacing is not None
                                    and roads.layer.pixels_per_metre >= scale * 0.999 else None)
                texture_scope = self.level, id(self.scene), scale, id(drawing_route), self.drift_guidance
                if hardware.present(texture_scope, view, pose, self.scene, compatible_roads, self.trail,
                                    drawing_route, self.drift_guidance):
                    self.last_render = now
                    self.navigation.hide()
                    if self.frame_job is not None:
                        self.frame_job[1].cancel()
                        self.frame_job = None
                    self.driving_frame = self.frame_key = None
                    self.software_frame = None
                    self.redraw = False
                    self.update_hud_chrome((width, height), orientation, camera_linked, camera_issue, route,
                                           browsing, previewing, backdrop_status)
                    return
            hardware.hide()
        catalog_view = None
        if previewing and sys.platform == "win32" and not self.catalog_native_failed:
            if self.catalog_surface is None:
                self.catalog_surface = NativePreview(self.canvas, software=not hardware or hardware.disabled)
            catalog_view = MapViewport((width, height), center, zoom_range)
            catalog_key = self.level, id(self.scene), id(route)
        if self.frame_job is not None and self.frame_job[1].done():
            previous, job, view = self.frame_job
            self.frame_job = None
            if previous == scope and not self.redraw:
                try:
                    result = job.result()
                except (ValueError, OSError, MemoryError):
                    self.frame_key = None
                    self.next_render = now + 0.25
                    return
                if catalog_view is not None and isinstance(view, MapViewport):
                    image, pixels = result
                    if self.catalog_surface.target is None and self.catalog_frame is None:
                        left, top = (image.width - width) // 2, (image.height - height) // 2
                        self.present_hud_frame(image.crop((left, top, left + width, top + height)))
                        self.position_hud_image((0, 0))
                        self.catalog_native_after = now + 0.12
                    self.catalog_frame = catalog_key, view, image, pixels
                else:
                    if software_driving and view is not None and isinstance(result, tuple):
                        self.software_frame = result
                        self.software_frame_is_detailed = reuse_at_rest and self.software_raster_is_detailed(view, roads)
                    else:
                        self.software_frame = None
                        self.present_hud_frame(result[0] if isinstance(result, tuple) else result)
                    self.driving_frame = (scope, view) if view is not None else None
                    if view is None:
                        self.position_hud_image((0, 0))
                self.last_render = now
        if catalog_view is not None and now >= self.catalog_native_after:
            if self.catalog_frame is not None and self.catalog_frame[0] == catalog_key:
                _, source, image, pixels = self.catalog_frame
                try:
                    first_native = self.catalog_surface.target is None
                    self.catalog_surface.present(source, catalog_view, image, pixels, None,
                                                 self.canvas.cget("cursor"))
                    if pixels is not None:
                        self.catalog_frame = catalog_key, source, image, None
                    if first_native:
                        self.canvas.itemconfigure(self.image, state="hidden")
                except (OSError, ValueError, MemoryError, tk.TclError):
                    self.catalog_surface.close()
                    self.catalog_surface = self.catalog_frame = catalog_view = None
                    self.catalog_native_failed = True
                    self.invalidate()
            else:
                self.catalog_surface.hide()
        view = offset = None
        if driving and self.driving_frame is not None and self.driving_frame[0] == scope:
            view = self.driving_frame[1]
            offset = view.player_offset(pose)
            position, player = view.placement(offset)
            if max(map(abs, offset)) <= view.padding + min(view.size) / 3:
                if software_driving and self.present_software_frame(view, position, player, pose):
                    self.navigation.hide()
                else:
                    self.position_hud_image(position)
                    self.navigation.draw(view, player, pose)
            else:
                # A respawn or lost telemetry can jump beyond the prepared area.
                self.canvas.itemconfigure(self.image, state="hidden")
                self.navigation.hide()
                if self.software_surface is not None:
                    self.software_surface.hide()
        else:
            self.navigation.hide()
            cached_zoom = (software_driving and self.driving_frame and self.driving_frame[0][:-1] == content
                           and self.present_cached_zoom(self.driving_frame[1], scale, pose))
            if self.software_surface is not None and not cached_zoom:
                self.software_surface.hide()
        if self.frame_job is not None or now < self.next_render:
            return
        key = (scope, id(roads), camera_linked, camera_issue, self.camera_online_block,
               self.motion_settings, self.arrow_status, backdrop_status)
        if reused_zoom:
            self.frame_key, self.redraw = key, False
        # Faster raster updates matter during a turn. Translation can keep
        # using the current full-resolution map between worker jobs.
        turning = software_driving and view is not None and view.turn_at_edge(rotation, measured=True) >= 3
        fast_turn = (turning and self.software_surface is not None
                     and self.software_surface.has_rotation_headroom())
        moved = driving and (fast_turn or view is None or view.needs_frame(offset, rotation)
                             or (now - self.last_render > 0.2 and max(map(abs, offset)) > 1))
        if key == self.frame_key and not self.redraw and not moved:
            return
        self.frame_key, self.redraw = key, False
        from render import DrivingViewport

        view = DrivingViewport((width, height), (pose.x, pose.y), scale, rotation) if driving else None
        interval = DRIVING_FRAME_INTERVAL
        if view and not fast_turn:
            pixels = math.prod(view.raster_size)
            interval = max(interval, min(DRIVING_LARGE_FRAME_INTERVAL, pixels / DRIVING_PIXELS_PER_SECOND))
        if turning and pose.speed >= 0.25 and roads is not None and self.software_raster_is_detailed(view, roads):
            interval = min(interval, 1 / 30)
        # Allow a late tick to catch up during a turn without queuing extra frames.
        elapsed = now - self.next_render
        self.next_render = now + interval - (elapsed if turning and elapsed <= 0.25 * interval else 0)
        if software_driving and orientation == "vehicle" and received is not None and self.pose_heading_rate:
            # Keep the bounded prediction when a redraw uses the same sample.
            age = max(0, time.perf_counter() - received)
            if age <= 0.10:
                lead = min(0.045, age + DRIVING_PRESENT_POLL_MS / 1000 + interval / 2)
                advance = max(-0.025, min(0.025, self.pose_heading_rate * lead))
                rotation = math.remainder(view.rotation + advance, math.tau)
                view = replace(view, rotation=rotation, measured_rotation=view.rotation)
        render_size, render_zoom = (view.raster_size, view.raster_zoom) if view else ((width, height), zoom_range)
        if catalog_view is not None:
            padding = math.ceil(max(width, height) * CATALOG_ZOOM_MARGIN)
            render_size = width + 2 * padding, height + 2 * padding
            render_zoom = min(render_size) / (2 * scale)
        draw_frame = (partial(draw_native_map, self.draw_map)
                      if catalog_view is not None or software_driving else self.draw_map)
        self.frame_job = scope, self.hud_worker.submit(
            draw_frame, render_size, None if view else pose, rotation, render_zoom, self.scene, roads,
            () if previewing else tuple(self.trail), center=view.center if view else center, route=drawing_route,
            drift_guide=self.drift_guidance and not browsing, saved_route=saved_route,
            map_preview=previewing, navigation=not driving and catalog_view is None, opaque=True, compact_route=driving,
        ), catalog_view or view
        self.update_hud_chrome((width, height), orientation, camera_linked, camera_issue, route,
                               browsing, previewing, backdrop_status)

    def update_hud_chrome(self, size, orientation, camera_linked, camera_issue, route, browsing, previewing,
                          backdrop_status):
        width, height = size
        camera_label = "CAMERA UP" if camera_linked else "CAMERA OFF" if self.camera_online_block else "CAMERA WAIT"
        direction = {"camera": camera_label, "vehicle": "VEHICLE UP", "north": "NORTH UP"}[orientation]
        color = theme.ACCENT if self.pose else theme.DISABLED
        title = map_label(self.level, self.scene.level.name if self.scene else None) or "Universal Minimap"
        overview = self.pose is None and self.scene and self.scene.driving_layer is not None and not previewing
        waiting = "" if self.pose or previewing else self.motion_settings.waiting_message(self.args.udp_port)
        message = "" if overview else waiting
        if self.args.demo:
            status = "Preview · simulated telemetry"
        elif browsing:
            status = backdrop_status or ("Relay preview · North up" if previewing else "Relay routes · Current map")
        elif route is not None and route.legs:
            status = "Custom route active"
            if self.drift_guidance:
                status = self.arrow_status or ("Enable MCP for road arrows" if not self.camera_available else status)
        elif self.failure:
            status = self.failure
        elif self.level_job:
            status = "Loading level assets…"
        elif self.graph_job:
            status = "Loading live road graph…"
        elif self.pose and not self.level:
            status = ("Waiting to identify the level" if self.log.identity is not None
                      else "BeamNG log not found · Check the user folder")
        elif self.pose and orientation == "camera" and self.camera_online_block:
            status = "BeamMP pauses the camera feed · North up"
        elif self.pose and orientation == "camera" and not camera_linked:
            status = camera_issue or "Waiting for camera rotation"
        elif self.pose and self.scene and (self.scene.segments or self.scene.terrain):
            if self.runtime_roads:
                status = "Live · navigation roads"
            else:
                status = "Camera linked" if self.camera_available else "Live · MotionSim"
        elif self.pose:
            status = "Coordinates · no readable local map assets"
        elif overview:
            status = waiting.split("\n", 1)[0]
        else:
            status = f"Listening on 127.0.0.1:{self.args.udp_port}"
        chrome = (direction, color, title, message, status, width, height)
        if chrome != self.hud_chrome:
            self.direction.configure(text=direction)
            self.dot.configure(fg=color)
            self.title.configure(text=title)
            self.canvas.itemconfigure(self.message, text=message)
            self.status.configure(text=status)
            self.canvas.coords(self.message, width / 2, height / 2)
            self.hud_chrome = chrome

    def position_hud_image(self, position):
        if position != self.image_position:
            self.canvas.coords(self.image, *position)
            self.image_position = position

    def present_hud_frame(self, image):
        # Tk can paste slowly into a displayed image. Reuse the offscreen buffer.
        photo = self.back_photo
        if photo is not None and (photo.width(), photo.height()) == image.size:
            photo.paste(image)
        else:
            photo = self.photo_type(image, master=self.root)
        self.canvas.itemconfigure(self.image, image=photo, state="normal")
        self.photos, self.back_photo = photo, self.photos

    def clear_software_zoom(self):
        self.software_zoom_frame = None
        surface = getattr(self, "software_surface", None)
        if surface is not None:
            surface.clear_zoom_texture()

    def software_raster_is_detailed(self, view, roads):
        scene = self.scene
        if scene is None:
            return False
        atlas = scene.driving_layer
        if not scene.segments or (atlas is not None and atlas.pixels_per_metre >= view.scale):
            return True
        if roads is None or self.frame_key is None or self.frame_key[1] != id(roads):
            return False
        from render import grid_spacing_for

        radius = math.hypot(*view.raster_size) / (2 * view.scale)
        return (roads.grid_spacing == grid_spacing_for(view.raster_zoom)
                and roads.layer.pixels_per_metre >= view.scale * 0.999 and roads.contains(*view.center, radius))

    def restore_software_zoom(self, scope, pose, rotation):
        surface = self.software_surface
        cached = self.software_zoom_frame
        if surface is None:
            return False
        if cached and cached[0][0][:-1] != scope[:-1]:
            self.clear_software_zoom()
            cached = None
        active = self.driving_frame
        if (active is None or active[0] == scope or active[0][:-1] != scope[:-1]
                or self.software_frame is None or not self.software_frame_is_detailed):
            return False
        outgoing = active, self.software_frame
        if cached and cached[0][0] == scope:
            view = cached[0][1]
            if (max(map(abs, view.player_offset(pose))) <= 0.5 and view.turn_at_edge(rotation) <= 0.5
                    and surface.restore_zoom_texture(cached[1][0])):
                self.driving_frame, self.software_frame = cached
                self.software_zoom_frame = outgoing
                return True
        if surface.keep_zoom_texture(self.software_frame[0]):
            self.software_zoom_frame = outgoing
        return False

    def present_cached_zoom(self, view, scale, pose):
        if self.software_surface is None or self.software_frame is None:
            return False
        offset = view.player_offset(pose)
        if max(map(abs, offset)) > view.padding + min(view.size) / 3:
            return False
        width, height = view.size
        size = self.software_frame[0].size
        ratio = scale / view.scale
        player = width / 2, height / 2
        left = player[0] - (player[0] + view.padding + offset[0]) * ratio
        top = player[1] - (player[1] + view.padding + offset[1]) * ratio
        if left <= 0 and top <= 0 and left + size[0] * ratio >= width and top + size[1] * ratio >= height:
            return self.present_software_frame(replace(view, scale=scale), (left, top), player, pose, ratio)
        # Keep the detailed view visible until a larger region is ready.
        if self.software_surface.visible:
            return True
        position, player = view.placement(offset)
        return self.present_software_frame(view, position, player, pose)

    def present_software_frame(self, view, position, player, pose, bitmap_scale=1):
        if self.software_frame is None:
            return False
        image, pixels = self.software_frame
        if self.software_surface is None:
            self.software_surface = SoftwareDrivingSurface(self.canvas)
        surface = self.software_surface
        try:
            if not surface.visible:
                self.canvas.itemconfigure(self.image, state="hidden")
            surface.present_driving(view, image, pixels, position, player, pose, bitmap_scale)
        except (OSError, ValueError, MemoryError, tk.TclError):
            surface.close()
            self.software_surface = self.software_frame = None
            self.software_zoom_frame = None
            self.software_presentation = False
            self.present_hud_frame(image)
            return False
        if pixels is not None and surface.source is image:
            self.software_frame = image, None
        return True

    def capture(self):
        drafts = dict(self.off_map_drafts)
        if self.map_preview and self.map_preview.external_map and self.map_preview.editor:
            editor = self.map_preview.editor
            if editor.has_edits():
                drafts[editor.level] = editor.capture()
            elif editor.suspended_editor:
                drafts[editor.level] = editor.suspended_editor
        return {
            "geometry": self.root.geometry(),
            "zoom": self.range,
            "orientation": self.orientation,
            "editor": self.pending_editor_state or self.drift.capture(),
            "off_map_drafts": drafts,
        }

    def dismiss_startup_notice(self):
        if self.startup_notice is not None:
            self.startup_notice.destroy()
            self.startup_notice = None

    def close(self):
        if self.live_timer is not None:
            self.root.after_cancel(self.live_timer)
        if self.relay_live:
            self.relay_live.close()
        self.player_pins.close()
        self.closed = True
        self.dismiss_startup_notice()
        if self.account_window:
            self.account_window.close()
        self.close_preview()
        if self.hardware_map is not None:
            self.hardware_map.close()
        if self.software_surface is not None:
            self.software_surface.close()
        if self.catalog_surface is not None:
            self.catalog_surface.close()
        if self.map_library:
            self.map_library.shutdown()
        self.placement.save()
        self.root.after_cancel(self.key_timer)
        self.presentation_timer.set_active(False)
        if self.tick_timer is not None:
            self.root.after_cancel(self.tick_timer)
        if self.reload_timer is not None:
            self.root.after_cancel(self.reload_timer)
        if self.catalog:
            self.catalog.shutdown()
        self.keys.close()
        if self.receiver:
            self.receiver.close()
        if self.overview_job is not None:
            self.overview_job[1].set()
        self.log_worker.shutdown(wait=False, cancel_futures=True)
        self.raster_cache_worker.shutdown(wait=False, cancel_futures=True)
        self.worker.shutdown(wait=False, cancel_futures=True)
        self.hud_worker.shutdown(wait=False, cancel_futures=True)
        if self.route_worker is not None:
            Thread(target=self.route_worker.close, name="map-route-exit").start()
        self.camera_worker.shutdown(wait=False, cancel_futures=True)
        if self.menu_worker:
            self.menu_worker.shutdown(wait=False, cancel_futures=True)
        self.arrow_worker.shutdown(wait=False, cancel_futures=True)
        if self.relay_worker:
            self.relay_worker.shutdown(wait=False, cancel_futures=True)
        if self.update_worker:
            self.update_worker.shutdown(wait=False, cancel_futures=True)
        self.root.destroy()


def set_window_icon(window, args):
    if sys.platform != "win32":
        return
    icon = (getattr(args, "install_folder", None) or Path(__file__).resolve().parent) / APP_ICON
    if icon.is_file():
        try:
            window.iconbitmap(default=str(icon))
        except tk.TclError:
            pass


def startup_relay_account(args, session, *, force=False):
    data = args.profile / "settings" / "universalMinimapOverlay"
    sync_folder = detect_sync_folder(args, data, Path(__file__).resolve().parent)
    relay = RelaySync(args.game, args.profile, data, sync_folder, account_only=True)
    try:
        account = read_linked_account(relay.code_path)
    except (OSError, ValueError):
        account = None
    try:
        key = read_sync_key(relay.code_path, account)
    except (OSError, ValueError):
        key = None
    if getattr(args, "offline", False):
        set_offline_mode(relay.code_path, True)
        return RelayAccess(account)
    if not force:
        if relay.offline:
            return RelayAccess(account)
        if account and account.nickname and key:
            return RelayAccess(account, True)
        if session and session.state.is_file():
            # A running overlay can keep its local session without opening account setup on reload.
            return RelayAccess(account)
    root = tk.Tk()
    root.withdraw()
    set_window_icon(root, args)
    approved = []
    window = LinkWindow(root, relay, approved.append, account=account, startup=True)
    if session:
        session.ready.touch()
    root.deiconify()
    root.mainloop()
    window.close()
    root.destroy()
    return approved[0] if approved else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--game", type=Path, help="Override the detected BeamNG.drive installation directory")
    parser.add_argument("--profile", type=Path, help="Override the detected BeamNG user directory")
    parser.add_argument("--udp-port", type=int, help="Override the MotionSim port saved in BeamNG")
    parser.add_argument("--camera-port", type=int, help="Override the auto-detected local MCP port, or use 0 to skip it")
    parser.add_argument("--level", type=str, help="Use this level instead of the current BeamNG log")
    parser.add_argument("--shared-maps", type=Path, help="Reuse and save prepared map data in this shared folder")
    parser.add_argument("--relay-sync-folder", type=Path, help="Override the automatically detected local sync folder")
    parser.add_argument("--install-folder", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--import-map-cache", type=Path, help="Install a downloaded Relay map cache for --level")
    parser.add_argument("--archive-installed-maps", action="store_true",
                        help="Prepare and upload road caches for installed maps without opening BeamNG")
    parser.add_argument("--link-relay", action="store_true", help="Link or re-link your Relay account without opening the overlay")
    parser.add_argument("--offline", action="store_true", help="Start with Relay sync disabled")
    parser.add_argument("--demo", action="store_true", help="Simulate motion on local Jungle Rock Island assets")
    parser.add_argument("--hardware-hud", action=argparse.BooleanOptionalAction, default=True, help=argparse.SUPPRESS)
    parser.add_argument("--check", action="store_true", help="Check that a map can be read without opening a window")
    parser.add_argument("--replace-overlay", action="store_true", help="Reuse an existing minimap if it is already running")
    parser.add_argument("--show-relay-setup", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--reload-session", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.game = args.game or find_game()
    args.profile = args.profile or default_profile(args.game)
    if args.udp_port is None:
        args.udp_port = read_motion_settings(args.profile).port
    if args.level and not safe_level(args.level):
        parser.error("invalid level identifier")
    if not 1 <= args.udp_port <= 65535 or (args.camera_port is not None and not 0 <= args.camera_port <= 65535):
        parser.error("UDP or camera port is out of range")
    if args.link_relay:
        return 0 if startup_relay_account(args, None, force=True) else 1
    if args.import_map_cache:
        if not args.level:
            parser.error("--import-map-cache needs the cache's map identifier in --level")
        try:
            folder = args.profile / "settings" / "universalMinimapOverlay" / "maps"
            import_map_cache(args.game, args.profile, args.level, args.import_map_cache, folder)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(f"Imported the map cache for {args.level}.")
        return 0
    if args.archive_installed_maps:
        folder = args.profile / "settings" / "universalMinimapOverlay"
        sync_folder = detect_sync_folder(args, folder, Path(__file__).resolve().parent)
        sync = RelaySync(args.game, args.profile, folder, sync_folder, account_only=True)
        try:
            if not sync.connection_code():
                parser.error("Go online and fetch an upload key before archiving installed maps.")
        except (OSError, ValueError):
            parser.error("The saved Relay connection is unavailable. Link your account again.")
        known = set()
        try:
            offset = 0
            while offset is not None:
                payload = request(sync.code_path, MAP_CATALOG, {"offset": offset}, 32 * 1024)
                entries, offset = map_page(payload, offset)
                known.update(entry.key for entry in entries)
        except CatalogError:
            # Upload-only invites can archive maps without reading the shared library.
            pass
        log = LevelLog(args.profile / "beamng.log")
        log.read()
        try:
            summary = sync.archive_installed_maps(beammp_name=log.beammp_name, known_archives=known,
                                                  report=lambda message: print(message, flush=True))
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(", ".join(f"{count} {status}" for status, count in summary.items()))
        return 1 if summary["rejected"] else 0
    if args.check:
        level = args.level or LevelLog(args.profile / "beamng.log").read() or "jungle_rock_island"
        scene = map_layers(args.game, args.profile, level, shared_folder=args.shared_maps)
        print(f"{level}: {len(scene.segments)} authored road segments, {len(scene.terrain)} terrain layer(s), "
              f"{len(scene.level.points)} locations")
        if scene.segments or scene.terrain:
            return 0
        print(f'No map geometry found for {level} at "{args.game}". Check that BeamNG and this map are installed, '
              'or point --game at the correct BeamNG.drive folder.', file=sys.stderr)
        return 1
    reuse_running = args.replace_overlay and not args.demo
    already_running = reuse_running and overlay_running()
    if already_running and not args.show_relay_setup:
        return 0
    session = ReloadSession(args.reload_session) if args.reload_session else None
    access = RelayAccess() if args.demo else startup_relay_account(args, session, force=args.show_relay_setup)
    if access is None or already_running:
        return 0
    root = tk.Tk()
    root.withdraw()
    set_window_icon(root, args)
    try:
        overlay = Overlay(root, args, session.read() if session else None, relay_access=access, update_session=session)
    except (OSError, ImportError, tk.TclError) as exc:
        if reuse_running and isinstance(exc, MotionPortError) and overlay_running():
            root.destroy()
            return 0
        root.withdraw()
        if session is None or not session.state.exists():
            messagebox.showerror(OVERLAY_TITLE, str(exc), parent=root)
        else:
            print(str(exc), file=sys.stderr)
        root.destroy()
        return 1
    exit_code = 0

    def check_for_update():
        nonlocal exit_code
        try:
            if (overlay.last_render or overlay.keys.visible is False) and not session.ready.exists():
                session.ready.touch()
            if session.snapshot_request.exists():
                session.write(overlay.capture(), snapshot=True)
                session.snapshot_request.unlink(missing_ok=True)
            if session.request.exists():
                session.write(overlay.capture())
                # Claim the request after the state is durable. A withdrawn request leaves this window running.
                session.request.unlink()
                exit_code = RELOAD_EXIT
                overlay.close()
                return
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            print(f"Could not prepare a live minimap update: {exc}", file=sys.stderr)
        overlay.reload_timer = root.after(250, check_for_update)

    if session:
        overlay.reload_timer = root.after(250, check_for_update)
    root.mainloop()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
