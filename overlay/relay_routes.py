"""Portable saved-route files for Relay's authenticated drift route library."""

import json
from pathlib import Path
from urllib.parse import urlencode

from beamng_data import safe_level
from drift import read_route
from map_cache import write_bytes


RELAY_ROUTES = "https://gptrelay.tech/drift-routes"
ROUTE_LIMIT = 1024 * 1024


def relay_url(level, *, upload=False):
    return f"{RELAY_ROUTES}?{urlencode({'map': level})}" + ("#upload" if upload else "")


def encode_route(level, map_name, title, route, *, sync=False):
    if len(route.points) < 2 or len(route.line) < 2:
        raise ValueError("Save the route before exporting it to Relay.")
    payload = {
        "format": "beamng-drift-route",
        "version": 1,
        "map": {"id": level, "name": route.map_name or map_name},
        "title": route.title or title,
        "route": {
            "points": route.points, "line": route.line, "loop": route.loop,
            "gaps": route.gaps, "vertices": route.vertices,
        },
        "created_at": route.created_at,
        "updated_at": route.updated_at,
    }
    if route.map_fingerprint:
        payload["map"]["fingerprint"] = route.map_fingerprint
    if sync:
        payload.update(sync_id=route.relay_id, revision=route.relay_revision)
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > ROUTE_LIMIT:
        raise ValueError("Relay route files must be at most 1 MiB.")
    return encoded


def export_route(path: Path, level, map_name, title, route):
    write_bytes(path, encode_route(level, map_name, title, route, sync=bool(route.relay_id and route.relay_revision)))


def read_shared_route(path, remote_id):
    with path.open("rb") as source:
        encoded = source.read(ROUTE_LIMIT + 1)
    if len(encoded) > ROUTE_LIMIT:
        raise ValueError("Relay route files must be at most 1 MiB.")
    return decode_shared_route(json.loads(encoded), remote_id)


def decode_shared_route(payload, remote_id):
    if (not isinstance(payload, dict) or payload.get("format") != "beamng-drift-route"
            or type(payload.get("version")) is not int or payload["version"] != 1):
        raise ValueError("Unsupported Relay route format.")
    map_info = payload.get("map")
    level = map_info.get("id") if isinstance(map_info, dict) else None
    data = payload.get("route")
    if not isinstance(level, str) or not safe_level(level) or not isinstance(data, dict):
        raise ValueError("Invalid Relay route or map.")
    route = read_route({**data, "relay_origin": remote_id, "relay_id": None, "relay_revision": 0,
                        "map_fingerprint": map_info.get("fingerprint"), "map_name": map_info.get("name"),
                        "title": payload.get("title"),
                        "created_at": payload.get("created_at"), "updated_at": payload.get("updated_at")})
    if route is None or len(route.points) < 2 or len(route.line) < 2:
        raise ValueError("Relay route has no saved geometry.")
    return level, route
