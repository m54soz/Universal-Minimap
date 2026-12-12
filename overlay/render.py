"""Cached, world-aligned layers for the native desktop minimap canvas."""

from collections import OrderedDict
from dataclasses import dataclass
from functools import cached_property, lru_cache
import math
from threading import local

from PIL import Image, ImageColor, ImageDraw, ImageFilter, ImageFont
from drift import GUIDE_COLOR, ROAD_COLOR, SAVED_COLOR, distance as point_distance
import ui_theme as theme


PAPER = theme.MAP_BG
ROAD_EDGE = ImageColor.getcolor(theme.BG, "RGBA")
PAVED_ROAD = (166, 184, 187, 255)
DIRT_ROAD = (176, 155, 118, 255)
TRAIL_ROAD = (132, 117, 97, 255)
DRIVING_PADDING = 36
_fonts = local()


def map_font():
    if not hasattr(_fonts, "font"):
        _fonts.font = ImageFont.load_default(size=10)
    return _fonts.font


def visible_resize_area(image, size, left, top, ratio):
    x0, y0 = max(0, math.ceil(left)), max(0, math.ceil(top))
    x1 = min(size[0], math.floor(left + image.width * ratio))
    y1 = min(size[1], math.floor(top + image.height * ratio))
    if x1 <= x0 or y1 <= y0:
        return None
    box = (max(0, (x0 - left) / ratio), max(0, (y0 - top) / ratio),
           min(image.width, (x1 - left) / ratio), min(image.height, (y1 - top) / ratio))
    return (x1 - x0, y1 - y0), box, (x0, y0)


def resize_visible(image, size, left, top, ratio, resampling):
    area = visible_resize_area(image, size, left, top, ratio)
    if area is None:
        return None
    output_size, box, position = area
    return image.resize(output_size, resampling, box=box), position


@dataclass
class Layer:
    image: Image.Image
    left: float
    top: float
    pixels_per_metre: float

    def __post_init__(self):
        # Pillow otherwise converts the entire source layer on each filtered
        # resize or rotation. Keep it premultiplied and convert only the viewport.
        if self.image.mode == "RGBA":
            self.image = self.image.convert("RGBa")

    @cached_property
    def coverage(self):
        bounds = self.image.getbbox()
        if bounds is None:
            return None
        left, top, right, bottom = bounds
        return (self.left + left / self.pixels_per_metre, self.top - bottom / self.pixels_per_metre,
                self.left + right / self.pixels_per_metre, self.top - top / self.pixels_per_metre)

    def covers_view(self, x, y, width, height):
        if self.coverage is None:
            return False
        left, bottom, right, top = self.coverage
        return left <= x + width and right >= x - width and bottom <= y + height and top >= y - height

    def affine(self, size, x, y, scale, angle):
        w, h = size
        cosine = math.cos(angle) * self.pixels_per_metre / scale
        sine = math.sin(angle) * self.pixels_per_metre / scale
        offset_x = (x - self.left) * self.pixels_per_metre - cosine * w / 2 + sine * h / 2
        offset_y = (self.top - y) * self.pixels_per_metre - sine * w / 2 - cosine * h / 2
        return cosine, -sine, offset_x, sine, cosine, offset_y

    def project(self, size, x, y, scale, angle, resampling=Image.Resampling.BILINEAR):
        patch = self.image.transform(size, Image.Transform.AFFINE, self.affine(size, x, y, scale, angle), resampling)
        return patch.convert("RGBA") if patch.mode == "RGBa" else patch

    @cached_property
    def alpha(self):
        return self.image.getchannel("a")

    @cached_property
    def small_rgb_source(self):
        return self.image.convert("RGBA").convert("RGB")

    def resize_opaque(self, size, box):
        if self.image.mode != "RGBa" or self.image.width * self.image.height > 512 * 512:
            return None
        left, top, right, bottom = box
        # Bilinear resize looks farther into the source when downsampling.
        support_x = max(1, (right - left) / size[0])
        support_y = max(1, (bottom - top) / size[1])
        crop = (max(0, math.floor(left - support_x)), max(0, math.floor(top - support_y)),
                min(self.image.width, math.ceil(right + support_x)),
                min(self.image.height, math.ceil(bottom + support_y)))
        if self.alpha.crop(crop).getextrema()[0] != 255:
            return None
        return self.small_rgb_source.resize(size, Image.Resampling.BILINEAR, box=box)

    def project_opaque(self, size, x, y, scale, angle):
        """Skip the grid and blend only when every sampled source pixel is opaque."""
        if self.image.mode != "RGBa":
            return None
        a, b, c, d, e, f = self.affine(size, x, y, scale, angle)
        w, h = size
        xs = c, c + a * w, c + b * h, c + a * w + b * h
        ys = f, f + d * w, f + e * h, f + d * w + e * h
        # Include neighbors used by Pillow's bilinear sampler.
        left, top = math.floor(min(xs)) - 1, math.floor(min(ys)) - 1
        right, bottom = math.ceil(max(xs)) + 1, math.ceil(max(ys)) + 1
        if left < 0 or top < 0 or right > self.image.width or bottom > self.image.height:
            return None
        box = left, top, right, bottom
        if self.alpha.crop(box).getextrema()[0] != 255:
            return None
        source = self.image.crop(box).convert("RGBA").convert("RGB")
        return source.transform(size, Image.Transform.AFFINE, (a, b, c - left, d, e, f - top),
                                Image.Resampling.BILINEAR)

    def north_up_area(self, size, x, y, scale):
        left = size[0] / 2 + (self.left - x) * scale
        top = size[1] / 2 + (y - self.top) * scale
        return visible_resize_area(self.image, size, left, top, scale / self.pixels_per_metre)

    def paint_north_up(self, target, x, y, scale):
        # Resize just the part of the layer drawn into this canvas.
        area = self.north_up_area(target.size, x, y, scale)
        if area is None:
            return
        output_size, box, position = area
        solid = self.resize_opaque(output_size, box)
        if solid is not None:
            target.paste(solid, position)
            return
        patch = self.image.resize(output_size, Image.Resampling.BILINEAR, box=box).convert("RGBA")
        if target.mode == "RGB":
            target.paste(patch, position, patch)
        else:
            target.alpha_composite(patch, position)


def terrain_layer(terrain, adjacent=()):
    (xmin, ymin, xmax, ymax), count, heights, water = terrain
    step = (xmax - xmin) / (count - 1)
    valid = [v for v in heights if v is not None]
    if not valid:
        return None
    low, high = min(valid), max(valid)
    image = Image.new("RGBA", (count, count))
    # Use a world-space fade around the edge of available terrain. A neighboring
    # block on that side keeps the shared edge opaque.
    fade_span = min((xmax - xmin) * 0.22, max(90, min(220, step * 11)))
    epsilon = step * 1.05
    west = [(y0, y1) for x0, y0, x1, y1 in adjacent if x0 < xmin and x1 >= xmin - epsilon]
    east = [(y0, y1) for x0, y0, x1, y1 in adjacent if x1 > xmax and x0 <= xmax + epsilon]
    south = [(x0, x1) for x0, y0, x1, y1 in adjacent if y0 < ymin and y1 >= ymin - epsilon]
    north = [(x0, x1) for x0, y0, x1, y1 in adjacent if y1 > ymax and y0 <= ymax + epsilon]

    # The perpendicular coordinate only decides whether a neighboring block
    # covers this part of the edge.
    def shared_offset(coordinate, edges):
        return fade_span if any(start <= coordinate <= end for start, end in edges) else 0

    columns = []
    for x in range(count):
        east_distance = (count - 1 - x) * step
        west_distance = x * step
        world_x = xmin + west_distance
        columns.append((x, max(0, x - 1), min(count - 1, x + 1), west_distance, east_distance,
                        shared_offset(world_x, south), shared_offset(world_x, north)))
    height_range = max(1, high - low)
    derivative_span = 2 * step
    pixels = []
    for y in range(count - 1, -1, -1):
        south_distance = y * step
        north_distance = (count - 1 - y) * step
        world_y = ymin + south_distance
        west_shared = shared_offset(world_y, west)
        east_shared = shared_offset(world_y, east)
        row = y * count
        below_row = max(0, y - 1) * count
        above_row = min(count - 1, y + 1) * count
        for x, left_col, right_col, west_distance, east_distance, south_shared, north_shared in columns:
            h = heights[row + x]
            if h is None:
                pixels.append((0, 0, 0, 0))
                continue
            left, right = heights[row + left_col], heights[row + right_col]
            below, above = heights[below_row + x], heights[above_row + x]
            dx = (right - left) / derivative_span if left is not None and right is not None else 0
            dy = (above - below) / derivative_span if below is not None and above is not None else 0
            shade = max(0, min(1, (0.45 * dx + 0.55 * dy + 0.7) / math.sqrt(1 + dx * dx + dy * dy)))
            if water is not None and h < water:
                red, green, blue = 23, 54, 72
            else:
                fraction = (h - low) / height_range
                red, green, blue = 36 + fraction * 28, 54 + fraction * 18, 50 + fraction * 20
            distance = min(west_distance + west_shared, east_distance + east_shared,
                           south_distance + south_shared, north_distance + north_shared)
            alpha = 255
            if distance < fade_span:
                blend = distance / fade_span
                alpha = round(255 * blend * blend * (3 - 2 * blend))
            light = 0.67 + shade * 0.50
            pixels.append((round(red * light), round(green * light), round(blue * light), alpha))
    image.putdata(pixels)
    return Layer(image, xmin - step / 2, ymax + step / 2, 1 / step)


def preview_backdrop(level, terrain):
    scene = MapLayers(level, preview_only=True)
    if terrain:
        left = min(tile[0] for tile in terrain)
        bottom = min(tile[1] for tile in terrain)
        right = max(tile[2] for tile in terrain)
        top = max(tile[3] for tile in terrain)
        scale = 640 / max(right - left, top - bottom)
        margin = 5
        image = Image.new("RGBA", (math.ceil((right - left) * scale) + margin * 2,
                                   math.ceil((top - bottom) * scale) + margin * 2))
        draw = ImageDraw.Draw(image)
        for x0, y0, x1, y1, shade in terrain:
            bounds = (margin + round((x0 - left) * scale), margin + round((top - y1) * scale),
                      margin + round((x1 - left) * scale), margin + round((top - y0) * scale))
            draw.rectangle(bounds, fill=(round(39 + shade * 27), round(58 + shade * 22), round(48 + shade * 19), 230))
        scene.terrain.append(Layer(image.filter(ImageFilter.GaussianBlur(2)), left - margin / scale,
                                   top + margin / scale, scale))
    return scene


def outline_points(nodes):
    """Continuous width ribbons from authored control nodes, with shared joins."""
    points = [nodes[0]]
    for node in nodes[1:]:
        if math.hypot(node[0] - points[-1][0], node[1] - points[-1][1]) > 0.001:
            points.append(node)
    if len(points) < 2:
        return []
    normals = []
    for a, b in zip(points, points[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = math.hypot(dx, dy)
        normals.append((-dy / length, dx / length))
    result = []
    closed = points[0][:2] == points[-1][:2]
    for i, (x, y, z, width) in enumerate(points):
        first = normals[i - 1] if i or closed else normals[0]
        second = normals[i] if i < len(normals) else normals[0] if closed else normals[-1]
        nx, ny = first[0] + second[0], first[1] + second[1]
        length = math.hypot(nx, ny)
        if length < 1e-5:
            nx, ny = second
        else:
            nx, ny = nx / length, ny / length
        offset = min(100, max(0.25, width / 2)) / max(0.4, nx * second[0] + ny * second[1])
        result.append((x, y, z, x + nx * offset, y + ny * offset, x - nx * offset, y - ny * offset))
    return result


@dataclass
class RoadRaster:
    layer: Layer
    x: float
    y: float
    scale: float
    draw_radius: float
    allowed_movement: float
    includes_terrain: bool = False
    grid_spacing: int | float | None = None

    def contains(self, x, y, radius):
        return max(abs(self.x - x), abs(self.y - y)) + radius <= self.draw_radius


class MapLayers:
    CELL = 256
    DRIVING_SIDE = 3072
    TILE_SIDE = 512
    TILE_COUNT = 28

    def __init__(self, level, *, preview_only=False):
        self.level = level
        self.preview_only = preview_only
        self.driving_layer = None
        self.driving_tiles = OrderedDict()
        self.driving_tile_settings = None
        bounds = [sample[0] for sample in level.terrain]
        self.terrain = []
        for index, sample in enumerate(level.terrain):
            layer = terrain_layer(sample, bounds[:index] + bounds[index + 1:])
            if layer:
                self.terrain.append(layer)
        self.cells, self.long, self.segments, self.segment_bounds = {}, [], [], []
        min_x = min_y = math.inf
        max_x = max_y = -math.inf
        for nodes, grip in level.roads:
            samples = outline_points(nodes)
            for left, right in zip(samples, samples[1:]):
                segment = left, right, grip
                i = len(self.segments)
                self.segments.append(segment)
                xa, xb = min(left[3], left[5], right[3], right[5]), max(left[3], left[5], right[3], right[5])
                ya, yb = min(left[4], left[6], right[4], right[6]), max(left[4], left[6], right[4], right[6])
                self.segment_bounds.append((xa, ya, xb, yb))
                min_x, max_x = min(min_x, xa), max(max_x, xb)
                min_y, max_y = min(min_y, ya), max(max_y, yb)
                x1, x2, y1, y2 = (math.floor(v / self.CELL) for v in (xa, xb, ya, yb))
                if (x2 - x1 + 1) * (y2 - y1 + 1) > 128:
                    self.long.append(i)
                    continue
                for ix in range(x1, x2 + 1):
                    for iy in range(y1, y2 + 1):
                        self.cells.setdefault((ix, iy), []).append(i)
        self.road_bounds = (min_x, min_y, max_x, max_y) if self.segments else None

    def prepare_driving(self):
        """Draw the whole level once, with a bounded image for large custom maps."""
        if self.driving_layer is not None:
            return
        bounds = [layer.coverage for layer in self.terrain if layer.coverage is not None]
        if self.road_bounds is not None:
            bounds.append(self.road_bounds)
        if not bounds:
            return
        left = min(rect[0] for rect in bounds) - 12
        bottom = min(rect[1] for rect in bounds) - 12
        right = max(rect[2] for rect in bounds) + 12
        top = max(rect[3] for rect in bounds) + 12
        width, height = right - left, top - bottom
        density = min(3, (self.DRIVING_SIDE - 1) / max(width, height))
        size = math.ceil(width * density), math.ceil(height * density)
        try:
            image = Image.new("RGBA", size)
            x, y = left + size[0] / (2 * density), top - size[1] / (2 * density)
            for terrain in self.terrain:
                terrain.paint_north_up(image, x, y, density)
            self.paint_roads(image, range(len(self.segments)), left, top, density, 1, 1)
            self.driving_layer = Layer(image, left, top, density)
        except MemoryError:
            return  # Regional tiles remain available if a whole-map image won't fit.

    def roads(self, x, y, scale, radius, *, include_terrain=False, grid_spacing=None):
        # Reuse this north-up image as the vehicle moves and the camera orbits.
        if grid_spacing is not None:
            return self.driving_roads(x, y, scale, radius, grid_spacing)
        movement = max(60, radius * 0.28)
        extent = radius + movement + 12
        density = min(3 * scale, 1024 / extent)
        side = min(2048, max(4, math.ceil(2 * extent * density)))
        density = side / (2 * extent)
        includes_terrain = bool(include_terrain and self.terrain)
        image = Image.new("RGBA", (side, side))
        left, top = x - extent, y + extent
        ids = self.road_ids(left, y - extent, x + extent, top)
        outline_width = max(1, round(1.15 * density / scale))
        center_width = max(1, round(density / scale))
        self.paint_roads(image, ids, left, top, density, outline_width, center_width)
        # Filter the supersampled roads once when the cache is built. Rotation
        # can then use the cheaper bilinear transform on each displayed frame.
        display_side = min(side, max(4, math.ceil(3.5 * extent * scale)))
        if display_side < side:
            image = image.convert("RGBa").resize((display_side, display_side), Image.Resampling.LANCZOS)
            density = display_side / (2 * extent)
        if includes_terrain:
            ground = Image.new("RGBA", image.size)
            for terrain in self.terrain:
                terrain.paint_north_up(ground, x, y, density)
            ground.alpha_composite(image.convert("RGBA"))
            image = ground
        return RoadRaster(Layer(image, left, top, density), x, y, scale, extent, movement, includes_terrain)

    def road_ids(self, left, bottom, right, top):
        ids = set(self.long)
        first_x, last_x = math.floor(left / self.CELL), math.floor(right / self.CELL)
        first_y, last_y = math.floor(bottom / self.CELL), math.floor(top / self.CELL)
        if (last_x - first_x + 1) * (last_y - first_y + 1) <= len(self.cells):
            for ix in range(first_x, last_x + 1):
                for iy in range(first_y, last_y + 1):
                    ids.update(self.cells.get((ix, iy), ()))
        else:
            for (ix, iy), segments in self.cells.items():
                if first_x <= ix <= last_x and first_y <= iy <= last_y:
                    ids.update(segments)
        return sorted(i for i in ids if (
            self.segment_bounds[i][0] <= right and self.segment_bounds[i][2] >= left
            and self.segment_bounds[i][1] <= top and self.segment_bounds[i][3] >= bottom))

    def driving_roads(self, x, y, scale, radius, spacing):
        # Calculate density independently of how much offscreen map is requested.
        # Requests at this zoom reuse the same world pixels as the car moves.
        movement = min(max(96, radius * 0.45), max(16, 1024 / scale - radius - 12))
        extent = radius + movement + 12
        full_side = min(2048, math.ceil(2 * extent * 1.5 * scale))
        density = full_side / (2 * extent)
        # Keep a smaller region ready around the visible map. The tile cache
        # fills in the next strip as needed instead of drawing it all at startup.
        inset = math.floor(movement * 0.48 * density)
        side = full_side - 2 * inset
        left = round((x - extent) * density) + inset
        top = round((-y - extent) * density) + inset
        extent = side / (2 * density)
        settings = density, scale, spacing
        if settings != self.driving_tile_settings:
            self.driving_tiles.clear()
            self.driving_tile_settings = settings
        image = Image.new("RGB", (side, side))
        span = self.TILE_SIDE
        for row in range(top // span, (top + side - 1) // span + 1):
            for column in range(left // span, (left + side - 1) // span + 1):
                key = column, row
                tile = self.driving_tiles.get(key)
                if tile is None:
                    tile = self.paint_driving_tile(column, row, density, scale, spacing)
                    self.driving_tiles[key] = tile
                    if len(self.driving_tiles) > self.TILE_COUNT:
                        self.driving_tiles.popitem(last=False)
                else:
                    self.driving_tiles.move_to_end(key)
                image.paste(tile, (column * span - left, row * span - top))
        world_left, world_top = left / density, -top / density
        layer = Layer(image, world_left, world_top, density)
        return RoadRaster(layer, world_left + extent, world_top - extent, scale, extent, movement * 0.32,
                          bool(self.terrain), spacing)

    def paint_driving_tile(self, column, row, density, scale, spacing):
        # Filter with an overlapping edge so a road crossing two tiles stays continuous.
        pad = 3
        span = self.TILE_SIDE
        side = span + 2 * pad
        left, top = (column * span - pad) / density, -(row * span - pad) / density
        extent = side / (2 * density)
        x, y = left + extent, top - extent
        image = Image.new("RGB", (side, side), PAPER)
        width = max(1, round(density / scale))
        paint_grid(image, x, y, density, 0, spacing, width)
        for terrain in self.terrain:
            if terrain.covers_view(x, y, extent, extent):
                terrain.paint_north_up(image, x, y, density)
        ids = self.road_ids(left, y - extent, x + extent, top)
        self.paint_roads(image, ids, left, top, density, max(1, round(1.15 * density / scale)), width)
        return image.filter(ImageFilter.BoxBlur(0.5)).crop((pad, pad, span + pad, span + pad))

    def paint_roads(self, image, ids, left, top, density, outline_width, center_width):
        canvas = ImageDraw.Draw(image)

        def at(segment, index):
            return ((segment[index] - left) * density, (top - segment[index + 1]) * density)

        layers = {}
        for index in ids:
            a, b, grip = self.segments[index]
            altitude = math.floor((a[2] + b[2]) / 8)
            color = PAVED_ROAD if grip >= 0.9 else DIRT_ROAD if grip >= 0.25 else TRAIL_ROAD
            layers.setdefault(altitude, []).append((at(a, 3), at(b, 3), at(b, 5), at(a, 5),
                                                   at(a, 0), at(b, 0), color))
        for altitude in sorted(layers):
            segments = layers[altitude]
            for a0, b0, b1, a1, *_ in segments:
                canvas.line((a0, b0), fill=ROAD_EDGE, width=outline_width)
                canvas.line((a1, b1), fill=ROAD_EDGE, width=outline_width)
            for a0, b0, b1, a1, start, end, color in segments:
                canvas.polygon((a0, b0, b1, a1), fill=color)
                canvas.line((start, end), fill=color, width=center_width)


def visible_fraction(a, b, width, height):
    left, right = 0.0, 1.0
    for start, end, limit in zip(a, b, (width, height)):
        delta = end - start
        if not delta:
            if start < 0 or start > limit:
                return None
            continue
        near, far = sorted((-start / delta, (limit - start) / delta))
        left, right = max(left, near), min(right, far)
        if left >= right:
            return None
    return left, right


def centerline_paths(route, bounds, view_bounds, scale, compact):
    ranges = route.centerline.visible_ranges(bounds if len(route.line) > 65 else None)
    for first, last in ranges:
        stroke = route.driving_stroke(first, last, scale) if compact and scale is not None else None
        if stroke is None:
            yield route.line[first:last], compact
        else:
            for line in stroke.visible_lines(view_bounds):
                yield line, False


def draw_route(draw, route, project, width, height, drift_guide, saved, font, selected_waypoint=None, *, bounds=None,
               view_bounds=None, scale=None, compact=False):
    color = SAVED_COLOR if saved else ROAD_COLOR
    # The detailed preview rounds every join. The driving view uses a thin,
    # continuous stroke without Python-side arc drawing at each vertex.
    joint = None if compact else "curve"
    full_line = bool(route.line and route.legs) and (saved or all(leg.road for leg in route.legs))
    if full_line:
        for line, needs_compaction in centerline_paths(route, bounds, view_bounds, scale, compact):
            projected = (project(point[0], point[1]) for point in line)
            if needs_compaction:
                point = next(projected)
                on_screen = [point]
                for point in projected:
                    x, y = on_screen[-1]
                    if (point[0] - x) ** 2 + (point[1] - y) ** 2 >= 1:
                        on_screen.append(point)
                if point != on_screen[-1]:
                    on_screen.append(point)
            else:
                on_screen = list(projected)
            draw.line(on_screen, fill="#102437", width=6, joint=joint)
            draw.line(on_screen, fill=color, width=3, joint=joint)
    for leg in route.legs if drift_guide or not full_line else ():
        if not full_line and (saved or leg.road):
            on_screen = [project(*p[:2]) for p in leg.points]
            draw.line(on_screen, fill="#102437", width=6, joint=joint)
            draw.line(on_screen, fill=color, width=3, joint=joint)
        elif not full_line:
            # Keep a coherent dash pattern as the route is zoomed or rotated.
            on_screen = [project(*p[:2]) for p in leg.points]
            travel = 0.0
            for a, b in zip(on_screen, on_screen[1:]):
                length = point_distance(a, b)
                if length < 0.01:
                    continue
                visible = visible_fraction(a, b, width, height)
                if not visible:
                    travel += length
                    continue
                offset, end = (t * length for t in visible)
                first_dash = math.floor((travel + offset) / 10)
                last_dash = math.ceil((travel + end) / 10)
                for dash in range(first_dash, last_dash):
                    start = dash * 10 - travel
                    u, v = max(offset, start) / length, min(end, start + 5) / length
                    if u < v:
                        draw.line(((a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u),
                                   (a[0] + (b[0] - a[0]) * v, a[1] + (b[1] - a[1]) * v)),
                                  fill=color, width=2)
                travel += length
        if drift_guide:
            for run in leg.visible_guides(view_bounds):
                draw.line([project(p[0], p[1]) for p in run], fill=GUIDE_COLOR, width=2)
    for i, p in enumerate(() if saved else route.waypoints):
        x, y = project(*p[:2])
        if not (-8 <= x <= width + 8 and -8 <= y <= height + 8):
            continue
        selected = i == selected_waypoint
        draw.ellipse((x-7, y-7, x+7, y+7), fill="#ffd180" if selected else "#192c47",
                     outline="#fff0cc" if selected else ROAD_COLOR)
        draw.text((x, y), str(i + 1), anchor="mm", font=font, fill="#192c47" if selected else "#f0f5ff")


def map_scale_bar(width, scale, metric=True):
    units_per_metre = 1 if metric else 3.28084
    bar_target = min(64, width / 4)
    distance = max(1, round(bar_target * units_per_metre / scale))
    return f"{distance:,} {'m' if metric else 'ft'}", distance * scale / units_per_metre


def vehicle_arrow(x, y, heading):
    c, s = math.cos(heading), math.sin(heading)
    return [(x + a * c - b * s, y + a * s + b * c) for a, b in ((0, -13), (9, 10), (0, 6), (-9, 10))]


def map_projection(size, x, y, scale, rotation):
    w, h = size
    cosine, sine = math.cos(rotation) * scale, math.sin(rotation) * scale
    cx, cy = w / 2, h / 2

    def at(wx, wy):
        dx, dy = wx - x, wy - y
        return cx + dx * cosine - dy * sine, cy - dx * sine - dy * cosine

    return at


@dataclass(frozen=True)
class DrivingViewport:
    size: tuple
    center: tuple
    scale: float
    rotation: float
    padding: int = DRIVING_PADDING

    @property
    def raster_size(self):
        return tuple(span + 2 * self.padding for span in self.size)

    @property
    def raster_zoom(self):
        return min(self.raster_size) / (2 * self.scale)

    def player_offset(self, pose):
        dx = (pose.x - self.center[0]) * self.scale
        dy = (pose.y - self.center[1]) * self.scale
        cosine, sine = math.cos(self.rotation), math.sin(self.rotation)
        return dx * cosine - dy * sine, -dx * sine - dy * cosine

    def needs_frame(self, offset, rotation):
        turn = abs(math.remainder(rotation - self.rotation, math.tau))
        return max(map(abs, offset)) >= self.padding / 2 or turn * math.hypot(*self.size) / 2 >= 7

    def placement(self, offset):
        dx, dy = offset
        sx = round(min(self.padding, max(-self.padding, dx)))
        sy = round(min(self.padding, max(-self.padding, dy)))
        width, height = self.size
        return (-self.padding - sx, -self.padding - sy), (width / 2 + dx - sx, height / 2 + dy - sy)


class DrivingNavigation:
    """Keep player position and readouts independent of the scrolling bitmap."""

    def __init__(self, canvas):
        self.canvas = canvas
        self.tag = "driving-navigation"
        hidden = dict(tags=(self.tag,), state="hidden")
        self.arrow = canvas.create_polygon((0, 0, 0, 0, 0, 0), fill=theme.ACCENT, outline=theme.BG, width=2, **hidden)
        self.compass = canvas.create_oval(0, 0, 0, 0, fill=theme.BG, outline=theme.EDGE, **hidden)
        self.north = canvas.create_text(0, 0, text="N", fill=theme.TEXT, font=(theme.FONT, 8), **hidden)
        self.scale_bg = canvas.create_rectangle(0, 0, 0, 0, fill=theme.BG, outline=theme.DIVIDER, **hidden)
        self.scale_text = canvas.create_text(0, 0, anchor="nw", fill=theme.TEXT, font=(theme.FONT, 8), **hidden)
        self.scale_line = canvas.create_line(0, 0, 0, 0, fill=theme.MUTED, width=2, **hidden)
        self.speed_bg = canvas.create_rectangle(0, 0, 0, 0, fill=theme.BG, outline=theme.DIVIDER, **hidden)
        self.speed_text = canvas.create_text(0, 0, fill=theme.TEXT, font=(theme.FONT, 8), **hidden)
        self.visible = False
        self.readouts = self.heading = self.marker = self.speed = None

    def hide(self):
        if self.visible:
            self.visible = False
            self.canvas.itemconfigure(self.tag, state="hidden")

    def draw(self, view, player, pose):
        canvas = self.canvas
        if not self.visible:
            self.visible = True
            canvas.itemconfigure(self.tag, state="normal")
        marker = round(player[0], 1), round(player[1], 1), round(pose.heading - view.rotation, 3)
        if marker != self.marker:
            self.marker = marker
            canvas.coords(self.arrow, *(coord for pair in vehicle_arrow(*marker) for coord in pair))
        speed = round(pose.speed * 2.236936)
        if speed != self.speed:
            self.speed = speed
            canvas.itemconfigure(self.speed_text, text=f"{speed} mph")
        width, height = view.size
        heading = view.size, view.rotation
        if heading != self.heading:
            self.heading = heading
            radius = max(12, min(view.size) / 2 - 47)
            nx = width / 2 - math.sin(view.rotation) * radius
            ny = height / 2 - math.cos(view.rotation) * radius
            canvas.coords(self.compass, nx - 9, ny - 9, nx + 9, ny + 9)
            canvas.coords(self.north, nx, ny)
        readouts = view.size, view.scale
        if readouts != self.readouts:
            self.readouts = readouts
            label, bar = map_scale_bar(width, view.scale)
            canvas.coords(self.scale_text, 15, height - 33)
            canvas.itemconfigure(self.scale_text, text=label)
            left, _, right, _ = canvas.bbox(self.scale_text)
            canvas.coords(self.scale_bg, 8, height - 36, 22 + max(right - left, bar), height - 8)
            canvas.coords(self.scale_line, 15, height - 14, 15 + bar, height - 14)
            canvas.coords(self.speed_bg, width - 78, height - 36, width - 8, height - 8)
            canvas.coords(self.speed_text, width - 43, height - 22)


def grid_spacing_for(zoom):
    return 10 ** math.floor(math.log10(zoom / 2))


def paint_grid(image, x, y, scale, rotation, spacing, width=1):
    at = map_projection(image.size, x, y, scale, rotation)
    draw = ImageDraw.Draw(image)
    radius = math.hypot(*image.size) / (2 * scale)
    for xi in range(math.floor((x - radius) / spacing), math.ceil((x + radius) / spacing)):
        wx = xi * spacing
        draw.line((at(wx, y - radius), at(wx, y + radius)), fill="#1e2e3c", width=width)
    for yi in range(math.floor((y - radius) / spacing), math.ceil((y + radius) / spacing)):
        wy = yi * spacing
        draw.line((at(x - radius, wy), at(x + radius, wy)), fill="#1e2e3c", width=width)


def draw_backdrop(size, x, y, rotation, zoom, scene, roads, map_preview, opaque):
    scale = min(size) / (zoom * 2)
    spacing = grid_spacing_for(zoom)
    radius = math.hypot(*size) / (2 * scale)
    cached_view = roads and roads.contains(x, y, radius)
    if (opaque and cached_view and not map_preview and roads.grid_spacing == spacing
            and roads.layer.pixels_per_metre >= scale * 0.999):
        # One native-size sample from an already composited map. No temporary
        # alpha buffers, per-frame ground blending, or low-resolution upscale.
        sampling = (Image.Resampling.NEAREST if roads.layer.pixels_per_metre >= scale * 1.15
                    else Image.Resampling.BILINEAR)
        return roads.layer.project(size, x, y, scale, rotation, sampling)
    driving_layer = scene.driving_layer if scene is not None and not map_preview else None
    if opaque and rotation and driving_layer is not None:
        solid = driving_layer.project_opaque(size, x, y, scale, rotation)
        if solid is not None:
            return solid
    map_image = Image.new("RGB" if opaque else "RGBA", size, PAPER)
    paint_grid(map_image, x, y, scale, rotation, spacing)
    if driving_layer is not None:
        layers = (driving_layer,)
    else:
        use_roads = cached_view and roads.grid_spacing is None
        layers = list(scene.terrain) if scene is not None and not (use_roads and roads.includes_terrain) else []
        if use_roads:
            layers.append(roads.layer)
    for layer in layers:
        if not rotation:
            layer.paint_north_up(map_image, x, y, scale)
        else:
            patch = layer.project(size, x, y, scale, rotation)
            if opaque:
                map_image.paste(patch, (0, 0), patch)
            else:
                map_image.alpha_composite(patch)
    return map_image


@lru_cache(maxsize=256)
def location_label(name):
    font = map_font()
    width = int(font.getlength(name)) + 8
    chip = Image.new("RGBA", (width + 1, 15))
    draw = ImageDraw.Draw(chip)
    draw.rounded_rectangle((0, 0, width, 14), radius=2, fill=theme.SURFACE)
    draw.text((4, 1), name, font=font, fill=theme.TEXT)
    return chip


def draw_trail(draw, trail, project):
    run = []
    for x, y, first in trail:
        if first:
            if len(run) > 1:
                draw.line(run, fill="#58a3aa", width=2)
            run = []
        run.append(project(x, y))
    if len(run) > 1:
        draw.line(run, fill="#58a3aa", width=2)


def draw_map(size, pose, rotation, zoom, scene, roads, trail, metric=True, center=None, route=None, drift_guide=False,
             saved_route=False, selected_waypoint=None, map_preview=False, *, navigation=True, opaque=False,
             compact_route=False):
    w, h = size
    if pose is None and center is None:
        return Image.new("RGB" if opaque else "RGBA", size, PAPER)
    x, y = center or (pose.x, pose.y)
    scale = min(size) / (zoom * 2)
    at = map_projection(size, x, y, scale, rotation)
    cx, cy = w / 2, h / 2
    map_image = draw_backdrop(size, x, y, rotation, zoom, scene, roads, map_preview, opaque)
    draw = ImageDraw.Draw(map_image)
    font = map_font()
    draw_trail(draw, trail, at)
    if scene:
        labels = []
        for wx, wy, name in scene.level.points:
            px, py = at(wx, wy)
            if not (12 < px < w - 12 and 16 < py < h - 16) or math.hypot(px - cx, py - cy) < 24:
                continue
            draw.polygon(((px, py-4), (px+4, py), (px, py+4), (px-4, py)), fill="#eadab6")
            label = location_label(name[:28])
            label_width = label.width - 1
            tx, ty = min(px + 6, w - label_width - 4), py - 7
            if any(abs(tx - lx) < label_width + 20 and abs(ty - ly) < 17 for lx, ly in labels):
                continue
            labels.append((tx, ty))
            if opaque:
                map_image.paste(label, (int(tx), int(ty)), label)
            else:
                map_image.alpha_composite(label, (int(tx), int(ty)))
    if route:
        radius = (math.hypot(w, h) / 2 + 8) / scale
        cosine, sine = abs(math.cos(rotation)), abs(math.sin(rotation))
        horizontal = (w * cosine / 2 + h * sine / 2 + 8) / scale
        vertical = (w * sine / 2 + h * cosine / 2 + 8) / scale
        draw_route(draw, route, at, w, h, drift_guide, saved_route, font, selected_waypoint,
                   bounds=(x - radius, y - radius, x + radius, y + radius),
                   view_bounds=(x - horizontal, y - vertical, x + horizontal, y + vertical),
                   scale=scale, compact=compact_route)
    if pose:
        px, py = at(pose.x, pose.y)
        arrow = vehicle_arrow(px, py, pose.heading - rotation)
        draw.polygon(arrow, fill=theme.ACCENT, outline=theme.BG, width=2)
    if not navigation:
        return map_image
    compass = max(12, min(w, h) / 2 - (20 if map_preview else 47))
    nx, ny = cx - math.sin(rotation) * compass, cy - math.cos(rotation) * compass
    draw.ellipse((nx-9, ny-9, nx+9, ny+9), fill=theme.BG, outline=theme.EDGE)
    draw.text((nx, ny), "N", anchor="mm", font=font, fill=theme.TEXT)
    if h < 46:
        return map_image
    label, bar_width = map_scale_bar(w, scale, metric)
    left = 8
    right = left + 14 + max(bar_width, font.getlength(label))
    draw.rounded_rectangle((left, h - 36, right, h - 8), radius=3, fill=theme.BG, outline=theme.DIVIDER)
    draw.text((left + 7, h - 31), label, font=font, fill=theme.TEXT)
    draw.line((left + 7, h - 14, left + 7 + bar_width, h - 14), fill=theme.MUTED, width=2)
    if pose:
        speed = f"{pose.speed * 2.236936:.0f} mph"
        right = w - 8
        speed_left = right - 16 - font.getlength(speed)
        draw.rounded_rectangle((speed_left, h - 36, right, h - 8), radius=3, fill=theme.BG, outline=theme.DIVIDER)
        draw.text(((speed_left + right) / 2, h - 22), speed, anchor="mm", font=font, fill=theme.TEXT)
    return map_image
