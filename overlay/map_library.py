"""Discover and prepare road maps for the route editor, independently of BeamNG."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, replace
from hashlib import sha256
import json
from queue import Empty, SimpleQueue
from re import fullmatch
from threading import Event
import tkinter as tk
from zipfile import BadZipFile

from beammp_servers import server_label
from beamng_data import (STOCK_LEVELS, LevelData, has_route_roads, installed_levels, level_archive, load_level,
                         map_display_name, safe_level, stock_archive)
from drift import RoadGraph
from map_cache import PORTABLE_LIMIT, PORTABLE_VERSION, decode_portable, map_fingerprint, write_bytes
from relay_catalog import MAP_CATALOG, MAX_OFFSET, PAGE_SIZE, CatalogError, FolderCatalog, map_label, request
from relay_maps import RELAY_MAP_LIMIT, cache_fingerprint
from relay_upload import MapCacheRateLimit, download_map_cache
from tooltips import tooltip
import ui_theme as theme


@dataclass(frozen=True)
class LibraryMap:
    map_id: str
    map_name: str
    map_fingerprint: str
    relay: bool = False
    cached: bool = False
    installed: bool = False
    origin: str = ""
    server: str = ""

    @property
    def key(self):
        return self.map_id, self.map_fingerprint

    @property
    def modded(self):
        return self.origin in {"beammp", "local"} or (not self.origin and self.map_id.casefold() not in STOCK_LEVELS)


def valid_fingerprint(value):
    return isinstance(value, str) and fullmatch(r"[a-f0-9]{64}", value) is not None


def read_origin(map_id, payload, *, cached=False):
    kind = payload.get("kind") if isinstance(payload, dict) else None
    label = server_label(payload.get("server")) if kind == "beammp" else ""
    if kind == "beammp" and label:
        return "beammp", label
    if kind == "stock" or map_id.casefold() in STOCK_LEVELS:
        return "stock", ""
    return ("local", "") if cached else ("", "")


def map_page(payload, offset):
    rows, next_offset = payload.get("maps"), payload.get("next_offset")
    if (not isinstance(rows, list) or len(rows) > PAGE_SIZE or "next_offset" not in payload
            or (next_offset is not None and (type(next_offset) is not int or not offset < next_offset <= MAX_OFFSET))):
        raise CatalogError("Relay returned an invalid map list.")
    entries = []
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("map_id"), str) or not safe_level(row["map_id"])
                or not valid_fingerprint(row.get("fingerprint")) or type(row.get("cache_version")) is not int
                or row["cache_version"] != PORTABLE_VERSION or type(row.get("usable_roads")) is not bool):
            raise CatalogError("Relay returned an invalid map entry.")
        if row["usable_roads"]:
            level = row["map_id"]
            kind, label = read_origin(level, row.get("origin"))
            if kind:
                entries.append(LibraryMap(level, map_label(level, row.get("map_name")), row["fingerprint"], relay=True,
                                          origin=kind, server=label))
    return entries, next_offset


def folder_cache_bytes(payload):
    raw, expected = payload.get("raw"), payload.get("bytes")
    if not isinstance(raw, str) or type(expected) is not int or not 0 < expected <= RELAY_MAP_LIMIT:
        raise CatalogError("Relay returned invalid map data.")
    encoded = raw.encode("utf-8")
    if len(encoded) != expected or sha256(encoded).hexdigest() != payload.get("sha256"):
        raise CatalogError("Relay returned an invalid map checksum.")
    return encoded


def read_library_cache(path, fingerprint, level=None):
    with path.open("rb") as stream:
        encoded = stream.read(PORTABLE_LIMIT + 1)
    if len(encoded) > PORTABLE_LIMIT:
        raise ValueError("The prepared map is too large.")
    if level is None:
        package = json.loads(encoded)
        info = package.get("map") if isinstance(package, dict) else None
        level = info.get("id") if isinstance(info, dict) else None
        if not isinstance(level, str) or not safe_level(level):
            raise ValueError("The prepared map has no valid map ID.")
    data = decode_portable(encoded, level, fingerprint)
    if not has_route_roads(data["roads"]):
        raise ValueError("This map has no usable road data.")
    return level, data


class LibraryData:
    def __init__(self, relay, catalog_worker, shared_folder):
        self.relay = relay
        self.catalog_worker = catalog_worker
        self.shared_folder = shared_folder

    def folder_fetch(self, action, query, limit, cancelled):
        bridge = FolderCatalog(self.relay.folder, timeout=10)
        bridge.cancelled = cancelled
        return self.catalog_worker.submit(bridge.fetch, action, query, limit).result()

    def remote_page(self, code, offset, cancelled):
        if not code and getattr(self.relay, "account_only", False):
            return (), None
        query = {"offset": offset, "include_origin": 1 if code else True}
        while not cancelled.is_set():
            try:
                payload = (request(self.relay.code_path, MAP_CATALOG, query, 32 * 1024) if code else
                           self.folder_fetch("maps", {**query, "map": "map-library"}, 32 * 1024, cancelled))
                return map_page(payload, offset)
            except CatalogError as error:
                if error.code == "map-origin" and "include_origin" in query:
                    query = {"offset": offset}
                    continue
                if error.code != "limit" or not error.retry_after:
                    raise
                cancelled.wait(error.retry_after)
        return (), None

    def cache_path(self, entry):
        return self.relay.inbox / f"map-{entry.map_fingerprint}.relay-map.json"

    def cache_origin_path(self, fingerprint):
        return self.relay.inbox / f"map-{fingerprint}.relay-map-origin.json"

    def remember_origin(self, entry):
        if entry.origin not in {"stock", "beammp"}:
            return
        path = self.cache_origin_path(entry.map_fingerprint)
        payload = {"map_id": entry.map_id, "kind": entry.origin, "server": entry.server}
        try:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if not path.is_file() or path.read_bytes() != raw:
                write_bytes(path, raw)
        except OSError:
            pass  # The cached road data still works without its display label.

    def cached_maps(self, cancelled):
        for path in self.relay.inbox.glob("map-*.relay-map.json"):
            if cancelled.is_set():
                return
            fingerprint = path.name.removeprefix("map-").removesuffix(".relay-map.json")
            if valid_fingerprint(fingerprint):
                try:
                    level, data = read_library_cache(path, fingerprint)
                    try:
                        with self.cache_origin_path(fingerprint).open("rb") as stream:
                            source = json.loads(stream.read(2049))
                    except (OSError, ValueError):
                        source = None
                    if not isinstance(source, dict) or source.get("map_id") != level:
                        source = None
                    kind, label = read_origin(level, source, cached=True)
                    yield LibraryMap(level, map_label(level, data["name"]), fingerprint, cached=True,
                                     origin=kind, server=label)
                except (OSError, ValueError):
                    continue

    def cache(self, entry, code, cancelled):
        path = self.cache_path(entry)
        try:
            data = read_library_cache(path, entry.map_fingerprint, entry.map_id)[1]
            self.remember_origin(entry)
            return data
        except (OSError, ValueError):
            if not entry.relay:
                raise
        while not cancelled.is_set():
            if getattr(self.relay, "account_only", False) and (not code or code != self.relay.connection_code()):
                raise CatalogError("Go online and fetch an upload key to download from Relay.")
            try:
                if code:
                    raw = download_map_cache(code, entry.map_id, entry.map_fingerprint, RELAY_MAP_LIMIT)
                    if raw is None:
                        raise CatalogError("This prepared map is unavailable. Refresh the library and check your Relay account.")
                else:
                    query = {"map": entry.map_id, "fingerprint": entry.map_fingerprint, "cache_version": PORTABLE_VERSION}
                    raw = folder_cache_bytes(self.folder_fetch("map-cache", query, 6 * RELAY_MAP_LIMIT, cancelled))
                if cancelled.is_set():
                    return None
                data = decode_portable(raw, entry.map_id, entry.map_fingerprint)
                if not has_route_roads(data["roads"]):
                    raise CatalogError("This prepared map has no usable road data.")
                write_bytes(path, raw)
                self.remember_origin(entry)
                return data
            except MapCacheRateLimit as error:
                cancelled.wait(error.retry_after)
        return None

    def installed_maps(self, cancelled, known):
        game, profile = self.relay.game, self.relay.profile
        for level in dict.fromkeys(installed_levels(game, profile)):
            if cancelled.is_set():
                return
            try:
                archive = level_archive(game, profile, level)
                if archive is None:
                    continue
                with closing(archive):
                    fingerprint = map_fingerprint(archive, level)
                    name = map_display_name(archive, level)
                    kind = "stock" if stock_archive(game, level, archive) else "local"
                if (level, fingerprint) not in known:
                    data = self.installed_data(level, road_inventory=True)
                    if not has_route_roads(data.roads):
                        continue
                    name = name or data.name
                yield LibraryMap(level, map_label(level, name), fingerprint, installed=True, origin=kind)
            except (BadZipFile, OSError, ValueError, KeyError):
                continue

    def installed_data(self, level, *, road_inventory=False):
        return load_level(self.relay.game, self.relay.profile, level, self.relay.maps, self.shared_folder,
                          self.relay.inbox, road_inventory=road_inventory)

    def prepare_editor(self, entry, cancelled):
        if entry.cached or entry.relay:
            try:
                try:
                    data = read_library_cache(self.cache_path(entry), entry.map_fingerprint, entry.map_id)[1]
                except (OSError, ValueError):
                    code = self.relay.connection_code() if entry.relay else None
                    data = self.cache(entry, code, cancelled)
                if data:
                    data["name"] = map_label(entry.map_id, data["name"])
                    return self.editor_layers(LevelData(**data), cancelled)
                return None
            except (OSError, ValueError):
                if not entry.installed:
                    raise
        if cancelled.is_set():
            return None
        game, profile = self.relay.game, self.relay.profile
        if cache_fingerprint(game, profile, entry.map_id) != entry.map_fingerprint:
            raise ValueError("The installed map changed. Refresh the library before editing.")
        data = self.installed_data(entry.map_id)
        if not has_route_roads(data.roads) or cache_fingerprint(game, profile, entry.map_id) != entry.map_fingerprint:
            raise ValueError("Usable roads are unavailable for this map version. Refresh the library.")
        return self.editor_layers(data, cancelled)

    @staticmethod
    def editor_layers(data, cancelled):
        from render import MapLayers

        if cancelled.is_set():
            return None
        graph = RoadGraph(data.roads, data.runtime_roads)
        if not graph.segments:
            raise CatalogError("This map version has no usable roads.")
        return (MapLayers(data), graph) if not cancelled.is_set() else None


class MapLibrary:
    def __init__(self, view):
        self.view = view
        self.data = LibraryData(view.relay, view.catalog.worker, view.args.shared_maps)
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="map-library")
        self.updates = SimpleQueue()
        self.entries = {}
        self.job = self.cancelled = self.surface = None
        self.timer = None
        self.message = ""
        self.visible = []
        self.list_entries = {}
        self.refresh_pending = False

    def attach(self, surface):
        self.surface = surface
        frame = tk.Frame(surface.window, bg=theme.SURFACE, padx=18, pady=12)
        frame.pack(fill="both", expand=True)
        actions = tk.Frame(frame, bg=theme.SURFACE)
        actions.pack(fill="x", pady=(0, 8))
        self.refresh_button = self.view.button(actions, "Refresh", lambda: self.start("refresh"))
        self.refresh_button.pack(side="left")
        self.fetch_button = self.view.button(actions, "Fetch all maps", lambda: self.start("fetch"))
        tooltip(self.fetch_button, "Download the maps available in the shared Relay library. Requires an upload key.")
        self.fetch_button.pack(side="left", padx=5)
        self.cancel_button = self.view.button(actions, "Cancel", self.cancel)
        self.cancel_button.pack(side="left")
        self.new_button = self.view.button(actions, "New route", self.new_route, role="primary")
        self.new_button.pack(side="right")
        self.code_button = self.view.button(actions, "Relay account", self.view.open_relay_account)
        self.code_button.pack(side="right", padx=5)
        self.status = tk.Label(frame, text=self.message, bg=theme.SURFACE, fg=theme.MUTED, anchor="w",
                               font=(theme.FONT, 10))
        self.status.pack(side="bottom", fill="x", pady=(8, 0))
        rows = tk.Frame(frame, bg=theme.BG, highlightbackground=theme.DIVIDER, highlightthickness=1)
        rows.pack(fill="both", expand=True)
        scroll = theme.scrollbar(rows)
        scroll.pack(side="right", fill="y")
        self.list = tk.Listbox(rows, bg=theme.BG, fg=theme.TEXT, selectbackground=theme.SELECTION,
                               selectforeground=theme.TEXT, highlightthickness=0, borderwidth=0,
                               font=(theme.FONT, 11), exportselection=False,
                               yscrollcommand=scroll.set)
        self.list.pack(side="left", fill="both", expand=True)
        scroll.configure(command=self.list.yview)
        self.list.bind("<<ListboxSelect>>", lambda event: self.buttons())
        self.list.bind("<Double-Button-1>", lambda event: self.new_route())
        self.list.bind("<Return>", lambda event: self.new_route())
        self.refresh_list()
        if not self.job and not self.message:
            self.start("refresh")
        self.poll()

    def detach(self):
        if self.timer is not None:
            self.view.root.after_cancel(self.timer)
            self.timer = None
        self.surface = None
        if self.job and self.job[0] == "open":
            self.cancel()

    def shutdown(self):
        self.detach()
        self.cancel()
        self.worker.shutdown(wait=False, cancel_futures=True)

    def cancel(self):
        if self.cancelled:
            self.cancelled.set()

    def online_allowed(self):
        return getattr(self.view, "relay_online", True)

    def access_changed(self):
        self.cancel()
        if not self.online_allowed():
            self.entries = {entry.key: replace(entry, relay=False) for entry in self.entries.values()
                            if entry.installed or entry.cached}
        self.message = ""
        self.refresh_pending = False
        if self.surface:
            self.refresh_list()
            if self.job:
                self.refresh_pending = True
            else:
                self.start("refresh")

    def buttons(self):
        busy = self.job is not None
        for button in (self.refresh_button, self.code_button):
            button.configure(state="disabled" if busy else "normal")
        self.fetch_button.configure(state="normal" if self.online_allowed() and not busy else "disabled")
        self.cancel_button.configure(state="normal" if busy else "disabled")
        self.new_button.configure(state="normal" if not busy and self.selected_entry() else "disabled")

    def selected_entry(self):
        selected = self.list.curselection()
        return self.list_entries.get(selected[0]) if selected else None

    def refresh_list(self):
        selection = self.selected_entry()
        selected = selection.key if selection else None
        anchored = self.list.yview()[0]
        self.visible = sorted(self.entries.values(), key=lambda entry: (entry.modded, entry.map_name.casefold(), entry.key))
        self.list_entries.clear()
        self.list.delete(0, tk.END)
        names = {}
        for entry in self.visible:
            names[entry.map_name] = names.get(entry.map_name, 0) + 1
        previous_group = None
        for entry in self.visible:
            if previous_group != entry.modded:
                index = self.list.size()
                self.list.insert(tk.END, "Modded maps" if entry.modded else "Stock maps")
                self.list.itemconfigure(index, fg=theme.ACCENT, bg=theme.PANEL)
                previous_group = entry.modded
            index = self.list.size()
            self.list_entries[index] = entry
            source = ("Downloaded" if entry.cached else "On this PC" if entry.installed else "Relay · download available")
            if entry.server:
                source = f"{source} · BeamMP server {entry.server}"
            elif entry.modded:
                source = "Local only"
            name = (f"{entry.map_name} ({entry.map_id}, {entry.map_fingerprint[:8]})"
                    if names[entry.map_name] > 1 else entry.map_name)
            self.list.insert(tk.END, f"  {name}    ·    {source}")
            if selected == entry.key:
                self.list.selection_set(index)
        self.list.yview_moveto(anchored)
        self.buttons()

    def new_route(self):
        entry = self.selected_entry()
        if entry:
            self.start("open", entry)

    def start(self, action, entry=None):
        if self.job or (action == "fetch" and not self.online_allowed()):
            return
        self.cancelled = Event()
        work, args = ((self.data.prepare_editor, (entry,)) if entry else
                      (self.discover, (action == "fetch",)))
        self.message = f"Preparing {entry.map_name}…" if entry else "Checking for prepared maps…"
        self.status.configure(text=self.message)
        self.job = action, entry, self.worker.submit(work, *args, self.cancelled)
        self.buttons()

    def discover(self, fetch_all, cancelled):
        self.updates.put(("begin", None))
        known = set()
        for entry in self.data.cached_maps(cancelled):
            known.add(entry.key)
            self.updates.put(("map", entry))
        note = ""
        remote = {}
        code = None
        if self.online_allowed():
            try:
                code = self.view.relay.connection_code()
                offset = 0
                while offset is not None and not cancelled.is_set():
                    entries, offset = self.data.remote_page(code, offset, cancelled)
                    for entry in entries:
                        if entry.key not in remote:
                            remote[entry.key] = entry
                            self.updates.put(("map", entry))
                            if entry.key in known:
                                self.data.remember_origin(entry)
            except (OSError, ValueError) as error:
                note = str(error) if isinstance(error, CatalogError) else "Could not read the Relay map library."
        else:
            note = "Offline mode" if self.view.relay.offline else "Fetch an upload key to browse Relay"
        if fetch_all and not cancelled.is_set():
            present = sum(key in known for key in remote)
            failed = 0
            for index, entry in enumerate(remote.values(), 1):
                if cancelled.is_set():
                    break
                if entry.key in known:
                    continue
                self.updates.put(("status", f"Fetching {index}/{len(remote)} · {entry.map_name}"))
                try:
                    if self.data.cache(entry, code, cancelled) is not None:
                        known.add(entry.key)
                        present += 1
                        self.updates.put(("map", replace(entry, cached=True)))
                except (OSError, ValueError):
                    failed += 1
            if remote and not cancelled.is_set():
                report = f"{present}/{len(remote)} Relay maps ready on this PC"
                note = " · ".join(filter(None, (report, f"{failed} unavailable" if failed else "", note)))
        if not cancelled.is_set():
            self.updates.put(("status", "Checking installed BeamNG maps…"))
            for entry in self.data.installed_maps(cancelled, known):
                self.updates.put(("map", entry))
        return note

    def poll(self):
        changed = False
        while True:
            try:
                kind, value = self.updates.get_nowait()
            except Empty:
                break
            if kind == "begin":
                # Keep the last usable list until a refreshed scan has a replacement.
                self.discovered = set()
            elif kind == "map":
                if value.relay and not self.online_allowed():
                    if not (value.cached or value.installed):
                        continue
                    value = replace(value, relay=False)
                previous = self.entries.get(value.key) if value.key in self.discovered else None
                self.discovered.add(value.key)
                self.entries[value.key] = (replace(value, relay=value.relay or previous.relay,
                                                   cached=value.cached or previous.cached,
                                                   installed=value.installed or previous.installed,
                                                   origin=("beammp" if value.server or previous.server else
                                                           "stock" if previous.relay and previous.origin == "stock"
                                                           else value.origin),
                                                   server=value.server or previous.server)
                                           if previous else value)
                changed = True
            elif kind == "status":
                self.message = value
        if self.job and self.job[2].done():
            (action, entry, future), self.job = self.job, None
            try:
                result = future.result()
                if self.cancelled.is_set():
                    self.message = "Cancelled. Completed downloads are still available."
                elif action == "open":
                    if result:
                        self.message = f"{len({item.map_id for item in self.entries.values()})} maps with roads"
                        self.view.start_library_route(entry, *result)
                        return
                    self.message = "Usable road data is unavailable for this map."
                else:
                    self.entries = {key: self.entries[key] for key in self.discovered}
                    changed = True
                    count = len({item.map_id for item in self.entries.values()})
                    self.message = " · ".join(filter(None, (f"{count} maps with roads", result)))
            except (OSError, ValueError, RuntimeError) as error:
                self.message = str(error) if isinstance(error, ValueError) else "Could not prepare the selected map."
            if self.refresh_pending:
                self.refresh_pending = False
                self.start("refresh")
        if changed:
            self.refresh_list()
        else:
            self.buttons()
        self.status.configure(text=self.message)
        self.timer = self.view.root.after(120, self.poll)
