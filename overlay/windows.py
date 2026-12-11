"""BeamNG focus tracking and passive Windows zoom controls."""

import ctypes as c
from ctypes import wintypes as w
import json
from ntpath import basename
from re import fullmatch
import sys
import time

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


def lower_worker_priority():
    if sys.platform == "win32":
        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentThread.restype = w.HANDLE
        kernel.SetThreadPriority.argtypes = (w.HANDLE, c.c_int)
        kernel.SetThreadPriority(kernel.GetCurrentThread(), THREAD_PRIORITY_BELOW_NORMAL)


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

    def set_activation(self, enabled):
        style = self.get_style(self.top_window, GWL_EXSTYLE)
        style = (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        style = style & ~WS_EX_NOACTIVATE if enabled else style | WS_EX_NOACTIVATE
        self.set_style(self.top_window, GWL_EXSTYLE, style)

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
        if message == 0x00FF and not self.menu_open and self.game_in_front() and self.key_down(0x32):
            raw = RawInput()
            size = w.UINT(c.sizeof(raw))
            got = self.user32.GetRawInputData(lparam, 0x10000003, c.byref(raw), c.byref(size), c.sizeof(RawHeader))
            if got == size.value and raw.header.kind == 0 and raw.mouse.buttons & 0x0400:
                delta = c.c_short(raw.mouse.buttons >> 16).value
                if delta:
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
