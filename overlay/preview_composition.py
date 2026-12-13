"""Retain large-preview textures and move only their compositor visuals."""

import ctypes as c
from ctypes import wintypes as w
from functools import lru_cache
import math
from pathlib import Path
import sys

from windows import _check_d2d


Matrix = c.c_float * 6
identity = Matrix(1, 0, 0, 1, 0, 0)
LIBRARY_PATH = Path(sys.executable).with_name("UniversalMinimapPreview.dll")


class Layer(c.Structure):
    _fields_ = (("bitmap", c.c_void_p), ("matrix", Matrix))


@lru_cache(maxsize=1)
def preview_library(path):
    pointer, size, pixels = c.c_void_p, w.UINT, c.c_char_p
    library = c.CDLL(path)
    for name, args, result in (
        ("create", (pointer, w.BOOL, c.c_uint32, c.POINTER(pointer)), c.c_long),
        ("bitmap", (pointer, size, size, pixels, w.BOOL, c.POINTER(pointer)), c.c_long),
        ("patch", (pointer, pointer, c.POINTER(w.RECT), pixels), c.c_long),
        ("drop", (pointer,), None),
        ("present", (pointer, size, size, c.POINTER(Layer)), c.c_long),
        ("commits", (pointer,), size),
        ("close", (pointer,), None),
    ):
        function = getattr(library, f"minimap_preview_{name}")
        function.argtypes = args
        function.restype = result
    return library


class RetainedPreviewTarget:
    def __init__(self, window, size, background, *, software):
        self.library = preview_library(str(LIBRARY_PATH))
        self.handle = c.c_void_p()
        self.bitmaps = {}
        self.software = software
        self.surface_size = size
        self.layers = (Layer * 5)()
        red, green, blue = (round(channel * 255) for channel in background[:3])
        color = 0xff000000 | red << 16 | green << 8 | blue
        _check_d2d(self.library.minimap_preview_create(window, software, color, c.byref(self.handle)),
                   "Create retained preview compositor")

    def bitmap(self, size, pixels, *, alpha=True):
        if pixels is None or len(pixels) != 4 * math.prod(size):
            raise ValueError("Preview pixels do not fit the bitmap")
        bitmap = c.c_void_p()
        _check_d2d(self.library.minimap_preview_bitmap(self.handle, *size, pixels, alpha, c.byref(bitmap)),
                   "Upload a retained preview texture")
        self.bitmaps[bitmap.value] = size
        return bitmap.value

    def write_bitmap(self, bitmap, bounds, pixels):
        x, y, right, bottom = bounds
        width, height = self.bitmaps[bitmap]
        if not (0 <= x < right <= width and 0 <= y < bottom <= height
                and len(pixels) == 4 * (right - x) * (bottom - y)):
            raise ValueError("Preview patch does not fit its texture")
        _check_d2d(self.library.minimap_preview_patch(self.handle, bitmap, c.byref(w.RECT(*bounds)), pixels),
                   "Upload changed preview pixels")

    def drop(self, bitmap):
        if bitmap in self.bitmaps:
            del self.bitmaps[bitmap]
            self.library.minimap_preview_drop(bitmap)

    def present(self, size, atlas, overview, detail, projection, marker, compass, scale_label):
        for index, (bitmap, transform) in enumerate(((atlas, overview), (detail, projection),
                                                     marker, compass, scale_label)):
            self.layers[index] = Layer(bitmap, Matrix(*transform) if transform is not None else identity)
        _check_d2d(self.library.minimap_preview_present(self.handle, *size, self.layers),
                   "Commit the updated preview view")
        self.surface_size = size

    def commits(self):
        return self.library.minimap_preview_commits(self.handle)

    def close(self):
        for bitmap in tuple(self.bitmaps):
            self.drop(bitmap)
        if self.handle:
            self.library.minimap_preview_close(self.handle)
            self.handle.value = None
