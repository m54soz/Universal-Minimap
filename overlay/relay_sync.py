"""Durable local queue for Relay browser sync and invite uploads."""

from collections import deque
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from re import fullmatch
from time import monotonic, sleep
from zipfile import BadZipFile

from beammp_servers import resolve_server, server_label
from beamng_data import (beammp_archive, has_route_roads, installed_levels, level_archive, load_level, map_display_name,
                         safe_level, stock_archive)
from drift import Route, RouteStore
from map_cache import cache_key, decode_portable, map_fingerprint, read_cache, write_bytes
from relay_maps import RELAY_MAP_LIMIT, cache_fingerprint, encode_archive_map, import_map_cache
from relay_routes import ROUTE_LIMIT, encode_route, read_shared_route
from relay_upload import (INVITE, UploadResult, contributor_name, download_map_cache, offline_path, read_contributor_name,
                          read_legacy_code, read_linked_account, read_sync_key, read_upload_code, upload)


PACKAGE_NAME = r"(map|route)-([a-f0-9]{64})\.relay-\1\.json"


@dataclass(frozen=True)
class SyncResult:
    pending: int
    rejected: int
    issues: tuple[str, ...]
    imports: tuple[tuple[Path, tuple[int, int], str, Route], ...]
    downloaded_map: str | None
    invited: bool = False
    upload_message: str = ""
    needs_name: bool = False


class RelaySync:
    def __init__(self, game, profile, data_folder, sync_folder=None, *, account_only=False):
        self.game, self.profile = game, profile
        self.maps = data_folder / "maps"
        self.store = RouteStore(data_folder / "routes")
        self.folder = sync_folder or data_folder / "relay-sync"
        self.outbox = self.folder / "outbox"
        self.inbox = self.folder / "inbox"
        self.receipts = self.folder / "receipts"
        self.code_path = data_folder / "relay-upload-code.dat"
        self.account_only = account_only
        self.contributor_path = data_folder / "relay-uploader-name.txt"
        self.invite_queues = data_folder / "relay-invite-queues"
        self.invite_id = None
        self.account_id = None
        self.next_upload = 0.0
        self.upload_message = ""
        self.route_stamps = {}
        self.route_issues = {}
        self.map_stamps = {}
        self.map_issues = {}
        self.prepared_map_sources = {}
        self.map_packages = {}
        self.local_only_maps = set()
        self.server_names = {}
        self.stock_fingerprints = {}
        self.other_levels = deque()
        self.last_scan = float("-inf")
        self.active_stamp = None
        self.active_fingerprint = None
        self.current_level = None
        self.current_server = ""
        self.current_fingerprint = None
        self.next_map_check = 0.0
        self.download_stamp = None
        self.download_key = None
        self.next_download = 0.0

    def queue(self, kind, encoded, *, changed_by=None):
        name = f"{kind}-{sha256(encoded).hexdigest()}.relay-{kind}.json"
        path = self.outbox / name
        if self.receipt_status(name) == "accepted":
            return path
        author = contributor_name(changed_by or "")
        if kind == "route" and self.invite_id and author and not self.author_file(path).exists():
            write_bytes(self.author_file(path), author.encode("utf-8"))
        if not path.is_file():
            write_bytes(path, encoded)
        return path

    def author_file(self, path):
        return self.outbox.parent / "contributors" / path.name

    def recorded_author(self, path):
        return read_contributor_name(self.author_file(path)) if self.invite_id and path.name.startswith("route-") else ""

    def receipt_status(self, name):
        try:
            with (self.receipts / name).open("rb") as stream:
                encoded = stream.read(4097)
            if len(encoded) <= 4096:
                receipt = json.loads(encoded)
                if isinstance(receipt, dict):
                    return receipt.get("status")
        except (OSError, ValueError):
            pass
        return None

    def queue_routes(self):
        files = set(self.store.folder.glob("*.json"))
        for path in self.route_stamps.keys() - files:
            self.route_stamps.pop(path)
            self.route_issues.pop(path, None)
        for path in sorted(files):
            try:
                stat = path.stat()
                stamp = stat.st_mtime_ns, stat.st_size
                if self.route_stamps.get(path) == stamp:
                    continue
                source = json.loads(path.read_bytes())
                level = source.get("level") if isinstance(source, dict) else None
                if not isinstance(level, str) or not safe_level(level) or self.store.file(level) != path:
                    continue
                issues = []
                map_name = level.replace("_", " ").replace("-", " ").title()
                for name, route in self.store.load(level)[1].items():
                    if route.relay_origin or not route.line:
                        continue
                    try:
                        self.queue("route", encode_route(level, map_name, name, route, sync=True), changed_by=route.changed_by)
                    except ValueError as error:
                        issues.append(f"{route.title or name} · {error}")
                self.route_issues[path] = issues
                self.route_stamps[path] = stamp
            except (OSError, ValueError):
                continue  # A simultaneous save can replace the source. Try again next pass.

    def archive_origin(self, level, archive, address):
        if stock_archive(self.game, level, archive):
            return {"kind": "stock"}
        if not address or not beammp_archive(self.profile, archive):
            return None
        label, retry_at = self.server_names.get(address, ("", 0))
        now = monotonic()
        if now >= retry_at:
            label = resolve_server(self.profile, address)
            self.server_names[address] = label, now + (600 if label else 60)
        return {"kind": "beammp", "server": label} if label else None

    def queue_map(self, level, *, current, prepare=False, known_archives=None, address=""):
        try:
            archive = level_archive(self.game, self.profile, level)
            if archive is None:
                return None
            with closing(archive):
                origin = self.archive_origin(level, archive, address)
                if origin is None:
                    self.local_only_maps.add(level)
                    return None
                self.local_only_maps.discard(level)
                path, signature = cache_key(self.maps, level, archive)
                try:
                    stat = path.stat()
                    stamp = path, signature, stat.st_mtime_ns, stat.st_size
                except FileNotFoundError:
                    stamp = path, signature, None, None
                if current and stamp[:2] == self.active_stamp:
                    fingerprint = self.active_fingerprint
                elif current:
                    fingerprint = map_fingerprint(archive, level)
                    self.active_stamp, self.active_fingerprint = stamp[:2], fingerprint
                else:
                    fingerprint = None
                if prepare and self.prepared_map_sources.get(level) == (path, signature):
                    return fingerprint
                if not prepare and (stamp[-1] is None or self.map_stamps.get(level) == stamp):
                    return fingerprint
                if prepare and known_archives:
                    fingerprint = fingerprint or map_fingerprint(archive, level)
                    if (level, fingerprint) in known_archives:
                        self.prepared_map_sources[level] = path, signature
                        return fingerprint
                self.map_packages.pop(level, None)
                data = read_cache(path, signature)
                if prepare and (data is None or data["runtime_roads"]):
                    data = vars(load_level(self.game, self.profile, level, self.maps, authored_only=True))
                if data is None or data["runtime_roads"]:
                    return fingerprint
                if cache_key(self.maps, level, archive) != (path, signature):
                    return None  # The source map changed while reading it.
                if not has_route_roads(data["roads"]):
                    self.map_issues.pop(level, None)
                    if prepare:
                        self.prepared_map_sources[level] = path, signature
                    return fingerprint
                fingerprint = fingerprint or map_fingerprint(archive, level)
                if cache_key(self.maps, level, archive) != (path, signature):
                    return None
                if origin["kind"] == "stock":
                    self.stock_fingerprints[path, signature] = fingerprint
                try:
                    name = map_display_name(archive, level) or data["name"]
                    encoded = encode_archive_map(level, fingerprint, name, data, origin=origin if self.account_id else None)
                    self.map_packages[level] = self.queue("map", encoded)
                    self.map_issues.pop(level, None)
                except ValueError as error:
                    self.map_issues[level] = f"{data['name']} · {error}"
                self.map_stamps[level] = stamp
                if prepare:
                    self.prepared_map_sources[level] = path, signature
                return fingerprint
        except (BadZipFile, KeyError, OSError, ValueError):
            return None

    def mark_current(self, level, fingerprint):
        data = {"format": "beamng-relay-sync", "version": 1, "map": {"id": level, "fingerprint": fingerprint}}
        encoded = json.dumps(data, separators=(",", ":")).encode("utf-8")
        path = self.folder / "current-map.json"
        if not path.is_file() or path.read_bytes() != encoded:
            write_bytes(path, encoded)

    def queue_status(self, *, check_author=False):
        pending = rejected = 0
        needs_name = False
        for path in self.outbox.glob("*.json"):
            if fullmatch(PACKAGE_NAME, path.name) is None:
                continue
            state = self.receipt_status(path.name)
            if state == "accepted":
                path.unlink(missing_ok=True)
                if self.invite_id:
                    self.author_file(path).unlink(missing_ok=True)
            elif state == "rejected":
                rejected += 1
            elif state == "local":
                continue
            else:
                pending += 1
                if check_author and not needs_name:
                    needs_name = not self.recorded_author(path)
        return pending, rejected, needs_name

    def legacy_migration(self):
        try:
            code = read_legacy_code(self.code_path)
        except (OSError, ValueError):
            return None, ()
        if not code:
            return None, ()
        route_ids = {}
        for level in sorted(self.store.map_ids()):
            for route in self.store.load(level)[1].values():
                if route.relay_id and fullmatch(r"[a-f0-9]{64}", route.relay_id):
                    route_ids[route.relay_id] = None
        legacy = self.invite_queues / INVITE.fullmatch(code)[1] / "outbox"
        for path in sorted(legacy.glob("route-*.relay-route.json")):
            try:
                with path.open("rb") as stream:
                    encoded = stream.read(ROUTE_LIMIT + 1)
                data = json.loads(encoded) if len(encoded) <= ROUTE_LIMIT else None
                identifier = data.get("sync_id") if isinstance(data, dict) else None
                if isinstance(identifier, str) and fullmatch(r"[a-f0-9]{64}", identifier):
                    route_ids[identifier] = None
            except (OSError, ValueError):
                continue
        return code, tuple(route_ids)[:128]

    def copy_legacy_pending(self, folder):
        code, eligible = self.legacy_migration()
        if not code:
            return
        legacy = self.invite_queues / INVITE.fullmatch(code)[1]
        for path in (legacy / "outbox").glob("*.json"):
            match = fullmatch(PACKAGE_NAME, path.name)
            if not match or (folder / "receipts" / path.name).exists():
                continue
            kind, digest = match.groups()
            try:
                receipt = legacy / "receipts" / path.name
                if receipt.is_file():
                    with receipt.open("rb") as stream:
                        result = json.loads(stream.read(4097))
                    if isinstance(result, dict) and result.get("status") in {"accepted", "rejected", "local"}:
                        continue
                limit = RELAY_MAP_LIMIT if kind == "map" else ROUTE_LIMIT
                with path.open("rb") as stream:
                    raw = stream.read(limit + 1)
                if len(raw) > limit or sha256(raw).hexdigest() != digest:
                    continue
                package = json.loads(raw)
                if not isinstance(package, dict):
                    continue
                if kind == "route":
                    if package.get("sync_id") not in eligible:
                        continue
                else:
                    info = package.get("map")
                    if not isinstance(info, dict):
                        continue
                    level, fingerprint = info.get("id"), info.get("fingerprint")
                    if (not isinstance(level, str) or not safe_level(level) or not isinstance(fingerprint, str)
                            or not fullmatch(r"[a-f0-9]{64}", fingerprint)):
                        continue
                    if not has_route_roads(decode_portable(raw, level, fingerprint)["roads"]):
                        continue
                    if not self.allowed_shared_map(package, allow_beammp=False):
                        continue
                self.queue(kind, raw)
            except (OSError, ValueError):
                continue

    def select_queue(self, code, account=None):
        invite = INVITE.fullmatch(code) if code else None
        invite_id, account_id = invite[1] if invite else None, account.account_id if account else None
        if (invite_id, account_id) == (self.invite_id, self.account_id):
            return
        self.invite_id = invite_id
        self.account_id = account_id
        folder = self.folder
        if account_id:
            folder = self.code_path.parent / "relay-account-queues" / account_id
        elif invite_id:
            folder = self.invite_queues / invite_id
        self.outbox, self.receipts = folder / "outbox", folder / "receipts"
        if account_id:
            self.copy_legacy_pending(folder)
        self.route_stamps.clear()
        self.map_stamps.clear()
        self.prepared_map_sources.clear()
        self.map_packages.clear()
        self.other_levels.clear()
        self.last_scan = float("-inf")
        self.current_level = None
        self.next_upload = 0.0
        self.upload_message = ""
        self.download_key = None

    def upload_next(self, code, contributor, now):
        if self.offline or now < self.next_upload:
            return
        for path in sorted(self.outbox.glob("*.json")):
            match = fullmatch(PACKAGE_NAME, path.name)
            if match is None or self.receipt_status(path.name) in {"accepted", "rejected", "local"}:
                continue
            author = self.recorded_author(path) or contributor
            if not author:
                continue
            self.send_package(path, match, code, author, now)
            break
        else:
            self.upload_message = ""

    def allowed_shared_map(self, package, *, allow_beammp=True):
        info = package.get("map") if isinstance(package, dict) else None
        if not isinstance(info, dict):
            return False
        level, fingerprint = info.get("id"), info.get("fingerprint")
        if (not isinstance(level, str) or not safe_level(level) or not isinstance(fingerprint, str)
                or not fullmatch(r"[a-f0-9]{64}", fingerprint)):
            return False
        origin = package.get("origin")
        if isinstance(origin, dict) and origin.get("kind") == "beammp":
            label = origin.get("server")
            return bool(allow_beammp and self.account_id and label and server_label(label) == label)
        try:
            archive = level_archive(self.game, self.profile, level)
            if archive is None:
                return False
            with closing(archive):
                if not stock_archive(self.game, level, archive):
                    return False
                identity = cache_key(self.maps, level, archive)
                if identity not in self.stock_fingerprints:
                    self.stock_fingerprints[identity] = map_fingerprint(archive, level)
                return self.stock_fingerprints[identity] == fingerprint
        except (BadZipFile, OSError, KeyError, ValueError):
            return False

    def send_package(self, path, match, code, author, now):
        if self.offline:
            return UploadResult("wait", "Offline mode is active.")
        kind, digest = match.groups()
        limit = RELAY_MAP_LIMIT if kind == "map" else ROUTE_LIMIT
        with path.open("rb") as stream:
            encoded = stream.read(limit + 1)
        if len(encoded) > limit or sha256(encoded).hexdigest() != digest:
            write_bytes(self.receipts / path.name, b'{"status":"rejected"}')
            return UploadResult("rejected", "The queued package failed its checksum.")
        if kind == "map":
            try:
                shareable = self.allowed_shared_map(json.loads(encoded))
            except ValueError:
                shareable = False
            if not shareable:
                write_bytes(self.receipts / path.name, b'{"status":"local"}')
                return UploadResult("local", "The map cache stays on this PC.")
        result = upload(kind, encoded, code, author)
        if result.status in {"accepted", "rejected"}:
            write_bytes(self.receipts / path.name, json.dumps({"status": result.status}).encode("utf-8"))
            self.upload_message = ""
        else:
            self.next_upload = now + result.retry_after
            self.upload_message = result.message
        return result

    def archive_installed_maps(self, *, beammp_name="", known_archives=None, report=print, wait_seconds=100):
        account = read_linked_account(self.code_path)
        code = self.connection_code()
        if not code:
            raise ValueError("Go online and fetch an upload key before archiving installed maps.")
        author = (account.nickname or "Relay member") if account else contributor_name(beammp_name) or read_contributor_name(self.contributor_path)
        self.select_queue(code, account)
        self.outbox.mkdir(parents=True, exist_ok=True)
        self.receipts.mkdir(parents=True, exist_ok=True)
        maps = sorted(set(installed_levels(self.game, self.profile)), key=str.casefold)
        packages = {}
        summary = {"scanned": len(maps), "already available": 0, "accepted": 0, "queued": 0,
                   "rejected": 0, "local only": 0, "without roads or unavailable": 0}
        for level in maps:
            fingerprint = self.queue_map(level, current=False, prepare=True, known_archives=known_archives)
            if (level, fingerprint) in (known_archives or ()):
                summary["already available"] += 1
                report(f"{level} · Already on Relay")
            elif level in self.map_packages:
                packages[level] = self.map_packages[level]
                report(f"{level} · Prepared")
            elif level in self.local_only_maps:
                summary["local only"] += 1
                report(f"{level} · Modded map kept local")
            else:
                summary["without roads or unavailable"] += 1
                report(f"{level} · {self.map_issues.get(level, 'No usable road data or map unavailable')}")

        deadline = monotonic() + wait_seconds
        if packages and not author:
            report("Map packages are queued locally. Add an uploader name in the minimap to send them.")
        for level, path in packages.items():
            status = self.receipt_status(path.name)
            while author and status not in {"accepted", "rejected", "local"}:
                delay = self.next_upload - monotonic()
                if delay > 0:
                    if monotonic() + delay > deadline:
                        break
                    sleep(delay)
                try:
                    result = self.send_package(path, fullmatch(PACKAGE_NAME, path.name), code, author, monotonic())
                except OSError:
                    status = self.receipt_status(path.name)
                    break
                status = result.status
                if status == "wait":
                    report(f"{level} · {result.message}")
                    if not result.rate_limited:
                        # Let periodic sync retry outages and invalid invites after the user reconnects.
                        deadline = 0
                        break
            status = "local only" if status == "local" else status if status in {"accepted", "rejected"} else "queued"
            summary[status] += 1
            report(f"{level} · {status.capitalize()}")
        return summary

    def read_imports(self):
        for path in sorted(self.inbox.glob("route-*.relay-route.json")):
            match = fullmatch(r"route-([a-f0-9]{32})\.relay-route\.json", path.name)
            if not match:
                continue
            try:
                stat = path.stat()
                level, route = read_shared_route(path, match[1])
                yield path, (stat.st_mtime_ns, stat.st_size), level, route
            except (OSError, ValueError):
                continue  # Leave an incomplete or invalid import available for replacement.

    def download_current_map(self, code, level, fingerprint, now):
        key = level, fingerprint
        if self.download_key != key:
            self.download_key, self.next_download = key, 0.0
        if now < self.next_download:
            return
        self.next_download = now + 60.0
        try:
            self.fetch_compatible_map(code, level, fingerprint)
        except (OSError, ValueError):
            pass  # Keep using the local map and retry the shared cache later.

    def fetch_compatible_map(self, code, level, fingerprint):
        path = self.inbox / f"map-{fingerprint}.relay-map.json"
        if path.is_file():
            return path
        if self.offline or (self.account_only and code != self.connection_code()):
            return None
        encoded = download_map_cache(code, level, fingerprint, RELAY_MAP_LIMIT)
        if encoded is None or self.offline:
            return None
        decode_portable(encoded, level, fingerprint)
        write_bytes(path, encoded)
        return path

    def fetch_map_cache(self, level):
        code = self.connection_code()
        if not code:
            raise ValueError("Go online and fetch an upload key to download map caches.")
        fingerprint = cache_fingerprint(self.game, self.profile, level)
        path = self.fetch_compatible_map(code, level, fingerprint)
        if path is None:
            raise ValueError("No compatible cache is available to this connection code.")
        import_map_cache(self.game, self.profile, level, path, self.maps)

    @property
    def offline(self):
        return offline_path(self.code_path).is_file()

    def connection_code(self):
        if self.offline:
            return None
        if not self.account_only:
            return read_upload_code(self.code_path)
        account = read_linked_account(self.code_path)
        key = read_sync_key(self.code_path, account)
        return key.token if key else None

    def step(self, level, beammp_name="", *, joined=(), address=""):
        if self.offline:
            return SyncResult(0, 0, (), (), None)
        try:
            account = read_linked_account(self.code_path)
            code = self.connection_code()
        except (OSError, ValueError):
            return SyncResult(0, 0, (), (), None, True, "The saved Relay connection could not be opened.")
        if self.account_only and not code:
            return SyncResult(0, 0, (), (), None)
        for folder in (self.folder / "outbox", self.inbox, self.folder / "receipts"):
            folder.mkdir(parents=True, exist_ok=True)
        self.select_queue(code, account)
        for folder in (self.outbox, self.receipts):
            folder.mkdir(parents=True, exist_ok=True)
        self.queue_routes()
        now = monotonic()
        online = address if account else ""
        if (level, online) != (self.current_level, self.current_server) or now >= self.next_map_check:
            self.current_level = level
            self.current_server = online
            self.current_fingerprint = self.queue_map(level, current=True, prepare=bool(code), address=online) if level else None
            self.next_map_check = now + (15 if level in self.map_stamps else 3)
        fingerprint = self.current_fingerprint
        self.mark_current(level if fingerprint else "", fingerprint)
        if code:
            for previous, server in joined:
                if previous and previous != level:
                    self.queue_map(previous, current=False, prepare=True, address=server if account else "")
        if not self.other_levels and now - self.last_scan >= 300 and next(self.maps.glob("*.json.gz"), None):
            self.other_levels.extend(sorted(set(installed_levels(self.game, self.profile)) - {level}))
            self.last_scan = now
        for _ in range(min(3, len(self.other_levels))):
            self.queue_map(self.other_levels.popleft(), current=False)
        contributor = ""
        if code:
            if fingerprint:
                self.download_current_map(code, level, fingerprint, now)
            contributor = (account.nickname or "Relay member") if account else contributor_name(beammp_name) or read_contributor_name(self.contributor_path)
            self.upload_next(code, contributor, now)
        downloaded_map = None
        if fingerprint:
            path = self.inbox / f"map-{fingerprint}.relay-map.json"
            try:
                stamp = path, path.stat().st_mtime_ns
                if stamp != self.download_stamp:
                    self.download_stamp, downloaded_map = stamp, level
            except FileNotFoundError:
                pass
        pending, rejected, needs_name = self.queue_status(check_author=bool(code and not contributor))
        issues = [*self.map_issues.values(), *(issue for group in self.route_issues.values() for issue in group)]
        return SyncResult(pending, rejected, tuple(issues), tuple(self.read_imports()), downloaded_map,
                          bool(code), self.upload_message, needs_name)
