"""Prepare and install compatibility-checked Relay map cache bundles."""

from contextlib import closing
from urllib.parse import urlencode
from zipfile import BadZipFile

from beamng_data import is_map_title_key, level_archive, load_level
from map_cache import cache_key, encode_portable, map_fingerprint, read_cache, read_portable, write_cache, write_portable
from relay_routes import RELAY_ROUTES


RELAY_MAP_LIMIT = 2 * 1024 * 1024


def map_cache_url(level, fingerprint):
    return f"{RELAY_ROUTES}?{urlencode({'map': level, 'fingerprint': fingerprint})}#map-cache"


def installed_map(game, profile, level):
    archive = level_archive(game, profile, level)
    if archive is None:
        raise ValueError("Install the matching BeamNG map before using a shared cache.")
    return closing(archive)


def cache_fingerprint(game, profile, level):
    with installed_map(game, profile, level) as archive:
        return map_fingerprint(archive, level)


def encode_archive_map(level, fingerprint, name, data, *, origin=None):
    blocked = "/\\:@"
    if any(char in level for char in blocked):
        raise ValueError("The map ID is incompatible with the Relay archive.")
    if not name or is_map_title_key(name) or any(char in name for char in "/\\@"):
        name = level.replace("_", " ").replace("-", " ").title()
    name = name.replace(":", " -")
    points = [point for point in data["points"]
              if point[2].isprintable() and 0 < len(point[2]) <= 160 and not any(char in point[2] for char in blocked)]
    roads = data["roads"]
    if len(roads) > 20000 or any(len(nodes) > 20000 for nodes, _ in roads):
        raise ValueError("The full road network exceeds Relay’s map limits.")
    package = {**data, "name": name, "points": points[:4000], "terrain": data["terrain"][:32]}
    try:
        return encode_portable(level, fingerprint, package, limit=RELAY_MAP_LIMIT, origin=origin)
    except ValueError:
        if not package["terrain"]:
            raise
        # Large terrain samples can be omitted while preserving every road point and its elevation.
        return encode_portable(level, fingerprint, {**package, "terrain": []}, limit=RELAY_MAP_LIMIT, origin=origin)


def export_map_cache(game, profile, level, path, cache_folder):
    try:
        with installed_map(game, profile, level) as archive:
            fingerprint = map_fingerprint(archive, level)
            entry = cache_key(cache_folder, level, archive)
            data = read_cache(*entry)
        if data is None or data["runtime_roads"]:
            # Get saved-map geometry without reusing a live-only navigation graph.
            data = vars(load_level(game, profile, level))
        if cache_fingerprint(game, profile, level) != fingerprint:
            raise ValueError("The installed map changed while preparing its cache. Try again.")
        write_portable(path, level, fingerprint, data, limit=RELAY_MAP_LIMIT)
        return fingerprint
    except (BadZipFile, KeyError) as error:
        raise ValueError("The installed map archive could not be read.") from error


def import_map_cache(game, profile, level, path, cache_folder):
    try:
        with installed_map(game, profile, level) as archive:
            entry = cache_key(cache_folder, level, archive)
            cache = read_portable(path, level, map_fingerprint(archive, level))
            if cache_key(cache_folder, level, archive) != entry:
                raise ValueError("The installed map changed while checking the cache. Try again.")
        write_cache(*entry, cache)
    except (BadZipFile, KeyError) as error:
        raise ValueError("The installed map archive could not be read.") from error
