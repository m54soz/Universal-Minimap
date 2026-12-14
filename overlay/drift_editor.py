"""Native route editor used by the standalone overlay."""

from dataclasses import asdict, replace
from datetime import datetime, timezone
import math
from pathlib import Path
from time import time_ns
import re
import tkinter as tk
from tkinter import filedialog

from drift import (MAX_POINTS, MAX_ROUTE_TITLE, MAX_WAYPOINT_SNAP, Plan, RoadGraph, Route, RouteStore,
                   insert_waypoint, markers_for, move_waypoint, plan_route, public_editor_name, read_route,
                   remove_waypoint, route_start_pose, valid_point,
                   version_time)
from drift_arrows import ARROW_MODES
from relay_catalog import CatalogRoute, map_label
from relay_maps import export_map_cache, import_map_cache
from relay_routes import export_route
import ui_theme as theme


ROUTE_MESSAGES = {
    "start": "Click closer to a road.",
    "offroad": "Missing road? Shift-click to bridge a gap.",
    "duplicate": "Place the next waypoint farther away.",
    "bend": "Add a waypoint at each bend before that point.",
    "connection": "Road gap · Shift-click to place a short link.",
    "layer": "Other road level · Shift-click for a short link.",
    "gap_length": "Gap too long · Shift-click a closer point.",
    "gap_start": "Shift-click to rejoin a mapped road.",
    "loop": "Add waypoints at bends on the way back.",
}


def route_number(name):
    match = re.fullmatch(r"Route ([1-9][0-9]*)", name)
    return int(match[1]) if match else None


class DriftEditor:
    off_map = False

    def __init__(self, overlay, footer, store: RouteStore, *, level="", map_name=None, map_fingerprint=None):
        self.view, self.store = overlay, store
        self.off_map = footer is None
        self.level = level
        self.new_route = Route(map_name=map_name, map_fingerprint=map_fingerprint)
        self.scene = self.graph = None
        self.graph_job = None
        self.saved = store.load(level)[1] if level else {}
        self.active = self.selected = ""
        self.confirm_delete = ""
        self.plan = self.draft = self.preview = None
        self.pointer = None
        self.allowed = self.off_map
        self.revision = 0
        self.markers = ()
        self.map_job = None
        self.start_job = None
        self.start_visible = False
        self.move_mode = False
        self.move_index = None
        self.move_history = []
        self.waypoint_edit = None
        self.suspended_editor = None
        self.surface = self.panel = None
        self.route_title = tk.StringVar(master=overlay.root)
        self.loop = tk.BooleanVar(master=overlay.root)
        self.relay_result = None
        self.relay_message, self.relay_needs_name = "", False
        if self.off_map:
            return
        self.button = overlay.button(footer, "Drift Route", self.toggle)
        self.button.pack(side="right", padx=(2, 4))
        self.button.configure(state="disabled")
        self.off_button = overlay.button(footer, "Off", self.hide)
        if overlay.relay:
            self.find_button = overlay.button(footer, "Find routes", self.find_on_relay)
            self.find_button.pack(side="right", padx=(0, 3))
            self.find_button.configure(state="disabled")

    def mount(self, surface, name=None, state=None):
        if self.surface is surface:
            if name is not None and name != self.selected:
                self.edit(name, fit=True)
            return
        self.surface = surface
        surface.editor = self
        overlay = self.view
        self.panel = tk.Frame(surface.window, bg=theme.PANEL, padx=18, pady=9)
        self.panel.pack(side="top", fill="x", before=surface.canvas)
        head = tk.Frame(self.panel, bg=theme.PANEL)
        head.pack(fill="x")
        self.waypoint_buttons = {}
        for mode in ("move", "insert", "remove"):
            button = overlay.button(head, f"{mode.title()} waypoint", lambda mode=mode: self.toggle_move(mode))
            button.pack(side="left", padx=(0, 3))
            self.waypoint_buttons[mode] = button
        self.solo_note = self.label(head, "Drift guidance · Solo only", color=theme.MUTED)
        self.solo_note.pack(side="right")
        self.arrow_button = overlay.button(head, f"Arrows · {ARROW_MODES[overlay.arrow_mode]}", self.cycle_arrows,
                                           role="mode")
        select = tk.Frame(self.panel, bg=theme.PANEL)
        select.pack(fill="x", pady=4)
        overlay.button(select, "‹", lambda: self.browse(-1), width=2).pack(side="left", padx=(0, 3))
        overlay.button(select, "›", lambda: self.browse(1), width=2).pack(side="left")
        self.name = self.label(select, "New route")
        self.name.pack(side="left", padx=6)
        self.maps_button = theme.menu_button(select, "Saved maps ▾")
        self.maps_menu = theme.menu(self.maps_button, postcommand=self.populate_saved_maps)
        self.maps_button.configure(menu=self.maps_menu)
        self.maps_button.pack(side="left", padx=3)
        if overlay.relay:
            overlay.button(select, "Map library", overlay.open_map_library).pack(side="left", padx=3)
        overlay.button(select, "New", self.new).pack(side="right")
        self.show_button = overlay.button(select, "Show", self.show)
        self.show_button.configure(state="disabled")
        if not self.off_map:
            self.show_button.pack(side="right", padx=(0, 3))
        self.versions_button = theme.menu_button(select, "Previous versions ▾", state="disabled")
        self.versions_button.pack(side="right", padx=(0, 3))
        self.versions_menu = theme.menu(self.versions_button, postcommand=self.populate_versions)
        self.versions_button.configure(menu=self.versions_menu)
        naming = tk.Frame(self.panel, bg=theme.PANEL)
        naming.pack(fill="x", pady=(0, 3))
        self.label(naming, "Route name").pack(side="left", padx=(0, 6))
        self.title_entry = theme.entry(naming, textvariable=self.route_title, width=1)
        self.title_entry.pack(side="left", fill="x", expand=True, ipady=4)
        self.title_entry.bind("<ButtonPress-1>", self.start_title_entry)
        self.title_entry.bind("<FocusOut>", lambda event: surface.keys.end_text_input())
        self.title_entry.bind("<Return>", self.finish_title_entry)
        self.title_entry.bind("<Escape>", self.finish_title_entry)
        self.start_button = overlay.button(naming, "Go to start", self.go_to_start)
        self.start_button.configure(state="disabled")
        self.details = self.label(self.panel, "Place a waypoint at every bend", color=theme.MUTED)
        self.details.pack(anchor="w")
        actions = tk.Frame(self.panel, bg=theme.PANEL)
        actions.pack(fill="x", pady=(3, 0))
        self.loop_button = tk.Checkbutton(actions, text="Loop", variable=self.loop, command=self.change_loop,
                                          bg=theme.PANEL, fg=theme.TEXT, selectcolor=theme.SELECTION, activebackground=theme.PANEL,
                                          activeforeground=theme.TEXT, highlightthickness=0, font=(theme.FONT, 8))
        self.loop_button.pack(side="left")
        self.save_button = overlay.button(actions, "Save", self.save, role="primary")
        self.undo_button = overlay.button(actions, "Undo", self.undo)
        self.clear_button = overlay.button(actions, "Clear", self.clear)
        for button in (self.save_button, self.undo_button, self.clear_button):
            button.pack(side="right", padx=(1, 0))
        self.delete_button = overlay.button(actions, "Delete", self.delete, role="danger")
        self.delete_button.pack(side="right", padx=(1, 0))
        self.delete_button.configure(state="disabled")
        tk.Frame(self.panel, height=1, bg=theme.DIVIDER).pack(fill="x", pady=(7, 5))
        sharing = tk.Frame(self.panel, bg=theme.PANEL)
        sharing.pack(fill="x")
        self.find_shared_button = overlay.button(sharing, "Find routes", self.find_on_relay)
        self.find_shared_button.pack(side="left")
        self.export_button = overlay.button(sharing, "Export for Relay", self.export_for_relay)
        self.export_button.pack(side="left", padx=3)
        self.export_button.configure(state="disabled")
        if not self.off_map:
            overlay.button(sharing, "Map cache", self.toggle_map_actions).pack(side="right")
        self.map_actions = tk.Frame(self.panel, bg=theme.PANEL)
        for label, mode in (("Download cache", "download"), ("Export cache", "export"), ("Use cache", "import")):
            button = overlay.button(self.map_actions, label, lambda mode=mode: self.map_cache_action(mode))
            button.pack(side="left", padx=(0, 3))
            if mode == "download":
                self.download_button = button
        if overlay.relay:
            sync = tk.Frame(self.panel, bg=theme.PANEL)
            sync.pack(fill="x", pady=(3, 0))
            self.sync_label = self.label(sync, "Relay sync starting…", color=theme.MUTED)
            self.sync_label.bind("<Button-1>", self.show_relay_message)
            overlay.button(sync, "Relay account", overlay.open_relay_account).pack(side="right", padx=(3, 0))
            self.sync_label.pack(side="left", fill="x", expand=True)
        self.refresh_relay_controls()
        surface.canvas.bind("<ButtonPress-1>", self.down)
        surface.canvas.bind("<B1-Motion>", self.move)
        surface.canvas.bind("<ButtonRelease-1>", self.up)
        surface.canvas.configure(cursor="crosshair")
        self.update_guidance_controls()
        self.edit(name if name is not None else self.active, fit=True)
        if state is None and self.suspended_editor and (name is None or name == self.suspended_editor.get("selected")):
            state, self.suspended_editor = self.suspended_editor, None
        if state is not None:
            self.restore(state)

    @staticmethod
    def label(parent, text, color=theme.TEXT):
        return tk.Label(parent, text=text, fg=color, bg=theme.PANEL, font=(theme.FONT, 8), anchor="w")

    def sync(self, level, scene, allowed, *, solo=False):
        changed_level = level != self.level
        if changed_level:
            self.close()
            self.suspended_editor = None
            self.level = level
            self.saved = self.store.load(level)[1] if level else {}
            self.active = self.selected = ""
            self.scene = self.graph = None
            self.replace_plan(None)
        changed_allowed = allowed != self.allowed
        if changed_allowed:
            self.allowed = allowed
            self.button.configure(state="normal" if allowed else "disabled")
            if not allowed:
                self.close()
                self.off_button.pack_forget()
            elif self.plan and self.plan.legs:
                self.off_button.pack(side="right", padx=(2, 0))
        if self.view.relay and (changed_level or changed_allowed):
            self.refresh_relay_controls()
        if scene is not self.scene:
            self.scene, self.graph = scene, None
            self.replace_plan(None)
            if self.draft is not None and allowed:
                self.refresh(prefix=self.preview)
        if self.allowed and self.active in self.saved and self.plan is None:
            plan = self.plan_saved(self.frozen_route(self.active))
            if plan is not None:
                self.replace_plan(plan)
        if solo != self.start_visible:
            self.start_visible = solo
            if self.panel:
                self.update_guidance_controls()

    def update_guidance_controls(self):
        if self.off_map:
            self.solo_note.pack_forget()
        elif self.start_visible:
            self.solo_note.pack_forget()
            self.arrow_button.pack(side="right")
            self.start_button.pack(side="right", before=self.title_entry, padx=(5, 0))
            self.update_start_button()
        else:
            self.arrow_button.pack_forget()
            self.solo_note.pack(side="right")
            self.start_button.pack_forget()

    def cycle_arrows(self):
        mode = self.view.cycle_arrow_mode()
        self.arrow_button.configure(text=f"Arrows · {ARROW_MODES[mode]}")

    def capture(self):
        if self.draft is None and self.suspended_editor is not None:
            return {**self.suspended_editor, "active": self.active, "suspended": True}
        draft = self.draft
        if draft is not None:
            draft = replace(draft, title=self.route_title.get().strip() or None)
        if draft and self.preview and not self.preview.issue and len(self.preview.line) >= 2:
            draft = replace(draft, line=self.preview.line, vertices=self.preview.vertices)
        return {
            "level": self.level,
            "active": self.active,
            "selected": self.selected,
            "draft": asdict(draft) if draft is not None else None,
            "center": self.surface.center if self.surface else None,
            "range": self.surface.range if self.surface else None,
        }

    def restore(self, state):
        active = state.get("active")
        if isinstance(active, str) and active in self.saved:
            self.active = active
            self.replace_plan(self.plan_saved(self.frozen_route(active)))
        if state.get("suspended") is True:
            self.suspended_editor = {key: value for key, value in state.items() if key != "suspended"}
            return
        draft = read_route(state.get("draft"))
        if draft is not None:
            if self.surface is None:
                self.view.open_route_editor(state=state)
                return
            name = state.get("selected")
            if draft.history_id:
                name = next((slot for slot, route in self.saved.items() if route.history_id == draft.history_id), "")
            self.selected = name if isinstance(name, str) and name in self.saved else ""
            self.name.configure(text=self.selected or "New route")
            self.draft = draft
            self.route_title.set(draft.title or "")
            self.loop.set(draft.loop)
            center = state.get("center")
            if isinstance(center, (list, tuple)) and len(center) == 2 and valid_point((*center, 0)):
                self.surface.center = tuple(center)
            zoom = state.get("range")
            if type(zoom) in (float, int) and 12 <= zoom <= 2_000_000:
                self.surface.range = zoom
            self.refresh()

    def graph_for_scene(self):
        if self.graph is None:
            level = self.scene.level if self.scene and not self.scene.preview_only else None
            if not level or not level.roads:
                self.graph = RoadGraph([])
            elif self.graph_job is None or self.graph_job[0] is not self.scene:
                if self.graph_job is not None:
                    self.graph_job[1].cancel()
                self.graph_job = self.scene, self.view.worker.submit(RoadGraph, level.roads, level.runtime_roads)
                self.view.root.after(15, self.finish_graph, self.graph_job)
        return self.graph

    def finish_graph(self, request):
        if self.graph_job is not request:
            return
        scene, future = request
        if scene is not self.scene:
            future.cancel()
        elif not future.done():
            self.view.root.after(15, self.finish_graph, request)
            return
        self.graph_job = None
        if scene is not self.scene:
            return
        try:
            self.graph = future.result()
        except (OSError, ValueError, MemoryError, RuntimeError):
            self.graph = RoadGraph([])
        if self.surface is not None and self.draft is not None:
            if self.selected in self.saved and self.draft is self.saved[self.selected] and not self.draft.line:
                self.draft = self.frozen_route(self.selected)
            self.refresh(prefix=self.preview)

    def plan_saved(self, route):
        graph = None if route.line else self.graph_for_scene()
        return plan_route(route, graph) if route.line or graph is not None else None

    def set_off_map_scene(self, scene):
        self.scene, self.graph = scene, None
        if self.draft is not None:
            self.refresh(prefix=self.preview)

    def replace_plan(self, plan):
        if self.off_map:
            return
        self.plan = plan
        self.markers = tuple(markers_for(plan)) if plan else ()
        if self.allowed and plan and plan.legs:
            self.off_button.pack(side="right", padx=(2, 0))
        else:
            self.off_button.pack_forget()
        self.revision += 1
        self.view.invalidate()

    def toggle(self):
        self.view.open_route_editor()

    def close(self):
        if self.surface:
            self.view.close_preview()

    def detach(self):
        if self.draft is not None and self.has_edits():
            self.suspended_editor = self.capture()
        self.reset_moves()
        self.draft = self.preview = self.pointer = None
        self.surface = self.panel = None

    def has_edits(self):
        if self.draft is None:
            return False
        title = self.route_title.get().strip() or None
        current = self.saved.get(self.selected)
        return (self.draft != current or title != current.title) if current else bool(self.draft.points or title)

    def edit(self, name, *, fit=False):
        self.reset_moves()
        self.selected = name
        self.draft = self.frozen_route(name) if name in self.saved else self.new_route
        self.route_title.set(self.draft.title or "")
        self.loop.set(self.draft.loop)
        self.name.configure(text=name or "New route")
        self.refresh()
        if fit and self.surface:
            self.surface.fit_editor()

    def start_title_entry(self, event):
        if self.surface.keys.begin_text_input():
            self.title_entry.focus_force()

    def finish_title_entry(self, event):
        self.surface.canvas.focus_set()
        self.surface.keys.end_text_input()
        return "break"

    def frozen_route(self, name):
        route = self.saved[name]
        if route.line:
            return route
        graph = self.graph_for_scene()
        if graph is None:
            return route
        plan = plan_route(route, graph, legacy=True)
        if len(plan.line) < 2:
            return route
        frozen = replace(route, line=plan.line, vertices=plan.vertices).relay_edited(route)
        routes = {**self.saved, name: frozen}
        try:
            self.store.save(self.level, "", routes)
        except OSError:
            pass  # Keep the reconstructed line for this session if the library is read-only.
        self.saved = routes
        return frozen

    def browse(self, direction):
        if self.draft is None or not self.saved:
            return
        choices = list(self.saved)
        index = choices.index(self.selected) if self.selected in self.saved else (-1 if direction > 0 else 0)
        name = choices[(index + direction) % len(choices)]
        route = self.saved[name]
        if self.off_map and route.map_fingerprint and route.map_fingerprint != self.surface.map_fingerprint:
            row = CatalogRoute(route.relay_origin or "", route.title or name, "", 0, len(route.points),
                               route_revision=route.relay_published_revision, map_id=self.level,
                               map_name=map_label(self.level, route.map_name), map_fingerprint=route.map_fingerprint)
            self.view.open_off_map_editor(row, name=name)
        else:
            self.edit(name, fit=True)

    def new(self):
        if self.draft is not None:
            self.edit("")

    def populate_saved_maps(self):
        self.maps_menu.delete(0, tk.END)
        levels = sorted(self.store.map_ids(), key=lambda level: (map_label(level).casefold(), level))
        if not levels:
            self.maps_menu.add_command(label="No saved maps", state="disabled")
        for level in levels:
            self.maps_menu.add_command(label=map_label(level), state="disabled" if level == self.level else "normal",
                                       command=lambda level=level: self.view.open_saved_routes(level))

    def reset_moves(self):
        self.cancel_waypoint_edit()
        self.move_mode, self.move_index = False, None
        self.move_history.clear()

    def toggle_move(self, mode="move"):
        if self.draft is None or not self.draft.points:
            return
        self.cancel_waypoint_edit()
        self.move_mode, self.move_index = (False if self.move_mode == mode else mode), None
        self.refresh(self.preview)

    def refresh(self, preview=None, *, prefix=None):
        graph = self.graph_for_scene()
        if preview is None:
            preview = ((prefix or Plan([(*point, 0) for point in self.draft.points], [], 0))
                       if graph is None and not self.draft.line
                       else plan_route(self.draft, graph, prefix=prefix))
        self.preview = preview
        saved = self.saved.get(self.selected)
        can_show = saved and self.draft == saved and (saved.line or graph is not None)
        self.show_button.configure(state="normal" if can_show else "disabled")
        self.confirm_delete = ""
        self.delete_button.configure(text="Delete", state="normal" if saved else "disabled")
        self.export_button.configure(state="normal" if saved and (saved.line or graph is not None) else "disabled")
        self.versions_button.configure(state="normal" if saved else "disabled")
        self.update_start_button()
        count = len(self.draft.points)
        tip = ROUTE_MESSAGES.get(self.preview.issue, f"{count}/{MAX_POINTS} waypoints · Click to add · Drag to pan")
        can_edit_roads = bool(graph and graph.segments)
        for mode, enabled in (("move", count and can_edit_roads),
                              ("insert", 2 <= count < MAX_POINTS and can_edit_roads),
                              ("remove", count and len(self.preview.vertices) == count and not self.preview.issue)):
            self.waypoint_buttons[mode].configure(state="normal" if enabled else "disabled",
                                                  text=f"Cancel {mode}" if self.move_mode == mode
                                                  else f"{mode.title()} waypoint")
        if self.move_mode == "move":
            tip = ("Click the waypoint to move." if self.move_index is None else
                   f"Click the new position for waypoint {self.move_index + 1}.")
        elif self.move_mode == "insert":
            tip = ("Click the waypoint that should come before the new one." if self.move_index is None else
                   f"Click where to insert a waypoint after waypoint {self.move_index + 1}.")
        elif self.move_mode == "remove":
            tip = "Click the waypoint to remove. The route stays in place."
        if graph is None and self.move_mode != "remove":
            tip = "Preparing roads for route editing…"
        elif not can_edit_roads and self.move_mode != "remove":
            tip = ("Loading road data…" if self.off_map and self.surface.scene_job else
                   "Waypoint editing needs this map’s road data." if self.off_map else "This map has no usable road data.")
        road_state = "disabled" if graph is None or (self.off_map and not can_edit_roads) else "normal"
        for button in (self.loop_button, self.undo_button, self.clear_button):
            button.configure(state=road_state)
        self.details.configure(text=tip)
        if self.surface:
            self.surface.editor_changed()
        self.view.invalidate()

    def change_loop(self):
        if self.draft is not None:
            self.reset_moves()
            self.draft = replace(self.draft, loop=self.loop.get(), line=(), vertices=())
            self.refresh(prefix=self.preview)

    def undo(self):
        self.cancel_waypoint_edit()
        if self.move_history:
            self.move_mode, self.move_index = False, None
            self.draft, preview = self.move_history.pop()
            self.loop.set(self.draft.loop)
            self.refresh(preview)
        elif self.draft is not None and self.draft.points:
            self.reset_moves()
            points = self.draft.points[:-1]
            self.draft = replace(self.draft, points=points, line=(), vertices=(),
                                 gaps=tuple(i for i in self.draft.gaps if i < len(points)))
            self.refresh(prefix=self.preview)

    def clear(self):
        if self.draft is not None:
            self.reset_moves()
            self.draft = replace(self.draft, points=(), gaps=(), line=(), vertices=())
            self.refresh()

    def library_for_edit(self, name):
        if not self.off_map:
            return "", self.saved
        active, routes = self.store.load(self.level)
        if name:
            expected, current = self.saved.get(name), routes.get(name)
            if (not expected or not current or current.history_id != expected.history_id
                    or current.relay_revision != expected.relay_revision
                    or current.relay_published_revision != expected.relay_published_revision
                    or not current.same_version(expected)):
                self.details.configure(text="This saved route changed. Reopen it before making another version.")
                return None
        return active, routes

    def save(self):
        if getattr(self, "waypoint_edit", None):
            return
        if not self.allowed or not self.preview or not self.preview.legs:
            self.details.configure(text="Add two separate waypoints before saving.")
            return
        if self.preview.issue or (self.draft.loop and len(self.draft.points) < 3):
            self.details.configure(text="Finish the road route before saving.")
            return
        title = self.route_title.get().strip()
        if not title:
            self.details.configure(text="Enter a route name before saving.")
            return
        if len(title) > MAX_ROUTE_TITLE or not title.isprintable():
            self.details.configure(text=f"Use up to {MAX_ROUTE_TITLE} printable characters for the name.")
            return
        library = self.library_for_edit(self.selected)
        if library is None:
            return
        stored_active, saved = library
        number = 1
        while f"Route {number}" in saved:
            number += 1
        name = self.selected or f"Route {number}"
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        previous = saved.get(name)
        route = replace(self.draft, line=self.preview.line, vertices=self.preview.vertices, title=title,
                        created_at=(previous.created_at if previous else None) or timestamp, updated_at=timestamp,
                        changed_by=self.local_editor_name(), changed_at=timestamp,
                        map_fingerprint=previous.map_fingerprint if previous else self.draft.map_fingerprint,
                        map_name=previous.map_name if previous else self.draft.map_name)
        route = route.relay_edited(previous)
        routes = {**saved, name: route}
        try:
            self.store.save(self.level, stored_active, routes)
        except (OSError, ValueError):
            self.details.configure(text="Could not save the route to disk.")
            return
        self.saved = routes
        self.activate(name, self.preview, stay=True)
        if self.surface:
            self.edit(name)
            if self.view.relay:
                self.view.next_relay_check = 0.0
            self.details.configure(text="Route saved and ready to sync." if self.view.relay else "Route saved.")

    def local_editor_name(self):
        account = getattr(self.view, "relay_account", None)
        return account.nickname or None if account else None

    def populate_versions(self):
        self.versions_menu.delete(0, tk.END)
        current = self.saved.get(self.selected)
        if not current:
            return
        try:
            versions = self.store.versions(self.level, current)
        except (OSError, ValueError):
            self.versions_menu.add_command(label="Could not read route history", state="disabled")
            return
        if not versions:
            self.versions_menu.add_command(label="No previous saved versions", state="disabled")
            return
        self.versions_menu.add_command(label="Roll back to previous version",
                                       command=lambda: self.restore_version(current, versions[0].route))
        self.versions_menu.add_separator()
        for archived in versions:
            prior = archived.route
            moment = version_time(prior.changed_at) or version_time(prior.updated_at) or version_time(prior.created_at)
            archived_at = version_time(archived.archived_at)
            recorded = (moment.strftime("%d %b %Y, %H:%M:%S") if moment else
                        archived_at.strftime("Archived %d %b %Y, %H:%M:%S") if archived_at else "Date unavailable")
            label = f"{recorded} · {public_editor_name(prior.changed_by) or 'Unknown editor'} · {prior.title or self.selected}"
            self.versions_menu.add_command(label=label, command=lambda prior=prior: self.restore_version(current, prior))

    def restore_version(self, expected, prior):
        name = self.selected
        if not self.allowed or self.draft is None:
            return
        library = self.library_for_edit(name)
        if library is None:
            return
        stored_active, saved = library
        current = saved.get(name)
        if (not current or current.history_id != expected.history_id or not current.same_version(expected)
                or current.updated_at != expected.updated_at or current.relay_published_revision != expected.relay_published_revision):
            self.details.configure(text="This route changed. Open its previous versions again.")
            return
        if current.same_version(prior):
            self.details.configure(text="This version is already current.")
            return
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        restored = replace(current, points=prior.points, loop=prior.loop, line=prior.line,
                           gaps=prior.gaps, vertices=prior.vertices, title=prior.title,
                           updated_at=timestamp, changed_by=self.local_editor_name(), changed_at=timestamp,
                           map_fingerprint=prior.map_fingerprint, map_name=prior.map_name)
        if current.relay_id:
            restored = restored.relay_edited(current)
        routes = {**saved, name: restored}
        try:
            self.store.save(self.level, stored_active, routes)
        except (OSError, ValueError):
            self.details.configure(text="Could not restore this route to disk.")
            return
        self.saved = routes
        if self.active == name:
            self.replace_plan(self.plan_saved(restored))
            self.view.refresh_route_preview(replace(restored, relay_origin=current.relay_origin), self.plan)
        drafted = not self.draft.same_version(current) or self.route_title.get().strip() != (current.title or "")
        if not drafted:
            self.edit(name)
        if self.off_map and self.view.relay:
            self.view.next_relay_check = 0.0
        self.details.configure(text="Route version restored. Your draft is still open." if drafted else "Route version restored.")

    def delete(self):
        name = self.selected
        if not self.allowed or self.draft is None or name not in self.saved:
            return
        if self.confirm_delete != name:
            self.confirm_delete = name
            self.delete_button.configure(text="Confirm")
            self.details.configure(text=f"Confirm deletion of {name}.")
            return
        library = self.library_for_edit(name)
        if library is None:
            return
        stored_active, saved = library
        removed_number = route_number(name)
        remaining = list(saved)
        position = remaining.index(name)
        remaining.remove(name)
        renamed = {}
        for key in remaining:
            number = route_number(key)
            renamed[key] = f"Route {number - 1}" if number and removed_number and number > removed_number else key
        routes = {}
        for key in remaining:
            route = saved[key]
            if renamed[key] != key and route.relay_id and not route.title:
                revision = max(time_ns() // 1_000_000, route.relay_revision + 1)
                route = replace(route, relay_revision=revision)
            routes[renamed[key]] = route
        try:
            self.store.save(self.level, renamed.get(stored_active, ""), routes)
        except (OSError, ValueError):
            self.details.configure(text="Could not delete the saved route.")
            return
        self.saved = routes
        if self.active == name:
            self.active = ""
            self.replace_plan(None)
        else:
            self.active = renamed.get(self.active, "")
        selected = ""
        if remaining:
            selected = name if name in routes else renamed[remaining[min(position, len(remaining) - 1)]]
        self.edit(selected)
        shifted = any(old != new for old, new in renamed.items())
        self.details.configure(text=f"Deleted {name}." + (" Later routes renumbered." if shifted else ""))

    def show(self):
        if not self.allowed or self.draft is None or self.show_button.cget("state") != "normal":
            return
        route = self.frozen_route(self.selected)
        plan = self.plan_saved(route)
        if plan is None or not plan.legs:
            self.details.configure(text="This route has no visible path.")
            return
        self.activate(self.selected, plan)

    def update_start_button(self):
        selected = self.saved.get(self.selected)
        enabled = self.start_visible and self.start_job is None and selected and len(selected.line) >= 2
        self.start_button.configure(state="normal" if enabled else "disabled")

    def go_to_start(self):
        if not self.start_visible or self.start_job is not None or self.selected not in self.saved:
            return
        target = route_start_pose(self.saved[self.selected])
        if not target:
            self.details.configure(text="This route has no saved starting direction.")
            return
        if not self.view.camera:
            self.details.configure(text="Enable MCP server in BeamNG to teleport.")
            return
        level, selected = self.level, self.selected
        self.start_job = self.view.teleport_to_route_start(level, *target)
        self.details.configure(text="Moving to waypoint 1…")
        self.update_start_button()
        self.view.root.after(100, lambda: self.finish_teleport(level, selected))

    def finish_teleport(self, level, selected):
        if self.view.closed:
            return
        if not self.start_job.done():
            self.view.root.after(100, lambda: self.finish_teleport(level, selected))
            return
        job, self.start_job = self.start_job, None
        if self.panel:
            self.update_start_button()
        if self.draft is not None and self.level == level and self.selected == selected:
            self.details.configure(text=job.result())

    def refresh_relay_controls(self):
        online = self.online_allowed()
        button = getattr(self, "find_button", None)
        if button:
            button.configure(state="normal" if online and self.level and self.allowed else "disabled")
        if self.panel:
            state = "normal" if online else "disabled"
            self.find_shared_button.configure(state=state)
            self.download_button.configure(state=state)
            if self.view.relay:
                self.relay_status(self.relay_result)

    def online_allowed(self):
        return getattr(self.view, "relay_online", bool(getattr(self.view, "relay", None)))

    def find_on_relay(self):
        if self.online_allowed() and self.view.level and self.view.catalog:
            self.view.close_preview()
            if not self.view.catalog.visible:
                self.view.catalog.open(self.view.level)

    def show_relay_message(self, event):
        if self.relay_needs_name:
            self.view.open_relay_account()
        elif self.relay_message:
            self.details.configure(text=self.relay_message)

    def relay_status(self, result):
        self.relay_result = result
        if not self.panel:
            return
        self.relay_needs_name = not self.online_allowed() or bool(result and not result.invited)
        if not self.online_allowed():
            text = "Offline mode" if self.view.relay.offline else "Fetch upload key"
            self.relay_message = ""
        elif result is None:
            text = "Relay unavailable"
            self.relay_message = "Relay’s local sync folder is unavailable."
        elif self.relay_needs_name:
            text = "Fetch upload key"
            self.relay_message = ""
        elif result.upload_message:
            text = "Relay · Paused"
            self.relay_message = result.upload_message
        elif result.rejected or result.issues:
            text = f"Relay · {result.rejected + len(result.issues)} need attention"
            self.relay_message = result.issues[0] if result.issues else "Relay rejected a queued file."
        else:
            text = f"Relay · {result.pending} queued" if result.pending else "Relay · Queue empty"
            self.relay_message = ""
        self.sync_label.configure(text=text, cursor="hand2" if self.relay_needs_name or self.relay_message else "",
                                  fg=theme.WARNING if self.relay_needs_name else theme.MUTED)

    def update_shared_route(self, level, route, *, local_revision=None, sync_revision=None):
        if not route.relay_origin or not route.relay_published_revision:
            return False
        stored_active, saved = self.store.load(level)
        changed = {}
        for name, old in saved.items():
            if old.relay_origin == route.relay_origin and old.relay_published_revision < route.relay_published_revision:
                clock = max(old.relay_revision, sync_revision or 0) if old.relay_id else 0
                changed[name] = replace(route, relay_id=old.relay_id, relay_revision=clock, history_id=old.history_id)
            elif (local_revision is not None and old.relay_origin is None and old.relay_id == route.relay_id
                  and old.relay_revision == local_revision):
                changed[name] = replace(route, history_id=old.history_id,
                                        changed_by=route.changed_by or (old.changed_by if old.same_version(route) else None))
        if not changed:
            return False
        current_level = self.level == level
        selected = saved.get(self.selected) if current_level else None
        refresh_draft = (selected is not None and self.selected in changed and self.draft == selected
                         and not self.move_mode and self.route_title.get().strip() == (selected.title or ""))
        saved.update(changed)
        self.store.save(level, stored_active, saved)
        if current_level:
            self.saved = saved
            if self.active in changed:
                active = saved[self.active]
                self.replace_plan(self.plan_saved(active))
                self.view.refresh_route_preview(active, self.plan)
            if refresh_draft:
                self.edit(self.selected)
            else:
                self.view.invalidate()
        return True

    def record_published_editor(self, level, preview):
        stored_active, saved = self.store.load(level)
        matched = [slot for slot, route in saved.items()
                   if route.relay_origin == preview.relay_origin
                   and route.relay_published_revision == preview.relay_published_revision
                   and route.same_version(preview)
                   and (route.changed_by, route.changed_at) != (preview.changed_by, preview.changed_at)]
        if matched:
            for slot in matched:
                saved[slot] = replace(saved[slot], changed_by=preview.changed_by, changed_at=preview.changed_at)
            self.store.save(level, stored_active, saved)
            if self.level == level:
                self.saved = saved

    def import_shared_route(self, level, route):
        stored_active, saved = self.store.load(level)
        local = next(((name, old) for name, old in saved.items() if route.relay_id and old.relay_id == route.relay_id), None)
        if local:
            if local[1].relay_revision <= route.relay_revision:
                self.update_shared_route(level, route, local_revision=local[1].relay_revision, sync_revision=route.relay_revision)
            if self.level == level:
                self.saved = self.store.load(level)[1]
            return local[0]
        self.update_shared_route(level, route, sync_revision=route.relay_revision)
        stored_active, saved = self.store.load(level)
        for name, old in saved.items():
            if old.relay_origin == route.relay_origin:
                if route.relay_id and not old.relay_id and old.relay_published_revision == route.relay_published_revision:
                    saved[name] = replace(old, relay_id=route.relay_id, relay_revision=route.relay_revision)
                    self.store.save(level, stored_active, saved)
                if self.level == level:
                    self.saved = saved
                return name
        number = 1
        while f"Route {number}" in saved:
            number += 1
        name = f"Route {number}"
        saved[name] = route
        self.store.save(level, stored_active, saved)
        if self.level == level:
            self.saved = self.store.load(level)[1]
        return name

    def use_shared_route(self, level, route, plan):
        saved = self.saved.get(self.selected)
        title = self.route_title.get().strip() or None
        has_edits = self.draft and (self.draft.points or title) and (self.draft != saved or title != self.draft.title)
        state = self.capture() if has_edits else None
        name = self.import_shared_route(level, route)
        if self.saved[name].geometry() != route.geometry():
            plan = self.plan_saved(self.saved[name])
        if state is not None:
            self.suspended_editor = state
        self.activate(name, plan)

    def edit_shared_route(self, level, route):
        if self.allowed and self.level == level:
            self.view.open_route_editor(self.import_shared_route(level, route))

    def export_for_relay(self):
        level, name = self.level, self.selected
        if name not in self.saved:
            return
        route = self.frozen_route(name)
        map_name = self.scene.level.name if self.scene else level.replace("_", " ").title()
        filename = filedialog.asksaveasfilename(
            parent=self.surface.window, title="Export drift route for Relay",
            initialfile=f"{name}.relay-route.json", defaultextension=".json",
            filetypes=(("Relay drift route", "*.json"),),
        )
        if not filename:
            return
        try:
            export_route(Path(filename), level, map_name, name, route)
        except (OSError, ValueError) as exc:
            self.details.configure(text=str(exc))
            return
        self.details.configure(text="Route exported to the selected file.")

    def toggle_map_actions(self):
        if self.map_actions.winfo_manager():
            self.map_actions.pack_forget()
        else:
            self.map_actions.pack(fill="x", pady=(3, 0))

    def map_cache_action(self, mode):
        if not self.level or self.map_job is not None:
            return
        level = self.level
        args = self.view.args
        inputs = (args.game, args.profile, level)
        if mode == "download":
            if not self.online_allowed() or not self.view.relay:
                return
            self.map_job = self.view.relay_worker.submit(self.view.relay.fetch_map_cache, level)
        else:
            options = dict(parent=self.surface.window, filetypes=(("Relay map cache", "*.json"),))
            if mode == "export":
                path = filedialog.asksaveasfilename(title="Export map cache", defaultextension=".json",
                                                     initialfile=f"{level}.relay-map.json", **options)
            else:
                path = filedialog.askopenfilename(title="Use a downloaded map cache", **options)
            if not path:
                return
            operation = export_map_cache if mode == "export" else import_map_cache
            self.map_job = self.view.worker.submit(operation, *inputs, Path(path), self.view.data_folder / "maps")
        self.details.configure(text="Checking map compatibility…")
        self.view.root.after(100, lambda: self.finish_map_action(mode, level))

    def finish_map_action(self, mode, level):
        if self.view.closed:
            return
        if not self.map_job.done():
            self.view.root.after(100, lambda: self.finish_map_action(mode, level))
            return
        job, self.map_job = self.map_job, None
        try:
            job.result()
        except (OSError, ValueError) as exc:
            if self.panel:
                self.details.configure(text=str(exc))
            return
        if mode in ("import", "download"):
            if self.view.level == level:
                self.view.pending_editor_state = self.capture()
                self.view.reload_assets()
                if mode == "download":
                    self.view.next_relay_check = 0.0
            if self.panel:
                self.details.configure(text="Map cache installed.")
        elif self.panel:
            self.details.configure(text="Map cache exported to the selected file.")

    def activate(self, name, plan, *, stay=False):
        if self.off_map:
            return
        self.active = name
        self.replace_plan(plan)
        if not stay:
            self.close()
            if self.view.catalog:
                self.view.catalog.close()

    def hide(self):
        self.active = ""
        self.replace_plan(None)
        self.close()

    def down(self, event):
        if self.surface is None or self.draft is None or not self.allowed:
            return
        surface = self.surface
        surface.keys.end_text_input()
        scale = surface.pointer_scale()
        self.pointer = (event.x, event.y, surface.center, scale)

    def move(self, event):
        if self.surface is None or not self.pointer or self.draft is None:
            return
        x, y, center, scale = self.pointer
        dx, dy = event.x - x, event.y - y
        if scale > 0 and (math.hypot(dx, dy) >= 5 or self.surface.center != center):
            self.surface.center = (center[0] - dx / scale, center[1] + dy / scale)
            self.surface.request_view_update()

    def up(self, event):
        if self.surface is None or self.pointer is None or self.draft is None or not self.allowed:
            return
        x, y, center, scale = self.pointer
        self.pointer = None
        if self.surface.center != center or math.hypot(event.x - x, event.y - y) >= 5 or scale <= 0:
            return
        if not self.move_mode and len(self.draft.points) >= MAX_POINTS:
            self.details.configure(text=f"Route limit is {MAX_POINTS} waypoints.")
            return
        canvas = self.surface.canvas
        cx, cy = canvas.winfo_width() / 2, canvas.winfo_height() / 2
        wx, wy = center[0] + (event.x - cx) / scale, center[1] - (event.y - cy) / scale
        if self.move_mode:
            if not self.waypoint_edit:
                self.move_at(wx, wy, scale)
            return
        points = self.draft.points
        gap = bool(points and event.state & 0x0001)  # Tk Shift modifier.
        height = points[-1][2] if points and (gap or self.off_map) else 0 if self.off_map else self.view.pose.z
        value = (wx, wy, height)
        if not valid_point(value):
            return
        graph = self.graph_for_scene()
        if graph is None or not graph.segments:
            return
        radius = max(2, min(MAX_WAYPOINT_SNAP, 8 / scale))
        anchor = (graph.snap(value, radius, elevation_weight=0) if self.off_map and not points
                  else graph.waypoint_match(value, radius, gap))
        if anchor:
            value = (wx, wy, anchor[1][2])
        gaps = (*self.draft.gaps, len(points)) if gap else self.draft.gaps
        draft = replace(self.draft, points=(*points, value), line=(), gaps=gaps, vertices=())
        preview = plan_route(draft, graph, radius=radius, prefix=self.preview)
        if len(preview.waypoints) != len(draft.points):
            self.details.configure(text=ROUTE_MESSAGES[preview.issue])
            return
        self.move_history.append((self.draft, self.preview))
        self.draft = draft
        self.refresh(preview)

    def move_at(self, x, y, scale):
        points = self.draft.points
        if self.move_index is None:
            index = min(range(len(points)), key=lambda i: math.hypot(points[i][0] - x, points[i][1] - y))
            if math.hypot(points[index][0] - x, points[index][1] - y) * scale > 10:
                return
            if self.move_mode == "remove":
                self.edit_waypoint(remove_waypoint, self.draft, self.preview, index, self.graph_for_scene())
                return
            if self.move_mode == "insert" and index == len(points) - 1 and not self.draft.loop:
                self.details.configure(text="Pick an earlier waypoint, or cancel and click the map to add at the end.")
                return
            self.move_index = index
            self.refresh(self.preview)
            return
        index = self.move_index
        graph = self.graph_for_scene()
        if graph is None:
            return
        radius = max(2, min(MAX_WAYPOINT_SNAP, 8 / scale))
        target = (x, y, points[index][2])
        inserting = self.move_mode == "insert"
        anchor = graph.waypoint_match(target, radius, not inserting and index in self.draft.gaps)
        if anchor:
            target = (x, y, anchor[1][2])
        if not valid_point(target):
            return
        if inserting:
            self.edit_waypoint(insert_waypoint, self.draft, self.preview, index + 1, target, graph, radius)
        else:
            draft = replace(self.draft, points=(*points[:index], target, *points[index + 1:]))
            self.edit_waypoint(move_waypoint, self.draft, self.preview, index, target, graph, radius, draft=draft)

    def edit_waypoint(self, planner, *args, draft=None):
        def compute():
            result = planner(*args)
            return result if draft is None else (draft, result)

        if len(self.preview.line) < 4096:
            self.apply_waypoint_edit(*compute())
            return
        job = self.view.worker.submit(compute)
        self.waypoint_edit = job
        self.details.configure(text="Updating waypoint…")
        self.save_button.configure(state="disabled")
        self.view.root.after(8, self.finish_waypoint_edit, job, self.surface, self.draft)

    def finish_waypoint_edit(self, job, surface, original):
        if self.waypoint_edit is not job:
            return
        if not job.done():
            self.view.root.after(8, self.finish_waypoint_edit, job, surface, original)
            return
        self.waypoint_edit = None
        self.save_button.configure(state="normal")
        if self.surface is surface and self.draft is original:
            try:
                self.apply_waypoint_edit(*job.result())
            except (OSError, ValueError, RuntimeError, MemoryError):
                self.details.configure(text="Could not update the waypoint.")

    def cancel_waypoint_edit(self):
        job = getattr(self, "waypoint_edit", None)
        if job:
            job.cancel()
            self.waypoint_edit = None
            self.save_button.configure(state="normal")

    def apply_waypoint_edit(self, draft, preview):
        if preview.issue:
            self.details.configure(text=ROUTE_MESSAGES[preview.issue])
            return
        self.move_history.append((self.draft, self.preview))
        frozen = len(preview.line) >= 2
        self.draft = replace(draft, line=preview.line if frozen else (), vertices=preview.vertices if frozen else ())
        self.loop.set(draft.loop)
        self.move_mode, self.move_index = False, None
        self.refresh(preview)
