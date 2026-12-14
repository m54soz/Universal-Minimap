"""Read local BeamNG telemetry and level assets for the standalone overlay."""

from dataclasses import dataclass
import ctypes as ct
from errno import EADDRINUSE
from functools import lru_cache
from http.client import HTTPConnection, HTTPException
from pathlib import Path
import json
import math
import re
import socket
import struct
import sys
from threading import Event, Lock, Thread
from time import perf_counter
from zipfile import BadZipFile, ZipFile

from map_cache import cache_key, map_fingerprint, portable_path, read_cache, read_portable, write_cache, write_portable
from road_arrow_renderer import chevron_command, respawn_command


MOTION_PACKET = struct.Struct("<4s21f")
LEVEL_EVENT = re.compile(r"\|GELua\.levelLoading\|\s*Level (loaded|loading):?\s*['\"]?/?levels/([^/'\"]+)/")
LEVEL_END = re.compile(r"\|(?:GELua\.clientEndMission|engine::MainLoop::shutdown)\|")
UI_ROUTE = re.compile(
    r"^[\d.]+\|D\|GELua\.ge_extensions_ui_router_managers_transitionManager\."
    r"(?:TransitionManager\| Transition (?:started: (?P<target>[\w.:-]+) \((?P<started>transition_[\w-]+)\)"
    r"|completed: (?P<completed>transition_[\w-]+)|cancelled: (?P<cancelled>transition_[\w-]+))"
    r"|Router\| Router phase \w+ -> mountReady for route: (?P<committed>[\w.:-]+) after )",
    re.MULTILINE,
)
MISSION_LEVEL = re.compile(r"(?:^|/)levels/([^/'\"]+)/")
CAMERA_LISTENER = re.compile(r"\|GELua\.mcp_server\.[^|]+\|\s*MCP listening on http://127\.0\.0\.1:(\d+)/mcp")
MP_MAP = "|GELua.MPCoreNetwork.HandleNetwork| Received Map! "
MP_JOIN = "|GELua.MPCoreNetwork.connectToServer| Connecting to server "
MP_LEAVE = "|GELua.MPCoreNetwork.leaveServer| Reset Session Called!"
MP_EVENT = re.compile(r"^\s*[\d.]+\|[A-Z](?:" + "|".join(map(re.escape, (MP_JOIN, MP_MAP, MP_LEAVE))) + ")",
                      re.MULTILINE)
MP_NICKNAME = re.compile(r"^\s*[\d.]+\|[A-Z]\|GELua\.MPConfig\.setNickname\|\s*Nickname Set To: ([^\r\n]{1,320})\r?$",
                         re.MULTILINE)
MP_MAP_MARKERS = tuple(marker.encode("ascii") for marker in (MP_JOIN, MP_MAP, MP_LEAVE))
MP_STATE_MARKERS = (*MP_MAP_MARKERS, b"|GELua.MPConfig.setNickname|")
LEVEL_LOG_MARKERS = (b"Level loaded", b"Level loading", b"|GELua.clientEndMission|", b"|engine::MainLoop::shutdown|",
                     b"TransitionManager| Transition started: ", b"TransitionManager| Transition completed: ",
                     b"TransitionManager| Transition cancelled: ", b" -> mountReady for route:")
RELEVANT_LOG_LINE = re.compile(b"|".join(re.escape(marker) for marker in
                                         (*MP_STATE_MARKERS, *LEVEL_LOG_MARKERS, b"|GELua.mcp_server.")))
LOG_CHUNK = 512 * 1024
DEFAULT_MOTION_PORT = 4444


@dataclass(frozen=True)
class MotionSettings:
    enabled: bool | None = None
    address: str = "127.0.0.1"
    port: int = DEFAULT_MOTION_PORT

    def waiting_message(self, listening_port):
        if self.enabled is False:
            return "Turn on MotionSim UDP in BeamNG\nOptions → Other → Protocols"
        if self.address.casefold() not in ("127.0.0.1", "localhost"):
            return "MotionSim is sending to another address\nSet its address to 127.0.0.1"
        if self.port != listening_port:
            return f"BeamNG uses MotionSim port {self.port}\nMinimap is listening on {listening_port}"
        if self.enabled:
            return "Waiting for MotionSim packets\nEnter your vehicle and resume driving"
        return "Waiting for BeamNG telemetry\nCheck Options → Other → Protocols"


def read_motion_settings(profile: Path) -> MotionSettings:
    try:
        with (profile / "settings" / "settings.json").open(encoding="utf-8-sig") as stream:
            settings = json.load(stream)
    except (OSError, ValueError):
        return MotionSettings()
    if not isinstance(settings, dict):
        return MotionSettings()
    enabled = settings.get("protocols_motionSim_enabled", False)
    address = settings.get("protocols_motionSim_address")
    port = settings.get("protocols_motionSim_port")
    return MotionSettings(enabled if isinstance(enabled, bool) else None,
                          address.strip() if isinstance(address, str) else "127.0.0.1",
                          port if type(port) is int and 1 <= port <= 65535 else DEFAULT_MOTION_PORT)


def is_pause_route(route):
    return route.partition(":")[0].split(".", 1)[0] in ("pause", "menu", "options")


@dataclass(frozen=True)
class Pose:
    x: float
    y: float
    z: float
    speed: float
    heading: float
    velocity: tuple[float, float] = (0.0, 0.0)
    yaw_rate: float | None = None

    def heading_rate_since(self, previous: "Pose", elapsed: float,
                           anchor: tuple["Pose", float] | None = None) -> float:
        rate = self._heading_rate(previous, elapsed)
        if anchor is not None and elapsed < .014:
            anchor_pose, span = anchor
            if .014 <= span <= .060:
                anchored = self._heading_rate(anchor_pose, span)
                if (self.yaw_rate is not None and (anchored == self.yaw_rate
                        or (elapsed < .008 and not rate and anchored * self.yaw_rate > 0))):
                    return anchored
        return rate

    def _heading_rate(self, previous: "Pose", elapsed: float) -> float:
        if not 0.0025 <= elapsed <= 0.12:
            return 0.0
        turn = math.remainder(self.heading - previous.heading, math.tau)
        current, before = self.yaw_rate, previous.yaw_rate
        if current is not None and before is not None and elapsed <= 0.085:
            if max(abs(current), abs(before)) >= 0.9:
                # Use the current rotation rate during fast turns. The change
                # in measured bearing must agree with both physical samples.
                mean_rate = (current + before) / 2
                disagreement = abs(turn - mean_rate * elapsed)
                tolerance = math.radians(.35)
                if disagreement <= tolerance + .23 * abs(turn):
                    return current
                # Arrival jitter affects the receipt clock. Only allow it when
                # the observed rotation backs up the reported direction.
                if (turn * mean_rate > 0 and abs(turn) >= .0025 * abs(mean_rate)
                        and disagreement <= tolerance + .18 * abs(turn) + .008 * abs(mean_rate)):
                    return current
        rate = turn / elapsed
        return rate if elapsed >= 0.005 and abs(rate) <= math.tau else 0.0

    def for_display(self, age: float, heading_rate: float = 0.0, sample_interval: float = 0.0) -> "Pose":
        # Fill short gaps between MotionSim samples. Route recording and
        # respawn checks still use the original position from the game.
        limit = min(0.075, max(0.032, 1.25 * sample_interval))
        dt = min(limit, max(0.0, age))
        vx, vy = self.velocity
        if self.speed < 0.25 or max(abs(vx), abs(vy)) > 5000:
            vx = vy = 0.0
        if not dt or not (vx or vy or heading_rate):
            return self
        return Pose(self.x + vx * dt, self.y + vy * dt, self.z, self.speed,
                    math.remainder(self.heading + heading_rate * dt, math.tau), self.velocity, self.yaw_rate)


def decode_motion(packet: bytes) -> Pose | None:
    if len(packet) != MOTION_PACKET.size or not packet.startswith(b"BNG1"):
        return None
    _, x, y, z, vx, vy, vz, *rest = MOTION_PACKET.unpack(packet)
    yaw = rest[8]  # MotionSim reports the negated engine yaw.
    if not all(map(math.isfinite, (x, y, z, vx, vy, vz, yaw))):
        return None
    if max(abs(x), abs(y), abs(z)) > 1e8:
        return None
    # The vehicle's model points along local -Y at zero yaw. Map bearings
    # start at +Y (north); vehicle bearing therefore has a half-turn offset.
    heading = math.remainder(yaw + math.pi, math.tau)
    # The BNG1 angular velocity has the same sign as the observed map bearing.
    # Avoid projecting it while the vehicle is tipped.
    yaw_rate = rest[11] if rest[5] >= 0.75 and abs(rest[11]) <= 4 * math.pi else None
    return Pose(x, y, z, math.hypot(vx, vy, vz), heading, (vx, vy), yaw_rate)


class MotionPortError(OSError):
    pass


@dataclass(frozen=True)
class MotionSample:
    pose: Pose
    received_at: float


class NativeMotionSample(ct.Structure):
    _fields_ = (("received_at", ct.c_double), ("packet", ct.c_ubyte * MOTION_PACKET.size))


class NativeMotionPair(ct.Structure):
    _fields_ = (("previous", NativeMotionSample), ("latest", NativeMotionSample))


class NativeMotionHistory(ct.Structure):
    _fields_ = (*NativeMotionPair._fields_, ("heading_anchor", NativeMotionSample))


@lru_cache(maxsize=1)
def motion_reader_library():
    if sys.platform == "win32":
        try:
            dll = ct.CDLL(str(Path(sys.executable).with_name("MinimapMotionReceiver.dll")))
            dll.minimap_motion_start.argtypes = (ct.c_size_t,)
            dll.minimap_motion_start.restype = ct.c_void_p
            dll.minimap_motion_take.argtypes = (ct.c_void_p, ct.POINTER(NativeMotionSample))
            dll.minimap_motion_take.restype = ct.c_int
            dll.minimap_motion_stop.argtypes = (ct.c_void_p,)
            dll.minimap_motion_stop.restype = None
            recent = getattr(dll, "minimap_motion_recent", None)
            if recent is not None:
                recent.argtypes = (ct.c_void_p, ct.c_double, ct.POINTER(NativeMotionPair))
                recent.restype = ct.c_int
            history = getattr(dll, "minimap_motion_recent_with_history", None)
            if history is not None:
                history.argtypes = (ct.c_void_p, ct.c_double, ct.POINTER(NativeMotionHistory))
                history.restype = ct.c_int
            return dll
        except (AttributeError, OSError):
            pass
    return None


class MotionReceiver:
    """Keep the newest valid packet and its receipt time between window ticks."""

    def __init__(self, port: int):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            self.socket.bind(("127.0.0.1", port))
            self.socket.settimeout(0.2)
        except OSError as exc:
            self.socket.close()
            if exc.errno == EADDRINUSE or getattr(exc, "winerror", None) in (10013, 10048):
                alternate = 4445 if port == DEFAULT_MOTION_PORT else DEFAULT_MOTION_PORT
                raise MotionPortError(
                    f"MotionSim UDP port {port} on 127.0.0.1 is unavailable.\n\n"
                    "Close the app already using that port, or set a different port in BeamNG's "
                    "MotionSim settings and use the same port in the minimap launcher.\n\n"
                    f'Example: "Start Universal Minimap.cmd" --udp-port {alternate}'
                ) from exc
            raise
        self._stop = Event()
        self._lock = Lock()
        self._pending: MotionSample | None = None
        self._native_library = motion_reader_library()
        self._native = self._native_library.minimap_motion_start(self.socket.fileno()) if self._native_library else None
        if self._native:
            return
        self._reader = Thread(target=self._receive, name="MotionSim receiver", daemon=True)
        try:
            self._reader.start()
        except RuntimeError:
            self.socket.close()
            raise

    def _receive(self):
        while not self._stop.is_set():
            try:
                packet = self.socket.recv(1024)
            except TimeoutError:
                continue
            except OSError as exc:
                if getattr(exc, "winerror", None) == 10040:
                    continue
                break
            received_at = perf_counter()
            pose = decode_motion(packet)
            if pose is not None:
                with self._lock:
                    if not self._stop.is_set():
                        self._pending = MotionSample(pose, received_at)

    def latest(self) -> MotionSample | None:
        with self._lock:
            if self._stop.is_set():
                return None
            if not self._native:
                sample, self._pending = self._pending, None
                return sample
            item = NativeMotionSample()
            if not self._native_library.minimap_motion_take(self._native, ct.byref(item)):
                return None
        pose = decode_motion(bytes(item.packet))
        return MotionSample(pose, item.received_at) if pose is not None else None

    @property
    def supports_recent_motion(self):
        return bool(self._native and hasattr(self._native_library, "minimap_motion_recent"))

    def recent_after(self, received_at):
        with self._lock:
            if self._stop.is_set() or not self.supports_recent_motion:
                return None
            history = getattr(self._native_library, "minimap_motion_recent_with_history", None)
            pair = NativeMotionHistory() if history else NativeMotionPair()
            read = history or self._native_library.minimap_motion_recent
            if not read(self._native, received_at, ct.byref(pair)):
                return None
        previous, latest = decode_motion(bytes(pair.previous.packet)), decode_motion(bytes(pair.latest.packet))
        if previous is not None and latest is not None:
            samples = MotionSample(previous, pair.previous.received_at), MotionSample(latest, pair.latest.received_at)
            if history and pair.heading_anchor.received_at:
                anchor = decode_motion(bytes(pair.heading_anchor.packet))
                if anchor is not None:
                    return (*samples, MotionSample(anchor, pair.heading_anchor.received_at))
            return samples
        return None

    def close(self):
        self._stop.set()
        with self._lock:
            if self._native:
                self._native_library.minimap_motion_stop(self._native)
                self._native = None
            self.socket.close()
            self._pending = None


def camera_heading(rotation: dict) -> float | None:
    try:
        x, y, z, w = (float(rotation[key]) for key in ("x", "y", "z", "w"))
    except (KeyError, TypeError, ValueError):
        return None
    norm = math.hypot(x, y, z, w)
    if not math.isfinite(norm) or norm < 1e-8:
        return None
    x, y, z, w = x / norm, y / norm, z / norm, w / norm
    # BeamNG uses local +Y as forward. Project the rotated vector onto XY.
    dx, dy = 2 * (x * y - w * z), 1 - 2 * (x * x + z * z)
    return math.atan2(dx, dy) if math.hypot(dx, dy) > 0.001 else None


class CameraReader:
    """Local BeamNG MCP camera, navigation, and single-player tools."""

    def __init__(self, port: int):
        self.port = port
        self.last_heading = None
        self.camera_issue = "Waiting for the camera feed"

    def _request(self, body, limit, timeout):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            connection.request("POST", "/mcp", json.dumps(body, allow_nan=False), {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-11-25",
                "Connection": "close",
            })
            response = connection.getresponse()
            status = response.status
            if status != 200:
                return status, None
            raw = response.read(limit + 1)
            return status, json.loads(raw) if len(raw) <= limit else None
        finally:
            connection.close()

    def _tool_text(self, name, arguments, limit=64 * 1024, timeout=1.25, camera=False):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": name, "arguments": arguments}}
        try:
            status, envelope = self._request(request, limit, timeout)
            if status != 200:
                if camera:
                    self.camera_issue = f"Camera server returned HTTP {status}"
                return None
            if camera and isinstance(envelope.get("error"), dict):
                self.camera_issue = "Camera API request failed"
            result = envelope["result"]
            if result.get("isError"):
                if camera:
                    self.camera_issue = "Camera pose unavailable in BeamNG"
                return None
            return result["content"][0]["text"]
        except TimeoutError:
            if camera:
                self.camera_issue = "Camera server timed out"
            return None
        except ConnectionRefusedError:
            if camera:
                self.camera_issue = "Camera server is offline"
            return None
        except (OSError, HTTPException, ValueError, KeyError, IndexError, TypeError, AttributeError):
            return None

    def _read(self, name, arguments, limit=64 * 1024, timeout=1.25, camera=False):
        try:
            payload = json.loads(self._tool_text(name, arguments, limit, timeout, camera))
            return payload if isinstance(payload, dict) else None
        except (ValueError, TypeError):
            return None

    def road_tools(self, calls):
        """Only documented ray and temporary drawing calls are allowed here."""
        if not calls:
            return []
        if len(calls) > 96 or any(name not in ("raycast", "debug_draw", "debug_clear") for name, _ in calls):
            raise ValueError("Invalid road drawing batch")
        if any(name in ("debug_draw", "debug_clear") and
               not str(arguments.get("id", "")).startswith("umm-route-") for name, arguments in calls):
            raise ValueError("Road drawing requires an overlay-owned shape ID")
        if any(name == "debug_draw" and not 0 < arguments.get("ttl", 0) <= 0.85 for name, arguments in calls):
            raise ValueError("Road markers require a short expiry")
        request = [{"jsonrpc": "2.0", "id": i, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments}}
                   for i, (name, arguments) in enumerate(calls)]
        try:
            status, reply = self._request(request, 384 * 1024, 0.75)
            if status != 200 or not isinstance(reply, list):
                return None
            mapped = {item.get("id"): item.get("result") for item in reply if isinstance(item, dict)}
            answers = []
            for i, (name, _) in enumerate(calls):
                result = mapped.get(i)
                try:
                    text = None if result.get("isError") else result["content"][0]["text"]
                    answers.append(json.loads(text) if name == "raycast" and text else text)
                except (ValueError, AttributeError, TypeError, IndexError, KeyError):
                    answers.append(None)
            return answers
        except (OSError, HTTPException, ValueError):
            return None

    def read(self) -> tuple[float | None, bool]:
        payload = self._read("get_camera_state", {}, camera=True)
        if payload is None:
            return None, False
        heading = camera_heading(payload.get("rot"))
        if heading is not None:
            self.last_heading = heading
            self.camera_issue = ""
        elif self.last_heading is None:
            self.camera_issue = "Waiting for a horizontal camera angle"
        return self.last_heading, True

    def current_level(self):
        return self.status_level(self._read("get_status", {}) or {})

    def paint_road_chevrons(self, level, arrows):
        if not safe_level(level) or len(arrows) > 12:
            raise ValueError("Invalid road chevron frame")
        result = self._tool_text("run_lua", {"code": chevron_command(level, arrows)}, limit=4096, timeout=0.75)
        if isinstance(result, str) and 1 <= len(result) <= 2 and result.isascii() and result.isdecimal():
            count = int(result)
            return count if count <= len(arrows) else None
        return None

    def menu_and_respawn(self, level):
        if not safe_level(level):
            return None, None
        state = self._read("run_lua", {"code": respawn_command(level)}, limit=4096, timeout=0.4)
        name = state.get("route") if state else None
        if isinstance(name, str) and name:
            return is_pause_route(name), state.get("reset")
        return self.ui_menu_open(), None

    def ui_menu_open(self):
        state = self._read("get_ui_state", {}, timeout=0.4)
        for field in ("route", "currentRoute", "resolved", "name"):
            if not isinstance(state, dict):
                return None
            state = state.get(field)
        return is_pause_route(state) if isinstance(state, str) and state else None

    @staticmethod
    def status_level(status):
        path = status.get("level")
        match = MISSION_LEVEL.search(path.replace("\\", "/")) if isinstance(path, str) else None
        return match.group(1) if match and safe_level(match.group(1)) else ""

    def teleport_to_start(self, expected_level, position, heading, still_allowed):
        return self.teleport_vehicle(expected_level, position, heading, still_allowed, "Moved to waypoint 1.")

    def teleport_vehicle(self, expected_level, position, heading, still_allowed, success="Teleported."):
        if not still_allowed():
            return "Teleport is available in single-player only."
        status = self._read("get_status", {})
        if status is None:
            return "Enable MCP server in BeamNG to teleport."
        if self.status_level(status) != expected_level:
            return "BeamNG is on a different map."
        vehicle = status.get("vehicle")
        vehicle_id = vehicle.get("id") if isinstance(vehicle, dict) else None
        if type(vehicle_id) is not int or vehicle_id <= 0:
            return "Get into a vehicle to teleport."
        if not still_allowed():
            return "Teleport cancelled because the game state changed."
        # BeamNG's pose tool expects quatFromDir's convention: +Y is straight ahead.
        half_angle = heading / 2
        text = self._tool_text("set_position", {
            "id": vehicle_id,
            "pos": dict(zip(("x", "y", "z"), position)),
            "rot": {"x": 0, "y": 0, "z": math.sin(half_angle), "w": math.cos(half_angle)},
        }, timeout=2)
        if not isinstance(text, str) or not text.startswith(f"set vehicle {vehicle_id} to ("):
            return "BeamNG did not confirm the teleport."
        return success

    def navgraph(self, expected_level):
        if self.current_level() != expected_level:
            return []
        payload = self._read("get_navgraph", {"all": True, "maxNodes": 50000}, 32 * 1024 * 1024, timeout=3)
        if not payload or self.current_level() != expected_level:
            return []
        return navgraph_roads(payload.get("nodes"))


def navgraph_roads(records):
    if not isinstance(records, list):
        return []
    nodes = {}
    for node in records:
        if not isinstance(node, dict) or not isinstance(node.get("name"), str):
            continue
        point = node.get("pos")
        if not isinstance(point, dict):
            continue
        try:
            xyz = [float(point[k]) for k in ("x", "y", "z")]
            radius = float(node.get("radius") or 3)
        except (ValueError, TypeError, KeyError):
            continue
        if not all(math.isfinite(v) for v in (*xyz, radius)) or max(map(abs, xyz)) > 1e8:
            continue
        links = node.get("links")
        nodes[node["name"]] = (xyz + [min(200, max(0.5, radius * 2))],
                               links if isinstance(links, list) else [])
    seen = set()
    roads = []
    for name, (point, links) in nodes.items():
        for link in links:
            target = link.get("to") if isinstance(link, dict) else None
            if not isinstance(target, str) or target not in nodes or target == name:
                continue
            other, _ = nodes[target]
            key = tuple(sorted((name, target)))
            if key in seen or point[:2] == other[:2]:
                continue
            try:
                grip = float(link.get("drivability", 1))
            except (ValueError, TypeError):
                continue
            if math.isfinite(grip):
                seen.add(key)
                roads.append(([point, other], max(0, min(grip, 1))))
    return roads


class LevelLog:
    """Track level, multiplayer, and pause-menu state from BeamNG's local log."""

    def __init__(self, path: Path):
        self.path = path
        self.offset = 0
        self.identity = None
        self.partial = b""
        self.level = ""
        self.loading_level = ""
        self.known = False
        self.camera_port = None
        self.beammp = False
        self.beammp_name = ""
        self.beammp_endpoint = ""
        self.beammp_map = ""
        self.ui_route = ""
        self.ui_transition = None

    @property
    def menu_open(self):
        return bool(self.level and is_pause_route(self.ui_route))

    def joined_server(self, level):
        if (self.beammp and self.level == level and self.beammp_endpoint
                and self.beammp_map.casefold() == level.casefold()):
            return self.beammp_endpoint
        return ""

    def update_level_ui(self, event):
        if event.re is LEVEL_EVENT:
            state, level = event.groups()
            self.known = True
            level = level if safe_level(level) else ""
            self.level = level if state == "loaded" else ""
            self.loading_level = level if state == "loading" else ""
            if state == "loading":
                self.ui_route, self.ui_transition = "", None
        elif event.re is LEVEL_END:
            self.known = True
            self.level = self.loading_level = ""
            self.ui_route, self.ui_transition = "", None
        elif event["started"]:
            self.ui_transition = event["started"], event["target"], self.ui_route
        elif event["committed"]:
            # mountReady is reached after the router commits the route, before Vue acknowledges its mount.
            if self.ui_transition is None or event["committed"] == self.ui_transition[1]:
                self.ui_route = event["committed"]
        elif self.ui_transition:
            identifier, target, previous = self.ui_transition
            if event["completed"] == identifier or event["cancelled"] == identifier:
                self.ui_route = target if event["completed"] else previous
                self.ui_transition = None

    def read(self) -> str:
        try:
            with self.path.open("rb") as log:
                status = self.path.stat()
                identity = (status.st_ino, getattr(status, "st_birthtime_ns", status.st_ctime_ns))
                if identity != self.identity or status.st_size < self.offset:
                    self.identity = identity
                    self.offset = max(0, status.st_size - LOG_CHUNK)
                    if self.offset:
                        log.seek(self.offset - 1)
                        if log.read(1) != b"\n":
                            log.readline(4096)
                            self.offset = log.tell()
                    self.partial = b""
                    self.level = self.loading_level = ""
                    self.known = False
                    self.camera_port = None
                    self.ui_route, self.ui_transition = "", None
                    self.beammp, self.beammp_name = previous_multiplayer_state(log, self.offset)
                    self.beammp_endpoint, self.beammp_map = previous_multiplayer_map(log, self.offset)
                    for event in reversed(list(previous_level_ui_events(log, self.offset))):
                        self.update_level_ui(event)
                log.seek(self.offset)
                data = self.partial + log.read(LOG_CHUNK)
                self.offset = log.tell()
        except OSError:
            self.identity = None
            self.level = self.loading_level = ""
            self.known = False
            self.camera_port = None
            self.beammp = False
            self.beammp_name = ""
            self.beammp_endpoint = self.beammp_map = ""
            self.ui_route, self.ui_transition = "", None
            return ""
        lines = data.split(b"\n")
        self.partial = lines.pop()[-4096:]
        for line in lines:
            if RELEVANT_LOG_LINE.search(line) is None:
                continue
            text = line.decode("utf-8", errors="replace")
            event = MP_EVENT.match(text)
            if event:
                self.beammp = not event[0].endswith(MP_LEAVE)
                if event[0].endswith((MP_JOIN, MP_LEAVE)):
                    self.beammp_name = ""
                    self.beammp_endpoint = text[event.end():].strip() if self.beammp else ""
                    self.beammp_map = ""
                    self.loading_level = ""
                elif event[0].endswith(MP_MAP):
                    self.beammp_map = beammp_map_id(text[event.end():])
            elif self.beammp and (nickname := MP_NICKNAME.match(text)):
                self.beammp_name = nickname[1].strip()
            listener = CAMERA_LISTENER.search(text)
            if listener and 1 <= int(listener.group(1)) <= 65535:
                self.camera_port = int(listener.group(1))
            event = LEVEL_EVENT.search(text) or LEVEL_END.search(text) or UI_ROUTE.match(text)
            if event:
                self.update_level_ui(event)
                if event[0] == "|engine::MainLoop::shutdown|":
                    self.beammp = False
                    self.beammp_name = ""
                    self.beammp_endpoint = self.beammp_map = ""
        return self.level


def previous_log_chunks(log, end, markers):
    remainder = b""
    while end > 0:
        start = max(0, end - LOG_CHUNK)
        log.seek(start)
        chunk = log.read(end - start) + remainder
        first_break = (chunk.find(b"\n") + 1 or len(chunk)) if start else 0
        # Join a split event line as bytes so a split UTF-8 character can be decoded intact.
        remainder = chunk[:min(first_break, 4096)]
        if any(marker in chunk for marker in markers):
            text = chunk.decode("utf-8", errors="replace")
            yield text, (text.find("\n") + 1 or len(text)) if start else 0
        end = start


def previous_level_ui_events(log, end):
    for text, start in previous_log_chunks(log, end, LEVEL_LOG_MARKERS):
        events = [*LEVEL_EVENT.finditer(text, start), *LEVEL_END.finditer(text, start), *UI_ROUTE.finditer(text, start)]
        for event in sorted(events, key=lambda match: match.start(), reverse=True):
            yield event
            if event.re is LEVEL_END or (event.re is LEVEL_EVENT and event[1] == "loading"):
                return


def previous_multiplayer_state(log, end):
    active = None
    nickname = ""
    for text, start in previous_log_chunks(log, end, MP_STATE_MARKERS):
        events = [*MP_EVENT.finditer(text, start), *MP_NICKNAME.finditer(text, start)]
        for event in sorted(events, key=lambda match: match.start(), reverse=True):
            if event.re is MP_NICKNAME:
                nickname = nickname or event[1].strip()
            else:
                leaving = event[0].endswith(MP_LEAVE)
                if active is None:
                    active = not leaving
                if leaving:
                    return active, nickname if active else ""
                if event[0].endswith(MP_JOIN):
                    return active, nickname
    return bool(active), nickname if active else ""


def beammp_map_id(value):
    match = re.search(r"(?:^|/)levels/([^/'\"]+)(?:/|$)", value.strip())
    return match[1] if match and safe_level(match[1]) else ""


def previous_multiplayer_map(log, end):
    level = ""
    for text, start in previous_log_chunks(log, end, MP_MAP_MARKERS):
        for event in reversed(list(MP_EVENT.finditer(text, start))):
            if event[0].endswith(MP_LEAVE):
                return "", ""
            value = text[event.end():].splitlines()[0] if text[event.end():] else ""
            if event[0].endswith(MP_JOIN):
                return value.strip(), level
            if not level:
                level = beammp_map_id(value)
    return "", ""


def safe_level(level: str) -> bool:
    return (0 < len(level) <= 160 and level not in (".", "..") and
            all(char.isprintable() and char not in '/\\:<>"|?*' for char in level))


class Archive:
    def __init__(self, path: Path, directory: bool):
        self.path = path
        self.zip = None if directory else ZipFile(path)

    def names(self, prefix: str):
        if self.zip:
            return [name for name in self.zip.namelist() if name.startswith(prefix)]
        root = self.path / prefix
        return [p.relative_to(self.path).as_posix() for p in root.rglob("*") if p.is_file()]

    def asset(self, name):
        path = Path(name)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("Invalid level asset path")
        if self.zip:
            return self.zip.getinfo(name)
        target = (self.path / path).resolve()
        if not target.is_relative_to(self.path.resolve()):
            raise ValueError("Invalid level asset")
        return target

    def open(self, name):
        asset = self.asset(name)
        return self.zip.open(asset) if self.zip else asset.open("rb")

    def read(self, name: str, limit: int = 16 * 1024 * 1024) -> bytes:
        asset = self.asset(name)
        size = asset.file_size if self.zip else asset.stat().st_size
        if size > limit:
            raise ValueError("Level asset exceeds size limit")
        return self.zip.read(asset) if self.zip else asset.read_bytes()

    def close(self):
        if self.zip:
            self.zip.close()


# Stock level IDs also cover stock tutorial and showroom levels. An ID alone
# cannot make a user-installed archive stock, even under content/levels.
STOCK_LEVELS = frozenset({
    "automation_test_track", "autotest", "cliff", "derby", "driver_training", "east_coast_usa",
    "etk_driver_experience_center", "garage_v2", "gridmap", "gridmap_v2", "hirochi_raceway", "industrial",
    "italy", "johnson_valley", "jungle_rock_island", "showroom_v2", "showroom_v2_lighting_simple",
    "small_island", "smallgrid", "template", "utah", "west_coast_usa",
})


def stock_archive(game, level, archive):
    path = archive.path.resolve()
    return (archive.zip is not None and level.casefold() in STOCK_LEVELS
            and path.parent == (game / "content" / "levels").resolve()
            and path.stem.casefold() == level.casefold())


def beammp_archive(profile, archive):
    return (archive.zip is not None
            and archive.path.resolve().parent == (profile / "mods" / "multiplayer").resolve())


def archive_sources(game, profile, level=""):
    stock = game / "content" / "levels"
    mods = profile / "mods"
    unpacked = mods / "unpacked"
    # Use server-distributed assets when the server map is an installed add-on.
    directories = [profile, game, *(p for p in unpacked.glob("*") if p.is_dir())]
    candidates = [
        *sorted((mods / "multiplayer").glob("*.zip"), key=lambda p: p.stem.lower() != level.lower()),
        stock / f"{level}.zip",
        *mods.glob("*.zip"),
        *(mods / "repo").glob("*.zip"),
        *(p for p in stock.glob("*.zip") if p.stem != level),
    ]
    return directories, dict.fromkeys(candidates)


def level_archive(game: Path, profile: Path, level: str) -> Archive | None:
    if not safe_level(level):
        return None
    prefix = f"levels/{level}/"
    directories, candidates = archive_sources(game, profile, level)
    for directory in directories:
        if (directory / prefix).is_dir():
            return Archive(directory, directory=True)
    for path in candidates:
        try:
            archive = Archive(path, directory=False)
        except (BadZipFile, OSError):
            continue
        if any(name.endswith(("/info.json", "/items.level.json", "/main.level.json")) for name in archive.names(prefix)):
            return archive
        archive.close()
    return None


def installed_levels(game, profile):
    directories, candidates = archive_sources(game, profile)
    for directory in directories:
        for path in (directory / "levels").glob("*"):
            if path.is_dir() and safe_level(path.name):
                yield path.name
    for path in candidates:
        try:
            with ZipFile(path) as archive:
                levels = {parts[1] for name in archive.namelist() if name.startswith("levels/")
                          and name.endswith(("/info.json", "/items.level.json", "/main.level.json"))
                          and len(parts := name.split("/", 2)) == 3 and safe_level(parts[1])}
                yield from sorted(levels)
        except (BadZipFile, OSError):
            continue


def is_map_title_key(name):
    return isinstance(name, str) and bool(re.fullmatch(r"levels[. _-]+.+[. _-]+info[. _-]+title", name.strip(), re.I))


def map_display_name(archive, level):
    try:
        info = json.loads(archive.read(f"levels/{level}/info.json", 128 * 1024))
    except (BadZipFile, OSError, ValueError, KeyError):
        return ""
    name = (info.get("title") or info.get("name")) if isinstance(info, dict) else None
    if isinstance(name, str) and len(name) <= 160 and name.isprintable() and not is_map_title_key(name):
        return name.strip()
    return ""


def has_route_roads(roads):
    return any(math.hypot(right[0] - left[0], right[1] - left[1]) >= 0.08
               for nodes, _ in roads for left, right in zip(nodes, nodes[1:]))


def list_value(value, minimum):
    if not isinstance(value, list) or len(value) < minimum:
        return None
    fields = value[:minimum]
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in fields):
        return None
    return fields


def is_true(value):
    return value is True or value in ("true", "1", 1)


def road_samples(item):
    raw = item.get("nodes")
    if not isinstance(raw, list) or len(raw) < 2:
        return []
    nodes = [list_value(node, 4) for node in raw]
    if any(node is None for node in nodes):
        return []
    first, last = 0, len(nodes) - 1
    loop = is_true(item.get("looped")) and len(nodes) > 2
    if is_true(item.get("improvedSpline")) and not loop and len(nodes) >= 4:
        first += is_true(item.get("startTangent"))
        last -= is_true(item.get("endTangent"))
    return nodes[first:last + 1] + ([nodes[first]] if loop else [])


@dataclass
class LevelData:
    name: str
    roads: list
    points: list
    terrain: list
    runtime_roads: bool = False
    cache_entry: tuple[Path, str] | None = None
    raster_digest: bytes | None = None
    source_fingerprint: str | None = None

    def save_cache(self, *, identify_raster=False):
        if not self.cache_entry or not (self.roads or self.terrain):
            return
        data = {key: getattr(self, key) for key in ("name", "roads", "points", "terrain", "runtime_roads")}
        try:
            self.raster_digest = write_cache(*self.cache_entry, data, identify_raster=identify_raster)
        except (OSError, ValueError):
            pass  # A cache write must never prevent using the map.


def read_terrain(archive: Archive, item: dict, water: float | None):
    position = list_value(item.get("position"), 3)
    filename = item.get("terrainFile")
    if not position or not isinstance(filename, str):
        return None
    try:
        size_scale = float(item.get("squareSize", 1))
        max_height = float(item.get("maxHeight", 256))
        raw = archive.read(filename.lstrip("/"), 64 * 1024 * 1024)
        version, size = struct.unpack_from("<BI", raw)
    except (ValueError, KeyError, OSError, TypeError, struct.error, BadZipFile):
        return None
    if version != 9 or not 2 <= size <= 4096 or len(raw) < 5 + 3 * size * size:
        return None
    if not all(math.isfinite(value) and value > 0 for value in (size_scale, max_height)):
        return None
    count = min(129, size)
    indices = [round(i * (size - 1) / (count - 1)) for i in range(count)]
    # Native rows run in increasing world Y. flipYAxis is a source-image import
    # option, already applied to the native .ter before this reader sees it.
    layer_offset = 5 + 2 * size * size
    heights = []
    for y in indices:
        for x in indices:
            at = y * size + x
            height = struct.unpack_from("<H", raw, 5 + at * 2)[0]
            heights.append(None if raw[layer_offset + at] == 255 else position[2] + height * max_height / 65536)
    span = (size - 1) * size_scale
    return (position[0], position[1], position[0] + span, position[1] + span), count, heights, water


def load_level(game: Path, profile: Path, level: str, cache_folder: Path | None = None,
               shared_folder: Path | None = None, relay_inbox: Path | None = None,
               *, road_inventory=False, authored_only=False, identify_raster=False) -> LevelData:
    title = level.replace("_", " ").replace("-", " ").strip().title() or "Universal Minimap"
    output = LevelData(title, [], [], [])
    archive = level_archive(game, profile, level)
    if not archive:
        return output
    try:
        cached = None
        if cache_folder is not None:
            try:
                output.cache_entry = cache_key(cache_folder, level, archive)
            except OSError:
                pass
            if output.cache_entry:
                cached = read_cache(*output.cache_entry, identify_raster=identify_raster)
                if cached and authored_only and cached["runtime_roads"]:
                    # Build the authored copy separately from the richer live-only cache.
                    cached = output.cache_entry = None
        if (cached is None or cached["runtime_roads"]) and relay_inbox is not None and next(
                relay_inbox.glob("map-*.relay-map.json"), None) is not None:
            try:
                fingerprint = output.source_fingerprint = map_fingerprint(archive, level)
                path = relay_inbox / f"map-{fingerprint}.relay-map.json"
                match = LevelData(**read_portable(path, level, fingerprint), cache_entry=output.cache_entry,
                                  source_fingerprint=fingerprint)
                if is_map_title_key(match.name):
                    match.name = title
                if not road_inventory:
                    match.save_cache(identify_raster=identify_raster)
                return match
            except (OSError, BadZipFile, ValueError, KeyError):
                pass
        shared_path = None
        if shared_folder is not None:
            try:
                fingerprint = output.source_fingerprint or map_fingerprint(archive, level)
                output.source_fingerprint = fingerprint
                shared_path = portable_path(shared_folder, level, fingerprint)
                if cached is None and shared_path.is_file():
                    match = LevelData(**read_portable(shared_path, level, fingerprint), cache_entry=output.cache_entry,
                                      source_fingerprint=fingerprint)
                    if is_map_title_key(match.name):
                        match.name = title
                    if not road_inventory:
                        match.save_cache(identify_raster=identify_raster)
                    return match
            except (OSError, BadZipFile, ValueError, KeyError):
                pass  # Missing or invalid shared files must not prevent loading the installed map.
        if cached is not None:
            if is_map_title_key(cached["name"]):
                cached["name"] = title
            if not road_inventory and shared_path is not None and not shared_path.is_file() and not cached["runtime_roads"]:
                try:
                    write_portable(shared_path, level, fingerprint, cached)
                except (OSError, ValueError):
                    pass
            return LevelData(**cached, cache_entry=output.cache_entry, source_fingerprint=output.source_fingerprint)
        output.name = map_display_name(archive, level) or title
        prefix = f"levels/{level}/main/"
        waters, terrain = [], []
        for name in archive.names(prefix):
            if not name.endswith("/items.level.json"):
                continue
            try:
                data = archive.read(name)
            except (OSError, BadZipFile, KeyError, ValueError):
                continue
            for line in data.splitlines():
                try:
                    item = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(item, dict):
                    continue
                kind = item.get("class")
                if kind == "TerrainBlock":
                    terrain.append(item)
                if kind == "WaterPlane" and not is_true(item.get("hidden")):
                    point = list_value(item.get("position"), 3)
                    if point:
                        waters.append(point[2])
                if kind == "SpawnSphere":
                    point = list_value(item.get("position"), 3)
                    label = item.get("name")
                    if point and isinstance(label, str) and label.lower().startswith("spawns_"):
                        output.points.append((point[0], point[1], label[7:].replace("_", " ").title()))
                if kind in ("DecalRoad", "MeshRoad") and not is_true(item.get("hiddenInNavi")):
                    try:
                        drivability = float(item.get("drivability", 0))
                    except (ValueError, TypeError):
                        continue
                    if math.isfinite(drivability) and drivability > 0:
                        nodes = road_samples(item)
                        if len(nodes) > 1:
                            output.roads.append((nodes, min(drivability, 1)))
        if road_inventory:
            return output
        for item in terrain:
            sample = read_terrain(archive, item, waters[0] if len(waters) == 1 else None)
            if sample:
                output.terrain.append(sample)
        output.save_cache(identify_raster=identify_raster)
        if shared_path is not None and not shared_path.is_file() and (output.roads or output.terrain):
            try:
                if map_fingerprint(archive, level) == fingerprint:
                    write_portable(shared_path, level, fingerprint, vars(output))
            except (OSError, BadZipFile, ValueError, KeyError):
                pass
        return output
    finally:
        archive.close()
