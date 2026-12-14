"""BeamNG focus tracking and passive Windows zoom controls."""

import ctypes as c
from ctypes import wintypes as w
from functools import lru_cache
import json
from ntpath import basename
from pathlib import Path
from re import fullmatch
import sys
import time
from uuid import UUID

from map_cache import write_bytes


GW_HWNDPREV = 3
GW_HWNDNEXT = 2
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOACTIVATE = 0x08000000
GWL_EXSTYLE = -20
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SW_SHOWNOACTIVATE = 4
SW_HIDE = 0
HWND_TOPMOST = -1
HWND_BOTTOM = 1
POSITION_WITHOUT_ACTIVATING = 0x0213  # SWP_NOOWNERZORDER | SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE
SHOW_WITHOUT_ACTIVATING = POSITION_WITHOUT_ACTIVATING | 0x0040  # SWP_SHOWWINDOW
EVENT_SYSTEM_FOREGROUND = 3
OVERLAY_TITLE = "Universal Minimap Overlay"
THREAD_PRIORITY_BELOW_NORMAL = -1


class _Blend(c.Structure):
    _fields_ = [("operation", w.BYTE), ("flags", w.BYTE), ("opacity", w.BYTE), ("alpha", w.BYTE)]


class _DibHeader(c.Structure):
    _fields_ = [("size", w.DWORD), ("width", w.LONG), ("height", w.LONG),
                ("planes", w.WORD), ("bits", w.WORD), ("compression", w.DWORD),
                ("image_size", w.DWORD), ("x_resolution", w.LONG), ("y_resolution", w.LONG),
                ("colors", w.DWORD), ("important_colors", w.DWORD)]


class MapMarkerLayer:
    """An input-transparent child of the canvas for a single batched marker image."""

    def __init__(self, canvas):
        self.user32 = c.WinDLL("user32", use_last_error=True)
        self.gdi = c.WinDLL("gdi32", use_last_error=True)
        create = self.user32.CreateWindowExW
        create.argtypes = (w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, c.c_int, c.c_int, c.c_int, c.c_int,
                           w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID)
        create.restype = w.HWND
        self.window = create(0x00080020, "Static", None, 0x40000000, 0, 0, 0, 0,
                             canvas.winfo_id(), None, None, None)
        if not self.window:
            raise c.WinError(c.get_last_error())
        self.user32.DestroyWindow.argtypes = (w.HWND,)
        self.user32.ShowWindow.argtypes = (w.HWND, c.c_int)
        self.user32.SetWindowPos.argtypes = (w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT)
        self.user32.UpdateLayeredWindow.argtypes = (w.HWND, w.HDC, c.POINTER(w.POINT), c.POINTER(w.SIZE),
                                                   w.HDC, c.POINTER(w.POINT), w.DWORD, c.POINTER(_Blend), w.DWORD)
        self.gdi.CreateCompatibleDC.argtypes = (w.HDC,)
        self.gdi.CreateCompatibleDC.restype = w.HDC
        self.gdi.CreateDIBSection.argtypes = (w.HDC, c.POINTER(_DibHeader), w.UINT, c.POINTER(c.c_void_p),
                                             w.HANDLE, w.DWORD)
        self.gdi.CreateDIBSection.restype = w.HBITMAP
        self.gdi.SelectObject.argtypes = (w.HDC, w.HANDLE)
        self.gdi.SelectObject.restype = w.HANDLE
        self.gdi.DeleteObject.argtypes = (w.HANDLE,)
        self.gdi.DeleteDC.argtypes = (w.HDC,)
        self.dc = self.gdi.CreateCompatibleDC(None)
        self.bitmap = self.previous = None
        self.bits = c.c_void_p()
        self.size = self.position = None
        self.image = None
        self.visible = False
        if not self.dc:
            self.close()
            raise c.WinError(c.get_last_error())

    def release_bitmap(self):
        if self.bitmap:
            self.image = None
            self.gdi.SelectObject(self.dc, self.previous)
            self.gdi.DeleteObject(self.bitmap)
            self.bitmap = self.previous = None

    def backing(self, size):
        from PIL import Image

        width, height = size
        size_bytes = width * height * 4
        if size != self.size:
            self.release_bitmap()
            header = _DibHeader(c.sizeof(_DibHeader), width, -height, 1, 32)
            self.bitmap = self.gdi.CreateDIBSection(self.dc, c.byref(header), 0, c.byref(self.bits), None, 0)
            if not self.bitmap:
                raise c.WinError(c.get_last_error())
            self.previous = self.gdi.SelectObject(self.dc, self.bitmap)
            self.size = size
            pixels = (c.c_ubyte * size_bytes).from_address(self.bits.value)
            self.image = Image.frombuffer("RGBA", size, pixels, "raw", "RGBA", 0, 1)
            # The DIB is owned by this layer. Draw directly into its writable buffer.
            self.image.readonly = 0
        c.memset(self.bits, 0, size_bytes)
        return self.image

    def present(self, position):
        size, origin, blend = w.SIZE(*self.size), w.POINT(0, 0), _Blend(0, 0, 255, 1)
        if not self.user32.UpdateLayeredWindow(self.window, None, None, c.byref(size), self.dc,
                                                c.byref(origin), 0, c.byref(blend), 2):
            raise c.WinError(c.get_last_error())
        if self.position != position or not self.visible:
            if not self.user32.SetWindowPos(self.window, None, *position, 0, 0, 0x0251):
                raise c.WinError(c.get_last_error())
            self.position = position
        self.visible = True

    def hide(self):
        if self.visible:
            self.user32.ShowWindow(self.window, SW_HIDE)
            self.visible = False

    def close(self):
        self.release_bitmap()
        if self.dc:
            self.gdi.DeleteDC(self.dc)
            self.dc = None
        self.user32.DestroyWindow(self.window)


class PresentationTimer:
    """Request finer Tk timer wakeups only while the minimap is presenting motion."""

    def __init__(self):
        self.active = False
        self.winmm = None
        # Older Windows versions interpret this as a system-wide request.
        if sys.platform == "win32" and sys.getwindowsversion().build >= 19041:
            self.winmm = c.WinDLL("winmm", use_last_error=True)
            self.winmm.timeBeginPeriod.argtypes = [w.UINT]
            self.winmm.timeBeginPeriod.restype = w.UINT
            self.winmm.timeEndPeriod.argtypes = [w.UINT]
            self.winmm.timeEndPeriod.restype = w.UINT

    def set_active(self, active):
        if not self.winmm or active == self.active:
            return
        if active:
            self.active = self.winmm.timeBeginPeriod(1) == 0
        else:
            self.winmm.timeEndPeriod(1)
            self.active = False


class _PixelSize(c.Structure):
    _fields_ = [("width", w.UINT), ("height", w.UINT)]


class _PixelRect(c.Structure):
    _fields_ = [("left", w.UINT), ("top", w.UINT), ("right", w.UINT), ("bottom", w.UINT)]


class _PixelFormat(c.Structure):
    _fields_ = [("format", w.UINT), ("alpha", w.UINT)]


class _Point(c.Structure):
    _fields_ = [("x", c.c_float), ("y", c.c_float)]


class _RenderTargetProperties(c.Structure):
    _fields_ = [("type", w.UINT), ("format", _PixelFormat), ("dpi_x", c.c_float), ("dpi_y", c.c_float),
                ("usage", w.UINT), ("min_level", w.UINT)]


class _WindowTargetProperties(c.Structure):
    _fields_ = [("window", w.HWND), ("size", _PixelSize), ("present", w.UINT)]


class _BitmapProperties(c.Structure):
    _fields_ = [("format", _PixelFormat), ("dpi_x", c.c_float), ("dpi_y", c.c_float)]


def _com_method(obj, index, result, *args):
    # IUnknown and the Direct2D interfaces use the vtable order in d2d1.h.
    table = c.cast(obj, c.POINTER(c.POINTER(c.c_void_p)))[0]
    invoke = c.WINFUNCTYPE(result, c.c_void_p, *args)(table[index])
    return lambda *values: invoke(obj, *values)


def _check_d2d(result, action):
    if result < 0:
        raise OSError(result & 0xFFFFFFFF, action)


class HardwareMapTarget:
    """Direct2D window target. All calls run on the Tk window's thread."""

    def __init__(self, window, size, *, software=False, retain_contents=False):
        self.factory, self.target = c.c_void_p(), c.c_void_p()
        self.trail_brush = c.c_void_p()
        self.bitmaps = set()
        self.surface_size = size
        self.background = (c.c_float * 4)()
        self.matrix = (c.c_float * 6)()
        self.rectangle = (c.c_float * 4)()
        self.software = software
        self.retain_contents = retain_contents
        try:
            create_factory = c.WinDLL("d2d1").D2D1CreateFactory
            create_factory.argtypes = (w.UINT, c.c_void_p, c.c_void_p, c.c_void_p)
            create_factory.restype = c.c_long
            iid = UUID("06152247-6f50-465a-9245-118bfd3b6007").bytes_le
            _check_d2d(create_factory(0, (c.c_byte * 16).from_buffer_copy(iid), None, c.byref(self.factory)),
                       "Create Direct2D factory")
            self.create_window_target(window, size)
            self._create_bitmap = _com_method(self.target, 4, c.c_long, _PixelSize, c.c_char_p, w.UINT,
                                               c.c_void_p, c.c_void_p)
            solid_brush = _com_method(self.target, 8, c.c_long, c.c_void_p, c.c_void_p, c.c_void_p)
            trail_color = (c.c_float * 4)(0x58 / 255, 0xA3 / 255, 0xAA / 255, 1)
            _check_d2d(solid_brush(trail_color, None, c.byref(self.trail_brush)), "Create vehicle trail brush")
            self._draw_line = _com_method(self.target, 15, None, _Point, _Point, c.c_void_p, c.c_float, c.c_void_p)
            self._draw_bitmap = _com_method(self.target, 26, None, c.c_void_p, c.c_void_p, c.c_float, w.UINT,
                                             c.c_void_p)
            self._set_transform = _com_method(self.target, 30, None, c.c_void_p)
            self._push_clip = _com_method(self.target, 45, None, c.c_void_p, w.UINT)
            self._pop_clip = _com_method(self.target, 46, None)
            self._clear = _com_method(self.target, 47, None, c.c_void_p)
            self._begin = _com_method(self.target, 48, None)
            self._end = _com_method(self.target, 49, c.c_long, c.c_void_p, c.c_void_p)
        except OSError:
            self.close()
            raise

    def create_window_target(self, window, size):
        create_target = _com_method(self.factory, 14, c.c_long, c.c_void_p, c.c_void_p, c.c_void_p)
        # BGRA8, opaque window. DWM controls display timing.
        props = _RenderTargetProperties(1 if self.software else 2, _PixelFormat(87, 3), 96, 96, 0, 0)
        # Present immediately, and retain the previous image for preview marker updates.
        hwnd_props = _WindowTargetProperties(window, _PixelSize(*size), 3 if self.retain_contents else 2)
        _check_d2d(create_target(c.byref(props), c.byref(hwnd_props), c.byref(self.target)),
                   "Create hardware minimap target")
        self._resize = _com_method(self.target, 58, c.c_long, c.c_void_p)

    def bitmap(self, size, pixels, *, alpha=True):
        bitmap = c.c_void_p()
        props = _BitmapProperties(_PixelFormat(87, 1 if alpha else 3), 96, 96)
        _check_d2d(self._create_bitmap(_PixelSize(*size), pixels, 4 * size[0], c.byref(props), c.byref(bitmap)),
                   "Create minimap texture")
        self.bitmaps.add(bitmap.value)
        return bitmap.value

    @staticmethod
    def copy_bitmap(destination, source, offset, bounds):
        # ID2D1Bitmap::CopyFromBitmap. The first two unsigned values are the destination point.
        copy = _com_method(destination, 8, c.c_long, c.c_void_p, c.c_void_p, c.c_void_p)
        _check_d2d(copy(c.byref(_PixelSize(*offset)), source, c.byref(_PixelRect(*bounds))),
                   "Copy cached minimap pixels")

    @staticmethod
    def write_bitmap(bitmap, bounds, pixels):
        # ID2D1Bitmap::CopyFromMemory. The patch uses tightly packed BGRA rows.
        write = _com_method(bitmap, 10, c.c_long, c.c_void_p, c.c_char_p, w.UINT)
        pitch = 4 * (bounds[2] - bounds[0])
        _check_d2d(write(c.byref(_PixelRect(*bounds)), pixels, pitch), "Upload new minimap pixels")

    def drop(self, bitmap):
        if bitmap in self.bitmaps:
            self.bitmaps.remove(bitmap)
            _com_method(bitmap, 2, w.UINT)()

    def begin(self, size, background, *, clear=True):
        if self.surface_size != size:
            _check_d2d(self._resize(c.byref(_PixelSize(*size))), "Resize hardware minimap")
            self.surface_size = size
        self._begin()
        if clear:
            self.background[:] = background
            self._clear(self.background)

    def transform(self, xx=1, xy=0, yx=0, yy=1, dx=0, dy=0):
        self.matrix[:] = xx, xy, yx, yy, dx, dy
        self._set_transform(self.matrix)

    def draw(self, bitmap, bounds=None):
        if bounds is None:
            self._draw_bitmap(bitmap, None, 1.0, 1, None)
        else:
            self.rectangle[:] = bounds
            self._draw_bitmap(bitmap, self.rectangle, 1.0, 1, None)

    def push_clip(self, bounds):
        self.rectangle[:] = bounds
        self._push_clip(self.rectangle, 1)

    def pop_clip(self):
        self._pop_clip()

    def draw_around(self, bitmap, covered):
        """Draw overview pixels outside the opaque preview texture."""
        width, height = self.surface_size
        left, top, right, bottom = covered
        # Leave a pixel of overlap for fractional device coordinates and clipping.
        x0, y0 = max(0, int(left + 2)), max(0, int(top + 2))
        x1, y1 = min(width, int(right - 1)), min(height, int(bottom - 1))
        if x0 >= x1 or y0 >= y1:
            self.draw(bitmap)
            return
        overview = tuple(self.matrix)
        for x, y, right, bottom in ((0, 0, width, y0), (0, y1, width, height),
                                    (0, y0, x0, y1), (x1, y0, width, y1)):
            if right > x and bottom > y:
                self.transform()
                self.rectangle[:] = x, y, right, bottom
                self._push_clip(self.rectangle, 1)
                try:
                    self.transform(*overview)
                    self.draw(bitmap)
                finally:
                    self._pop_clip()

    def end(self):
        _check_d2d(self._end(None, None), "Present hardware minimap")

    def trail_segment(self, start, end):
        self._draw_line(_Point(*start), _Point(*end), self.trail_brush, 2.0, None)

    def close(self):
        for bitmap in tuple(self.bitmaps):
            self.drop(bitmap)
        for resource in (self.trail_brush, self.target, self.factory):
            if resource:
                _com_method(resource, 2, w.UINT)()
                resource.value = None


@lru_cache(maxsize=1)
def _composition_library():
    pointer, dimension = c.c_void_p, w.UINT
    try:
        library = c.CDLL(str(Path(sys.executable).with_name("UniversalMinimapRaster.dll")))
        for name, arguments in (
            ("create", (pointer, dimension, dimension, c.POINTER(pointer), c.POINTER(pointer))),
            ("resize", (pointer, dimension, dimension)),
            ("ready", (pointer,)),
            ("present", (pointer,)),
            ("close", (pointer,)),
        ):
            function = getattr(library, f"minimap_composition_{name}")
            function.argtypes = arguments
            function.restype = None if name == "close" else c.c_long
        return library
    except (OSError, AttributeError):
        return None


class CompositedMapTarget(HardwareMapTarget):
    """Submit full driving frames without waiting for a free compositor buffer."""

    def __init__(self, window, size):
        self.library = _composition_library()
        if self.library is None:
            raise OSError("Minimap composition is unavailable")
        self.composition = c.c_void_p()
        super().__init__(window, size)

    def create_window_target(self, window, size):
        result = self.library.minimap_composition_create(window, *size, c.byref(self.composition),
                                                         c.byref(self.target))
        _check_d2d(result, "Create composited minimap target")

    def ready(self):
        result = self.library.minimap_composition_ready(self.composition)
        _check_d2d(result, "Check minimap compositor")
        return result == 0

    def begin(self, size, background, *, clear=True):
        if self.surface_size != size:
            _check_d2d(self.library.minimap_composition_resize(self.composition, *size),
                       "Resize composited minimap")
            self.surface_size = size
        super().begin(size, background, clear=clear)

    def end(self):
        _check_d2d(self._end(None, None), "Draw composited minimap")
        result = self.library.minimap_composition_present(self.composition)
        _check_d2d(result, "Submit composited minimap")
        # Occlusion is a normal Present status. Expose and focus recovery redraw it.
        return result != 1  # S_FALSE means no free buffer.

    def close(self):
        try:
            super().close()
        finally:
            if self.composition:
                self.library.minimap_composition_close(self.composition)
                self.composition.value = None


class CompatibleMapSurface:
    """Reusable screen-resolution bitmap in the preview target's resource domain."""

    def __init__(self, parent, size):
        self.surface_size = size
        self.bitmap = c.c_void_p()
        self.target = c.c_void_p()
        self.matrix = (c.c_float * 6)()
        self.rectangle = (c.c_float * 4)()
        create = _com_method(parent.target, 12, c.c_long, c.c_void_p, c.c_void_p, c.c_void_p, w.UINT, c.c_void_p)
        # The prepared map covers the entire surface with opaque map or background pixels.
        pixel_format = _PixelFormat(87, 1)
        _check_d2d(create(None, c.byref(_PixelSize(*size)), c.byref(pixel_format), 0, c.byref(self.target)),
                   "Create preview backing bitmap")
        try:
            self._draw_bitmap = _com_method(self.target, 26, None, c.c_void_p, c.c_void_p, c.c_float, w.UINT,
                                             c.c_void_p)
            self._set_transform = _com_method(self.target, 30, None, c.c_void_p)
            self._push_clip = _com_method(self.target, 45, None, c.c_void_p, w.UINT)
            self._pop_clip = _com_method(self.target, 46, None)
            self._clear = _com_method(self.target, 47, None, c.c_void_p)
            self._begin = _com_method(self.target, 48, None)
            self._end = _com_method(self.target, 49, c.c_long, c.c_void_p, c.c_void_p)
            get_bitmap = _com_method(self.target, 57, c.c_long, c.c_void_p)
            _check_d2d(get_bitmap(c.byref(self.bitmap)), "Get preview backing bitmap")
        except OSError:
            self.close()
            raise

    transform = HardwareMapTarget.transform
    draw = HardwareMapTarget.draw
    draw_around = HardwareMapTarget.draw_around

    def compose(self, bitmap, projection, background, clear, atlas, overview, detail_bounds):
        self._begin()
        try:
            if clear:
                self._clear((c.c_float * 4)(*background))
            if overview is not None:
                self.transform(*overview)
                self.draw_around(atlas, detail_bounds)
            self.transform(*projection)
            self.draw(bitmap)
        finally:
            _check_d2d(self._end(None, None), "Draw preview backing bitmap")

    def close(self):
        for resource in (self.bitmap, self.target):
            if resource:
                _com_method(resource, 2, w.UINT)()
                resource.value = None


def set_worker_background(background):
    if sys.platform == "win32":
        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentThread.restype = w.HANDLE
        kernel.SetThreadPriority.argtypes = (w.HANDLE, c.c_int)
        kernel.SetThreadPriority(kernel.GetCurrentThread(), THREAD_PRIORITY_BELOW_NORMAL if background else 0)


def lower_worker_priority():
    set_worker_background(True)


def valid_geometry(value):
    return isinstance(value, str) and fullmatch(r"[1-9][0-9]{1,3}x[1-9][0-9]{1,3}(?:[+-]-?[0-9]{1,6}){2}", value)


class WindowPlacement:
    def __init__(self, root, path):
        self.root, self.path = root, path
        self.timer = None
        self.saved = None
        if path is not None:
            try:
                with path.open("rb") as source:
                    stored = json.loads(source.read(512))
                geometry = stored.get("geometry") if isinstance(stored, dict) else None
                if valid_geometry(geometry):
                    self.saved = geometry
            except (OSError, ValueError):
                pass

    def start(self):
        if self.path is not None:
            self.root.bind("<Configure>", self.changed, add="+")
            self.changed()

    def changed(self, event=None):
        if self.path is None or (event is not None and event.widget is not self.root):
            return
        if self.timer is not None:
            self.root.after_cancel(self.timer)
        self.timer = self.root.after(175, self.save_pending)

    def save_pending(self):
        self.timer = None
        self.save()

    def save(self, event=None):
        if self.path is None:
            return
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        geometry = self.root.geometry()
        if geometry == self.saved or not valid_geometry(geometry):
            return
        try:
            write_bytes(self.path, json.dumps({"geometry": geometry}).encode("utf-8"))
        except OSError:
            return
        self.saved = geometry


def overlay_running():
    """Recognize a responding overlay even when its window is clipped."""
    if sys.platform != "win32":
        return False
    user32 = c.WinDLL("user32", use_last_error=True)
    user32.FindWindowW.argtypes = [w.LPCWSTR, w.LPCWSTR]
    user32.FindWindowW.restype = w.HWND
    user32.SendMessageTimeoutW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM, w.UINT, w.UINT, c.POINTER(c.c_size_t)]
    user32.SendMessageTimeoutW.restype = w.LPARAM
    previous = user32.FindWindowW("TkTopLevel", OVERLAY_TITLE)
    result = c.c_size_t()
    return bool(previous and user32.SendMessageTimeoutW(previous, 0, 0, 0, 2, 350, c.byref(result)))  # WM_NULL


class RawDevice(c.Structure):
    _fields_ = [("page", w.USHORT), ("usage", w.USHORT),
                ("flags", w.DWORD), ("window", w.HWND)]


class RawHeader(c.Structure):
    _fields_ = [("kind", w.DWORD), ("size", w.DWORD), ("device", w.HANDLE), ("parameter", w.WPARAM)]


class RawMouse(c.Structure):
    _fields_ = [("move_flags", w.USHORT), ("buttons", w.ULONG),
                ("raw_buttons", w.ULONG), ("x", w.LONG), ("y", w.LONG), ("extra", w.ULONG)]


class RawInput(c.Structure):
    _fields_ = [("header", RawHeader), ("mouse", RawMouse)]


class MonitorInfo(c.Structure):
    _fields_ = [("size", w.DWORD), ("monitor", w.RECT), ("work", w.RECT), ("flags", w.DWORD)]


class ZoomKeys:
    def __init__(self, window, zoom, game_only=True):
        self.zoom = zoom
        self.game_only = game_only
        self.visible = None
        self.foreground = None
        self.game_active = False
        self.menu_open = False
        self.suppressed = False
        self.input_game = None
        self.focus_dirty = True
        self.focus_hook = None
        self.last_stack_check = 0.0
        self.held = (False, False)
        self.raw_registered = False
        self.user32 = None
        if sys.platform != "win32":
            return
        self.window = window
        self.user32 = c.WinDLL("user32", use_last_error=True)
        self.kernel32 = c.WinDLL("kernel32", use_last_error=True)
        self.controls = c.WinDLL("comctl32", use_last_error=True)
        self.gdi32 = c.WinDLL("gdi32", use_last_error=True)
        self.user32.GetForegroundWindow.restype = w.HWND
        self.user32.SetForegroundWindow.argtypes = [w.HWND]
        self.user32.SetForegroundWindow.restype = w.BOOL
        self.user32.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, c.c_int]
        self.user32.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
        self.user32.GetWindowThreadProcessId.restype = w.DWORD
        self.kernel32.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        self.kernel32.OpenProcess.restype = w.HANDLE
        self.kernel32.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD)]
        self.kernel32.QueryFullProcessImageNameW.restype = w.BOOL
        self.kernel32.CloseHandle.argtypes = [w.HANDLE]
        self.kernel32.CloseHandle.restype = w.BOOL
        self.user32.GetAncestor.argtypes = [w.HWND, w.UINT]
        self.user32.GetAncestor.restype = w.HWND
        self.user32.GetWindow.argtypes = [w.HWND, w.UINT]
        self.user32.GetWindow.restype = w.HWND
        self.user32.GetTopWindow.argtypes = [w.HWND]
        self.user32.GetTopWindow.restype = w.HWND
        self.user32.IsWindowVisible.argtypes = [w.HWND]
        self.user32.IsWindowVisible.restype = w.BOOL
        self.user32.IsIconic.argtypes = [w.HWND]
        self.user32.IsIconic.restype = w.BOOL
        self.user32.SetWindowPos.argtypes = [w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT]
        self.user32.SetWindowPos.restype = w.BOOL
        self.user32.ShowWindow.argtypes = [w.HWND, c.c_int]
        self.user32.ShowWindow.restype = w.BOOL
        self.user32.RedrawWindow.argtypes = [w.HWND, c.POINTER(w.RECT), w.HRGN, w.UINT]
        self.user32.SetWindowRgn.argtypes = [w.HWND, w.HRGN, w.BOOL]
        self.user32.SetWindowRgn.restype = c.c_int
        self.gdi32.CreateRectRgn.argtypes = [c.c_int] * 4
        self.gdi32.CreateRectRgn.restype = w.HRGN
        self.gdi32.DeleteObject.argtypes = [w.HANDLE]
        self.top_window = None
        if game_only:
            self.get_style = self.user32.GetWindowLongPtrW
            self.get_style.argtypes = [w.HWND, c.c_int]
            self.get_style.restype = c.c_ssize_t
            self.set_style = self.user32.SetWindowLongPtrW
            self.set_style.argtypes = [w.HWND, c.c_int, c.c_ssize_t]
            self.set_style.restype = c.c_ssize_t
        self.refresh_window()
        if zoom is None:
            return
        if game_only:
            self.watch_foreground()
        self.user32.GetAsyncKeyState.argtypes = [c.c_int]
        self.user32.GetAsyncKeyState.restype = c.c_short
        self.user32.RegisterRawInputDevices.argtypes = [c.POINTER(RawDevice), w.UINT, w.UINT]
        self.user32.RegisterRawInputDevices.restype = w.BOOL
        self.user32.GetRawInputData.argtypes = [w.HANDLE, w.UINT, w.LPVOID, c.POINTER(w.UINT), w.UINT]
        self.user32.GetRawInputData.restype = w.UINT

        procedure = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM, c.c_size_t, c.c_size_t)
        self.controls.SetWindowSubclass.argtypes = [w.HWND, procedure, c.c_size_t, c.c_size_t]
        self.controls.SetWindowSubclass.restype = w.BOOL
        self.controls.RemoveWindowSubclass.argtypes = [w.HWND, procedure, c.c_size_t]
        self.controls.RemoveWindowSubclass.restype = w.BOOL
        self.controls.DefSubclassProc.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        self.controls.DefSubclassProc.restype = c.c_ssize_t
        self.callback = procedure(self.message)
        if self.controls.SetWindowSubclass(window, self.callback, 1, 0):
            descriptor = RawDevice(1, 2, 0x100, window)  # Mouse, RIDEV_INPUTSINK
            self.raw_registered = bool(self.user32.RegisterRawInputDevices(c.byref(descriptor), 1, c.sizeof(descriptor)))
            if not self.raw_registered:
                self.controls.RemoveWindowSubclass(window, self.callback, 1)

    def watch_foreground(self):
        callback_type = c.WINFUNCTYPE(None, w.HANDLE, w.DWORD, w.HWND, w.LONG, w.LONG, w.DWORD, w.DWORD)
        self.foreground_callback = callback_type(self.on_foreground)
        self.user32.SetWinEventHook.argtypes = [w.DWORD, w.DWORD, w.HMODULE, callback_type, w.DWORD, w.DWORD, w.DWORD]
        self.user32.SetWinEventHook.restype = w.HANDLE
        self.user32.UnhookWinEvent.argtypes = [w.HANDLE]
        self.focus_hook = self.user32.SetWinEventHook(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND,
                                                     None, self.foreground_callback, 0, 0, 0)

    def on_foreground(self, hook, event, hwnd, object_id, child_id, thread, timestamp):
        self.focus_dirty = True

    def key_down(self, code):
        return bool(self.user32.GetAsyncKeyState(code) & 0x8000)

    def refresh_window(self):
        top = self.user32.GetAncestor(self.window, 2) or self.window
        if top == self.top_window:
            return
        self.top_window = top
        self.visible = None
        self.clipped = None
        if self.game_only:
            self.set_activation(bool(self.input_game))

    def set_activation(self, enabled, *, window=None):
        window = self.top_window if window is None else window
        style = self.get_style(window, GWL_EXSTYLE)
        style = (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        style = style & ~WS_EX_NOACTIVATE if enabled else style | WS_EX_NOACTIVATE
        self.set_style(window, GWL_EXSTYLE, style)

    def show_passive_notice(self, window):
        top = self.user32.GetAncestor(window, 2) or window
        self.set_activation(False, window=top)
        self.user32.SetWindowPos(top, None, 0, 0, 0, 0, SHOW_WITHOUT_ACTIVATING)

    def begin_text_input(self):
        if not self.game_only or self.user32 is None:
            return True
        foreground = self.user32.GetForegroundWindow()
        if self.input_game and foreground == self.top_window:
            return True
        if not self.game_in_front(foreground):
            return False
        self.input_game = foreground
        self.game_active = False
        self.set_activation(True)
        self.user32.SetForegroundWindow(self.top_window)
        return True

    def end_text_input(self):
        if self.input_game is None:
            return
        game, self.input_game = self.input_game, None
        self.set_activation(False)
        if self.user32.GetForegroundWindow() == self.top_window and self.game_in_front(game):
            self.user32.SetForegroundWindow(game)

    def window_executable(self, window):
        pid = w.DWORD()
        if not self.user32.GetWindowThreadProcessId(window, c.byref(pid)):
            return ""
        process = self.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not process:
            return ""
        try:
            path = c.create_unicode_buffer(32768)
            size = w.DWORD(len(path))
            if self.kernel32.QueryFullProcessImageNameW(process, 0, path, c.byref(size)):
                return basename(path.value).casefold()
            return ""
        finally:
            self.kernel32.CloseHandle(process)

    def game_in_front(self, window=None):
        if window is None:
            window = self.user32.GetForegroundWindow()
        if not window or window == self.top_window:
            return False
        executable = self.window_executable(window)
        if executable:
            return executable in ("beamng.drive.x64.exe", "beamng.drive.x64-vulkan.exe", "beamng.drive.exe")
        title = c.create_unicode_buffer(240)
        self.user32.GetWindowTextW(window, title, len(title))
        return title.value.casefold().startswith("beamng.drive")

    def work_area(self):
        if self.user32 is None:
            return None
        foreground = self.user32.GetForegroundWindow()
        self.user32.MonitorFromWindow.argtypes = [w.HWND, w.DWORD]
        self.user32.MonitorFromWindow.restype = w.HMONITOR
        self.user32.GetMonitorInfoW.argtypes = [w.HMONITOR, c.POINTER(MonitorInfo)]
        self.user32.GetMonitorInfoW.restype = w.BOOL
        monitor = self.user32.MonitorFromWindow(foreground if self.game_in_front(foreground) else self.top_window, 2)
        info = MonitorInfo(size=c.sizeof(MonitorInfo))
        if monitor and self.user32.GetMonitorInfoW(monitor, c.byref(info)):
            return info.work.left, info.work.top, info.work.right, info.work.bottom

    def set_menu_open(self, opened):
        if opened != self.menu_open:
            self.menu_open = opened
            self.focus_dirty = True

    def update_visibility(self, foreground, game_active, *, suppressed=False):
        if not self.game_only:
            self.visible = True
            return
        should_show = not (self.menu_open or suppressed) and (game_active or (self.visible is True and foreground == self.top_window))
        if should_show:
            ready = (self.visible is True and self.clipped is False and
                     self.user32.IsWindowVisible(self.top_window) and not self.user32.IsIconic(self.top_window) and
                     self.get_style(self.top_window, GWL_EXSTYLE) & WS_EX_TOPMOST and
                     (not game_active or self.is_above(foreground)))
            self.visible = bool(ready or self.show_above_game(foreground))
        elif self.visible is not False or self.clipped is not True:
            self.hide_overlay()

    def clip_window(self, clipped):
        # An empty region leaves the Tk window mapped and removes it from mouse hit testing.
        region = self.gdi32.CreateRectRgn(0, 0, 0, 0) if clipped else None
        if clipped and not region:
            return False
        if not self.user32.SetWindowRgn(self.top_window, region, True):
            if region:
                self.gdi32.DeleteObject(region)
            return False
        self.clipped = clipped
        return True

    def hide_overlay(self):
        if not self.clip_window(True):
            self.user32.ShowWindow(self.top_window, SW_HIDE)
        self.user32.SetWindowPos(self.top_window, w.HWND(HWND_BOTTOM), 0, 0, 0, 0, POSITION_WITHOUT_ACTIVATING)
        self.visible = False

    def is_above(self, game_window):
        window = self.user32.GetWindow(game_window, GW_HWNDPREV)
        for _ in range(256):
            if not window:
                return False
            if window == self.top_window:
                return True
            window = self.user32.GetWindow(window, GW_HWNDPREV)
        return False

    def show_above_game(self, game_window):
        if not self.user32.IsWindowVisible(self.top_window) or self.user32.IsIconic(self.top_window):
            self.user32.ShowWindow(self.top_window, SW_SHOWNOACTIVATE)
        if not self.user32.SetWindowPos(self.top_window, w.HWND(HWND_TOPMOST), 0, 0, 0, 0, SHOW_WITHOUT_ACTIVATING):
            return False
        # Leave other topmost windows above the minimap when they were already above the game.
        previous = self.window_above_game(game_window)
        if previous:
            self.user32.SetWindowPos(self.top_window, previous, 0, 0, 0, 0, POSITION_WITHOUT_ACTIVATING)
        if self.clipped is not False and not self.clip_window(False):
            return False
        self.user32.RedrawWindow(self.top_window, None, None, 0x0481)  # RDW_FRAME | RDW_ALLCHILDREN | RDW_INVALIDATE
        return bool(self.user32.IsWindowVisible(self.top_window) and not self.user32.IsIconic(self.top_window))

    def window_above_game(self, game_window):
        previous = None
        window = self.user32.GetTopWindow(None)
        while window and window != game_window and self.get_style(window, GWL_EXSTYLE) & WS_EX_TOPMOST:
            if window != self.top_window and self.user32.IsWindowVisible(window):
                previous = window
            window = self.user32.GetWindow(window, GW_HWNDNEXT)
        return previous

    def poll(self, *, suppressed=False):
        if self.user32 is None:
            return
        foreground = self.user32.GetForegroundWindow()
        if self.input_game and foreground != self.top_window:
            self.end_text_input()
        now = time.monotonic()
        if (self.focus_dirty or foreground != self.foreground or suppressed != self.suppressed
                or now - self.last_stack_check >= 0.1):
            self.focus_dirty = False
            self.suppressed = suppressed
            self.refresh_window()
            self.foreground, self.last_stack_check = foreground, now
            self.game_active = self.game_in_front(foreground)
            self.update_visibility(foreground, self.game_active, suppressed=suppressed)
        if self.zoom is None:
            return
        current = self.key_down(0xDB), self.key_down(0xDD)  # [ and ]
        if current != self.held and self.game_active and not self.menu_open:
            for was_down, is_down, direction in zip(self.held, current, (-1, 1)):
                if is_down and not was_down:
                    self.zoom(direction)
        self.held = current

    def message(self, hwnd, message, wparam, lparam, subclass_id, data):
        if message == 0x00FF and not self.menu_open and self.key_down(0x32):
            raw = RawInput()
            size = w.UINT(c.sizeof(raw))
            got = self.user32.GetRawInputData(lparam, 0x10000003, c.byref(raw), c.byref(size), c.sizeof(RawHeader))
            if got == size.value and raw.header.kind == 0 and raw.mouse.buttons & 0x0400:
                delta = c.c_short(raw.mouse.buttons >> 16).value
                if delta and self.game_in_front():
                    self.zoom(1 if delta > 0 else -1)
        return self.controls.DefSubclassProc(hwnd, message, wparam, lparam)

    def close(self):
        self.end_text_input()
        if self.focus_hook:
            self.user32.UnhookWinEvent(self.focus_hook)
            self.focus_hook = None
        if not self.raw_registered:
            return
        descriptor = RawDevice(1, 2, 1, None)  # RIDEV_REMOVE
        self.user32.RegisterRawInputDevices(c.byref(descriptor), 1, c.sizeof(descriptor))
        self.controls.RemoveWindowSubclass(self.window, self.callback, 1)
        self.raw_registered = False
