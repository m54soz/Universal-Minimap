"""A disk cache tied to the source level files, with atomic replacement."""

import gzip
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import zlib


FORMAT = 2
MAX_BYTES = 96 * 1024 * 1024
PORTABLE_FORMAT = "beamng-minimap-cache"
PORTABLE_VERSION = 1
PORTABLE_LIMIT = 16 * 1024 * 1024


def map_fingerprint(archive, level):
    prefix = f"levels/{level}/"
    names = sorted(name for name in archive.names(prefix)
                   if name.endswith(("/items.level.json", ".ter", "/info.json", "/main.level.json")))
    if not names:
        raise ValueError("This map has no shareable source files.")
    fingerprints = []
    for name in names:
        digest = hashlib.sha256()
        with archive.open(name) as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        fingerprints.append((name[len(prefix):], digest.hexdigest()))
    return hashlib.sha256(json.dumps(fingerprints, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def portable_path(folder, level, fingerprint):
    level_key = hashlib.sha256(level.encode("utf-8")).hexdigest()[:20]
    return folder / f"v{PORTABLE_VERSION}-{level_key}-{fingerprint}.relay-map.json"


def finite(value):
    return type(value) in (int, float) and abs(value) <= 1e6


def numbers(values, length):
    return isinstance(values, list) and len(values) == length and all(finite(v) for v in values)


def validate_layers(data):
    if not isinstance(data, dict) or set(data) != {"roads", "points", "terrain"}:
        raise ValueError("Invalid map layers.")
    roads, points, terrain = (data[key] for key in ("roads", "points", "terrain"))
    if not all(isinstance(layer, list) for layer in (roads, points, terrain)) or not (roads or terrain):
        raise ValueError("No minimap geometry was included.")
    for entry in roads:
        if not isinstance(entry, list) or len(entry) != 2:
            raise ValueError("Invalid road data.")
        nodes, grip = entry
        if (not finite(grip) or not 0 < grip <= 1 or not isinstance(nodes, list) or len(nodes) < 2
                or not all(numbers(node, 4) for node in nodes)):
            raise ValueError("Invalid road data.")
    for point in points:
        if (not isinstance(point, list) or len(point) != 3 or not all(finite(v) for v in point[:2])
                or not isinstance(point[2], str) or len(point[2]) > 200 or not point[2].isprintable()):
            raise ValueError("Invalid point of interest.")
    for tile in terrain:
        if not isinstance(tile, list) or len(tile) != 4:
            raise ValueError("Invalid map terrain.")
        bounds, count, heights, water = tile
        if (not numbers(bounds, 4) or not bounds[0] < bounds[2] or not bounds[1] < bounds[3]
                or type(count) is not int or not 2 <= count <= 129 or not isinstance(heights, list)
                or len(heights) != count**2 or not all(v is None or finite(v) for v in heights)
                or (water is not None and not finite(water))):
            raise ValueError("Invalid map terrain.")


def read_portable(path, level, fingerprint):
    with path.open("rb") as source:
        encoded = source.read(PORTABLE_LIMIT + 1)
    return decode_portable(encoded, level, fingerprint)


def decode_portable(encoded, level, fingerprint):
    if len(encoded) > PORTABLE_LIMIT:
        raise ValueError("The shared map cache is too large.")
    package = json.loads(encoded)
    if (not isinstance(package, dict) or package.get("format") != PORTABLE_FORMAT
            or type(package.get("version")) is not int or package["version"] != PORTABLE_VERSION):
        raise ValueError("Unsupported shared map cache format.")
    map_info = package.get("map")
    if (not isinstance(map_info, dict) or map_info.get("id") != level
            or map_info.get("fingerprint") != fingerprint):
        raise ValueError("The shared cache belongs to a different map or map version.")
    name = map_info.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 160 or not name.isprintable():
        raise ValueError("Invalid map name.")
    data = package.get("data")
    validate_layers(data)
    return {"name": name, **data, "runtime_roads": False}


def encode_portable(level, fingerprint, data, *, limit=PORTABLE_LIMIT, origin=None):
    if data.get("runtime_roads") or not (data["roads"] or data["terrain"]):
        raise ValueError("Only cached geometry from installed map files can be shared.")
    name = data.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 160 or not name.isprintable():
        raise ValueError("A saved map needs a valid name.")
    package = {
        "format": PORTABLE_FORMAT,
        "version": PORTABLE_VERSION,
        "map": {"id": level, "name": name, "fingerprint": fingerprint},
        "data": {key: data[key] for key in ("roads", "points", "terrain")},
    }
    if origin is not None:
        package["origin"] = origin
    encoded = json.dumps(package, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > limit:
        raise ValueError("This map cache is larger than the portable file limit.")
    return encoded


def write_portable(path, level, fingerprint, data, *, limit=PORTABLE_LIMIT):
    write_bytes(path, encode_portable(level, fingerprint, data, limit=limit))


def write_bytes(path, encoded):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as out:
            temporary = Path(out.name)
            out.write(encoded)
        os.replace(temporary, path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def cache_key(folder, level, archive):
    source = archive.path.resolve()
    token = hashlib.sha256(f"{source}\0{level}".encode("utf-8")).hexdigest()[:32]
    if archive.zip:
        stat = source.stat()
        changes = (stat.st_size, stat.st_mtime_ns)
    else:
        root = source / "levels" / level
        files = list((root / "main").rglob("items.level.json")) + list(root.rglob("*.ter"))
        changes = []
        for path in sorted(files):
            stat = path.stat()
            changes.append((path.relative_to(source).as_posix(), stat.st_size, stat.st_mtime_ns))
    signature = hashlib.sha256(json.dumps([FORMAT, changes]).encode("utf-8")).hexdigest()
    return folder / (token + ".json.gz"), signature


def read_cache(path, signature):
    try:
        raw = bytearray()
        with gzip.open(path, "rb") as source:
            # Reading the whole limit at once can reserve tens of MiB even
            # for a small cache while BeamNG is using most of the available RAM.
            while len(raw) <= MAX_BYTES:
                block = source.read1(min(64 * 1024, MAX_BYTES + 1 - len(raw)))
                if not block:
                    break
                raw.extend(block)
        if len(raw) > MAX_BYTES:
            return None
        item = json.loads(raw)
        if not isinstance(item, dict) or item.get("signature") != signature:
            return None
        data = item.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("name"), str):
            return None
        keys = ("name", "roads", "points", "terrain", "runtime_roads")
        if (all(isinstance(data.get(key), list) for key in ("roads", "points", "terrain"))
                and (data["roads"] or data["terrain"]) and isinstance(data.get("runtime_roads"), bool)):
            return {key: data[key] for key in keys}
    except (OSError, ValueError, EOFError, zlib.error):
        pass
    return None


def write_cache(path, signature, data):
    raw = json.dumps({"signature": signature, "data": data}, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_BYTES:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as out:
            temporary = Path(out.name)
            with gzip.GzipFile(fileobj=out, mode="wb", compresslevel=3) as compressed:
                compressed.write(raw)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
