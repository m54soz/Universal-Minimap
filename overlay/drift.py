"""Per-level route storage and geometry for the standalone route editor."""

from bisect import bisect_left
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from functools import cached_property
from hashlib import sha256
import heapq
from itertools import accumulate, chain, groupby, pairwise, starmap
import json
import math
from operator import itemgetter
import os
from pathlib import Path
from re import fullmatch
from secrets import token_hex
from tempfile import NamedTemporaryFile
from threading import Lock
from time import time_ns

from beamng_data import safe_level
from map_cache import write_bytes


MAX_POINTS = 50
MAX_ROUTE_TITLE = 80
MAX_SHARED_ROUTE_TITLE = 120
MAX_GAP_METRES = 50
MAX_WAYPOINT_SNAP = 18
DRIVING_STROKE_CACHE_ENTRIES = 64
DRIVING_STROKE_CACHE_POINTS = 64_000
SNAP = 27
ROAD_COLOR = "#7caeff"
SAVED_COLOR = "#bb8cff"
GUIDE_COLOR = "#ffd180"
Point = tuple[float, float, float, float]  # X, Y, elevation, full width
Waypoint = tuple[float, float, float]


def distance(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def interpolate(a, b, fraction):
    return tuple(x + (y - x) * fraction for x, y in zip(a, b))


@dataclass(frozen=True)
class Route:
    points: tuple[Waypoint, ...] = ()
    loop: bool = False
    line: tuple[Point, ...] = ()
    gaps: tuple[int, ...] = ()
    vertices: tuple[int, ...] = ()
    created_at: str | None = None
    updated_at: str | None = None
    relay_origin: str | None = field(default=None, compare=False)
    relay_id: str | None = field(default=None, compare=False)
    relay_revision: int = field(default=0, compare=False)
    title: str | None = field(default=None, compare=False)
    relay_published_revision: int = field(default=0, compare=False)
    history_id: str | None = field(default=None, compare=False)
    changed_by: str | None = field(default=None, compare=False)
    changed_at: str | None = field(default=None, compare=False)
    map_fingerprint: str | None = field(default=None, compare=False)
    map_name: str | None = field(default=None, compare=False)

    def geometry(self):
        return self.points, self.loop, self.line, self.gaps, self.vertices

    def relay_edited(self, previous):
        if previous and self.same_version(previous):
            return previous
        revision = max(time_ns() // 1_000_000, previous.relay_revision + 1 if previous else 1)
        identity = previous.relay_id if previous else None
        return replace(self, relay_origin=None, relay_id=identity or token_hex(32), relay_revision=revision,
                       relay_published_revision=0, history_id=previous.history_id if previous else token_hex(16))

    def same_version(self, other):
        return (self.title == other.title and self.map_fingerprint == other.map_fingerprint
                and self.geometry() == other.geometry())


@dataclass(frozen=True)
class ArchivedRoute:
    route: Route
    archived_at: str


def route_record(route):
    return {attribute.name: getattr(route, attribute.name) for attribute in fields(Route)}


def history_id(level, name, route):
    if route.history_id:
        return route.history_id
    seed = json.dumps([level, name, route.relay_id, route.relay_origin, route.created_at], separators=(",", ":"))
    return sha256(seed.encode("utf-8")).hexdigest()[:32]


def version_time(value):
    if isinstance(value, str) and len(value) <= 40:
        try:
            moment = datetime.fromisoformat(value)
            if moment.tzinfo is not None:
                return moment.astimezone()
        except (ValueError, OSError, OverflowError):
            pass
    return None


def editor_name(value):
    return value if isinstance(value, str) and 0 < len(value) <= 254 and value.strip() and value.isprintable() else None


def public_editor_name(value):
    name = editor_name(value)
    return "Relay member" if name and "@" in name else name


class RouteStore:
    def __init__(self, folder: Path):
        self.folder = folder

    def file(self, level):
        key = sha256(level.encode("utf-8")).hexdigest()[:32]
        return self.folder / (key + ".json")

    def map_ids(self):
        levels = []
        for path in self.folder.glob("*.json"):
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
                level = document.get("level") if isinstance(document, dict) else None
                if (isinstance(level, str) and safe_level(level) and path == self.file(level)
                        and isinstance(document.get("routes"), dict) and document["routes"]):
                    levels.append(level)
            except (OSError, ValueError):
                continue
        return levels

    def document(self, level):
        try:
            value = json.loads(self.file(level).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return "", {}, {}
        if (not isinstance(value, dict) or value.get("level") != level or not isinstance(value.get("routes"), dict)
                or not isinstance(value.get("history", {}), dict)):
            raise ValueError("Invalid saved route library.")
        routes = {}
        for name, entry in value["routes"].items():
            route = read_route(entry)
            if route is not None and len(route.points) > 1 and len(name) <= 40:
                if not route.relay_id and not route.relay_origin:
                    # Recreate the same identity until the next local save persists it.
                    seed = json.dumps([level, name, route.created_at, route.geometry()], separators=(",", ":"))
                    try:
                        revision = int(datetime.fromisoformat(route.updated_at or "").timestamp() * 1000)
                    except (ValueError, OverflowError, OSError):
                        revision = 1
                    route = replace(route, relay_id=sha256(seed.encode("utf-8")).hexdigest(),
                                    relay_revision=max(1, revision))
                routes[name] = replace(route, history_id=history_id(level, name, route))
        active = value.get("active")
        return active if isinstance(active, str) and active in routes else "", routes, value.get("history", {})

    def load(self, level):
        try:
            active, routes, _ = self.document(level)
            return active, routes
        except (OSError, TypeError, ValueError):
            return "", {}

    def versions(self, level, route):
        _, _, history = self.document(level)
        entries = history.get(route.history_id, [])
        if not isinstance(entries, list):
            raise ValueError("Invalid saved route history.")
        versions = []
        for entry in reversed(entries):
            prior = read_route(entry.get("route")) if isinstance(entry, dict) else None
            if prior and len(prior.points) > 1 and len(prior.line) > 1:
                versions.append(ArchivedRoute(prior, entry.get("archived_at", "")))
        return tuple(versions)

    def save(self, level, active, routes):
        _, prior_routes, history = self.document(level)
        prior_by_id = {route.history_id: route for route in prior_routes.values()}
        normalized = {}
        for name, route in routes.items():
            identifier = history_id(level, name, route)
            route = replace(route, history_id=identifier)
            prior = prior_by_id.get(identifier)
            if prior and len(prior.line) >= 2 and not prior.same_version(route):
                archived = {"route": route_record(prior), "archived_at": datetime.now(timezone.utc).isoformat()}
                entries = history.setdefault(identifier, [])
                if not isinstance(entries, list):
                    raise ValueError("Invalid saved route history.")
                entries.append(archived)
            normalized[name] = route
        self.folder.mkdir(parents=True, exist_ok=True)
        target = self.file(level)
        with NamedTemporaryFile("w", encoding="utf-8", dir=self.folder, suffix=".tmp", delete=False) as out:
            temp = Path(out.name)
            try:
                entries = {name: route_record(route) for name, route in normalized.items()}
                json.dump({"level": level, "active": active, "routes": entries, "history": history}, out, allow_nan=False,
                          separators=(",", ":"))
            except (TypeError, ValueError, OSError):
                out.close()
                temp.unlink(missing_ok=True)
                raise
        try:
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)


def valid_point(point):
    return (isinstance(point, (tuple, list)) and len(point) == 3
            and all(type(v) in (float, int) and abs(v) <= 1e6 for v in point))


@dataclass(frozen=True)
class SavedTeleport:
    name: str
    position: Waypoint
    heading: float

    @classmethod
    def read(cls, name, position, heading):
        if (not isinstance(name, str) or not 1 <= len(name) <= 60 or not name.isprintable()
                or name != name.strip() or not valid_point(position)
                or type(heading) not in (int, float) or not -math.pi <= heading <= math.pi):
            raise ValueError("Invalid saved teleport.")
        return cls(name, tuple(position), heading)


class TeleportStore:
    def __init__(self, folder):
        self.files = RouteStore(folder)

    def load(self, level):
        try:
            data = json.loads(self.files.file(level).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        if (not isinstance(data, dict) or data.get("level") != level
                or not isinstance(data.get("teleports"), list)):
            raise ValueError("Invalid saved teleports.")
        points = []
        for row in data["teleports"]:
            if not isinstance(row, dict):
                raise ValueError("Invalid saved teleport.")
            points.append(SavedTeleport.read(row.get("name"), row.get("position"), row.get("heading")))
        return points

    def add(self, level, name, position, heading):
        point = SavedTeleport.read(name, position, heading)
        points = self.load(level)
        if any(saved.name.casefold() == point.name.casefold() for saved in points):
            raise ValueError("A teleport already uses that name on this map.")
        points.append(point)
        data = {"level": level, "teleports": [vars(saved) for saved in points]}
        write_bytes(self.files.file(level), json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        return point


def read_route(entry):
    if not isinstance(entry, dict) or not isinstance(entry.get("points"), (list, tuple)):
        return None
    if not all(valid_point(p) for p in entry["points"]):
        return None
    points = tuple(tuple(p) for p in entry["points"])
    raw_line = entry.get("line", [])
    line = ()
    if raw_line and not (isinstance(raw_line, (list, tuple)) and len(raw_line) >= 2 and all(
            isinstance(p, (list, tuple)) and len(p) == 4 and valid_point(p[:3]) and
            type(p[3]) in (float, int) and abs(p[3]) <= 1e6 for p in raw_line)):
        return None
    if raw_line:
        line = tuple(tuple(p) for p in raw_line)
    raw_gaps = entry.get("gaps", [])
    gaps = ()
    if isinstance(raw_gaps, (list, tuple)):
        gaps = tuple(sorted({i for i in raw_gaps if type(i) is int and 0 < i < len(points)}))
    indices = entry.get("vertices")
    vertices = ()
    if (isinstance(indices, (list, tuple)) and len(indices) == len(points)
            and all(type(i) is int and 0 <= i < len(line) for i in indices)
            and all(i < j for i, j in zip(indices, indices[1:]))
            and all(line[i][:3] == point for i, point in zip(indices, points))):
        vertices = tuple(indices)
    created, updated, origin = (entry.get(key) for key in ("created_at", "updated_at", "relay_origin"))
    identity, revision = (entry.get(key) for key in ("relay_id", "relay_revision"))
    origin = origin if isinstance(origin, str) and fullmatch(r"[a-f0-9]{32}", origin) else None
    title, published, key, fingerprint = (entry.get(name) for name in ("title", "relay_published_revision", "history_id", "map_fingerprint"))
    map_name = entry.get("map_name")
    return Route(points, entry.get("loop") is True, line, gaps, vertices,
                 created if isinstance(created, str) else None, updated if isinstance(updated, str) else None,
                 origin,
                 identity if isinstance(identity, str) and fullmatch(r"[a-f0-9]{64}", identity) else None,
                 revision if type(revision) is int and 0 < revision < 2**53 else 0,
                 title if isinstance(title, str) and 0 < len(title) <= MAX_SHARED_ROUTE_TITLE and title.isprintable() else None,
                 published if origin and type(published) is int and 0 < published < 2**53 else 0,
                 key if isinstance(key, str) and fullmatch(r"[a-f0-9]{32}", key) else None,
                 editor_name(entry.get("changed_by")),
                 entry.get("changed_at") if version_time(entry.get("changed_at")) else None,
                 fingerprint if isinstance(fingerprint, str) and fullmatch(r"[a-f0-9]{64}", fingerprint) else None,
                 map_name if isinstance(map_name, str) and 0 < len(map_name) <= 160 and map_name.isprintable() else None)


def locate_vertices(points, line):
    """Find pin positions in older frozen paths without changing either."""
    indices = []
    for index, vertex in enumerate(line):
        if len(indices) == len(points):
            break
        if vertex[:3] == points[len(indices)]:
            indices.append(index)
    return tuple(indices) if len(indices) == len(points) else ()


def route_start_pose(route):
    """Use the exact first pin and look along the opening metres of the frozen first leg."""
    if len(route.points) < 2 or len(route.line) < 2:
        return None
    first = route.points[0]
    vertices = route.vertices or locate_vertices(route.points, route.line)
    leg = route.line[vertices[0]:vertices[1] + 1] if vertices else route.line
    remaining = 6.0
    fallback = None
    for a, b in zip(leg, leg[1:]):
        length = distance(a, b)
        if length < 0.05:
            continue
        if fallback is None:
            fallback = math.atan2(b[0] - a[0], b[1] - a[1])
        look = interpolate(a, b, min(1.0, remaining / length))
        remaining -= length
        if remaining <= 0:
            break
    if fallback is None:
        return None
    dx, dy = look[0] - leg[0][0], look[1] - leg[0][1]
    return first, math.atan2(dx, dy) if math.hypot(dx, dy) > 0.05 else fallback


@dataclass(frozen=True)
class Segment:
    a: Point
    b: Point
    start: int
    end: int
    road: int


class RoadGraph:
    CELL = 72
    WELD = 1.45
    WELD_HEIGHT = 0.85

    def __init__(self, roads, runtime=False):
        self.nodes = []
        self.segments = []
        self.links = defaultdict(list)
        self.cells = defaultdict(list)
        self.long = []
        welds = defaultdict(list)
        last_point, last_vertex = None, None

        def vertex(p):
            nonlocal last_point, last_vertex
            # Adjacent segments reuse their shared endpoint without changing
            # the weld table between the two lookups.
            if p == last_point:
                return last_vertex
            last_point = p
            x, y = math.floor(p[0] / self.WELD), math.floor(p[1] / self.WELD)
            for ix in range(x - 1, x + 2):
                for iy in range(y - 1, y + 2):
                    for index in welds.get((ix, iy), ()):
                        other = self.nodes[index]
                        if abs(p[2] - other[2]) < self.WELD_HEIGHT and distance(p, other) < self.WELD:
                            last_vertex = index
                            return index
            index = len(self.nodes)
            self.nodes.append(p)
            welds[x, y].append(index)
            last_vertex = index
            return index

        source = []
        for road, (points, _) in enumerate(roads):
            if len(points) < 2:
                continue
            closed = points[0][:3] == points[-1][:3]
            a = tuple(points[0][:4])
            valid_a = len(a) == 4 and valid_point(a[:3])
            for index, right in enumerate(points[1:]):
                b = tuple(right[:4])
                valid_b = len(b) == 4 and valid_point(b[:3])
                if valid_a and valid_b:
                    length = distance(a, b)
                    if length >= 0.08:
                        ends = self.WELD / length if not closed else 0.0
                        source.append((a, b, road, length, ends if index == 0 else 0.0,
                                       ends if index == len(points) - 2 else 0.0))
                a, valid_a = b, valid_b

        cuts = self.junctions(source) if not runtime else {}
        endpoints = {}
        for index, (a, b, road, _, before, after) in enumerate(source):
            split = [a, *(interpolate(a, b, t) for t in sorted(cuts.get(index, ()))), b]
            for left, right in zip(split, split[1:]):
                length = distance(left, right)
                if length < 0.0001:
                    continue
                i, j = vertex(left), vertex(right)
                edge = Segment(left, right, i, j, road)
                segment_index = len(self.segments)
                self.segments.append(edge)
                if i != j:
                    weight = distance(self.nodes[i], left) + length + distance(right, self.nodes[j])
                    self.links[i].append((j, weight, left, right, road))
                    self.links[j].append((i, weight, right, left, road))
                cells = self.segment_cells(left, right)
                if cells is None:
                    self.long.append(segment_index)
                else:
                    for cell in cells:
                        self.cells[cell].append(segment_index)
            if not runtime and before:
                endpoints[vertex(a)] = (a, b)
            if not runtime and after:
                endpoints[vertex(b)] = (b, a)
        self.connect_road_seams(endpoints)

    def connect_road_seams(self, endpoints):
        # Match facing dead ends on the same level, without touching nearby parallel lanes.
        cells = defaultdict(list)
        ends = {i: pair for i, pair in endpoints.items() if len(self.links[i]) == 1}
        for i, (a, _) in ends.items():
            cells[self.segment_cells(a, a)[0]].append(i)
        nearest = {}
        for i, (a, b) in ends.items():
            best = (math.inf, -1)
            for cell in self.segment_cells(a, a, 8):
                for j in cells.get(cell, ()):
                    c, d = ends[j]
                    gap = distance(a, c)
                    if not (self.WELD <= gap <= 8 and abs(a[2] - c[2]) <= max(0.85, 0.15 * gap)):
                        continue
                    dx, dy = c[0] - a[0], c[1] - a[1]
                    toward = (a[0] - b[0]) * dx + (a[1] - b[1]) * dy
                    back = (d[0] - c[0]) * dx + (d[1] - c[1]) * dy
                    if toward >= 0.8 * gap * distance(a, b) and back >= 0.8 * gap * distance(c, d):
                        best = min(best, (gap, j))
            if best[1] != -1:
                nearest[i] = best[1]
        for i, j in nearest.items():
            if i < j and nearest.get(j) == i:
                a, b = ends[i][0], ends[j][0]
                weight = distance(self.nodes[i], a) + distance(a, b) + distance(b, self.nodes[j])
                self.links[i].append((j, weight, a, b, -1))
                self.links[j].append((i, weight, b, a, -1))

    def segment_cells(self, a, b, padding=0):
        x0 = math.floor((min(a[0], b[0]) - padding) / self.CELL)
        y0 = math.floor((min(a[1], b[1]) - padding) / self.CELL)
        x1 = math.floor((max(a[0], b[0]) + padding) / self.CELL)
        y1 = math.floor((max(a[1], b[1]) + padding) / self.CELL)
        if (x1 - x0 + 1) * (y1 - y0 + 1) > 128:
            return None
        return [(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]

    def junctions(self, source):
        cuts = defaultdict(set)
        indexed = defaultdict(list)
        long = []
        directions = [(b[0] - a[0], b[1] - a[1]) for a, b, *_ in source]
        for index, (a, b, road, length, before, after) in enumerate(source):
            cells = self.segment_cells(a, b, self.WELD)
            if cells is None:
                candidates = range(index)
                long.append(index)
            else:
                candidates = set(long)
                for cell in cells:
                    candidates.update(indexed[cell])
                    indexed[cell].append(index)
            dx, dy = directions[index]
            for other in candidates:
                c, d, other_road, other_length, other_before, other_after = source[other]
                if road == other_road:
                    continue
                ex, ey = directions[other]
                determinant = dx * ey - dy * ex
                if abs(determinant) < 0.2 * length * other_length:
                    continue  # Near-parallel roads don't cross here.
                px, py = c[0] - a[0], c[1] - a[1]
                t = (px * ey - py * ex) / determinant
                u = (px * dy - py * dx) / determinant
                if not (-before <= t <= 1 + after and -other_before <= u <= 1 + other_after):
                    continue
                t, u = max(0, min(1, t)), max(0, min(1, u))
                first, second = interpolate(a, b, t), interpolate(c, d, u)
                if abs(first[2] - second[2]) >= self.WELD_HEIGHT or distance(first, second) >= self.WELD:
                    continue
                if 0 < t < 1:
                    cuts[index].add(t)
                if 0 < u < 1:
                    cuts[other].add(u)
        return cuts

    def projections(self, point, radius):
        x, y = point[:2]
        candidates = set(self.long)
        for ix in range(math.floor((x - radius) / self.CELL), math.floor((x + radius) / self.CELL) + 1):
            for iy in range(math.floor((y - radius) / self.CELL), math.floor((y + radius) / self.CELL) + 1):
                candidates.update(self.cells.get((ix, iy), ()))
        for index in sorted(candidates):
            edge = self.segments[index]
            a, b = edge.a, edge.b
            dx, dy = b[0] - a[0], b[1] - a[1]
            t = max(0, min(1, ((x - a[0]) * dx + (y - a[1]) * dy) / (dx * dx + dy * dy)))
            projected = interpolate(a, b, t)
            offset = distance(point, projected)
            if offset <= radius:
                yield index, projected, offset

    def snap(self, point, radius=SNAP, elevation_weight=10):
        nearest = min(self.projections(point, radius),
                      key=lambda hit: hit[2] + min(elevation_weight, abs(point[2] - hit[1][2]) * 0.45),
                      default=None)
        return nearest[:2] if nearest else None

    def waypoint_match(self, point, radius, gap=False):
        match = self.snap(point, min(radius, 3) if gap else radius, elevation_weight=2.0)
        return None if gap and match and abs(match[1][2] - point[2]) > 2.5 else match

    def waypoint_leg(self, start, end):
        span = distance(start[1], end[1])
        limit = span + min(120, max(16, span * 0.5))
        # Try the road along the waypoint line before looking farther to either side.
        for width in (6, min(23, max(12, span * 0.13)), min(55, max(18, span * 0.4))):
            path = self.route(start, end, width=width, limit=limit)
            if path is not None:
                return path
        road = self.segments[start[0]].road
        if road == self.segments[end[0]].road:
            # The line through a clear bend can sit well off the direct chord.
            return self.route(start, end, limit=limit, road=road)
        return None

    def route(self, start, end, *, width=None, limit=math.inf, road=None):
        first, origin = start
        last, target = end
        if first == last:
            return [origin, target]
        dx, dy = target[0] - origin[0], target[1] - origin[1]
        span_squared = dx * dx + dy * dy

        def inside(point):
            if width is None:
                return True
            x, y = point[0] - origin[0], point[1] - origin[1]
            t = max(0, min(1, (dx * x + dy * y) / span_squared)) if span_squared else 0
            return (x - t * dx)**2 + (y - t * dy)**2 <= width**2

        start_edge, end_edge = self.segments[first], self.segments[last]
        costs, back, pending, destinations = {}, {}, [], {}
        for node, point in ((start_edge.start, start_edge.a), (start_edge.end, start_edge.b)):
            if not inside(point) or not inside(self.nodes[node]):
                continue
            cost = distance(origin, point) + distance(point, self.nodes[node])
            if cost < costs.get(node, math.inf):
                costs[node] = cost
                back[node] = (None, origin, point)
                heapq.heappush(pending, (cost + distance(self.nodes[node], target), cost, node))
        for node, point in ((end_edge.start, end_edge.a), (end_edge.end, end_edge.b)):
            if not inside(point) or not inside(self.nodes[node]):
                continue
            cost = distance(self.nodes[node], point) + distance(point, target)
            if cost < destinations.get(node, (math.inf, None))[0]:
                destinations[node] = (cost, point)
        if not destinations:
            return None
        winner, best = None, limit
        while pending:
            estimate, cost, node = heapq.heappop(pending)
            if estimate > best:
                break
            if cost != costs[node]:
                continue
            if node in destinations:
                potential = cost + destinations[node][0]
                if potential < best or (winner is None and potential == best):
                    winner, best = node, potential
            for neighbor, weight, a, b, edge_road in self.links[node]:
                if road is not None and edge_road != road:
                    continue
                candidate = cost + weight
                estimate = candidate + distance(self.nodes[neighbor], target)
                if (estimate <= best and candidate < costs.get(neighbor, math.inf)
                        and inside(a) and inside(b) and inside(self.nodes[neighbor])):
                    costs[neighbor] = candidate
                    back[neighbor] = (node, a, b)
                    heapq.heappush(pending, (estimate, candidate, neighbor))
        if winner is None:
            return None
        route = [target, destinations[winner][1]]
        while winner is not None:
            route.append(self.nodes[winner])
            winner, a, b = back[winner]
            route.extend((b, a))
        return [point for point, _ in groupby(reversed(route))]


@dataclass(frozen=True)
class Polyline:
    points: tuple[Point, ...]

    @cached_property
    def xy_bytes(self):
        from array import array

        xy = chain.from_iterable(map(itemgetter(0, 1), self.points))
        return memoryview(array("d", xy)).cast("B")

    def _section(self, start, stop):
        x, y, *_ = zip(*self.points[start:stop])
        return start, stop, min(x), min(y), max(x), max(y)

    @cached_property
    def sections(self):
        count = len(self.points)
        return [self._section(start, min(count, start + 65)) for start in range(0, count - 1, 64)]

    def preserve_sections(self, previous, prefix, suffix):
        """Reuse bounds for proven unchanged points on the same section grid."""
        if "sections" in self.__dict__:
            return
        count = len(self.points)
        shift = count - len(previous.points)
        reusable = previous.sections
        result = []
        for start in range(0, count - 1, 64):
            stop = min(count, start + 65)
            if stop <= prefix and reusable[start // 64][1] == stop:
                result.append(reusable[start // 64])
            elif start >= count - suffix and shift % 64 == 0:
                section = reusable[(start - shift) // 64]
                result.append((start, stop, *section[2:]) if shift else section)
            else:
                result.append(self._section(start, stop))
        self.__dict__["sections"] = result

    def visible_ranges(self, bounds):
        if bounds is None:
            yield 0, len(self.points)
            return
        left, bottom, right, top = bounds
        start = end = None
        for first, last, west, south, east, north in self.sections:
            if west <= right and east >= left and south <= top and north >= bottom:
                start = first if start is None else start
                end = last
            elif start is not None:
                yield start, end
                start = end = None
        if start is not None:
            yield start, end

    def visible_lines(self, bounds):
        for start, stop in self.visible_ranges(bounds):
            yield self.points[start:stop]


@dataclass
class Leg:
    points: list[Point]
    length: float
    road: bool
    guide: list[Point] | None

    @cached_property
    def guide_bounds(self):
        x, y, *_ = zip(*self.guide)
        return min(x), min(y), max(x), max(y)

    @cached_property
    def guide_strokes(self):
        runs = []
        run = []
        guide = self.guide or ()
        offsets = map(distance, guide, self.points)
        for index, (start_offset, end_offset) in enumerate(pairwise(offsets)):
            if max(start_offset, end_offset) > 0.24:
                if not run:
                    run.append(guide[index])
                run.append(guide[index + 1])
            elif run:
                runs.append(Polyline(tuple(run)))
                run = []
        if run:
            runs.append(Polyline(tuple(run)))
        return tuple(runs)

    def visible_guides(self, bounds):
        for stroke, start, stop in self.visible_guide_ranges(bounds):
            yield stroke.points[start:stop]

    def visible_guide_ranges(self, bounds):
        if not self.guide:
            return
        if bounds is not None:
            left, bottom, right, top = bounds
            west, south, east, north = self.guide_bounds
            if west > right or east < left or south > top or north < bottom:
                return
        for stroke in self.guide_strokes:
            for start, stop in stroke.visible_ranges(bounds):
                yield stroke, start, stop


def route_bounds(sections):
    bounds = list(sections)
    if bounds:
        west, south, east, north = zip(*bounds)
        return min(west), min(south), max(east), max(north)


@dataclass
class Plan:
    waypoints: list
    legs: list[Leg]
    length: float
    line: tuple[Point, ...] = ()
    issue: str = ""
    vertices: tuple[int, ...] = ()

    @cached_property
    def centerline(self):
        return Polyline(self.line)

    @cached_property
    def driving_bounds(self):
        if not self.legs:
            return None
        if self.line:
            if len(self.line) == 1:
                x, y = self.line[0][:2]
                return x, y, x, y
            return route_bounds(section[2:] for section in self.centerline.sections)
        return route_bounds((x, y, x, y) for leg in self.legs for x, y, *_ in leg.points)

    @cached_property
    def driving_guide_bounds(self):
        return route_bounds(leg.guide_bounds for leg in self.legs if leg.guide)

    @cached_property
    def native_guide_geometry(self):
        from array import array

        points, ranges = bytearray(), array("i")
        for leg in self.legs:
            for stroke in leg.guide_strokes:
                start = len(points) // 16
                points.extend(stroke.xy_bytes)
                ranges.extend((start, len(points) // 16))
        return points, ranges

    @cached_property
    def driving_strokes(self):
        return Lock(), OrderedDict()

    def driving_stroke(self, first, last, scale):
        """Reuse the driving view's existing one-pixel spacing at this scale."""
        key = first, last, scale
        lock, cached = self.driving_strokes
        with lock:
            if key in cached:
                cached.move_to_end(key)
                return cached[key]
        stroke = compact_stroke(self.line[first:last], 1 / (scale * scale))
        if stroke is not None and len(stroke.points) > DRIVING_STROKE_CACHE_POINTS:
            return stroke
        with lock:
            cached[key] = stroke
            cached.move_to_end(key)
            # A tightly folded route can intersect the view in dozens of ranges.
            # Bound both their count and the point references they retain.
            points = sum(len(item.points) for item in cached.values() if item is not None)
            while len(cached) > DRIVING_STROKE_CACHE_ENTRIES or points > DRIVING_STROKE_CACHE_POINTS:
                _, expired = cached.popitem(last=False)
                if expired is not None:
                    points -= len(expired.points)
        return stroke


def compact_stroke(points, minimum):
    # Projection preserves distances up to a uniform scale. At an exact pixel
    # tie, let the renderer apply its original screen-space comparison.
    kept = [points[0]]
    epsilon = minimum * 1e-8
    for point in points[1:]:
        dx, dy = point[0] - kept[-1][0], point[1] - kept[-1][1]
        squared = dx * dx + dy * dy
        if abs(squared - minimum) <= epsilon:
            return None
        if squared >= minimum:
            kept.append(point)
    if points[-1][:2] != kept[-1][:2]:
        kept.append(points[-1])
    return Polyline(tuple(kept))


def sample(points):
    lengths = list(accumulate(starmap(distance, pairwise(points)), initial=0.0))
    length = lengths[-1]
    if length < 0.2:
        return [], 0.0
    count = min(720, max(1, math.ceil(length / 3.5)))
    index = 1
    sampled = [points[0]]
    for i in range(1, count):
        d = length * i / count
        index = bisect_left(lengths, d, lo=index)
        span = lengths[index] - lengths[index - 1]
        fraction = (d - lengths[index - 1]) / span if span else 0
        sampled.append(interpolate(points[index - 1], points[index], fraction))
    return [*sampled, points[-1]], length


def corner_angles(points, probe):
    turns = []
    for i, p in enumerate(points):
        a, b = points[max(0, i - probe)], points[min(len(points) - 1, i + probe)]
        ux, uy, vx, vy = p[0] - a[0], p[1] - a[1], b[0] - p[0], b[1] - p[1]
        turns.append(math.atan2(ux * vy - uy * vx, ux * vx + uy * vy))
    return turns


def suggested_line(points, length):
    spacing = max(0.5, length / max(1, len(points) - 1))
    turns = corner_angles(points, max(1, round(10 / spacing)))
    lead = max(2, round(22 / spacing))
    offsets = [0.0] * len(points)
    i = 1
    while i < len(points) - 1:
        if abs(turns[i]) < 0.14:
            i += 1
            continue
        start, direction = i, math.copysign(1, turns[i])
        while i < len(points) - 1 and direction * turns[i] >= 0.1:
            i += 1
        total = sum(abs(turns[j]) for j in range(start, i))
        apex = sum(j * abs(turns[j]) for j in range(start, i)) / total
        near, far = max(0, start - lead), min(len(points) - 1, i - 1 + lead)
        for j in range(near + 1, far):
            phase = (j - near) / (apex - near) if j < apex else (far - j) / (far - apex)
            offset = direction * (-math.sin(2 * math.pi * phase) * 0.65 + phase**4 * 0.85)
            if abs(offset) > abs(offsets[j]):
                offsets[j] = max(-1, min(1, offset))
    guide = []
    for i, p in enumerate(points):
        a, b = points[max(0, i - 1)], points[min(len(points) - 1, i + 1)]
        span = distance(a, b)
        offset = offsets[i] * max(0, min(4, p[3] / 2 - 1.2))
        guide.append((p[0] - (b[1] - a[1]) * offset / span, p[1] + (b[0] - a[0]) * offset / span, p[2], p[3])
                     if span > 0.05 else p)
    return guide


def plan_route(route, graph, radius=MAX_WAYPOINT_SNAP, *, legacy=False, prefix=None):
    if route.line:
        vertices = route.vertices or locate_vertices(route.points, route.line)
        return road_plan([(*point, 0) for point in route.points], route.line, vertices=vertices)
    if legacy:
        return legacy_plan(route, graph)
    if not route.points:
        return road_plan([], ())
    shared = 0
    if prefix and prefix.vertices:
        for new, previous in zip(route.points, prefix.waypoints):
            if new != previous[:3]:
                break
            shared += 1
    if shared:
        waypoints = prefix.waypoints[:shared]
        vertices = list(prefix.vertices[:shared])
        line = list(prefix.line[:vertices[-1] + 1])
        start = None
        if shared < len(route.points) or route.loop:
            start = graph.waypoint_match(route.points[shared - 1], MAX_WAYPOINT_SNAP, shared - 1 in route.gaps)
    else:
        start = graph.waypoint_match(route.points[0], radius)
        if start is None:
            return road_plan([], (), "start")
        waypoints = [(*route.points[0], start[1][3])]
        line, vertices, shared = waypoints.copy(), [0], 1

    def result(issue=""):
        return road_plan(waypoints, tuple(line), issue, tuple(vertices))

    for index in range(shared, len(route.points)):
        point = route.points[index]
        gap = index in route.gaps
        end = graph.waypoint_match(point, radius, gap)
        if end is None and not gap:
            return result("offroad")
        previous = waypoints[-1]
        target = (*point, end[1][3] if end else 0)
        if distance(previous, target) < 0.2 and abs(previous[2] - target[2]) < graph.WELD_HEIGHT:
            return result("duplicate")
        if gap:
            if distance(previous, target) > MAX_GAP_METRES:
                return result("gap_length")
            extend_line(line, ((*previous[:3], 0), (*target[:3], 0)), target)
        elif start is None:
            return result("gap_start")
        else:
            section = graph.waypoint_leg(start, end)
            if section is None:
                if abs(previous[2] - target[2]) > 4 and distance(previous, target) <= MAX_GAP_METRES + 20:
                    issue = "layer"
                else:
                    issue = "bend" if graph.route(start, end) else "connection"
                return result(issue)
            extend_line(line, section, target)
        start = end
        waypoints.append(target)
        vertices.append(len(line) - 1)
    if route.loop and len(waypoints) >= 3:
        first = graph.waypoint_match(route.points[0], MAX_WAYPOINT_SNAP)
        section = graph.waypoint_leg(start, first) if start and first else None
        if section is None:
            return result("loop")
        extend_line(line, section, waypoints[0])
    return result()


def extend_line(line, section, target):
    for point in (*section, target):
        if point != line[-1]:
            line.append(point)


def move_waypoint(route, preview, index, target, graph, radius):
    points = (*route.points[:index], target, *route.points[index + 1:])
    edited = replace(route, points=points, line=(), vertices=())
    sources = [*range(index), None, *range(index + 1, len(points))]
    return rebuild_waypoint_legs(route, edited, preview, sources, index, graph, radius)


def insert_waypoint(route, preview, index, target, graph, radius):
    gaps = tuple(gap + (gap >= index) for gap in route.gaps)
    edited = replace(route, points=(*route.points[:index], target, *route.points[index:]),
                     line=(), gaps=gaps, vertices=())
    sources = [*range(index), None, *range(index, len(route.points))]
    return edited, rebuild_waypoint_legs(route, edited, preview, sources, index, graph, radius)


def remove_waypoint(route, preview, index, graph):
    points = (*route.points[:index], *route.points[index + 1:])
    loop = route.loop and len(points) >= 3
    # Gaps mark the incoming leg. If its endpoint is removed, the merged
    # leg still contains that gap unless the gap fell before the new start.
    gaps = tuple(sorted({gap - (gap > index) for gap in route.gaps
                         if 0 < gap - (gap > index) < len(points)}))
    edited = replace(route, points=points, loop=loop, line=(), gaps=gaps, vertices=())
    if not points or len(preview.vertices) != len(route.points) or preview.issue:
        return edited, plan_route(edited, graph)
    kept = [vertex for slot, vertex in enumerate(preview.vertices) if slot != index]
    first, last = kept[0], kept[-1]
    if first == 0 and (loop or (not route.loop and last == len(preview.line) - 1)):
        return edited, replace(preview, waypoints=[preview.line[vertex] for vertex in kept], vertices=tuple(kept))
    if loop:
        line = (*preview.line[first:], *preview.line[1:first + 1])
    else:
        line = preview.line[first:last + 1]
    vertices = tuple(vertex - first for vertex in kept)
    return edited, road_plan([line[vertex] for vertex in vertices], line, vertices=vertices)


def rebuild_waypoint_legs(original, edited, preview, sources, changed, graph, radius):
    if preview.issue or len(preview.vertices) != len(original.points) or len(edited.points) == 1:
        return plan_route(edited, graph, radius=radius)

    target = edited.points[changed]
    anchor = graph.waypoint_match(target, radius, changed in edited.gaps)
    if anchor is None and changed not in edited.gaps:
        return replace(preview, issue="offroad")
    waypoints = [(*target, anchor[1][3] if anchor else 0) if slot is None
                 else preview.line[preview.vertices[slot]] for slot in sources]
    line, vertices = [waypoints[0]], [0]
    count = len(waypoints) - 1 + int(edited.loop and len(waypoints) >= 3)
    for start in range(count):
        end = (start + 1) % len(waypoints)
        if changed in (start, end):
            first, last = waypoints[start], waypoints[end]
            gaps = tuple(i for i, slot in enumerate((start, end)) if slot in edited.gaps)
            pinned = Plan([first], [], 0.0, (first,), vertices=(0,))
            leg = plan_route(Route((first[:3], last[:3]), gaps=gaps), graph,
                             radius=MAX_WAYPOINT_SNAP, prefix=pinned)
            if leg.issue:
                return replace(preview, issue=leg.issue)
            extend_line(line, leg.line[1:-1], last)
        else:
            stop = preview.vertices[sources[end]] + 1 if end else len(preview.line)
            line.extend(preview.line[preview.vertices[sources[start]] + 1:stop])
        if end:
            vertices.append(len(line) - 1)
    return road_plan(waypoints, tuple(line), vertices=tuple(vertices))


def road_plan(waypoints, line, issue="", vertices=()):
    points, length = sample(line) if len(line) >= 2 else ([], 0.0)
    legs = [Leg(points, length, True, suggested_line(points, length))] if points else []
    return Plan(waypoints, legs, length, line, issue, vertices)


def legacy_plan(route, graph):
    matches = [graph.snap(point) for point in route.points]
    waypoints = [(*p, match[1][3] if match else 0) for match, p in zip(matches, route.points)]
    if not waypoints:
        return road_plan([], ())
    line, vertices = [waypoints[0]], [0]
    count = len(waypoints) - 1 + int(route.loop and len(waypoints) >= 3)
    for i in range(count):
        j = (i + 1) % len(waypoints)
        path = graph.route(matches[i], matches[j]) if matches[i] and matches[j] else None
        extend_line(line, path or ((*waypoints[i][:3], 0), (*waypoints[j][:3], 0)), waypoints[j])
        if j != 0:
            vertices.append(len(line) - 1)
    return road_plan(waypoints, tuple(line), vertices=tuple(vertices))


def markers_for(plan):
    """A sparse, bounded series of forward chevrons for the 3D road view."""
    result = []
    spacing = max(14, plan.length / 180)
    for leg in plan.legs:
        sample_spacing = max(0.5, leg.length / max(1, len(leg.points) - 1))
        turns = corner_angles(leg.points, max(1, round(10 / sample_spacing)))
        lookahead = max(1, round(15 / sample_spacing))
        travel = spacing
        for i, (a, b) in enumerate(zip(leg.points, leg.points[1:])):
            d = distance(a, b)
            travel += d
            if travel < spacing or d < 0.05:
                continue
            travel %= spacing
            kind = "road" if leg.road and max(a[3], b[3]) > 0 else "manual"
            bend = max(map(abs, turns[max(0, i - 1):i + lookahead + 1]))
            result.append((*a[:3], (b[0] - a[0]) / d, (b[1] - a[1]) / d, kind, bend))
            if leg.guide and distance(a, leg.guide[i]) > 0.35:
                p, q = leg.guide[i:i + 2]
                travel_on_guide = distance(p, q)
                if travel_on_guide > 0.05:
                    result.append((*p[:3], (q[0] - p[0]) / travel_on_guide, (q[1] - p[1]) / travel_on_guide, "guide"))
            if len(result) >= 400:
                return result[:400]
    return result
