"""Browse published routes in the overlay and apply them to their own map."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import tkinter as tk

from drift import road_plan
from relay_catalog import (CatalogError, FolderCatalog, find_routes, follow_route, preview_route,
                           preview_viewport, published_history, remove_upload, restore_published_route, route_backdrop)
from tooltips import tooltip
import ui_theme as theme


class RelayRouteBrowser:
    def __init__(self, overlay):
        self.view = overlay
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="relay-catalog")
        self.visible = False
        self.level = ""
        self.query = ""
        self.rows = ()
        self.result_slots = []
        self.all_maps = False
        self.own_only = False
        self.confirm_remove = None
        self.removal_notice = ""
        self.bridge = None
        self.native_enabled = False
        self.previous_pages = []
        self.offset, self.next_offset = 0, None
        self.job, self.poll_timer = None, None
        self.follow_job, self.next_follow = None, 0.0
        self.follow_due = {}
        self.route = self.plan = self.center = self.zoom_range = None
        self.preview_row = None
        self.history = self.history_confirm = None
        self.history_first_page = True

        self.panel = tk.Frame(overlay.root, bg=theme.PANEL, padx=7, pady=5)
        head = tk.Frame(self.panel, bg=theme.PANEL)
        head.pack(fill="x")
        overlay.button(head, "‹ Back", self.close).pack(side="left")
        self.code_button = overlay.button(head, "Relay", self.open_account)
        tooltip(self.code_button, "Open Relay account and sync settings.")
        self.code_button.pack(side="right")
        self.scope_button = overlay.button(head, "All maps", self.toggle_all_maps)
        self.scope_button.pack(side="right", padx=(0, 3))
        search = tk.Frame(self.panel, bg=theme.PANEL)
        search.pack(fill="x", pady=(3, 2))
        self.name = tk.StringVar(master=overlay.root)
        self.entry = theme.entry(search, textvariable=self.name, width=1)
        overlay.button(search, "Search", self.search).pack(side="right", padx=(4, 0))
        self.label(search, "Route name").pack(side="left", padx=(0, 5))
        self.entry.pack(side="left", fill="x", expand=True, ipady=3)
        self.entry.bind("<ButtonPress-1>", self.focus_entry)
        self.entry.bind("<FocusOut>", lambda event: self.view.keys.end_text_input())
        self.entry.bind("<Return>", self.search_entered)

        results = tk.Frame(self.panel, bg=theme.BG, highlightbackground=theme.DIVIDER, highlightthickness=1)
        scroll = theme.scrollbar(results)
        scroll.pack(side="right", fill="y")
        self.results = tk.Listbox(results, height=3, width=1, bg=theme.BG, fg=theme.TEXT,
                                  selectbackground=theme.SELECTION, selectforeground=theme.TEXT,
                                  exportselection=False, borderwidth=0, highlightthickness=0,
                                  font=(theme.FONT, 9), yscrollcommand=scroll.set)
        self.results.pack(side="left", fill="x", expand=True)
        scroll.configure(command=self.results.yview)
        self.results.bind("<<ListboxSelect>>", self.select)
        self.results.bind("<MouseWheel>", self.scroll_results)

        footer = tk.Frame(self.panel, bg=theme.PANEL)
        self.next_button = overlay.button(footer, "Next ›", self.next_page)
        self.next_button.pack(side="right")
        self.back_button = overlay.button(footer, "‹ Prev", self.previous_page)
        self.back_button.pack(side="right", padx=(0, 3))
        self.status = self.label(footer, "")
        self.status.pack(side="left", fill="x", expand=True)
        actions = tk.Frame(self.panel, bg=theme.PANEL)
        self.mine = overlay.button(actions, "My uploads", self.toggle_owned)
        self.mine.pack(side="left")
        self.remove_button = overlay.button(actions, "Remove", self.remove_selected, role="danger")
        tooltip(self.remove_button, "Remove the selected route from the shared Relay library. Local saves stay on their PCs.")
        self.remove_button.configure(state="disabled")
        self.use_button = overlay.button(actions, "Use route", self.use_route, role="primary")
        self.use_button.configure(state="disabled")
        self.use_button.pack(side="right", padx=(0, 3))
        description = tk.Frame(self.panel, bg=theme.PANEL)
        self.edit_button = overlay.button(description, "Edit route", self.edit_route)
        self.details = self.label(description, "")
        self.details.configure(wraplength=245, justify="left")
        self.details.pack(side="left", fill="x", expand=True)
        description.pack(side="bottom", fill="x")
        actions.pack(side="bottom", fill="x", pady=(2, 0))
        footer.pack(side="bottom", fill="x", pady=(3, 0))
        results.pack(fill="x")
        self.history_button = overlay.button(self.panel, "Previous Route Versions ▾", self.toggle_history)
        self.history_panel = tk.Frame(self.panel, bg=theme.PANEL)
        self.history_current = self.label(self.history_panel, "")
        self.history_current.configure(wraplength=285, justify="left")
        self.history_current.pack(fill="x")
        history_rows = tk.Frame(self.history_panel, bg=theme.BG, highlightbackground=theme.DIVIDER,
                                highlightthickness=1)
        history_rows.pack(fill="x")
        history_scroll = theme.scrollbar(history_rows)
        history_scroll.pack(side="right", fill="y")
        self.history_list = tk.Listbox(history_rows, height=3, width=1, bg=theme.BG, fg=theme.TEXT,
                                       selectbackground=theme.SELECTION, exportselection=False, borderwidth=0,
                                       highlightthickness=0, font=(theme.FONT, 8), yscrollcommand=history_scroll.set)
        self.history_list.pack(side="left", fill="x", expand=True)
        history_scroll.configure(command=self.history_list.yview)
        self.history_list.bind("<<ListboxSelect>>", lambda event: self.reset_history_confirmation())
        history_actions = tk.Frame(self.history_panel, bg=theme.PANEL)
        history_actions.pack(fill="x")
        self.history_restore = overlay.button(history_actions, "Roll back", self.restore_version)
        self.history_restore.pack(side="left")
        self.history_older = overlay.button(history_actions, "Older ›", self.older_versions)
        self.history_older.pack(side="right")
        self.history_newest = overlay.button(history_actions, "Newest", self.load_history)
        self.history_newest.pack(side="right", padx=(0, 3))
        self.history_note = self.label(self.history_panel, "")
        self.history_note.configure(wraplength=285, justify="left")
        self.history_note.pack(fill="x")

    @staticmethod
    def label(parent, text):
        return tk.Label(parent, text=text, bg=theme.PANEL, fg=theme.MUTED, anchor="w",
                        font=(theme.FONT, 8))

    def open(self, level):
        if not self.online_allowed():
            return
        self.level, self.visible = level, True
        self.all_maps = False
        self.update_scope_controls()
        self.panel.pack(side="bottom", fill="x", before=self.view.canvas)
        self.name.set("")
        self.update_code_button()
        self.own_only = False
        self.mine.configure(text="My uploads", state="normal")
        self.removal_notice = ""
        self.search()

    def close(self):
        if not self.visible:
            return
        self.visible = False
        self.view.keys.end_text_input()
        self.cancel_request()
        self.clear_preview()
        self.panel.pack_forget()

    def shutdown(self):
        self.close()
        self.reset_follow()
        self.worker.shutdown(wait=False, cancel_futures=True)

    def focus_entry(self, event):
        if self.view.keys.begin_text_input():
            self.entry.focus_force()

    def search_entered(self, event):
        self.view.canvas.focus_set()
        self.view.keys.end_text_input()
        self.search()
        return "break"

    def scroll_results(self, event):
        if event.delta:
            self.results.yview_scroll(-1 if event.delta > 0 else 1, "units")
        return "break"

    def open_account(self):
        if self.job and self.job[0] in ("remove", "restore"):
            return
        self.view.open_relay_account()

    def update_code_button(self):
        self.native_enabled = False
        if self.online_allowed():
            try:
                self.native_enabled = bool(self.view.relay.connection_code())
            except (OSError, ValueError):
                pass
        self.update_remove_visibility()

    def online_allowed(self):
        return getattr(self.view, "relay_online", getattr(getattr(self.view, "relay", None), "account_only", False) is not True)

    def can_remove(self):
        return bool(self.native_enabled and self.online_allowed() and getattr(self.view, "relay_admin", False))

    def update_remove_visibility(self):
        if self.can_remove():
            if not self.remove_button.winfo_manager():
                self.remove_button.pack(side="right", before=self.use_button)
            self.set_removal(bool(self.selected_route()))
        else:
            self.set_removal(False)
            self.remove_button.pack_forget()

    def clear_preview(self):
        self.route = self.plan = self.center = self.zoom_range = None
        self.preview_row = None
        self.history_button.pack_forget()
        self.history_panel.pack_forget()
        self.history = self.history_confirm = None
        self.use_button.configure(state="disabled")
        self.edit_button.pack_forget()
        self.details.configure(text="")
        self.view.invalidate()

    @property
    def current_map_plan(self):
        return self.plan if self.preview_row and self.preview_row.map_id == self.level else None

    def search(self):
        if self.job and self.job[0] in ("remove", "restore"):
            return
        self.query = self.name.get()
        self.previous_pages.clear()
        self.load_page(0)

    def toggle_owned(self):
        if self.job and self.job[0] in ("remove", "restore"):
            return
        self.own_only = not self.own_only
        self.mine.configure(text="All routes" if self.own_only else "My uploads")
        self.search()

    def toggle_all_maps(self):
        if self.job and self.job[0] in ("remove", "restore"):
            return
        self.all_maps = not self.all_maps
        self.update_scope_controls()
        self.search()

    def update_scope_controls(self):
        self.scope_button.configure(text="Current map" if self.all_maps else "All maps")
        self.results.configure(height=5 if self.all_maps else 3)

    def load_page(self, offset):
        self.offset, self.next_offset = offset, None
        self.rows = ()
        self.result_slots.clear()
        self.results.delete(0, tk.END)
        self.clear_preview()
        self.status.configure(text="Searching Relay…")
        self.back_button.configure(state="disabled")
        self.next_button.configure(state="disabled")
        self.set_removal(False)
        self.start_request("search", find_routes, self.query, offset, self.own_only, all_maps=self.all_maps)

    def previous_page(self):
        if self.previous_pages:
            self.load_page(self.previous_pages.pop())

    def next_page(self):
        if self.next_offset is not None:
            self.previous_pages.append(self.offset)
            self.load_page(self.next_offset)

    def selected_slot(self):
        selection = self.results.curselection()
        if selection and selection[0] < len(self.result_slots):
            return self.result_slots[selection[0]]
        return None

    def selected_route(self):
        slot = self.selected_slot()
        return self.rows[slot] if slot is not None else None

    def populate_results(self):
        previous_map = None
        for slot, row in enumerate(self.rows):
            if self.all_maps and row.map_id != previous_map:
                previous_map = row.map_id
                self.results.insert(tk.END, row.map_name)
                self.results.itemconfigure(len(self.result_slots), background=theme.CONTROL, foreground=theme.MUTED,
                                           selectbackground=theme.CONTROL, selectforeground=theme.MUTED)
                self.result_slots.append(None)
            self.results.insert(tk.END, self.result_text(row, grouped=self.all_maps))
            self.result_slots.append(slot)

    def select(self, event):
        if self.job and self.job[0] in ("remove", "restore"):
            return
        row = self.selected_route()
        self.cancel_request()
        self.clear_preview()
        self.set_removal(bool(row))
        if row is None:
            self.results.selection_clear(0, tk.END)
            self.status.configure(text="Select a route to preview")
            return
        self.status.configure(text="Loading route preview…")
        if row.map_id == self.level:
            self.start_request("preview", preview_route, row.id)
        else:
            self.start_request("preview", preview_route, row.id, request_level=row.map_id)

    def set_removal(self, allowed):
        self.confirm_remove = None
        self.remove_button.configure(text="Remove", state="normal" if allowed and self.can_remove() else "disabled")

    def remove_selected(self):
        row = self.selected_route()
        if (not row or not self.can_remove()
                or (self.job and self.job[0] in ("remove", "restore"))):
            return
        if self.confirm_remove != (row.map_id, row.id):
            self.confirm_remove = row.map_id, row.id
            self.remove_button.configure(text="Confirm")
            self.details.configure(text="Remove this route from Relay? Local saves remain available.")
            return
        self.set_removal(False)
        self.mine.configure(state="disabled")
        self.back_button.configure(state="disabled")
        self.next_button.configure(state="disabled")
        self.clear_preview()
        self.status.configure(text="Removing route…")
        self.start_request("remove", remove_upload, row.id, request_level=row.map_id)

    def toggle_history(self):
        if self.job and self.job[0] in ("remove", "restore"):
            return
        if self.history_panel.winfo_manager():
            self.history_panel.pack_forget()
            return
        self.history_panel.pack(fill="x", pady=(1, 0))
        self.load_history()

    def load_history(self, before=None):
        row = self.selected_route()
        if (not self.visible or not self.native_enabled or not self.route or not row or row.map_id != self.level
                or not row.yours or (self.job and self.job[0] in ("remove", "restore"))):
            return
        self.history, self.history_confirm = None, None
        self.history_first_page = before is None
        self.history_list.delete(0, tk.END)
        self.history_current.configure(text="")
        self.history_restore.configure(state="disabled")
        self.history_older.configure(state="disabled")
        self.history_newest.configure(state="disabled")
        self.history_note.configure(text="Loading previous versions…")
        self.start_request("history", published_history, self.route.relay_origin, before)

    def older_versions(self):
        if self.history and self.history.next_before_revision is not None:
            self.load_history(self.history.next_before_revision)

    def present_history(self, history):
        if not self.history_panel.winfo_manager():
            return
        self.history, self.history_confirm = history, None
        if history.current_changed_by or history.current_changed_at:
            stamp = history.current_changed_at.strftime("%d %b %Y, %H:%M:%S") if history.current_changed_at else "Date unavailable"
            self.history_current.configure(text=f"Current · {stamp} · {history.current_changed_by or 'Unknown editor'}")
        if history.current_changed_by and self.route and self.route.relay_published_revision == history.revision:
            changed_at = history.current_changed_at.isoformat() if history.current_changed_at else self.route.changed_at
            self.route = replace(self.route, changed_by=history.current_changed_by, changed_at=changed_at)
            try:
                self.view.drift.record_published_editor(self.level, self.route)
            except (OSError, ValueError):
                pass
        self.history_newest.configure(state="normal")
        self.history_older.configure(state="normal" if history.next_before_revision else "disabled")
        self.history_list.delete(0, tk.END)
        for version in history.versions:
            stamp = version.changed_at.strftime("%d %b %Y, %H:%M:%S") if version.changed_at else "Date unavailable"
            self.history_list.insert(tk.END, f"{stamp} · {version.changed_by or 'Unknown editor'} · {version.title}")
        if history.versions:
            self.history_list.selection_set(0)
        self.reset_history_confirmation()

    def reset_history_confirmation(self):
        self.history_confirm = None
        indices = self.history_list.curselection()
        selected = self.history.versions[indices[0]] if self.history and indices else None
        self.history_restore.configure(text="Roll back" if self.history_first_page and indices == (0,) else "Restore version",
                                       state="normal" if selected else "disabled")
        self.history_note.configure(text=selected.title if selected else "No previous published versions.")

    def restore_version(self):
        indices = self.history_list.curselection()
        if not indices or not self.history or not self.route or self.job:
            return
        revision = self.history.versions[indices[0]].revision
        if self.history_confirm != revision:
            self.history_confirm = revision
            self.history_restore.configure(text="Confirm restore")
            self.history_note.configure(text="Publish this version again? The current version stays in history.")
            return
        self.history_confirm = None
        self.history_restore.configure(state="disabled")
        self.history_older.configure(state="disabled")
        self.history_newest.configure(state="disabled")
        self.mine.configure(state="disabled")
        self.next_button.configure(state="disabled")
        self.back_button.configure(state="disabled")
        self.history_note.configure(text="Restoring published version…")
        self.start_request("restore", restore_published_route, self.route.relay_origin, self.history.revision, revision,
                           self.view.drift.local_editor_name())

    def use_route(self):
        selected = self.selected_route()
        if (self.route is None or self.plan is None or not self.view.drift.allowed
                or self.level != self.view.level or not self.visible or not selected
                or selected.map_id != self.level or selected.id != self.route.relay_origin):
            return
        try:
            self.view.drift.use_shared_route(self.level, self.route, self.plan)
        except (OSError, ValueError):
            self.details.configure(text="Could not save this route to your minimap library.")

    def edit_route(self):
        selected = self.selected_route()
        if (not self.visible or not selected or not self.route
                or self.level != self.view.level or selected.id != self.route.relay_origin):
            return
        try:
            if selected.map_id == self.level:
                self.view.drift.edit_shared_route(self.level, self.route)
            else:
                self.view.open_off_map_editor(self.preview_row, route=self.route)
        except (OSError, ValueError):
            self.details.configure(text="Could not open this route for editing.")

    def start_request(self, kind, operation, *args, request_level=None, **options):
        if not self.online_allowed():
            return
        self.cancel_bridge()
        self.cancel_follow()
        if self.job is not None:
            self.job[1].cancel()
        if kind in ("search", "preview") and not self.native_enabled:
            if getattr(self.view.relay, "account_only", False):
                self.status.configure(text="Fetch an upload key in Relay account.")
                return
            self.bridge = FolderCatalog(self.view.relay.folder)
            options["bridge"] = self.bridge
            if kind == "preview":
                options["own"] = self.own_only
        future = self.worker.submit(operation, self.view.relay.code_path, request_level or self.level, *args, **options)
        self.job = kind, future
        if self.poll_timer is None:
            self.poll_timer = self.view.root.after(60, self.finish_request)

    def cancel_request(self):
        self.cancel_bridge()
        if self.job is not None:
            if self.job[0] not in ("remove", "restore"):
                self.job[1].cancel()
            self.job = None
        if self.poll_timer is not None:
            self.view.root.after_cancel(self.poll_timer)
            self.poll_timer = None

    def cancel_bridge(self):
        if self.bridge is not None:
            self.bridge.cancelled.set()
            self.bridge = None

    def cancel_follow(self):
        if self.follow_job is not None:
            _, _, _, bridge, future = self.follow_job
            if bridge:
                bridge.cancelled.set()
            future.cancel()
            self.follow_job = None

    def reset_follow(self):
        self.cancel_follow()
        self.follow_due.clear()
        self.next_follow = 0.0

    def fetch_backdrop(self, row, cancelled):
        if cancelled.is_set() or not self.online_allowed():
            return None
        if self.native_enabled or getattr(self.view.relay, "account_only", False):
            return route_backdrop(self.view.relay.code_path, row.map_id, row.id, row.route_revision)
        bridge = FolderCatalog(self.view.relay.folder, timeout=14)
        bridge.cancelled = cancelled
        # Serialize browser-folder traffic with the foreground catalog and route updates.
        future = self.worker.submit(route_backdrop, self.view.relay.code_path, row.map_id, row.id,
                                    row.route_revision, bridge=bridge)
        return future.result()

    def refresh_followed_routes(self, now):
        if not self.online_allowed():
            return
        level, drift = self.view.level, self.view.drift
        if self.follow_job is not None and self.follow_job[-1].done():
            requested_level, identifier, local_revision, _, future = self.follow_job
            self.follow_job = None
            if requested_level == level == drift.level:
                try:
                    result = future.result()
                    if result is not None:
                        row, route = result
                        drift.update_shared_route(level, route, local_revision=local_revision,
                                                  sync_revision=row.sync_revision)
                        if (self.visible and self.route and self.route.relay_origin == row.id
                                and self.route.relay_published_revision < row.route_revision):
                            self.display_preview(row, route, refresh=True)
                except CatalogError as error:
                    if error.code == "missing":
                        self.follow_due[identifier] = now + 300
                    else:
                        self.next_follow = now + 45
                except (OSError, ValueError):
                    self.next_follow = now + 45
        if not level or level != drift.level or self.job or self.follow_job or now < self.next_follow:
            return
        active = drift.saved.get(drift.active)
        preview = self.route if self.visible and self.preview_row and self.preview_row.map_id == level else None
        known, owned, priority = {}, {}, set()
        for route in (active, preview, *drift.saved.values()):
            if route is None:
                continue
            if route.relay_origin:
                key = route.relay_origin
                known[key] = max(known.get(key, 0), route.relay_published_revision)
            elif route.relay_id:
                key = route.relay_id
                owned[key] = max(owned.get(key, 0), route.relay_revision)
            else:
                continue
            if route is active or route is preview:
                priority.add(key)
        targets = {**known, **owned}
        for identifier in self.follow_due.keys() - targets.keys():
            self.follow_due.pop(identifier)
        ready = (key for key in targets if now >= self.follow_due.get(key, 0.0))
        identifier = min(ready, key=lambda key: (key not in priority, self.follow_due.get(key, 0.0)), default=None)
        if identifier is None:
            self.next_follow = now + 1
            return
        local = identifier in owned
        revision = targets[identifier]
        self.follow_due[identifier] = now + (28 if identifier in priority else 180 if local else 120)
        self.next_follow = now + 10
        bridge = None if getattr(self.view.relay, "account_only", False) else FolderCatalog(self.view.relay.folder, timeout=8)
        future = self.worker.submit(follow_route, self.view.relay.code_path, bridge, level, identifier, revision, local=local)
        self.follow_job = level, identifier, revision if local else None, bridge, future

    def finish_request(self):
        self.poll_timer = None
        if not self.visible or self.level != self.view.level or self.job is None:
            return
        kind, future = self.job
        if not future.done():
            self.poll_timer = self.view.root.after(60, self.finish_request)
            return
        self.job = None
        self.bridge = None
        self.mine.configure(state="normal")
        self.back_button.configure(state="normal" if self.previous_pages else "disabled")
        self.next_button.configure(state="normal" if self.next_offset is not None else "disabled")
        try:
            result = future.result()
        except CatalogError as error:
            if kind in ("history", "restore"):
                message = ("Only the Relay account that published this route can manage its previous versions."
                           if error.code in ("browse", "missing") else str(error))
                self.history_note.configure(text=message)
                self.history_newest.configure(state="normal")
                return
            status = {"sync": "Check Relay Sync", "invite": "Check your upload key",
                      "browse": "Browsing permission needed"}.get(error.code, "Could not load Relay routes")
            if kind == "remove":
                status = "Upload removal not confirmed"
            self.status.configure(text=status)
            self.details.configure(text=str(error))
            if kind == "remove":
                row = self.selected_route()
                if error.code == "admin":
                    self.view.update_relay_admin(False)
                self.set_removal(bool(row))
            return
        if kind == "remove":
            self.removal_notice = "Removed from Relay. Local saves remain available."
            self.load_page(self.offset)
            return
        if kind == "history":
            self.present_history(result)
            return
        first, second = result
        if kind == "search":
            self.rows, self.next_offset = first, second
            self.populate_results()
            self.next_button.configure(state="normal" if self.next_offset is not None else "disabled")
            empty = "No matching routes" if self.all_maps else "No matching routes on this map"
            self.status.configure(text="Select a route to preview" if self.rows else empty)
            if self.removal_notice:
                self.details.configure(text=self.removal_notice)
                self.removal_notice = ""
        else:
            row, route = first, second
            if kind == "restore":
                try:
                    self.view.drift.update_shared_route(self.level, route, sync_revision=row.sync_revision)
                except (OSError, ValueError):
                    self.history_note.configure(text="Published restore saved. Local refresh will retry.")
                    self.history_newest.configure(state="normal")
                    self.display_preview(row, route, refresh=True)
                    return
                self.display_preview(row, route, refresh=True)
                self.status.configure(text="Route version restored")
                self.load_history()
            else:
                self.display_preview(row, route)

    def display_preview(self, row, route, *, refresh=False):
        self.route = route
        self.preview_row = row
        self.plan = road_plan([(*p, 0) for p in route.points], route.line, vertices=route.vertices)
        if not refresh:
            self.center, self.zoom_range = preview_viewport(route)
        slot = self.selected_slot()
        if slot is not None and self.rows[slot].id == row.id and self.rows[slot] != row:
            index = self.results.curselection()[0]
            self.rows = (*self.rows[:slot], row, *self.rows[slot + 1:])
            scroll, _ = self.results.yview()
            self.results.delete(index)
            self.results.insert(index, self.result_text(row, grouped=self.all_maps))
            self.results.selection_set(index)
            self.results.yview_moveto(scroll)
        self.status.configure(text=f"{row.metres:,.0f} m · {row.pins} waypoints")
        attribution = f"Uploaded by {row.uploader}" if row.uploader else "Uploaded"
        if row.uploaded_at:
            attribution += f" · {row.uploaded_at:%d %b %Y, %H:%M}"
        current_map = row.map_id == self.level
        if not current_map:
            self.details.configure(text=f"Edit or preview on {row.map_name}. Load it to drive the route.")
        elif self.confirm_remove is None:
            self.details.configure(text=attribution if row.uploaded_at or row.uploader else "")
        self.use_button.configure(state="normal" if current_map else "disabled")
        self.edit_button.configure(text="Edit route" if route.relay_id else "Edit local copy")
        self.edit_button.pack(side="right", padx=(3, 0))
        if current_map and row.yours and self.native_enabled and not self.history_button.winfo_manager():
            self.history_button.pack(anchor="w", pady=(1, 0))
        self.view.refresh_route_preview(route, self.plan)
        self.view.invalidate()

    def zoom(self, direction):
        if self.zoom_range is not None:
            self.zoom_range = min(2_000_000, max(12, self.zoom_range * (1 / 1.35 if direction > 0 else 1.35)))

    @staticmethod
    def result_text(row, *, grouped=False):
        date = f"{row.uploaded_at:%d %b %Y}  " if row.uploaded_at else ""
        indent = "    " if grouped else ""
        return f"{indent}{date}{row.title}"
