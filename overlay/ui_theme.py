"""Shared colors and desktop controls for the minimap windows."""

import ctypes as c
from ctypes import wintypes as w
import sys
import tkinter as tk
from tkinter import ttk


BG = "#0b1119"
MAP_BG = "#0d1721"
SURFACE = "#121c27"
PANEL = "#151f2b"
CONTROL = "#1e2c3a"
HOVER = "#293e4e"
PRESSED = "#334e61"
DIVIDER = "#2b3c4c"
EDGE = "#43596b"
TEXT = "#f2f7fc"
MUTED = "#b3c5d5"
DISABLED = "#8393a3"
ACCENT = "#68e2d3"
ACCENT_HOVER = "#9af3e7"
ACCENT_INK = "#0a2428"
WARNING = "#ffd18b"
DESTRUCTIVE = "#ffd0d4"
SELECTION = "#244f60"
FONT = "Segoe UI"

_BUTTON_COLORS = {
    "default": (CONTROL, HOVER, PRESSED, TEXT, DIVIDER),
    "primary": (ACCENT, ACCENT_HOVER, "#4bcabb", ACCENT_INK, ACCENT),
    "mode": ("#192f39", "#23424d", "#2c5260", "#b5eee9", "#365662"),
    "danger": ("#382731", "#50303b", "#613442", DESTRUCTIVE, "#61404c"),
}


def style_button(widget, role="default"):
    base, _, pressed, foreground, border = _BUTTON_COLORS[role]
    widget.configure(bg=base, fg=foreground, activebackground=pressed, activeforeground=foreground,
                     disabledforeground=DISABLED if role != "primary" else "#254348",
                     highlightbackground=border, highlightcolor=ACCENT, highlightthickness=1,
                     borderwidth=0, relief="flat", overrelief="flat")
    if not hasattr(widget, "minimap_role"):
        def show_color(event, index):
            if str(widget["state"]) != "disabled":
                widget.configure(bg=_BUTTON_COLORS[widget.minimap_role][index])

        widget.bind("<Enter>", lambda event: show_color(event, 1), add="+")
        widget.bind("<Leave>", lambda event: show_color(event, 0), add="+")
    widget.minimap_role = role


def button(parent, text, command, width=None, *, role="default", large=False):
    dimensions = {"width": width} if width else {}
    widget = tk.Button(parent, text=text, command=command, font=(FONT, 10 if large else 9, "bold"),
                       padx=11 if large else 7, pady=7 if large else 3, **dimensions)
    style_button(widget, role)
    return widget


def entry(parent, **options):
    return tk.Entry(parent, bg=BG, fg=TEXT, relief="flat", borderwidth=0, insertbackground=ACCENT,
                    insertwidth=2, highlightbackground=DIVIDER, highlightcolor=ACCENT, highlightthickness=1,
                    selectbackground=SELECTION, selectforeground=TEXT, font=(FONT, 10), **options)


def menu_button(parent, text, **options):
    return tk.Menubutton(parent, text=text, bg=CONTROL, fg=TEXT, activebackground=HOVER, activeforeground=TEXT,
                         disabledforeground=DISABLED, relief="flat", borderwidth=0, highlightthickness=1,
                         highlightbackground=DIVIDER, highlightcolor=ACCENT, font=(FONT, 9, "bold"),
                         padx=7, pady=3, **options)


def menu(parent, **options):
    return tk.Menu(parent, tearoff=False, bg=SURFACE, fg=TEXT, activebackground=SELECTION,
                   activeforeground=TEXT, disabledforeground=DISABLED, font=(FONT, 9), **options)


def scrollbar(parent):
    style = ttk.Style(parent)
    if style.theme_use() != "clam":
        style.theme_use("clam")
    style.configure("Minimap.Vertical.TScrollbar", background=EDGE, troughcolor=BG, bordercolor=BG,
                    darkcolor=EDGE, lightcolor=EDGE, arrowcolor=TEXT, gripcount=0, arrowsize=9)
    style.map("Minimap.Vertical.TScrollbar", background=[("active", HOVER), ("pressed", PRESSED)])
    return ttk.Scrollbar(parent, orient="vertical", style="Minimap.Vertical.TScrollbar")


def dark_caption(window):
    if sys.platform != "win32" or not window.winfo_exists():
        return
    try:
        ancestor = c.windll.user32.GetAncestor
        ancestor.argtypes = (w.HWND, w.UINT)
        ancestor.restype = w.HWND
        handle = ancestor(window.winfo_id(), 2)
        attribute = c.windll.dwmapi.DwmSetWindowAttribute
        attribute.argtypes = (w.HWND, w.DWORD, c.c_void_p, w.DWORD)
        attribute.restype = c.c_long
        enabled = w.BOOL(1)
        if not handle:
            return
        if attribute(handle, 20, c.byref(enabled), c.sizeof(enabled)):
            attribute(handle, 19, c.byref(enabled), c.sizeof(enabled))
        for identifier, color in ((35, BG), (36, TEXT)):
            rgb = bytes.fromhex(color[1:])
            value = w.DWORD(int.from_bytes(rgb, "little"))
            attribute(handle, identifier, c.byref(value), c.sizeof(value))
    except (AttributeError, OSError, tk.TclError):
        pass  # Older Windows versions use their usual title bar.
