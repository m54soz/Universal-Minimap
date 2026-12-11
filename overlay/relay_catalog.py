"""Access Relay's published drift routes, scoped to the loaded map by default."""

from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from http.client import HTTPSConnection, HTTPException
import json
from math import isfinite
from re import IGNORECASE, fullmatch, sub
from threading import Event
from time import monotonic
from urllib.parse import urlencode
from uuid import uuid4

from beamng_data import is_map_title_key, safe_level
from drift import MAX_SHARED_ROUTE_TITLE, public_editor_name, version_time
from map_cache import write_bytes
from relay_routes import ROUTE_LIMIT, decode_shared_route
from relay_upload import LINKED_TOKEN, RELAY_HOST, SYNC_TOKEN, contributor_header, contributor_name, read_upload_code, retry_delay


CATALOG = "/api/minimap-catalog/routes"
OWNED_CATALOG = "/api/minimap-catalog/owned-routes"
MAP_CATALOG = "/api/minimap-catalog/maps"
CONTRIBUTIONS = "/api/minimap-contributions/routes"
PAGE_SIZE = 24
MAX_OFFSET = 24000
BRIDGE_FORMAT = "beamng-relay-catalog"


class CatalogError(ValueError):
    def __init__(self, message, *, code="error", retry_after=None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class CatalogRoute:
    id: str
    title: str
    uploader: str
    metres: float
    pins: int
    yours: bool = False
    uploaded_at: datetime | None = None
    route_revision: int = 0
    sync_revision: int | None = None
    map_id: str = ""
    map_name: str = ""
    map_fingerprint: str | None = None


@dataclass(frozen=True)
class RouteBackdrop:
    roads: list
    terrain: list
    cache_fingerprint: str | None = None


@dataclass(frozen=True)
class PublishedVersion:
    revision: int
    title: str
    changed_at: datetime | None
    changed_by: str | None


@dataclass(frozen=True)
class PublishedHistory:
    revision: int
    versions: tuple[PublishedVersion, ...]
    next_before_revision: int | None
    current_changed_by: str | None
    current_changed_at: datetime | None


class FolderCatalog:
    """Ask the connected, signed-in Relay tab to read its own route API."""

    def __init__(self, folder, *, timeout=25):
        self.folder = folder
        self.timeout = timeout
        self.cancelled = Event()

    def fetch(self, action, query, limit):
        if self.cancelled.is_set():
            raise CatalogError("Relay search cancelled.")
        identifier = uuid4().hex
        request_data = {"format": BRIDGE_FORMAT, "version": 1, "id": identifier, "action": action, **query}
        try:
            write_bytes(self.folder / "catalog-request.json", json.dumps(request_data, separators=(",", ":")).encode("utf-8"))
        except OSError as error:
            raise CatalogError("The Relay Sync folder is unavailable on this PC.", code="sync") from error
        response = self.folder / "catalog-response.json"
        deadline = monotonic() + self.timeout
        observed = None
        while monotonic() < deadline and not self.cancelled.is_set():
            packet = None
            try:
                info = response.stat()
                signature = info.st_ino, info.st_mtime_ns, info.st_size
                if signature != observed:
                    with response.open("rb") as stream:
                        contents = stream.read(limit + 4097)
                    packet = json.loads(contents) if len(contents) <= limit + 4096 else None
                    observed = signature
            except (OSError, ValueError):
                pass  # The browser may still be replacing the response file.
            if (isinstance(packet, dict) and packet.get("format") == BRIDGE_FORMAT
                    and type(packet.get("version")) is int and packet["version"] == 1
                    and packet.get("id") == identifier and packet.get("map") == query["map"]):
                if packet.get("status") == "ok" and isinstance(packet.get("payload"), dict):
                    return packet["payload"]
                error = packet.get("error")
                if not isinstance(error, str) or not error.strip() or len(error) > 240 or not error.isprintable():
                    error = "Relay Sync could not load this route."
                raise CatalogError(error, code="sync")
            self.cancelled.wait(0.16)
        raise CatalogError("Link your Relay account to search directly, or reconnect this folder in the signed-in Relay tab.",
                           code="sync")


def request(code_path, path, query, limit, *, delete=False, body=None, contributor=None):
    maps = path == MAP_CATALOG
    try:
        code = read_upload_code(code_path)
    except (OSError, ValueError) as error:
        raise CatalogError("Link your Relay account again.", code="invite") from error
    if not code:
        raise CatalogError("Fetch an upload key in Relay account to use the shared library.", code="invite")
    linked = bool(SYNC_TOKEN.fullmatch(code) or LINKED_TOKEN.fullmatch(code))
    try:
        with closing(HTTPSConnection(RELAY_HOST, timeout=4)) as connection:
            target = f"{path}?{urlencode(query)}"
            headers = {"Authorization": f"Bearer {code}", "Accept": "application/json"}
            if contributor and not linked:
                headers["X-Relay-Contributor"] = contributor_header(contributor)
            if delete or body is not None:
                encoded = b"{}" if delete else json.dumps(body, separators=(",", ":")).encode()
                connection.request("POST", target, encoded, {**headers, "Content-Type": "application/json"})
            else:
                connection.request("GET", target, headers=headers)
            response = connection.getresponse()
            if response.status == 400 and maps and "include_origin" in query:
                raise CatalogError("This Relay catalog does not support source labels yet.", code="map-origin")
            if response.status == 401:
                message = ("Relay no longer accepts this upload key. Open Relay account." if linked
                           else "That upload code is invalid or revoked.")
                raise CatalogError(message, code="invite")
            if response.status == 403:
                if delete and linked:
                    raise CatalogError("Relay administrator access is required to remove published routes.", code="admin")
                if maps:
                    raise CatalogError("Ask the invite owner to enable Download map caches.", code="cache")
                raise CatalogError("Ask the invite owner to enable Browse drift routes.", code="browse")
            if response.status == 404:
                if maps:
                    raise CatalogError("The Relay map library is unavailable.", code="missing")
                raise CatalogError("This Relay upload is unavailable." if delete else "This Relay route or catalog is unavailable.",
                                   code="missing")
            if response.status == 409:
                raise CatalogError("The route changed. Reload its previous versions and try again.", code="conflict")
            if response.status == 429:
                raise CatalogError("Relay is limiting requests. Try again shortly.", code="limit",
                                   retry_after=retry_delay(response))
            if response.status != 200:
                raise CatalogError("The Relay map library is temporarily unavailable." if maps else
                                   "Relay route browsing is temporarily unavailable.")
            encoded = response.read(limit + 1)
    except (OSError, HTTPException) as error:
        raise CatalogError("Could not connect to Relay. Try again.") from error
    if len(encoded) > limit:
        raise CatalogError("The Relay response exceeds the preview limit.")
    try:
        payload = json.loads(encoded)
    except ValueError as error:
        raise CatalogError("Relay did not return a valid catalog response.") from error
    if not isinstance(payload, dict):
        raise CatalogError("Relay did not return a valid catalog response.")
    return payload


def route_id(value):
    return isinstance(value, str) and fullmatch(r"[a-f0-9]{32}", value) is not None


def map_label(map_id, name=None):
    title = name.strip() if isinstance(name, str) and len(name) <= 160 and name.isprintable() else ""
    if is_map_title_key(title):
        title = ""
    if not title or "_" in title or (title.casefold() == map_id.casefold() and title.islower()):
        title = sub(r"[_-]+", " ", title or map_id).strip().title()
    return sub(r"\b(?:usa|etk|uk)\b", lambda match: match[0].upper(), title, flags=IGNORECASE) or map_id


def route_summary(row, level=None):
    map_id = row.get("map_id") if isinstance(row, dict) else None
    if not isinstance(map_id, str) or not safe_level(map_id) or (level is not None and map_id != level) or not route_id(row.get("id")):
        raise CatalogError("Relay returned an invalid route for this map.")
    title, uploader = row.get("title"), row.get("uploader")
    metres, pins = row.get("metres"), row.get("pins")
    if (not isinstance(title, str) or not title.strip() or len(title) > MAX_SHARED_ROUTE_TITLE or not title.isprintable()
            or not isinstance(uploader, str) or len(uploader) > 254 or len(uploader.splitlines()) > 1
            or type(metres) not in (float, int) or not 0 <= metres <= 1e12 or not isfinite(metres)
            or type(pins) is not int or not 2 <= pins <= 128):
        raise CatalogError("Relay returned an invalid route description.")
    uploaded = None
    timestamp = row.get("uploaded_at")
    if isinstance(timestamp, str) and len(timestamp) <= 35:
        try:
            candidate = datetime.fromisoformat(timestamp)
            if candidate.tzinfo is not None:
                uploaded = candidate.astimezone()
        except (ValueError, OverflowError, OSError):
            pass
    owner = row.get("yours")
    yours = owner is True or (type(owner) is int and owner == 1)
    revision, sync_revision = row.get("route_revision", 0), row.get("sync_revision") if yours else None
    if (type(revision) is not int or not 0 <= revision < 2**53
            or (sync_revision is not None and (type(sync_revision) is not int or not 0 < sync_revision < 2**53))):
        raise CatalogError("Relay returned an invalid route revision.")
    return CatalogRoute(row["id"], title, public_editor_name(uploader) or "", metres, pins, yours, uploaded, revision, sync_revision,
                        map_id, map_label(map_id, row.get("map_name")))


def find_routes(code_path, level, name, offset=0, own=False, *, bridge=None, all_maps=False):
    if not safe_level(level) or type(offset) is not int or not 0 <= offset <= MAX_OFFSET:
        raise CatalogError("Open a map to search for its routes.")
    name = name.strip()
    if len(name) > 120 or (name and not name.isprintable()):
        raise CatalogError("Search by a route name of up to 120 characters.")
    query = {"scope": "all", "q": name, "offset": offset} if all_maps else {"map": level, "q": name, "offset": offset}
    if bridge:
        payload = bridge.fetch("search", {**query, "map": level, "own": own}, 64 * 1024)
    else:
        payload = request(code_path, OWNED_CATALOG if own else CATALOG, query, 64 * 1024)
    rows, next_offset = payload.get("routes"), payload.get("next_offset")
    matches_scope = payload.get("scope") == "all" if all_maps else payload.get("map_id") == level
    if (not matches_scope or not isinstance(rows, list) or len(rows) > PAGE_SIZE
            or (next_offset is not None and (type(next_offset) is not int or not offset < next_offset <= MAX_OFFSET))):
        raise CatalogError("Relay returned an invalid route list.")
    summaries = tuple(route_summary(row, None if all_maps else level) for row in rows)
    if own and any(not route.yours for route in summaries):
        raise CatalogError("Relay returned an invalid list of your uploads.")
    return summaries, next_offset


def preview_route(code_path, level, identifier, *, bridge=None, own=False, since_revision=0):
    if (not safe_level(level) or not route_id(identifier)
            or type(since_revision) is not int or not 0 <= since_revision < 2**53):
        raise CatalogError("Select a saved route for this map.")
    query = {"map": level}
    if since_revision:
        query["since_revision"] = since_revision
    if bridge:
        payload = bridge.fetch("preview", {**query, "route_id": identifier, "own": own}, ROUTE_LIMIT + 8192)
    else:
        payload = request(code_path, f"{CATALOG}/{identifier}/preview", query, ROUTE_LIMIT + 8192)
    if payload.get("unchanged") is True:
        if since_revision and type(payload.get("route_revision")) is int and payload["route_revision"] == since_revision:
            return None
        raise CatalogError("Relay returned an invalid route revision.")
    summary, route = decode_preview(payload, level, identifier, own=own)
    if since_revision and summary.route_revision <= since_revision:
        return None
    return summary, route


def route_backdrop(code_path, level, identifier, revision, *, bridge=None):
    if not safe_level(level) or not route_id(identifier) or not valid_revision(revision):
        raise CatalogError("Select a published route to preview its map.")
    query = {"map": level}
    if bridge:
        payload = bridge.fetch("backdrop", {**query, "route_id": identifier}, 256 * 1024)
    else:
        payload = request(code_path, f"{CATALOG}/{identifier}/backdrop", query, 256 * 1024)
    if payload.get("map_id") != level or not valid_revision(payload.get("route_revision")) or payload["route_revision"] != revision:
        raise CatalogError("This map backdrop belongs to a different route revision.")
    roads, terrain, match = payload.get("roads"), payload.get("terrain"), payload.get("match")
    if not isinstance(roads, list) or not isinstance(terrain, list) or len(roads) > 1801 or len(terrain) > 200:
        raise CatalogError("Relay returned an invalid map backdrop.")
    if match is None and not roads and not terrain:
        return None
    if match not in ("exact", "map_id"):
        raise CatalogError("Relay returned an invalid map backdrop.")

    def valid_coordinates(values, length):
        return (isinstance(values, list) and len(values) == length and
                all(type(v) in (int, float) and abs(v) <= 1e6 for v in values))

    if (any(not isinstance(road, list) or len(road) < 2 or not all(valid_coordinates(point, 2) for point in road)
            for road in roads) or sum(map(len, roads)) > 3601
            or any(not valid_coordinates(tile, 5) or tile[0] > tile[2] or tile[1] > tile[3] or not 0 <= tile[4] <= 1
                   for tile in terrain)):
        raise CatalogError("Relay returned an invalid map backdrop.")
    fingerprint = payload.get("fingerprint")
    if (type(payload.get("cache_version")) is not int or payload["cache_version"] != 1
            or not isinstance(fingerprint, str) or fullmatch(r"[a-f0-9]{64}", fingerprint) is None):
        fingerprint = None
    return RouteBackdrop(roads, [tile for tile in terrain if tile[0] < tile[2] and tile[1] < tile[3]], fingerprint)


def decode_preview(payload, level, identifier, *, own=False):
    summary = route_summary(payload.get("route"), level)
    if summary.id != identifier or (own and not summary.yours):
        raise CatalogError("Relay returned a different route.")
    try:
        preview_level, route = decode_shared_route(payload.get("package"), identifier)
    except (TypeError, ValueError) as error:
        raise CatalogError("Relay did not return usable saved route geometry.") from error
    if preview_level != level:
        raise CatalogError("This preview belongs to a different map.")
    if route.title != summary.title:
        raise CatalogError("Relay returned mismatched route names.")
    description = payload["route"]
    identity = description.get("sync_id") if summary.yours else None
    if identity is not None and (not isinstance(identity, str) or fullmatch(r"[a-f0-9]{64}", identity) is None
                                 or summary.sync_revision is None):
        raise CatalogError("Relay returned an invalid upload identity.")
    changed_at = description.get("changed_at") or description.get("updated_at")
    return (replace(summary, map_fingerprint=route.map_fingerprint),
            replace(route, relay_published_revision=summary.route_revision,
                    relay_id=identity, relay_revision=summary.sync_revision or 0,
                    changed_by=public_editor_name(description.get("changed_by")),
                    changed_at=changed_at if version_time(changed_at) else None))


def find_owned_route(code_path, level, sync_id, *, bridge=None):
    if not safe_level(level) or not isinstance(sync_id, str) or fullmatch(r"[a-f0-9]{64}", sync_id) is None:
        raise CatalogError("Select a local route for this map.")
    query = {"map": level, "sync_id": sync_id}
    if bridge:
        payload = bridge.fetch("search", {**query, "own": True}, 8192)
    else:
        payload = request(code_path, OWNED_CATALOG, query, 8192)
    rows = payload.get("routes")
    if payload.get("map_id") != level or not isinstance(rows, list) or len(rows) > 1 or payload.get("next_offset") is not None:
        raise CatalogError("Relay returned an invalid upload for this map.")
    if not rows:
        return None
    row = route_summary(rows[0], level)
    if not row.yours or row.sync_revision is None or not row.route_revision:
        raise CatalogError("Relay did not confirm the version of your upload.")
    return row


def follow_route(code_path, bridge, level, identifier, revision, *, local=False):
    def follow(transport):
        if not local:
            return preview_route(code_path, level, identifier, bridge=transport, since_revision=revision)
        owned = find_owned_route(code_path, level, identifier, bridge=transport)
        if owned is None or owned.sync_revision < revision:
            return None
        row, route = preview_route(code_path, level, owned.id, own=True, bridge=transport)
        if row.route_revision != owned.route_revision or row.sync_revision is None or row.sync_revision < revision:
            return None  # The publication changed between the lookup and the read. Try again next pass.
        return row, replace(route, relay_id=identifier, relay_revision=row.sync_revision)

    if bridge is None:
        return follow(None)
    if code_path.is_file():
        try:
            return follow(None)
        except CatalogError as error:
            if error.code not in {"invite", "browse"} or bridge.cancelled.is_set():
                raise
    return follow(bridge)


def remove_upload(code_path, level, identifier):
    if not safe_level(level) or not route_id(identifier):
        raise CatalogError("Select a published route for its map.")
    payload = request(code_path, f"{CONTRIBUTIONS}/{identifier}/delete", {"map": level}, 4096, delete=True)
    if payload.get("deleted") is not True:
        raise CatalogError("Relay did not confirm the removal.")


def valid_revision(value):
    return type(value) is int and 0 < value < 2**53


def published_history(code_path, level, identifier, before_revision=None):
    if not safe_level(level) or not route_id(identifier) or (before_revision is not None and not valid_revision(before_revision)):
        raise CatalogError("Select one of your published routes on this map.")
    query = {"map": level}
    if before_revision is not None:
        query["before_revision"] = before_revision
    payload = request(code_path, f"{CATALOG}/{identifier}/versions", query, 64 * 1024)
    revision, items, next_before = (payload.get(key) for key in ("route_revision", "versions", "next_before_revision"))
    if (payload.get("route_id") != identifier or payload.get("map_id") != level or not valid_revision(revision)
            or not isinstance(items, list) or len(items) > PAGE_SIZE):
        raise CatalogError("Relay returned invalid route history.")
    versions = []
    upper = min(before_revision, revision) if before_revision else revision
    for item in items:
        old_revision = item.get("route_revision") if isinstance(item, dict) else None
        title = item.get("title") if isinstance(item, dict) else None
        if (not valid_revision(old_revision) or old_revision >= upper or not isinstance(title, str)
                or not 1 <= len(title) <= MAX_SHARED_ROUTE_TITLE or not title.isprintable()):
            raise CatalogError("Relay returned invalid route history.")
        versions.append(PublishedVersion(old_revision, title, version_time(item.get("changed_at")),
                                         public_editor_name(item.get("changed_by"))))
        upper = old_revision
    if next_before is not None and (not versions or not valid_revision(next_before) or next_before != upper):
        raise CatalogError("Relay returned an invalid route history page.")
    return PublishedHistory(revision, tuple(versions), next_before, public_editor_name(payload.get("current_changed_by")),
                            version_time(payload.get("current_changed_at")))


def restore_published_route(code_path, level, identifier, expected, target, contributor=None):
    if not safe_level(level) or not route_id(identifier) or not valid_revision(expected) or not valid_revision(target) or target >= expected:
        raise CatalogError("Select a previous version of your published route.")
    payload = request(code_path, f"{CONTRIBUTIONS}/{identifier}/restore", {"map": level}, ROUTE_LIMIT + 8192,
                      body={"expected_revision": expected, "target_revision": target},
                      contributor=contributor_name(contributor or ""))
    row, route = decode_preview(payload, level, identifier, own=True)
    if row.route_revision <= expected:
        raise CatalogError("Relay did not confirm a new route revision.")
    return row, route


def preview_viewport(route):
    xs, ys, _, _ = zip(*route.line)
    west, east, south, north = min(xs), max(xs), min(ys), max(ys)
    extent = max(east - west, north - south)
    return ((west + east) / 2, (south + north) / 2), max(20, extent * 0.66)
