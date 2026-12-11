"""Resolve the active BeamMP address locally to a display name."""

from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from ipaddress import ip_address
import json
import re


DIRECTORY_LIMIT = 16 * 1024 * 1024


def endpoint_key(value):
    host, separator, port = value.strip().rpartition(":")
    host = host.strip("[]").strip().rstrip(".").casefold()
    if not separator or not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535:
        return None
    try:
        host = str(ip_address(host))
    except ValueError:
        if not re.fullmatch(r"[a-z0-9.-]{1,253}", host):
            return None
    return host, int(port)


def server_label(value):
    if not isinstance(value, str):
        return ""
    value = re.sub(r"\^(?:#[a-f0-9]{6}|[a-z0-9])", "", value, flags=re.I)
    if (re.search(r"(?:\d{1,3}\.){3}\d{1,3}|\b(?:[0-9a-f]{0,4}:){2,}[0-9a-f:]+|https?://|www\.", value, re.I)
            or "@" in value or "\\" in value):
        return ""
    display = " ".join("".join(char if char.isprintable() else " " for char in value).split())
    return " ".join(display.replace("/", " · ").replace(":", " – ").split())[:80].strip()


def match_server(rows, endpoint, *, favorites=False):
    if not isinstance(rows, list):
        return ""
    labels = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("ip"), str) or (favorites and row.get("custom")):
            continue
        if endpoint_key(f"{row['ip']}:{row.get('port')}") == endpoint:
            label = server_label(row.get("strippedName") or row.get("sname"))
            if label and endpoint[0] not in label.casefold():
                labels.add(label)
    return next(iter(labels)) if len(labels) == 1 else ""


def resolve_server(profile, address):
    endpoint = endpoint_key(address)
    if not endpoint:
        return ""
    try:
        with closing(HTTPSConnection("backend.beammp.com", timeout=5)) as connection:
            connection.request("GET", "/servers-info", headers={"Accept": "application/json", "User-Agent": "Universal Minimap"})
            response = connection.getresponse()
            if response.status == 200:
                raw = response.read(DIRECTORY_LIMIT + 1)
                label = match_server(json.loads(raw), endpoint) if len(raw) <= DIRECTORY_LIMIT else ""
                if label:
                    return label
    except (OSError, HTTPException, ValueError):
        pass
    try:
        with (profile / "settings" / "BeamMP" / "favorites.json").open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        return match_server(json.loads(raw), endpoint, favorites=True) if len(raw) <= 1024 * 1024 else ""
    except (OSError, ValueError):
        return ""
