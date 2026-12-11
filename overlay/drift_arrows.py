"""Short-lived single-player chevrons drawn through built-in BeamNG tools."""

import math


NEARBY = 12
SHOW_RADIUS = 155
ARROW_MODES = {"both": "Both", "drift": "Drift line", "route": "Drift route"}
DRIFT_COLOR = (192, 112, 255, 220)
ROUTE_COLORS = ((0.30, (45, 169, 255, 220)), (0.62, (255, 199, 52, 220)),
                (1.10, (255, 128, 34, 220)), (math.inf, (255, 65, 58, 226)))
ARROW_KINDS = {
    "both": ("road", "manual", "guide"),
    "drift": ("guide",),
    "route": ("road", "manual"),
}


def marker_color(marker):
    if marker[5] == "guide":
        return DRIFT_COLOR
    tightness = marker[6] if len(marker) > 6 else 0
    return next(color for threshold, color in ROUTE_COLORS if tightness < threshold)


def point(x, y, z):
    return {"x": x, "y": y, "z": z}


class RoadArrows:
    def __init__(self, api):
        self.api = api
        self.revision = None
        self.projected = {}
        self.visible = 0

    def update(self, level, revision, markers, player, still_allowed, *, mode="both"):
        if not still_allowed():
            return None
        if self.revision != revision:
            self.revision = revision
            self.projected.clear()
        if not markers and not self.visible:
            return None
        if self.api.current_level() != level or not still_allowed():
            return "Road arrows waiting for BeamNG MCP"

        candidates = []
        kinds = ARROW_KINDS[mode]
        for i, marker in enumerate(markers):
            if marker[5] not in kinds:
                continue
            d2 = (marker[0] - player.x)**2 + (marker[1] - player.y)**2
            if 36 < d2 <= SHOW_RADIUS**2 and abs(marker[2] - player.z) < 90:
                candidates.append((d2, i))
        wanted = [i for _, i in sorted(candidates)[:NEARBY]]
        missing = [i for i in wanted if i not in self.projected]
        if missing:
            rays = [ray for i in missing for ray in self.rays(markers[i])]
            found = self.api.road_tools(rays)
            if found is None:
                return "Could not project road arrows"
            if not still_allowed():
                return None
            for index, i in enumerate(missing):
                self.projected[i] = self.project(found[index*3:index*3+3], markers[i])

        frame = [(*self.projected[i], marker_color(markers[i])) for i in wanted if self.projected[i]]
        if (frame or self.visible) and still_allowed():
            count = self.api.paint_road_chevrons(level, frame)
            if count is None:
                return "Road arrows waiting for BeamNG MCP"
            self.visible = count
            if frame and not count:
                return "BeamNG did not draw the road arrows"
        return "Road arrows active" if self.visible else "Road arrows appear near the route"

    @staticmethod
    def rays(marker):
        x, y, z, dx, dy, kind = marker[:6]
        length, width = (1.2, 0.84) if kind == "guide" else (1.55, 1.22)
        vertices = ((x + dx * length, y + dy * length),
                    (x - dx * length - dy * width, y - dy * length + dx * width),
                    (x - dx * length + dy * width, y - dy * length - dx * width))
        above, below = (26, 70) if kind == "manual" else (2.6, 5.0)
        return [("raycast", {"from": point(vx, vy, z + above), "to": point(vx, vy, z - below)})
                for vx, vy in vertices]

    @staticmethod
    def project(hits, marker):
        if len(hits) != 3:
            return None
        vertices = []
        for hit in hits:
            try:
                if not hit["hit"]:
                    return None
                normal = float(hit["norm"]["z"])
                x, y, z = (float(hit["pt"][key]) for key in ("x", "y", "z"))
                if not all(map(math.isfinite, (x, y, z, normal))) or normal < 0.4:
                    return None
                if marker[5] != "manual" and abs(z - marker[2]) > 4:
                    return None
                vertices.append(point(x, y, z + 0.11))
            except (KeyError, TypeError, ValueError):
                return None
        tip, left, right = (v["z"] for v in vertices)
        if abs(left - right) > 1.6 or abs(tip - (left + right) / 2) > 2.2:
            return None
        return vertices
