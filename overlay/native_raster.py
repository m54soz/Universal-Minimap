"""Optional exact RGB operations from the bundled Windows x64 runtime."""

from collections import deque
from array import array
import ctypes as c
import math
from pathlib import Path
import sys
from threading import local
from time import perf_counter

from PIL import Image


def load_library():
    if sys.platform != "win32":
        return None
    path = Path(sys.executable).with_name("UniversalMinimapRaster.dll")
    try:
        library = c.CDLL(str(path))
        library.rgb_affine.argtypes = (c.c_void_p, c.c_int, c.c_int, c.c_void_p, c.c_int, c.c_int, c.c_void_p)
        library.rgb_affine.restype = None
        library.blur_tile_512.argtypes = (c.c_void_p, c.c_void_p)
        library.blur_tile_512.restype = None
    except (OSError, AttributeError):
        return None
    return library


_library = load_library()
_buffers = local()
_route_stroke = getattr(_library, "minimap_route_stroke", None)
if _route_stroke is not None:
    _route_stroke.argtypes = (c.c_void_p, c.c_int, c.c_int, c.c_double, c.c_double, c.c_double, c.c_int, c.c_int,
                              c.c_void_p, c.c_void_p, c.c_int, c.c_int, c.c_void_p, c.c_void_p, c.c_int, c.c_int,
                              c.c_int, c.c_int, c.c_int, c.POINTER(c.c_int))
    _route_stroke.restype = c.c_int

gpu_route_draws = 0
gpu_route_aborts = 0


def use_hardware_route_worker():
    """Enable the hardware shader only in the background route process."""
    global _route_stroke
    cpu = _route_stroke
    if cpu is None:
        return
    try:
        path = Path(sys.executable).with_name("UniversalMinimapGpuRoute.dll")
        library = c.CDLL(str(path))
        initialize = library.minimap_test_gpu_route_initialize
        initialize.argtypes, initialize.restype = (), c.c_int
        if not initialize():
            return
        paint = library.minimap_test_gpu_route
        status = library.minimap_test_gpu_route_status
        idle = getattr(library, "minimap_test_gpu_route_idle", None)
    except (OSError, AttributeError):
        return
    paint.argtypes, paint.restype = cpu.argtypes, cpu.restype
    status.argtypes, status.restype = (), c.c_long
    if idle is not None:
        idle.argtypes, idle.restype = (), c.c_int
    gpu_ready = True
    retry_at = None
    previous_timeout = False

    def render(*args):
        global gpu_route_draws, gpu_route_aborts
        nonlocal gpu_ready, retry_at, previous_timeout
        if not gpu_ready or args[11] + args[15] < 8192:
            return cpu(*args)
        if retry_at is not None:
            if perf_counter() < retry_at:
                return cpu(*args)
            ready = idle()
            if ready < 0:
                gpu_ready = False
            if ready != 1:
                return cpu(*args)
            retry_at = None
        result = paint(*args)
        if result >= 0:
            gpu_route_draws += 1
            previous_timeout = False
            return result
        error = status()
        if error < 0:
            gpu_route_aborts += 1
            # WAIT_TIMEOUT or DXGI_ERROR_WAS_STILL_DRAWING may clear without a device reset.
            if idle is not None and not previous_timeout and (error & 0xFFFFFFFF) in (0x80070102, 0x887A000A):
                previous_timeout = True
                retry_at = perf_counter() + .25
            else:
                gpu_ready = False
        return cpu(*args)

    _route_stroke = render


_compact_route = getattr(_library, "minimap_compact_route", None)
if _compact_route is not None:
    _compact_route.argtypes = (c.c_void_p, c.c_int, c.c_void_p, c.c_int, c.POINTER(c.c_double), c.c_double,
                               c.c_void_p, c.c_void_p, c.c_void_p, c.POINTER(c.c_int))
    _compact_route.restype = c.c_int
_clip_route = getattr(_library, "minimap_clip_route", None)
if _clip_route is not None:
    _clip_route.argtypes = (c.c_void_p, c.c_int, c.c_void_p, c.c_int, c.POINTER(c.c_double),
                            c.c_void_p, c.c_void_p, c.POINTER(c.c_int))
    _clip_route.restype = c.c_int
_road_tile = getattr(_library, "minimap_road_tile", None)
_blur_and_road_tile = getattr(_library, "minimap_blur_and_road_tile", None)
if _road_tile is not None:
    _road_tile.argtypes = (c.c_void_p, c.c_void_p, c.c_int, c.c_int, c.c_void_p, c.c_size_t, c.c_void_p, c.c_size_t,
                           c.c_int, c.c_int, c.c_double, c.c_int, c.c_int, c.c_void_p)
    _road_tile.restype = c.c_int
    if _blur_and_road_tile is not None:
        _blur_and_road_tile.argtypes = _road_tile.argtypes[:2] + _road_tile.argtypes[4:]
        _blur_and_road_tile.restype = c.c_int


def has_road_tile():
    return _road_tile is not None


def road_tile(image, geometry, ids, origin, density, widths, colors, *, padded=False):
    raster = _blur_and_road_tile if padded else _road_tile
    if raster is None or image.mode != "RGB":
        return None
    if (padded and image.size != (518, 518)) or (not padded and max(image.size) > 512):
        return None
    size = (512, 512) if padded else image.size
    indices = array("I", ids)
    bgra = pack_pixels(image, "BGRX")
    output = getattr(_buffers, "road_tile_pixels", None)
    output_bytes = 4 * math.prod(size)
    if output is None or len(output) < output_bytes:
        output = _buffers.road_tile_pixels = c.create_string_buffer(output_bytes)
    palette = (c.c_uint32 * 4)(*(0xff000000 | red << 16 | green << 8 | blue for red, green, blue, _ in colors))
    pointer, count = indices.buffer_info()
    layout = () if padded else size
    if not raster(bgra, output, *layout, geometry.buffer_info()[0], len(geometry) // 14,
                  pointer, count, *origin, density, *widths, palette):
        return None
    return _decode_pixels("RGB", size, output, "BGRX")


def has_route_stroke():
    return _route_stroke is not None


def has_compact_route():
    return _compact_route is not None


def has_guide_clip():
    return _clip_route is not None


def compact_route_geometry(line, bounds, minimum):
    count = len(line.points)
    if _compact_route is None or not 2 <= count <= 200_000:
        return None
    ranges = array("i", (edge for span in line.visible_ranges(bounds) for edge in span))
    view = (c.c_double * 4)(*bounds)
    raw = line.xy_bytes
    source = c.addressof(c.c_char.from_buffer(raw))
    capacity = getattr(_buffers, "route_geometry_capacity", 0)
    if capacity < count:
        _buffers.route_geometry_scratch = c.create_string_buffer(16 * count)
        _buffers.route_geometry_points = c.create_string_buffer(16 * count)
        _buffers.route_geometry_ends = (c.c_int * count)()
        _buffers.route_geometry_capacity = count
    points, ends = _buffers.route_geometry_points, _buffers.route_geometry_ends
    result = (c.c_int * 2)()
    if not _compact_route(source, count, ranges.buffer_info()[0], len(ranges) // 2, view, minimum,
                          _buffers.route_geometry_scratch, points, ends, result):
        return None
    return points, ends, result[1], result[0]


def clip_guide_geometry(geometry, bounds):
    data, ranges = geometry
    count = len(data) // 16
    if not count:
        return None, None, 0, 0
    if _clip_route is None or not 2 <= count <= 200_000:
        return None
    view = (c.c_double * 4)(*bounds)
    source = c.addressof(c.c_char.from_buffer(data))
    capacity = getattr(_buffers, "guide_geometry_capacity", 0)
    if capacity < count:
        _buffers.guide_geometry_points = c.create_string_buffer(16 * count)
        _buffers.guide_geometry_ends = (c.c_int * count)()
        _buffers.guide_geometry_capacity = count
    points, ends = _buffers.guide_geometry_points, _buffers.guide_geometry_ends
    result = (c.c_int * 2)()
    if not _clip_route(source, count, ranges.buffer_info()[0], len(ranges) // 2, view, points, ends, result):
        return None
    return points, ends, result[1], result[0]


def route_stroke(size, projection, crop, road, guides, widths, *, compact=None, clip_guide=None):
    def packed(paths):
        points, ends = bytearray(), array("i")
        for stroke, start, stop in paths:
            if stop - start >= 2:
                points.extend(stroke.xy_bytes[16 * start:16 * stop])
                ends.append(len(points) // 16)
        return points, ends

    def locations(points, ends):
        pointer = c.addressof(c.c_char.from_buffer(points)) if points else None
        return pointer, ends.buffer_info()[0], len(ends), len(points) // 16

    width, height = size
    if not (1 <= width <= 4096 and 1 <= height <= 4096 and width * height <= 5 * 1024 * 1024):
        return None
    if compact is not None:
        road_args = compact_route_geometry(*compact)
        if road_args is None:
            return None
    else:
        road_points, road_ends = packed(road)
        road_args = locations(road_points, road_ends)
    guide_args = clip_guide_geometry(*clip_guide) if clip_guide is not None else None
    if guide_args is None:
        guide_points, guide_ends = packed(guides)
        guide_args = locations(guide_points, guide_ends)
    required = 4 * width * height
    pixels = getattr(_buffers, "route_pixels", None)
    if pixels is None or len(pixels) < required:
        pixels = _buffers.route_pixels = c.create_string_buffer(required)
    rect = (c.c_int * 4)()
    result = _route_stroke(pixels, width, height, *projection, *crop, *road_args, *guide_args, *widths, rect)
    if result == 0:
        return None, None
    if result != 1:
        return None
    x0, y0, x1, y1 = rect
    return pixels[:4 * (x1 - x0) * (y1 - y0)], (x0 + crop[0], y0 + crop[1], x1 + crop[0], y1 + crop[1])


_trail = getattr(_library, "draw_driving_trail", None)
if _trail is not None:
    _trail.argtypes = (c.c_void_p, c.c_void_p, c.c_void_p, c.c_int) + (c.c_double,) * 6
    _trail.restype = None
_filter = getattr(_library, "filter_interior_rgbx", None)
if _filter is not None:
    _filter.argtypes = _library.rgb_affine.argtypes
    _filter.restype = c.c_int
_resize_supported = getattr(_library, "resize_supported", None)
_resize = getattr(_library, "resize_exact", None) if _resize_supported and _resize_supported() else None
if _resize is not None:
    _resize.argtypes = (c.c_void_p, c.c_int, c.c_int, c.c_void_p, c.c_int, c.c_int, c.c_void_p)
    _resize.restype = c.c_int
_compose = getattr(_library, "paste_rgba_exact", None)
if _compose is not None:
    _compose.argtypes = (c.c_void_p, c.c_int, c.c_int, c.c_void_p, c.c_int)
    _compose.restype = None


def available():
    return _library is not None


class DrivingTrail:
    """Keep a packed copy of the current trail for native drawing."""

    def __init__(self, capacity):
        self._points = deque(maxlen=capacity)
        self._capacity = capacity
        self._next = 0
        self._packed = (c.c_double * (6 * capacity))()

    def __len__(self):
        return len(self._points)

    def __iter__(self):
        return iter(self._points)

    def __getitem__(self, index):
        return self._points[index]

    def append(self, point):
        offset = 3 * self._next
        mirror = offset + 3 * self._capacity
        self._packed[offset:offset + 3] = point
        # Mirror the ring so even a wrapped trail occupies one contiguous span.
        self._packed[mirror:mirror + 3] = point
        self._next = (self._next + 1) % self._capacity
        self._points.append(point)

    def clear(self):
        self._points.clear()
        self._next = 0

    def packed(self):
        first = (self._next - len(self._points)) % self._capacity
        return c.byref(self._packed, first * 3 * c.sizeof(c.c_double))


class NativeTrail:
    def __init__(self):
        self.points = ()
        self.buffer = None

    def draw(self, target, trail, center, projection, size):
        if len(trail) < 2:
            return True
        if _trail is None:
            return False
        context = getattr(target, "target", None)
        brush = getattr(target, "trail_brush", None)
        if not isinstance(context, c.c_void_p) or not context or not brush:
            return False
        if isinstance(trail, DrivingTrail):
            _trail(context, brush, trail.packed(), len(trail), *center, *projection, *size)
            return True
        points = tuple(map(tuple, trail))
        if points != self.points:
            self.buffer = (c.c_double * (3 * len(points)))(*(value for point in points for value in point))
            self.points = points
        _trail(context, brush, self.buffer, len(points), *center, *projection, *size)
        return True


def pack_pixels(image, layout):
    size = image.width * image.height * 4
    # Large four-byte textures can be encoded directly into the final bytes
    # object. Pillow's public method encodes chunks and then copies them again.
    if size >= 256 * 1024 and layout in ("BGRX", "RGBX", "BGRa", "RGBa"):
        try:
            image.load()
            encoder = Image._getencoder(image.mode, "raw", (layout,))
            encoder.setimage(image.im, (0, 0, *image.size))
            count, status, pixels = encoder.encode(size)
            if status > 0 and count == len(pixels) == size:
                return pixels
        except (AttributeError, TypeError, ValueError, RuntimeError, MemoryError):
            pass  # Pillow versions without the encoder API use the public path.
    return image.tobytes("raw", layout)


def _decode_pixels(mode, size, output, layout):
    # frombytes decodes into its own image memory before the scratch buffer is reused.
    try:
        return Image.frombytes(mode, size, output, "raw", layout)
    except TypeError:
        return Image.frombytes(mode, size, output.raw, "raw", layout)


def project_rgb(image, size, matrix, *, filtered=False):
    if (not _library or image.mode != "RGB" or min(size) <= 0 or math.prod(size) < 320 * 240
            or not all(math.isfinite(value) for value in matrix) or (filtered and _filter is None)):
        return None
    if getattr(_buffers, "source", None) is not image:
        _buffers.source_pixels = pack_pixels(image, "RGBX")
        _buffers.source = image
    if getattr(_buffers, "size", None) != size:
        _buffers.affine_output = c.create_string_buffer(math.prod(size) * 4)
        _buffers.size = size
    output = _buffers.affine_output
    coefficients = (c.c_double * 6)(*matrix)
    arguments = (_buffers.source_pixels, *image.size, output, *size, coefficients)
    if filtered:
        if not _filter(*arguments):
            return None
    else:
        _library.rgb_affine(*arguments)
    return _decode_pixels("RGB", size, output, "RGBX")


def resize_rgb(image, size, box):
    try:
        pixels = _resize_rgb_pixels(image, size, box)
        if pixels is not None:
            layout = "RGBX" if image.mode == "RGB" else "RGBa"
            return _decode_pixels(image.mode, size, pixels, layout)
    except MemoryError:
        pass
    return None


def _resize_rgb_pixels(image, size, box):
    if (_resize is None or image.mode not in ("RGB", "RGBa")
            or not 200_000 <= math.prod(size) <= 10_000_000 or size[0] * image.height > 16_000_000):
        return None
    if getattr(_buffers, "resize_size", None) != size:
        _buffers.resize_output = c.create_string_buffer(math.prod(size) * 4)
        _buffers.resize_size = size
    output = _buffers.resize_output
    layout = "RGBX" if image.mode == "RGB" else "RGBa"
    coordinates = (c.c_float * 4)(*box)
    return output if _resize(pack_pixels(image, layout), *image.size, output, *size, coordinates) else None


def compose_north_up(size, parts, rows):
    if _compose is None or not parts or not all(image.mode == "RGBa" for image, _ in parts):
        return None
    try:
        width, height = size
        span = 4 * width
        # Join the grid rows directly in the mutable buffer used for blending.
        raw = bytearray().join(rows)
        if len(raw) != span * height:
            return None
        destination = (c.c_char * len(raw)).from_buffer(raw)
        address = c.addressof(destination)
        for image, (part_size, box, (x, y)) in parts:
            pixels = _resize_rgb_pixels(image, part_size, box)
            if pixels is None:
                patch = image.resize(part_size, Image.Resampling.BILINEAR, box=box)
                pixels = pack_pixels(patch, "RGBa")
            _compose(pixels, *part_size, address + 4 * (x + y * width), width)
        # Decode only after every layer has been applied to the scratch buffer.
        return _decode_pixels("RGB", size, destination, "RGBX")
    except MemoryError:
        return None


def blur_driving_tile(image):
    if not _library or image.mode != "RGB" or image.size != (518, 518):
        return None
    size = (512, 512)
    if not hasattr(_buffers, "tile_output"):
        _buffers.tile_output = c.create_string_buffer(math.prod(size) * 4)
    output = _buffers.tile_output
    _library.blur_tile_512(pack_pixels(image, "RGBX"), output)
    return _decode_pixels("RGB", size, output, "RGBX")
