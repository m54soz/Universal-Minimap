"""A disk cache tied to the source level files, with atomic replacement."""

from collections import OrderedDict
import ctypes
from functools import lru_cache
import gzip
import hashlib
from io import BytesIO
from itertools import chain
import json
import os
from pathlib import Path
from re import fullmatch
from struct import pack
import sys
from tempfile import NamedTemporaryFile
import zlib
from zipfile import BadZipFile, ZIP_STORED, ZipFile


FORMAT = 2
MAX_BYTES = 96 * 1024 * 1024
PORTABLE_FORMAT = "beamng-minimap-cache"
PORTABLE_VERSION = 1
PORTABLE_LIMIT = 16 * 1024 * 1024
RASTER_FILE_LIMIT = 12 * 1024 * 1024
RASTER_STORAGE_LIMIT = 48 * 1024 * 1024
DRIVING_TILE_FILE_LIMIT = 1024 * 1024
DRIVING_TILE_STORAGE_LIMIT = 64 * 1024 * 1024
DRIVING_TILE_PACK_LIMIT = 6 * 1024 * 1024
DRIVING_TILE_PACK_MEMBERS = 512
# Change the identifier when the whole-map renderer changes its pixels or projection.
RASTER_MAGIC = b"UMMATLS1"
RASTER_XPRESS_MAGIC = b"UMMXPRS1"
# Match only tiles made with the same sampling, colors, and projection.
DRIVING_TILE_VERSION = b"UMMTILE1"
SHARED_DENSITY_TILE_VERSION = b"UMMTILE2"
DRIVING_TILE_XPRESS = b"UMMTILX1"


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


def read_cache(path, signature, *, identify_raster=False):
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
            result = {key: data[key] for key in keys}
            if identify_raster:
                result["raster_digest"] = hashlib.sha256(raw).digest()
            return result
    except (OSError, ValueError, EOFError, zlib.error):
        pass
    return None


def write_cache(path, signature, data, *, identify_raster=False):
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
    return hashlib.sha256(raw).digest() if identify_raster else None


def raster_cache_path(geometry_path):
    return geometry_path.parent / "rendered" / (geometry_path.name.removesuffix(".json.gz") + ".atlas")


@lru_cache(maxsize=2)
def xpress_api(operation):
    if sys.platform != "win32":
        return None
    try:
        cabinet = ctypes.WinDLL("cabinet.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
        create = getattr(cabinet, f"Create{operation}or")
        call = getattr(cabinet, operation)
        close = getattr(cabinet, f"Close{operation}or")
    except (AttributeError, OSError):
        return None
    pointer = ctypes.c_void_p
    count = ctypes.c_size_t
    create.argtypes = ctypes.c_uint32, pointer, ctypes.POINTER(pointer)
    call.argtypes = pointer, pointer, count, pointer, count, ctypes.POINTER(count)
    close.argtypes = (pointer,)
    create.restype = call.restype = close.restype = ctypes.c_int
    return create, call, close


def xpress_buffer(operation, data, capacity):
    api = xpress_api(operation)
    if api is None:
        return None
    create, call, close = api
    handle = ctypes.c_void_p()
    if not create(4, None, ctypes.byref(handle)):  # COMPRESS_ALGORITHM_XPRESS_HUFF
        return None
    try:
        output = ctypes.create_string_buffer(capacity)
        count = ctypes.c_size_t()
        if call(handle, data, len(data), output, capacity, ctypes.byref(count)):
            return output[:count.value]
    finally:
        close(handle)
    return None


def checked_xpress_pixels(encoded, checksum, expected):
    if zlib.crc32(encoded).to_bytes(4, "little") != checksum:
        return None
    pixels = xpress_buffer("Decompress", encoded, expected)
    return pixels if pixels is not None and len(pixels) == expected else None


def read_raster(path, digest, size):
    try:
        with path.open("rb") as stream:
            magic = stream.read(len(RASTER_MAGIC))
            if magic not in (RASTER_MAGIC, RASTER_XPRESS_MAGIC) or stream.read(len(digest)) != digest:
                return None
            checksum = stream.read(4) if magic == RASTER_XPRESS_MAGIC else None
            encoded = stream.read(RASTER_FILE_LIMIT + 1)
        if len(encoded) <= RASTER_FILE_LIMIT:
            expected = size[0] * size[1] * 4
            if checksum is not None:
                return checked_xpress_pixels(encoded, checksum, expected)
            codec = zlib.decompressobj()
            pixels = codec.decompress(encoded, expected + 1)
            if len(pixels) == expected and codec.eof and not codec.unused_data:
                return pixels
    except (OSError, ValueError, zlib.error, MemoryError):
        pass
    return None


def write_raster(path, digest, pixels):
    try:
        encoded = xpress_buffer("Compress", pixels, RASTER_FILE_LIMIT)
    except MemoryError:
        encoded = None
    if encoded is None:
        encoded = zlib.compress(pixels, level=1)
        if len(encoded) > RASTER_FILE_LIMIT:
            return
        contents = RASTER_MAGIC + digest + encoded
    else:
        contents = RASTER_XPRESS_MAGIC + digest + zlib.crc32(encoded).to_bytes(4, "little") + encoded
    write_bytes(path, contents)
    prune_rendered_files(path.parent.glob("*.atlas"), RASTER_STORAGE_LIMIT, keep=path)


def driving_tile_path(geometry_path, digest, density, scale, spacing, column, row, *, widths=None, samples=2):
    if widths is None:
        version = DRIVING_TILE_VERSION
        grid = (float(density).hex(), float(scale).hex(), float(spacing).hex(), column, row)
    else:
        version = SHARED_DENSITY_TILE_VERSION
        grid = (float(density).hex(), float(spacing).hex(), *widths, column, row)
    if samples != 2:
        version += f"-native-samples-{samples}".encode("ascii")
    token = hashlib.sha256(version + digest + repr(grid).encode("ascii")).hexdigest()
    return geometry_path.parent / "rendered-tiles" / f"{token}.png"


def driving_tile_pack_path(geometry_path):
    return geometry_path.parent / "rendered-tiles" / (geometry_path.name.removesuffix(".json.gz") + ".tilepack")


def read_driving_tile_pack(geometry_path):
    try:
        with driving_tile_pack_path(geometry_path).open("rb") as stream:
            raw = stream.read(DRIVING_TILE_PACK_LIMIT + 1)
        if len(raw) <= DRIVING_TILE_PACK_LIMIT:
            archive = ZipFile(BytesIO(raw))
            entries = archive.infolist()
            if len(entries) <= DRIVING_TILE_PACK_MEMBERS and all(
                    entry.compress_type == ZIP_STORED and 0 < entry.file_size <= DRIVING_TILE_FILE_LIMIT
                    and fullmatch(r"[a-f0-9]{64}\.tile", entry.filename) for entry in entries):
                return archive
            archive.close()
    except (OSError, ValueError, MemoryError, BadZipFile):
        pass
    return None


def read_driving_tile(path, size, *, archive=None):
    from PIL import Image

    if xpress_api("Decompress") is not None:
        header = DRIVING_TILE_XPRESS + pack("<II", *size)
        expected = size[0] * size[1] * 3
        if archive is not None:
            try:
                raw = archive.read(path.with_suffix(".tile").name)
                if raw.startswith(header):
                    pixels = checked_xpress_pixels(raw[len(header) + 4:], raw[len(header):len(header) + 4], expected)
                    if pixels is not None:
                        return Image.frombytes("RGB", size, pixels)
            except (KeyError, OSError, ValueError, MemoryError, BadZipFile, RuntimeError):
                pass
        try:
            with path.with_suffix(".tile").open("rb") as stream:
                if stream.read(len(header)) == header:
                    checksum = stream.read(4)
                    encoded = stream.read(DRIVING_TILE_FILE_LIMIT + 1)
                    if len(encoded) <= DRIVING_TILE_FILE_LIMIT:
                        pixels = checked_xpress_pixels(encoded, checksum, expected)
                        if pixels is not None:
                            return Image.frombytes("RGB", size, pixels)
        except (OSError, ValueError, MemoryError):
            pass  # An older PNG may still be available for this tile.
    try:
        with path.open("rb") as stream:
            data = stream.read(DRIVING_TILE_FILE_LIMIT + 1)
        if len(data) <= DRIVING_TILE_FILE_LIMIT:
            with Image.open(BytesIO(data), formats=("PNG",)) as tile:
                if tile.size == size and tile.mode == "RGB":
                    tile.load()
                    return tile
    except (OSError, ValueError, MemoryError, Image.DecompressionBombError):
        pass
    return None


def xpress_driving_tile_bytes(size, encoded):
    checksum = zlib.crc32(encoded).to_bytes(4, "little")
    header = DRIVING_TILE_XPRESS + pack("<II", *size)
    return header + checksum + encoded


def write_driving_tile_pack(geometry_path, tiles):
    path = driving_tile_pack_path(geometry_path)
    try:
        entries = OrderedDict()
        existing = read_driving_tile_pack(geometry_path)
        if existing is not None:
            with existing:
                for name in existing.namelist():
                    try:
                        entries[name] = existing.read(name)
                    except (BadZipFile, RuntimeError):
                        continue
        paths = {}
        for tile_path, size, encoded in tiles:
            name = tile_path.with_suffix(".tile").name
            entries[name] = xpress_driving_tile_bytes(size, encoded)
            entries.move_to_end(name)
            paths[name] = tile_path
        # Reserve space for the ZIP index and the short hashed entry names.
        used = sum(len(data) + 256 for data in entries.values())
        while used + 64 > DRIVING_TILE_PACK_LIMIT or len(entries) > DRIVING_TILE_PACK_MEMBERS:
            _, data = entries.popitem(last=False)
            used -= len(data) + 256
        output = BytesIO()
        with ZipFile(output, "w", compression=ZIP_STORED) as archive:
            for name, data in entries.items():
                archive.writestr(name, data)
        write_bytes(path, output.getvalue())
        prune_driving_tiles(path.parent)
        return {source for name, source in paths.items() if name in entries}
    except (OSError, ValueError, MemoryError, BadZipFile):
        return set()


def compress_driving_tile(tile):
    if tile.mode == "RGB" and xpress_api("Compress") is not None:
        try:
            return xpress_buffer("Compress", tile.tobytes(), DRIVING_TILE_FILE_LIMIT)
        except (OSError, ValueError, MemoryError):
            pass
    return None


def write_driving_tiles(tiles, *, prepared=None):
    folder = None
    written = set()
    for path, tile in tiles:
        try:
            encoded = compress_driving_tile(tile) if prepared is None else prepared[path]
            if encoded is not None:
                write_bytes(path.with_suffix(".tile"), xpress_driving_tile_bytes(tile.size, encoded))
            else:
                png = BytesIO()
                tile.save(png, format="PNG", compress_level=1)
                if png.tell() > DRIVING_TILE_FILE_LIMIT:
                    continue
                write_bytes(path, png.getvalue())
            folder = path.parent
            written.add(path)
        except (OSError, ValueError, MemoryError):
            continue
    if folder is not None:
        prune_driving_tiles(folder)
    return written


def prune_driving_tiles(folder):
    paths = chain(folder.glob("*.png"), folder.glob("*.tile"), folder.glob("*.tilepack"))
    prune_rendered_files(paths, DRIVING_TILE_STORAGE_LIMIT)


def prune_rendered_files(paths, storage_limit, *, keep=None):
    files = []
    total = 0
    for item in paths:
        try:
            info = item.stat()
        except OSError:
            continue
        total += info.st_size
        if item != keep:
            files.append((info.st_mtime_ns, item, info.st_size))
    for _, item, size in sorted(files):
        if total <= storage_limit:
            break
        try:
            item.unlink(missing_ok=True)
        except OSError:
            continue
        total -= size
