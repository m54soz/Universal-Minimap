"""DirectComposition presenter for retained roads, routes, and HUD layers."""

import ctypes as c
from ctypes import wintypes as w
from functools import lru_cache
from pathlib import Path
import sys

from native_raster import pack_pixels
from region_motion_bounds import compositor_motion
from windows import HardwareMapTarget, _check_d2d


class RoadPatch(c.Structure):
    _fields_ = (("rectangle", w.RECT), ("pixels", c.c_char_p))


@lru_cache(maxsize=1)
def animated_library():
    ptr, size = c.c_void_p, w.UINT
    library = c.CDLL(str(Path(sys.executable).with_name("UniversalMinimapRaster.dll")))
    try:
        for name, arguments in (
            ("create", (ptr, c.POINTER(ptr), c.POINTER(ptr))),
            ("stage", (ptr, size, size, c.c_char_p, size, size, c.c_char_p, size, size)),
            ("scroll", (ptr, c.POINTER(w.RECT), c.c_int, c.c_int, c.POINTER(RoadPatch), size)),
            ("begin", (ptr, size, size, size, c.POINTER(w.POINT))),
            ("finish", (ptr,)),
            ("present", (ptr,) + (c.c_float,) * 7 + (c.c_double,) * 2),
            ("commit", (ptr,)),
            ("close", (ptr,)),
        ):
            function = getattr(library, f"minimap_animated_{name}")
            function.argtypes = arguments
            function.restype = None if name == "close" else c.c_long
    except AttributeError as error:
        raise OSError("The installed runtime has no animated HUD renderer") from error
    software = getattr(library, "minimap_animated_create_software", None)
    if software is not None:
        software.argtypes = library.minimap_animated_create.argtypes
        software.restype = c.c_long
    begin = getattr(library, "minimap_animated_begin_annotations", None)
    next_layer = getattr(library, "minimap_animated_next_annotation", None)
    if begin is not None and next_layer is not None:
        begin.argtypes = (ptr, size, size, c.POINTER(w.POINT))
        next_layer.argtypes = (ptr, c.POINTER(w.POINT))
        begin.restype = next_layer.restype = c.c_long
    zoom = tuple(getattr(library, f"minimap_animated_{name}_zoom", None)
                 for name in ("remember", "restore", "forget"))
    if all(function is not None for function in zoom):
        for function, result in zip(zoom, (c.c_long, c.c_long, None)):
            function.argtypes = (ptr,)
            function.restype = result
    copy = getattr(library, "minimap_animated_stage_road_copy", None)
    if copy is not None:
        copy.argtypes = (ptr, size, size, c.c_char_p, c.POINTER(w.RECT), w.LONG, w.LONG,
                         c.POINTER(RoadPatch), size, size, size, c.c_char_p, size, size)
        copy.restype = c.c_long
    return library


class AnimatedHudTarget(HardwareMapTarget):
    def __init__(self, window, size, *, software=False):
        self.animation = c.c_void_p()
        self.offset = w.POINT()
        self.retained_backdrop = None
        self.library = animated_library()
        self.batch_available = all(getattr(self.library, f"minimap_animated_{name}", None) is not None
                                   for name in ("begin_annotations", "next_annotation"))
        self.batch_unavailable_size = None
        self.zoom_available = all(getattr(self.library, f"minimap_animated_{name}_zoom", None) is not None
                                  for name in ("remember", "restore", "forget"))
        self.saved_zoom = None
        self.road_copy = getattr(self.library, "minimap_animated_stage_road_copy", None)
        super().__init__(window, size, software=software)

    def create_window_target(self, window, size):
        args = (window, c.byref(self.animation), c.byref(self.target))
        create_software = getattr(self.library, "minimap_animated_create_software", None)
        if self.software and create_software is not None and create_software(*args) >= 0:
            return
        self.software = False
        _check_d2d(self.library.minimap_animated_create(*args), "Create animated driving HUD")

    def update_backdrop(self, region, previous):
        overlap = region.overlap
        if overlap is None:
            # The route can change scale while the road surface stays identical.
            return None if region.backdrop is self.retained_backdrop else region.backdrop
        if overlap.previous is previous and previous.size == region.size:
            source = w.RECT(*overlap.source_box)
            left, top = overlap.destination
            if (left, top) == (source.left, source.top):
                return None
            patches = (RoadPatch * len(overlap.patches))(
                *(RoadPatch(w.RECT(*rectangle), pixels) for rectangle, pixels in overlap.patches))
            try:
                _check_d2d(self.library.minimap_animated_scroll(self.animation, c.byref(source),
                           left - source.left, top - source.top, patches, len(patches)), "Scroll retained road pixels")
                return None
            except OSError as error:
                if error.errno == 0x8899000C:
                    raise
        return pack_pixels(overlap.image, "BGRX")

    def swap_zoom(self, region, previous):
        key = region.zoom_key
        prior = None if previous is None else previous.zoom_key
        if key is not None and key == self.saved_zoom:
            result = self.library.minimap_animated_restore_zoom(self.animation)
            if result == 0:
                self.saved_zoom = prior
                if prior is None:
                    self.library.minimap_animated_forget_zoom(self.animation)
                self.retained_backdrop = region.backdrop
                return True
            self.saved_zoom = None
        if key is not None and prior is not None and prior[0] == key[0] and prior[1] != key[1]:
            if self.library.minimap_animated_remember_zoom(self.animation) == 0:
                self.saved_zoom = prior
                return False
        if self.saved_zoom is not None and (key is None or self.saved_zoom[0] != key[0]):
            self.library.minimap_animated_forget_zoom(self.animation)
            self.saved_zoom = None
        return False

    def stage(self, region, previous):
        if self.zoom_available and self.swap_zoom(region, previous):
            return
        if self.road_copy is not None and region.road_style is not None:
            if self.stage_road_copy(region, previous):
                self.retained_backdrop = region.backdrop if region.overlap is None else None
                return
            self.road_copy = None
        if region.overlap is not None:
            # Scrolling can change the surface even if a later route upload fails.
            self.retained_backdrop = None
        backdrop = self.update_backdrop(region, previous)
        x, y, right, bottom = region.route_box or (0, 0, 0, 0)
        _check_d2d(self.library.minimap_animated_stage(
            self.animation, *region.size, backdrop, right - x, bottom - y, region.route, x, y),
            "Stage the detailed road and drift textures")
        if region.overlap is None:
            self.retained_backdrop = region.backdrop

    def stage_road_copy(self, region, previous):
        overlap = region.overlap
        x, y, right, bottom = region.route_box or (0, 0, 0, 0)
        route = right - x, bottom - y, region.route, x, y
        if overlap is not None and overlap.previous is previous:
            source = w.RECT(*overlap.source_box)
            patches = (RoadPatch * len(overlap.patches))(
                *(RoadPatch(w.RECT(*rectangle), pixels) for rectangle, pixels in overlap.patches))
            result = self.road_copy(self.animation, *region.size, None, c.byref(source),
                                    *overlap.destination, patches, len(patches), *route)
            if result == 0:
                return True
            if result == c.c_long(0x8899000C).value:
                _check_d2d(result, "Retain the detailed road pixels")
        full = region.backdrop if overlap is None else pack_pixels(overlap.image, "BGRX")
        result = self.road_copy(self.animation, *region.size, full, None, 0, 0, None, 0, *route)
        if result == c.c_long(0x8899000C).value:
            _check_d2d(result, "Stage the detailed road pixels")
        return result == 0

    def begin_layer(self, layer, size):
        _check_d2d(self.library.minimap_animated_begin(self.animation, layer, *size, c.byref(self.offset)),
                   "Begin the screen-aligned HUD layer")

    def begin_annotations(self, size):
        if not self.batch_available or size == self.batch_unavailable_size:
            return False
        result = self.library.minimap_animated_begin_annotations(self.animation, *size, c.byref(self.offset))
        _check_d2d(result, "Begin the screen-aligned HUD drawing")
        if result == 1:  # This window size needs separate surfaces.
            self.batch_unavailable_size = size
            return False
        return True

    def next_annotation(self):
        _check_d2d(self.library.minimap_animated_next_annotation(self.animation, c.byref(self.offset)),
                   "Select the navigation layer")

    def transform(self, xx=1, xy=0, yx=0, yy=1, dx=0, dy=0):
        super().transform(xx, xy, yx, yy, dx + self.offset.x, dy + self.offset.y)

    def end(self):
        _check_d2d(self.library.minimap_animated_finish(self.animation), "Finish the screen-aligned HUD layer")
        self.offset.x = self.offset.y = 0

    def present_view(self, view, region, stamp, vx, vy, rate, horizon):
        transform = compositor_motion(view, region.left, region.top, region.density, (vx, vy), rate)
        _check_d2d(self.library.minimap_animated_present(
            self.animation, *transform, stamp, horizon), "Commit animated map and HUD")

    def commit_layers(self):
        _check_d2d(self.library.minimap_animated_commit(self.animation), "Commit screen-aligned HUD layers")

    def close(self):
        try:
            super().close()
        finally:
            self.retained_backdrop = None
            if self.animation:
                self.library.minimap_animated_close(self.animation)
                self.animation.value = None
