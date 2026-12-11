"""Short button help rendered inside the existing window."""

import tkinter as tk

import ui_theme as theme


def tooltip(widget, message):
    window = widget.winfo_toplevel()
    pending = hint = None

    def hide(event=None):
        nonlocal pending, hint
        if pending is not None:
            widget.after_cancel(pending)
            pending = None
        if hint is not None:
            if hint.winfo_exists():
                hint.destroy()
            hint = None

    def show():
        nonlocal pending, hint
        pending = None
        if not widget.winfo_ismapped():
            return
        hint = tk.Label(window, text=message, bg=theme.CONTROL, fg=theme.TEXT, justify="left",
                        highlightbackground=theme.EDGE, highlightthickness=1, font=(theme.FONT, 9),
                        wraplength=max(90, min(280, window.winfo_width() - 24)), padx=8, pady=5)
        x = widget.winfo_rootx() - window.winfo_rootx()
        y = widget.winfo_rooty() - window.winfo_rooty()
        width, height = hint.winfo_reqwidth(), hint.winfo_reqheight()
        x = max(1, min(x, window.winfo_width() - width - 1))
        under = y + widget.winfo_height() + 3
        hint.place(x=x, y=under if under + height < window.winfo_height() else max(1, y - height - 3))
        hint.lift()

    def schedule(event):
        nonlocal pending
        hide()
        pending = widget.after(520, show)

    for event in ("<Enter>", "<FocusIn>"):
        widget.bind(event, schedule, add="+")
    for event in ("<Leave>", "<FocusOut>", "<ButtonPress>", "<Unmap>", "<Destroy>"):
        widget.bind(event, hide, add="+")
