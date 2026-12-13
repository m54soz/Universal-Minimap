"""Cached, world-aligned layers for the native desktop minimap canvas."""

from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import cached_property, lru_cache
from itertools import islice
import math
from array import array
from threading import Lock, local
from time import monotonic
import tkinter as tk

from PIL import Image, ImageColor, ImageDraw, ImageFilter, ImageFont
from drift import GUIDE_COLOR, ROAD_COLOR, SAVED_COLOR, distance as point_distance
from map_cache import (compress_driving_tile, driving_tile_path, raster_cache_path, read_driving_tile, read_driving_tile_pack, read_raster,
                       write_driving_tile_pack, write_driving_tiles, write_raster, xpress_api, xpress_buffer)
from native_raster import (NativeTrail, blur_driving_tile, compose_north_up, has_compact_route, has_guide_clip,
                           has_road_tile, has_route_stroke,
                           pack_pixels, project_rgb, resize_rgb, road_tile, route_stroke)
import ui_theme as theme


PAPER = theme.MAP_BG
GRID_COLOR = "#1e2e3c"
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


def resize_bilinear(image, size, box):
    result = resize_rgb(image, size, box)
    return result if result is not None else image.resize(size, Image.Resampling.BILINEAR, box=box)


@dataclass
class Layer:
    image: Image.Image
    left: float
    top: float
    pixels_per_metre: float
    sparse: bool = False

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
        matrix = self.affine(size, x, y, scale, angle)
        if resampling == Image.Resampling.BILINEAR:
            patch = project_rgb(self.image, size, matrix)
            if patch is not None:
                return patch
        patch = self.image.transform(size, Image.Transform.AFFINE, matrix, resampling)
        return patch.convert("RGBA") if patch.mode == "RGBa" else patch

    @cached_property
    def alpha(self):
        return self.image.getchannel("a")

    @cached_property
    def small_rgb_source(self):
        return self.image.convert("RGBA").convert("RGB")

    def resize_opaque(self, size, box, *, allow_large=False):
        if self.image.mode != "RGBa" or (not allow_large and self.image.width * self.image.height > 512 * 512):
            return None
        left, top, right, bottom = box
        # Bilinear resize looks farther into the source when downsampling.
        support_x = max(1, (right - left) / size[0])
        support_y = max(1, (bottom - top) / size[1])
        crop = (max(0, math.floor(left - support_x)), max(0, math.floor(top - support_y)),
                min(self.image.width, math.ceil(right + support_x)),
                min(self.image.height, math.ceil(bottom + support_y)))
        if allow_large:
            if self.image.crop(crop).getchannel("a").getextrema()[0] != 255:
                return None
            return resize_bilinear(self.image, size, box).convert("RGBA").convert("RGB")
        if self.alpha.crop(crop).getextrema()[0] != 255:
            return None
        return resize_bilinear(self.small_rgb_source, size, box)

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

    def paint_north_up(self, target, x, y, scale, *, blank_target=False):
        # Resize just the part of the layer drawn into this canvas.
        area = self.north_up_area(target.size, x, y, scale)
        if area is not None:
            self.paint_resized(target, *area, blank_target=blank_target)

    def paint_resized(self, target, output_size, box, position, *, blank_target=False):
        solid = self.resize_opaque(output_size, box)
        if solid is not None:
            target.paste(solid, position)
            return
        patch = resize_bilinear(self.image, output_size, box)
        if self.sparse and target.mode == "RGB" and 512 * 512 <= patch.width * patch.height <= 6_000_000:
            self.paste_sparse(target, patch, position)
            return
        patch = patch.convert("RGBA")
        if target.mode == "RGB":
            target.paste(patch, position, patch)
        elif blank_target:
            # The first terrain patch already contains the pixels obtained by blending over transparency.
            target.paste(patch, position)
        else:
            target.alpha_composite(patch, position)

    @staticmethod
    def paste_sparse(target, patch, position):
        # Clip after resizing so the same filter still reaches every road edge.
        # Avoid scanning an extra full alpha plane on very large textures.
        alpha = patch.getchannel("a")
        span = 256
        x, y = position
        for top in range(0, patch.height, span):
            for left in range(0, patch.width, span):
                tile = (left, top, min(left + span, patch.width), min(top + span, patch.height))
                bounds = alpha.crop(tile).getbbox()
                if bounds is not None:
                    l, t, r, b = bounds
                    colored = patch.crop((left + l, top + t, left + r, top + b)).convert("RGBA")
                    target.paste(colored, (x + left + l, y + top + t), colored)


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
    shared_density: bool = False
    driving_owner: object | None = field(default=None, repr=False, compare=False)
    preview_blocks: tuple[int, int, int, int] | None = None

    @cached_property
    def backdrop_pixels(self):
        """Pack the finished road region once for all views that use it."""
        return pack_pixels(self.layer.image, "BGRX")

    def contains(self, x, y, radius):
        return max(abs(self.x - x), abs(self.y - y)) + radius <= self.draw_radius

    def covers_view(self, x, y, half_width, half_height):
        return (abs(self.x - x) + half_width <= self.draw_radius and
                abs(self.y - y) + half_height <= self.draw_radius)

    def covers_preview(self, size, x, y, scale):
        if self.preview_blocks is None:
            return True
        if size is None:
            return False
        bounds = preview_sample_bounds(self.layer, size, x, y, scale)
        if bounds is None:
            return True
        left, top, right, bottom = self.preview_blocks
        return left <= bounds[0] and top <= bounds[1] and right >= bounds[2] and bottom >= bounds[3]

    def covers_rotated_frame(self, size, x, y, scale, angle):
        width, height = size
        cosine, sine = abs(math.cos(angle)), abs(math.sin(angle))
        # Leave source pixels for the interpolation at the edges of the frame.
        margin = 2 / self.layer.pixels_per_metre
        half_width = (width * cosine + height * sine) / (2 * scale) + margin
        half_height = (width * sine + height * cosine) / (2 * scale) + margin
        return self.covers_view(x, y, half_width, half_height)


def preview_sample_bounds(layer, size, x, y, scale, *, lead=0):
    area = layer.north_up_area(size, x, y, scale)
    if area is None:
        return None
    output, (left, top, right, bottom), _ = area
    # Preserve source pixels used by both the bilinear resize and its
    # wider filter when reducing a high-density raster.
    margin = math.ceil(max(1, (right - left) / output[0], (bottom - top) / output[1])
                       + lead * layer.pixels_per_metre / scale) + 2
    width, height = layer.image.size
    return (max(0, math.floor(left) - margin), max(0, math.floor(top) - margin),
            min(width, math.ceil(right) + margin), min(height, math.ceil(bottom) + margin))


class MapLayers:
    ROAD_PAINT_BLOCK = 768
    CELL = 256
    DRIVING_SIDE = 3072
    TILE_SIDE = 512
    TILE_COUNT = 28
    ZOOM_TILE_COUNT = 48
    PREFETCH_TILE_COUNT = 6
    COMPRESSED_TILE_BUDGET = 6 * 1024 * 1024
    RETIRED_TILE_COUNT = 6
    ROAD_EDGE_SAMPLES = 2
    DENSITY_STEPS = 8

    def __init__(self, level, *, preview_only=False):
        self.level = level
        self.preview_only = preview_only
        self.driving_layer = None
        self.driving_overview_smooth = False
        self.pending_driving_cache = None
        self.driving_region_owner = object()
        self.driving_tiles = OrderedDict()
        self.pending_driving_tiles = deque(maxlen=self.TILE_COUNT)
        self.pending_compressed_driving_tiles = OrderedDict()
        self.prefetched_driving_tiles = OrderedDict()
        self.retired_driving_tiles = OrderedDict()
        self.driving_cache_lock = Lock()
        self.compressed_tiles = OrderedDict()
        self.compressed_tile_bytes = 0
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

    def overview_layout(self, *, aligned=False):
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
        density = min(3, (self.DRIVING_SIDE - (2 if aligned else 1)) / max(width, height))
        if aligned:
            left = math.floor(left * density) / density
            top = math.ceil(top * density) / density
        size = math.ceil((right - left) * density), math.ceil((top - bottom) * density)
        return size, left, top, density

    def paint_overview_terrain(self, size, left, top, density):
        image = Image.new("RGBA", size)
        x, y = left + size[0] / (2 * density), top - size[1] / (2 * density)
        for index, terrain in enumerate(self.terrain):
            terrain.paint_north_up(image, x, y, density, blank_target=index == 0)
        return image

    def prepare_driving(self):
        """Draw the whole level once, with a bounded image for large custom maps."""
        if self.driving_layer is not None:
            return
        smooth = self.smooth_overview(cache_only=True)
        if smooth is not None:
            self.driving_layer = smooth
            self.driving_overview_smooth = True
            return
        layout = self.overview_layout()
        if layout is None:
            return
        size, left, top, density = layout
        cache = self.level.cache_entry if self.level.raster_digest else None
        if cache is not None:
            path = raster_cache_path(cache[0])
            pixels = read_raster(path, self.level.raster_digest, size)
            if pixels is not None:
                try:
                    self.driving_layer = Layer(Image.frombytes("RGBa", size, pixels), left, top, density)
                    return
                except MemoryError:
                    del pixels
        try:
            image = self.paint_overview_terrain(*layout)
            self.paint_roads(image, range(len(self.segments)), left, top, density, 1, 1)
            self.driving_layer = Layer(image, left, top, density)
            if cache is not None:
                self.pending_driving_cache = path, self.level.raster_digest
        except MemoryError:
            return  # Regional tiles remain available if a whole-map image won't fit.

    def smooth_overview(self, cancelled=None, *, cache_only=False, ready=None):
        """Share the overview with filtered road edges between the HUD and preview."""
        if cancelled is not None and cancelled.is_set():
            return None
        if self.driving_overview_smooth:
            return self.driving_layer
        digest = self.level.raster_digest
        entry = self.level.cache_entry
        path = raster_cache_path(entry[0]).with_suffix(".preview-aa2-v1.atlas") if entry and digest else None
        if cache_only and path is None:
            return None
        layout = self.overview_layout(aligned=True)
        if layout is None:
            return None
        size, left, top, density = layout
        if path is not None:
            pixels = read_raster(path, digest, size)
            if pixels is not None:
                try:
                    return Layer(Image.frombytes("RGBa", size, pixels), left, top, density)
                except MemoryError:
                    pass
        if cache_only:
            return None
        image = self.paint_overview_terrain(*layout).convert("RGBa")
        if not self.paint_road_tiles(image, left, top, density, 1, 1, cancelled=cancelled, ready=ready):
            return None
        if ready is not None:
            ready.wait()
        if cancelled is not None and cancelled.is_set():
            return None
        if path is not None:
            try:
                write_raster(path, digest, pack_pixels(image, "RGBa"))
            except (OSError, MemoryError, ValueError):
                pass
        return Layer(image, left, top, density)

    def paint_road_tiles(self, image, left, top, density, outline, width, *, blank=False, cancelled=None,
                         blocks=None, ready=None):
        image_width, image_height = image.size
        block = self.ROAD_PAINT_BLOCK
        # The paint margin includes road outlines whose centre lies in a
        # neighbouring block. Only the interior is copied to the overview.
        pad = max(outline, width) + 2
        start_x, start_y, stop_x, stop_y = blocks or (0, 0, image_width, image_height)
        for y in range(start_y, stop_y, block):
            for x in range(start_x, stop_x, block):
                if ready is not None:
                    ready.wait()
                if cancelled is not None and cancelled.is_set():
                    return False
                right, bottom = min(x + block, image_width), min(y + block, image_height)
                a, b = max(x - pad, 0), max(y - pad, 0)
                c, d = min(right + pad, image_width), min(bottom + pad, image_height)
                tile_left, tile_top = left + a / density, top - b / density
                ids = self.road_ids(tile_left, top - d / density, left + c / density, tile_top)
                if ids:
                    patch = Image.new(image.mode, (c - a, d - b)) if blank else image.crop((a, b, c, d))
                    self.paint_sampled_roads(patch, ids, tile_left, tile_top, density, outline, width, blank=blank)
                    image.paste(patch.crop((x - a, y - b, right - a, bottom - b)), (x, y))
        return True

    def save_prepared_driving(self):
        if self.pending_driving_cache is None:
            return
        path, digest = self.pending_driving_cache
        self.pending_driving_cache = None
        layer = self.driving_layer
        try:
            write_raster(path, digest, pack_pixels(layer.image, "RGBa"))
        except (OSError, MemoryError, ValueError):
            pass  # The original map assets still work if the optional raster cannot be written.

    def save_prepared_driving_tiles(self):
        with self.driving_cache_lock:
            pending = self.pending_compressed_driving_tiles
            size = (self.TILE_SIDE, self.TILE_SIDE)
            packed = {path: (size, self.compressed_tiles[key]) for key, path in pending.items()}
            pending.clear()
            queue = self.pending_driving_tiles
            tiles = [queue.popleft() for _ in range(min(len(queue), 8))]
        prepared = {}
        for path, tile in tiles:
            existing = packed.pop(path, None)
            encoded = existing[1] if existing is not None else compress_driving_tile(tile)
            prepared[path] = encoded
            if encoded is not None:
                # Keep tiles from the active region toward the end of the archive.
                packed[path] = tile.size, encoded
        packed_paths = (write_driving_tile_pack(self.level.cache_entry[0],
                                                ((path, size, data) for path, (size, data) in packed.items()))
                        if packed and self.level.cache_entry else set())
        if packed_paths:
            self.__dict__.pop("driving_tile_archive", None)
        remaining = [(path, tile) for path, tile in tiles if path not in packed_paths]
        written = packed_paths | write_driving_tiles(remaining, prepared=prepared)
        with self.driving_cache_lock:
            queue = self.pending_driving_tiles
            duplicates = [(path, tile) for path, tile in queue if path in written]
            if duplicates:
                self.pending_driving_tiles = deque(
                    (item for item in queue if item[0] not in written), maxlen=queue.maxlen)
        for path, tile in (*tiles, *duplicates):
            if path in written:
                tile.driving_tile_path = None

    def roads(self, x, y, scale, radius, *, include_terrain=False, grid_spacing=None, reuse_density=False,
              urgent=False, previous=None, preview_size=None):
        # Reuse this north-up image as the vehicle moves and the camera orbits.
        if grid_spacing is not None:
            if urgent:
                from windows import set_worker_background

                set_worker_background(False)
            try:
                return self.driving_roads(x, y, scale, radius, grid_spacing, reuse_density=reuse_density,
                                          previous=previous)
            finally:
                if urgent:
                    set_worker_background(True)
        movement = max(60, radius * 0.28)
        extent = radius + movement + 12
        density = min(3 * scale, 1024 / extent)
        side = min(2048, max(4, math.ceil(2 * extent * density)))
        density = side / (2 * extent)
        includes_terrain = bool(include_terrain and self.terrain)
        left, top = x - extent, y + extent
        outline_width = max(1, round(1.15 * density / scale))
        center_width = max(1, round(density / scale))
        # Filter the supersampled roads once when the cache is built. Rotation
        # can then use the cheaper bilinear transform on each displayed frame.
        display_side = min(side, max(4, math.ceil(3.5 * extent * scale)))
        if display_side == side and not include_terrain:
            # A large preview hits the texture cap before it can oversample the
            # whole raster. Filter its roads in local blocks at the same density.
            left, top = round(left * density) / density, round(top * density) / density
            image = Image.new("RGBa", (side, side))
            layer = Layer(image, left, top, density, sparse=True)
            blocks = None
            if preview_size is not None:
                bounds = preview_sample_bounds(layer, preview_size, x, y, scale, lead=96)
                if bounds:
                    block = self.ROAD_PAINT_BLOCK
                    a, b, c, d = bounds
                    blocks = (a // block * block, b // block * block,
                              min(side, math.ceil(c / block) * block), min(side, math.ceil(d / block) * block))
                    if blocks == (0, 0, side, side):
                        blocks = None
            ids = self.road_ids(left, top - side / density, left + side / density, top)
            clipped = False
            if ids:
                clipped = self.paint_sampled_roads(image, ids, left, top, density, outline_width, center_width,
                                                   blank=True, blocks=blocks)
            return RoadRaster(layer, left + extent, top - extent, scale, extent, movement,
                              preview_blocks=blocks if clipped else None)
        image = Image.new("RGBA", (side, side))
        ids = self.road_ids(left, y - extent, x + extent, top)
        self.paint_roads(image, ids, left, top, density, outline_width, center_width)
        if display_side < side:
            image = image.convert("RGBa").resize((display_side, display_side), Image.Resampling.LANCZOS)
            density = display_side / (2 * extent)
        if includes_terrain:
            ground = Image.new("RGBA", image.size)
            for terrain in self.terrain:
                terrain.paint_north_up(ground, x, y, density)
            ground.alpha_composite(image.convert("RGBA"))
            image = ground
        return RoadRaster(Layer(image, left, top, density, sparse=not includes_terrain),
                          x, y, scale, extent, movement, includes_terrain)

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

    def driving_roads(self, x, y, scale, radius, spacing, *, reuse_density=False, previous=None):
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
        shared_density = False
        if reuse_density:
            # Round up to a world resolution nearby HUD sizes can share.
            tier = 2 ** (math.ceil(math.log2(density) * self.DENSITY_STEPS) / self.DENSITY_STEPS)
            if math.ceil(2 * (radius + 12) * tier) + 2 <= side:
                density = tier
                left = round(x * density - side / 2)
                top = round(-y * density - side / 2)
                shared_density = True
        extent = side / (2 * density)
        widths = self.driving_stroke_widths(density, scale)
        settings = density, spacing, widths
        image, repair = self.reuse_driving_region(previous, left, top, side, settings)
        span = self.TILE_SIDE
        keys = [(settings, column, row)
                for row in range(top // span, (top + side - 1) // span + 1)
                for column in range(left // span, (left + side - 1) // span + 1)]
        # Refresh the tiles already covering this region before filling misses.
        # A miss must not evict a nearby tile the same request is about to use.
        tiles = self.driving_tiles
        limit = self.ZOOM_TILE_COUNT if reuse_density else self.TILE_COUNT
        for key in keys:
            if key in tiles:
                tiles.move_to_end(key)
        if repair is None:
            image = Image.new("RGB", (side, side))
        # Retained pixels already include the antialiased result from these tiles.
        for key in keys if repair != () else ():
            _, column, row = key
            offset_x, offset_y = column * span - left, row * span - top
            if repair is not None:
                uncovered = tuple((max(x0, offset_x), max(y0, offset_y),
                                   min(x1, offset_x + span), min(y1, offset_y + span))
                                  for x0, y0, x1, y1 in repair
                                  if x0 < offset_x + span and offset_x < x1
                                  and y0 < offset_y + span and offset_y < y1)
                if not uncovered:
                    continue
            tile = tiles.get(key)
            if tile is None:
                prepared = self.prefetched_driving_tiles.pop(key, None)
                if prepared is not None:
                    tile, path = prepared
                else:
                    tile, path = self.load_driving_tile(key, scale, shared_density)
                if path is not None:
                    with self.driving_cache_lock:
                        self.pending_driving_tiles.append((path, tile))
                tiles[key] = tile
            if repair is None:
                image.paste(tile, (offset_x, offset_y))
            else:
                for l, t, r, b in uncovered:
                    box = l - offset_x, t - offset_y, r - offset_x, b - offset_y
                    image.paste(tile.crop(box), (l, t))
        # A zoom burst may alternate between two complete sets of nearby tiles.
        # Retain those sets in memory until the usual layout settle window ends.
        while len(tiles) > limit:
            evicted_key, evicted = tiles.popitem(last=False)
            self.hold_driving_tile(evicted_key, evicted)
        world_left, world_top = left / density, -top / density
        layer = Layer(image, world_left, world_top, density)
        return RoadRaster(layer, world_left + extent, world_top - extent, scale, extent, movement * 0.32,
                          bool(self.terrain), spacing, shared_density, self.driving_region_owner)

    def reuse_driving_region(self, previous, left, top, side, settings):
        density, spacing, widths = settings
        if (previous is None or previous.driving_owner is not self.driving_region_owner
                or previous.layer.pixels_per_metre != density or previous.grid_spacing != spacing
                or self.driving_stroke_widths(density, previous.scale) != widths):
            return None, None
        layer = previous.layer
        dx, dy = round(layer.left * density) - left, round(-layer.top * density) - top
        previous_width, previous_height = layer.image.size
        if dx == dy == 0 and layer.image.size == (side, side):
            return layer.image, ()
        x0, y0 = max(0, dx), max(0, dy)
        x1, y1 = min(side, dx + previous_width), min(side, dy + previous_height)
        if x0 >= x1 or y0 >= y1 or 4 * (x1 - x0) * (y1 - y0) < 3 * side * side:
            return None, None
        # The two images come from the same immutable, pixel-aligned tiles.
        # The old image initializes the overlap. Strips initialize the rest.
        image = Image.new("RGB", (side, side), None)
        image.paste(layer.image, (dx, dy))
        strips = ((0, 0, side, y0), (0, y1, side, side),
                  (0, y0, x0, y1), (x1, y0, side, y1))
        return image, tuple(box for box in strips if box[0] < box[2] and box[1] < box[3])

    def load_driving_tile(self, key, scale, shared_density):
        settings, column, row = key
        density, spacing, widths = settings
        span = self.TILE_SIDE
        tile = self.recover_driving_tile(key, span)
        if tile is not None:
            return tile, None
        path = None
        cache_entry, digest = self.level.cache_entry, self.level.raster_digest
        if cache_entry and digest:
            path = driving_tile_path(cache_entry[0], digest, density, scale, spacing, column, row,
                                     widths=widths if shared_density else None, samples=4 if has_road_tile() else 2)
            tile = read_driving_tile(path, (span, span), archive=self.driving_tile_archive)
        if tile is not None:
            return tile, None
        tile = self.paint_driving_tile(column, row, density, scale, spacing)
        if has_road_tile() and not getattr(tile, "native_road_tile", False):
            path = None
        if path is not None:
            tile.driving_tile_path = path
        return tile, path

    @cached_property
    def driving_tile_archive(self):
        entry = self.level.cache_entry
        return read_driving_tile_pack(entry[0]) if entry and xpress_api("Decompress") is not None else None

    def prepare_next_road_tile(self, roads, x, y, vx, vy):
        """Prepare one tile beyond the current region on the background worker."""
        speed = max(abs(vx), abs(vy))
        if not speed or roads.grid_spacing is None:
            return
        layer = roads.layer
        density, scale = layer.pixels_per_metre, roads.scale
        settings = density, roads.grid_spacing, self.driving_stroke_widths(density, scale)
        span = self.TILE_SIDE
        size = layer.image.width
        lead = min(0.65, 80 / speed)
        left = round((x + lead * vx) * density - size / 2)
        top = round(-(y + lead * vy) * density - size / 2)
        center_column, center_row = x * density / span, -y * density / span
        columns = range(left // span, (left + size - 1) // span + 1)
        rows = range(top // span, (top + size - 1) // span + 1)
        prepared = self.prefetched_driving_tiles
        stale = None
        if len(prepared) >= self.PREFETCH_TILE_COUNT:
            stale = next((key for key in prepared
                          if key[0] != settings or key[1] not in columns or key[2] not in rows), None)
            if stale is None:
                return  # Keep the prepared tiles the vehicle is still approaching.
        cells = ((column, row) for row in rows for column in columns)
        for column, row in sorted(cells, key=lambda cell: (cell[0] + 0.5 - center_column) ** 2
                                  + (cell[1] + 0.5 - center_row) ** 2):
            key = settings, column, row
            if key in self.driving_tiles or key in prepared:
                continue
            prepared[key] = self.load_driving_tile(key, scale, roads.shared_density)
            if stale is not None:
                del prepared[stale]
            return

    def recover_driving_tile(self, key, span):
        with self.driving_cache_lock:
            retired = self.retired_driving_tiles.pop(key, None)
            if retired is not None:
                return retired
            data = self.compressed_tiles.get(key)
            if data is None:
                return None
            self.compressed_tiles.move_to_end(key)
        try:
            expected = 3 * span * span
            pixels = xpress_buffer("Decompress", data, expected)
            if pixels is not None and len(pixels) == expected:
                return Image.frombytes("RGB", (span, span), pixels)
        except (MemoryError, ValueError):
            pass
        with self.driving_cache_lock:
            if self.compressed_tiles.get(key) is data:
                self.compressed_tile_bytes -= len(self.compressed_tiles.pop(key))
                self.pending_compressed_driving_tiles.pop(key, None)
        return None

    def hold_driving_tile(self, key, tile):
        if xpress_api("Compress") is None:
            return
        with self.driving_cache_lock:
            if key in self.compressed_tiles:
                return
            self.retired_driving_tiles[key] = tile
            self.retired_driving_tiles.move_to_end(key)
            if len(self.retired_driving_tiles) > self.RETIRED_TILE_COUNT:
                self.retired_driving_tiles.popitem(last=False)

    def compress_retired_driving_tile(self):
        with self.driving_cache_lock:
            if not self.retired_driving_tiles:
                return
            key, tile = next(iter(self.retired_driving_tiles.items()))
        try:
            data = xpress_buffer("Compress", tile.tobytes(), 128 * 1024)
        except MemoryError:
            data = None
        with self.driving_cache_lock:
            # The map worker may have already restored or dropped this tile.
            if self.retired_driving_tiles.get(key) is not tile:
                return
            del self.retired_driving_tiles[key]
            if data is None:
                return
            self.compressed_tiles[key] = data
            if (path := getattr(tile, "driving_tile_path", None)) is not None:
                self.pending_compressed_driving_tiles[key] = path
            self.compressed_tile_bytes += len(data)
            while self.compressed_tile_bytes > self.COMPRESSED_TILE_BUDGET:
                old_key, previous = self.compressed_tiles.popitem(last=False)
                self.pending_compressed_driving_tiles.pop(old_key, None)
                self.compressed_tile_bytes -= len(previous)

    @staticmethod
    def driving_stroke_widths(density, scale):
        return max(1, round(1.15 * density / scale)), max(1, round(density / scale))

    @cached_property
    def native_road_segments(self):
        packed = array("d")
        for a, b, grip in self.segments:
            packed.extend((*a[3:5], *b[3:5], *b[5:7], *a[5:7], *a[:2], *b[:2],
                           math.floor((a[2] + b[2]) / 8), grip))
        return packed

    def paint_driving_tile(self, column, row, density, scale, spacing):
        # Filter with an overlapping edge so a road crossing two tiles stays continuous.
        pad = 3
        span = self.TILE_SIDE
        side = span + 2 * pad
        left, top = (column * span - pad) / density, -(row * span - pad) / density
        extent = side / (2 * density)
        x, y = left + extent, top - extent
        image = Image.new("RGB", (side, side), PAPER)
        outline, width = self.driving_stroke_widths(density, scale)
        paint_grid(image, x, y, density, 0, spacing, width)
        for terrain in self.terrain:
            if terrain.covers_view(x, y, extent, extent):
                terrain.paint_north_up(image, x, y, density)
        ids = self.road_ids(left, y - extent, x + extent, top)
        native_arguments = None
        if ids and has_road_tile():
            native_arguments = (self.native_road_segments, ids, (column * span, row * span), density,
                                (outline, width), (ROAD_EDGE, PAVED_ROAD, DIRT_ROAD, TRAIL_ROAD))
            if (tile := road_tile(image, *native_arguments, padded=True)) is not None:
                tile.native_road_tile = True
                return tile
        tile = blur_driving_tile(image)
        if tile is None:
            tile = image.filter(ImageFilter.BoxBlur(0.5)).crop((pad, pad, span + pad, span + pad))
        if ids:
            if native_arguments:
                painted = road_tile(tile, *native_arguments)
                if painted is not None:
                    painted.native_road_tile = True
                    return painted
            self.paint_sampled_roads(tile, ids, left + pad / density, top - pad / density, density, outline, width)
        elif has_road_tile():
            tile.native_road_tile = True
        return tile

    def paint_sampled_roads(self, image, ids, left, top, density, outline_width, center_width, *, blank=False,
                            blocks=None):
        # Duplicate the background pixels under the roads. Only the road edges
        # acquire partial coverage when the samples are averaged back down.
        west = south = math.inf
        east = north = -math.inf
        for index in ids:
            x0, y0, x1, y1 = self.segment_bounds[index]
            west, south = min(west, x0), min(south, y0)
            east, north = max(east, x1), max(north, y1)
        margin = max(outline_width, center_width) + 1
        x0 = max(0, math.floor((west - left) * density) - margin)
        x1 = min(image.width, math.ceil((east - left) * density) + margin)
        y0 = max(0, math.floor((top - north) * density) - margin)
        y1 = min(image.height, math.ceil((top - south) * density) + margin)
        if x0 >= x1 or y0 >= y1:
            return
        samples = self.ROAD_EDGE_SAMPLES
        try:
            size = (x1 - x0) * samples, (y1 - y0) * samples
            if blank:
                # The larger preview textures still fit on low-memory
                # hardware. Bound the oversampling scratch allocation.
                if math.prod(size) > 8_000_000:
                    self.paint_road_tiles(image, left, top, density, outline_width, center_width, blank=True,
                                          blocks=blocks)
                    return blocks is not None
                patch = Image.new(image.mode, size)
            else:
                patch = image.crop((x0, y0, x1, y1)).resize(size, Image.Resampling.NEAREST)
            origin = (round(left * density) + x0) * samples, (round(-top * density) + y0) * samples
            self.paint_roads(patch, ids, left, top, density * samples, outline_width * samples,
                             center_width * samples, sample_origin=origin)
            image.paste(patch.reduce(samples), (x0, y0))
        except MemoryError:
            self.paint_roads(image, ids, left, top, density, outline_width, center_width)

    def paint_roads(self, image, ids, left, top, density, outline_width, center_width, *, sample_origin=None):
        canvas = ImageDraw.Draw(image)
        pen = getattr(canvas, "draw", None)
        colors = (ROAD_EDGE, PAVED_ROAD, DIRT_ROAD, TRAIL_ROAD)
        if all(hasattr(pen, name) for name in ("draw_ink", "draw_lines", "draw_polygon")):
            # Use the same Pillow primitives with the fixed colors packed
            # once per image, instead of once per road edge and fill.
            edge, paved, dirt, trail = map(pen.draw_ink, colors)
            line, fill = pen.draw_lines, pen.draw_polygon
        else:
            edge, paved, dirt, trail = colors

            def line(points, color, width):
                canvas.line(points, fill=color, width=width)

            def fill(points, color, _):
                canvas.polygon(points, fill=color)

        if sample_origin is None:
            def at(segment, index):
                return ((segment[index] - left) * density, (top - segment[index + 1]) * density)
        else:
            pixel_left, pixel_top = sample_origin

            def at(segment, index):
                return (math.floor(segment[index] * density) - pixel_left,
                        math.floor(-segment[index + 1] * density) - pixel_top)

        layers = {}
        previous = None
        for index in ids:
            a, b, grip = self.segments[index]
            if a is previous:
                a0, a1, start = b0, b1, end
            else:
                a0, a1, start = at(a, 3), at(a, 5), at(a, 0)
            b0, b1, end = at(b, 3), at(b, 5), at(b, 0)
            previous = b
            altitude = math.floor((a[2] + b[2]) / 8)
            color = paved if grip >= 0.9 else dirt if grip >= 0.25 else trail
            layers.setdefault(altitude, []).append((a0, b0, b1, a1, start, end, color))
        for altitude in sorted(layers):
            segments = layers[altitude]
            for a0, b0, b1, a1, *_ in segments:
                line((a0, b0), edge, outline_width)
                line((a1, b1), edge, outline_width)
            for a0, b0, b1, a1, start, end, color in segments:
                fill((a0, b0, b1, a1), color, 1)
                line((start, end), color, center_width)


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
    for stroke, start, stop, needs_compaction in centerline_ranges(route, bounds, view_bounds, scale, compact):
        yield stroke.points[start:stop], needs_compaction


def centerline_ranges(route, bounds, view_bounds, scale, compact):
    ranges = route.centerline.visible_ranges(bounds if len(route.line) > 65 else None)
    for first, last in ranges:
        stroke = route.driving_stroke(first, last, scale) if compact and scale is not None else None
        if stroke is None:
            yield route.centerline, first, last, compact
        else:
            for start, stop in stroke.visible_ranges(view_bounds):
                yield stroke, start, stop, False


def draw_preview_outline(draw, path, pixels, offset, affected):
    """Draw the six-pixel route stroke, reusing the bearing at adjacent joins."""
    fill = "#102437"
    draw.line(pixels, fill=fill, width=6)
    left, top = offset
    xmin, ymin, xmax, ymax = affected
    # Pillow uses the same filled arc for every join. Resolve the ink once.
    raw_arc = ink = None
    if isinstance(draw, ImageDraw.ImageDraw):
        raw_arc = getattr(draw.draw, "draw_pieslice", None)
        get_ink = getattr(draw, "_getink", None)
        if raw_arc is not None and get_ink is not None:
            ink = get_ink(None, fill)[1]
    incoming = None
    for previous, (x, y), (end_x, end_y) in zip(path, islice(path, 1, None), islice(path, 2, None)):
        # This join cannot reach the pixels that will be copied from the crop.
        if x < xmin - 4 or x > xmax + 4 or y < ymin - 4 or y > ymax + 4:
            incoming = None
            continue
        if incoming is None:
            incoming = math.degrees(math.atan2(x - previous[0], previous[1] - y)) % 360
        outgoing = math.degrees(math.atan2(end_x - x, y - end_y)) % 360
        if incoming != outgoing:
            # Join the outside edges with the same arc as the full Pillow stroke.
            if outgoing - 180 > incoming or (outgoing < incoming and outgoing + 180 > incoming):
                start, end = (outgoing + 90) - 90, (incoming + 90) - 90
            else:
                start, end = (incoming - 90) - 90, (outgoing - 90) - 90
            box = (x - 3 + 1, y - 3 + 1, x + 3 - 1, y + 3 - 1)
            if left or top:
                # Quantize in the original viewport before translating to the crop.
                box = int(box[0]) - left, int(box[1]) - top, int(box[2]) - left, int(box[3]) - top
            if ink is None:
                draw.pieslice(box, start, end, fill=fill)
            else:
                raw_arc(box, start, end, ink, 1)
        incoming = outgoing


def draw_guides(draw, paths, width=2):
    for points in paths:
        draw.line(points, fill=GUIDE_COLOR, width=width)


def draw_route(draw, route, project, width, height, drift_guide, saved, font, selected_waypoint=None, *, bounds=None,
               view_bounds=None, scale=None, compact=False, stroke_scale=1, paint_waypoints=True, repair=None):
    color = SAVED_COLOR if saved else ROAD_COLOR
    # The detailed preview rounds every join. The driving view uses a thin,
    # continuous stroke without Python-side arc drawing at each vertex.
    joint = None if compact else "curve"
    outline, stroke, guide_stroke = (round(pixels * stroke_scale) for pixels in (6, 3, 2))
    preview_bounds = (0, 0, width - 1, height - 1) if joint and outline == 6 else None
    full_line = bool(route.line and route.legs) and (saved or all(leg.road for leg in route.legs))
    if full_line and repair is not None:
        # The repair comes from a single continuous preview stroke. Draw all
        # outlines before the inner lines so crossings have the same colors.
        repair_bounds, offset, affected = repair
        left, top = offset
        interiors = []
        for line in route.centerline.visible_lines(repair_bounds):
            path = [project(point[0], point[1]) for point in line]
            pixels = [(int(px) - left, int(py) - top) for px, py in path]
            draw_preview_outline(draw, path, pixels, offset, affected)
            interiors.append(pixels)
        for pixels in interiors:
            draw.line(pixels, fill=color, width=stroke)
    elif full_line:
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
            if preview_bounds is None:
                draw.line(on_screen, fill="#102437", width=outline, joint=joint)
            else:
                draw_preview_outline(draw, on_screen, on_screen, (0, 0), preview_bounds)
            draw.line(on_screen, fill=color, width=stroke, joint=joint)
    for leg in route.legs if drift_guide or not full_line else ():
        if not full_line and (saved or leg.road):
            on_screen = [project(*p[:2]) for p in leg.points]
            if preview_bounds is None:
                draw.line(on_screen, fill="#102437", width=outline, joint=joint)
            else:
                draw_preview_outline(draw, on_screen, on_screen, (0, 0), preview_bounds)
            draw.line(on_screen, fill=color, width=stroke, joint=joint)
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
                                  fill=color, width=guide_stroke)
                travel += length
        if drift_guide:
            draw_guides(draw, ([project(p[0], p[1]) for p in run] for run in leg.visible_guides(view_bounds)),
                        guide_stroke)
    if not saved and paint_waypoints:
        draw_waypoints(draw, waypoint_positions(route.waypoints, project, width, height), font, selected_waypoint)


def waypoint_positions(waypoints, project, width, height):
    for i, p in enumerate(waypoints):
        x, y = project(*p[:2])
        if -8 <= x <= width + 8 and -8 <= y <= height + 8:
            yield i, x, y


@lru_cache(maxsize=512)
def waypoint_glyph(font, number, start):
    # Match Pillow's fractional text placement so labels keep the same pixels.
    mask, offset = font.getmask2(str(number), "L", anchor="mm", start=start)
    return Image.frombytes("L", mask.size, bytes(mask)), offset


def draw_waypoints(draw, positions, font, selected_waypoint, *, cache_labels=False):
    cacheable = cache_labels and isinstance(font, ImageFont.FreeTypeFont) and draw.fontmode == "L"
    for i, x, y in positions:
        selected = i == selected_waypoint
        draw.ellipse((x-7, y-7, x+7, y+7), fill="#ffd180" if selected else "#192c47",
                     outline="#fff0cc" if selected else ROAD_COLOR)
        color = "#192c47" if selected else "#f0f5ff"
        if cacheable:
            x_fraction, x_integer = math.modf(x)
            y_fraction, y_integer = math.modf(y)
            mask, (offset_x, offset_y) = waypoint_glyph(font, i + 1, (x_fraction, y_fraction))
            draw.bitmap((int(x_integer) + offset_x, int(y_integer) + offset_y), mask, fill=color)
        else:
            draw.text((x, y), str(i + 1), anchor="mm", font=font, fill=color)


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
    cx, cy = w / 2, h / 2
    if rotation == 0:
        def north_up(wx, wy):
            return cx + (wx - x) * scale, cy - (wy - y) * scale

        return north_up
    cosine, sine = math.cos(rotation) * scale, math.sin(rotation) * scale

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
    measured_rotation: float | None = field(default=None, kw_only=True)

    @property
    def raster_size(self):
        return tuple(span + 2 * self.padding for span in self.size)

    @property
    def raster_zoom(self):
        return min(self.raster_size) / (2 * self.scale)

    @property
    def world_half_extents(self):
        width, height = self.size
        cosine, sine = abs(math.cos(self.rotation)), abs(math.sin(self.rotation))
        return ((width * cosine + height * sine) / (2 * self.scale),
                (width * sine + height * cosine) / (2 * self.scale))

    def player_offset(self, pose):
        dx = (pose.x - self.center[0]) * self.scale
        dy = (pose.y - self.center[1]) * self.scale
        cosine, sine = math.cos(self.rotation), math.sin(self.rotation)
        return dx * cosine - dy * sine, -dx * sine - dy * cosine

    def turn_at_edge(self, rotation, *, measured=False):
        previous = self.measured_rotation if measured and self.measured_rotation is not None else self.rotation
        turn = abs(math.remainder(rotation - previous, math.tau))
        return turn * math.hypot(*self.size) / 2

    def needs_frame(self, offset, rotation):
        return max(map(abs, offset)) >= self.padding / 2 or self.turn_at_edge(rotation, measured=True) >= 7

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


def paint_grid(image, x, y, scale, rotation, spacing, width=1, *, viewport=None):
    size, offset = viewport if viewport is not None else (image.size, None)
    project = map_projection(size, x, y, scale, rotation)
    if offset is None:
        at = project
    else:
        def at(wx, wy):
            px, py = project(wx, wy)
            return int(px) - offset[0], int(py) - offset[1]
    draw = ImageDraw.Draw(image)
    radius = math.hypot(*size) / (2 * scale)
    for xi in range(math.floor((x - radius) / spacing), math.ceil((x + radius) / spacing)):
        wx = xi * spacing
        draw.line((at(wx, y - radius), at(wx, y + radius)), fill=GRID_COLOR, width=width)
    for yi in range(math.floor((y - radius) / spacing), math.ceil((y + radius) / spacing)):
        wy = yi * spacing
        draw.line((at(x - radius, wy), at(x + radius, wy)), fill=GRID_COLOR, width=width)


def preview_grid_rows(size, x, y, scale, spacing, bounds=None):
    """Prepare the same one-pixel north-up grid directly in RGBX order."""
    left, top, right, bottom = bounds if bounds is not None else (0, 0, *size)
    width = right - left
    paper = bytes((*ImageColor.getrgb(PAPER), 255))
    grid = bytes((*ImageColor.getrgb(GRID_COLOR), 255))
    vertical = bytearray(paper * width)
    horizontal = grid * width
    radius = math.hypot(*size) / (2 * scale)
    project = map_projection(size, x, y, scale, 0)
    for xi in range(math.floor((x - radius) / spacing), math.ceil((x + radius) / spacing)):
        position = int(project(xi * spacing, y)[0]) - left
        if 0 <= position < width:
            offset = position * 4
            vertical[offset:offset + 4] = grid
    rows = {int(project(x, yi * spacing)[1])
            for yi in range(math.floor((y - radius) / spacing), math.ceil((y + radius) / spacing))}
    normal = bytes(vertical)
    for row in range(top, bottom):
        yield horizontal if row in rows else normal


def draw_backdrop(size, x, y, rotation, zoom, scene, roads, map_preview, opaque):
    scale = min(size) / (zoom * 2)
    spacing = grid_spacing_for(zoom)
    radius = math.hypot(*size) / (2 * scale)
    cached_view = roads and roads.contains(x, y, radius)
    if (opaque and roads and not map_preview and roads.grid_spacing == spacing
            and roads.layer.pixels_per_metre >= scale * 0.999
            and (cached_view or roads.covers_rotated_frame(size, x, y, scale, rotation))):
        # One native-size sample from an already composited map. No temporary
        # alpha buffers, per-frame ground blending, or low-resolution upscale.
        layer = roads.layer
        filtered = project_rgb(layer.image, size, layer.affine(size, x, y, scale, rotation), filtered=True)
        if filtered is not None:
            return filtered
        sampling = (Image.Resampling.NEAREST if layer.pixels_per_metre >= scale * 1.15
                    else Image.Resampling.BILINEAR)
        return layer.project(size, x, y, scale, rotation, sampling)
    driving_layer = scene.driving_layer if scene is not None and not map_preview else None
    if driving_layer is not None:
        return paint_driving_overview(size, x, y, rotation, scale, spacing, driving_layer, opaque)
    layers = backdrop_layers(scene, roads if cached_view and roads.grid_spacing is None else None)
    return paint_backdrop(size, x, y, scale, rotation, spacing, layers, opaque, exact_composite=map_preview)


def paint_driving_overview(size, x, y, rotation, scale, spacing, layer, opaque):
    if opaque:
        if rotation:
            solid = layer.project_opaque(size, x, y, scale, rotation)
            if solid is not None:
                return solid
        else:
            area = layer.north_up_area(size, x, y, scale)
            if area is not None and area[0] == size:
                solid = layer.resize_opaque(size, area[1], allow_large=True)
                if solid is not None:
                    return solid
    return paint_backdrop(size, x, y, scale, rotation, spacing, (layer,), opaque)


def backdrop_layers(scene, roads):
    layers = list(scene.terrain) if scene is not None and not (roads and roads.includes_terrain) else []
    if roads is not None:
        layers.append(roads.layer)
    return layers


def paint_backdrop(size, x, y, scale, rotation, spacing, layers, opaque, *, exact_composite=False):
    if exact_composite and opaque and not rotation and math.prod(size) >= 2_000_000:
        parts = [(layer.image, area) for layer in layers
                 if (area := layer.north_up_area(size, x, y, scale)) is not None]
        composed = compose_north_up(size, parts, preview_grid_rows(size, x, y, scale, spacing))
        if composed is not None:
            return composed
    map_image = Image.new("RGB" if opaque else "RGBA", size, PAPER)
    paint_grid(map_image, x, y, scale, rotation, spacing)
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


def shift_preview_backdrop(previous, origin, center, zoom, scene, roads):
    width, height = previous.size
    scale = min(previous.size) / (2 * zoom)
    x, y = center
    px, py = (x - origin[0]) * scale, (origin[1] - y) * scale
    dx, dy = round(px), round(py)
    if (not (dx or dy) or abs(dx - px) > 1e-6 or abs(dy - py) > 1e-6
            or abs(dx) >= width or abs(dy) >= height
            or (width - abs(dx)) * (height - abs(dy)) < 0.75 * width * height):
        return None
    if roads is not None:
        radius = math.hypot(width, height) / (2 * scale)
        if roads.grid_spacing is not None or not (roads.contains(*origin, radius) and roads.contains(x, y, radius)):
            return None
    left, top = max(0, -dx), max(0, -dy)
    right, bottom = min(width, width - dx), min(height, height - dy)
    layers = backdrop_layers(scene, roads)
    if not layers:
        return None
    # Keep the filtered layer edge on the newly rendered side of a join.
    # A one-pixel rounding difference at an old viewport edge can otherwise
    # survive the copy as a seam.
    left = min(right, left + 2) if left else left
    top = min(bottom, top + 2) if top else top
    right = max(left, right - 2) if right < width else right
    bottom = max(top, bottom - 2) if bottom < height else bottom
    overlap = left, top, right, bottom
    areas = []
    for layer in layers:
        old = layer.north_up_area(previous.size, *origin, scale)
        new = layer.north_up_area(previous.size, x, y, scale)
        if clip_layer_area(old, overlap, (-dx, -dy)) != clip_layer_area(new, overlap):
            return None
        if new is not None:
            areas.append((layer, new))
    # The overlap copy and the strips below initialize every destination pixel.
    shifted = Image.new("RGB", previous.size, None)
    shifted.paste(previous, (-dx, -dy))
    spacing = grid_spacing_for(zoom)
    for x0, y0, x1, y1 in ((0, 0, left, height), (right, 0, width, height),
                           (left, 0, right, top), (left, bottom, right, height)):
        if x1 > x0 and y1 > y0:
            bounds = x0, y0, x1, y1
            size = x1 - x0, y1 - y0
            parts = []
            for layer, area in areas:
                cropped = clip_layer_area(area, bounds)
                if cropped is None:
                    continue
                (w, h), (sx, sy, sr, sb), (ix, iy) = area
                ax, ay, ar, ab = cropped
                wx, wy = (sr - sx) / w, (sb - sy) / h
                box = (sx + (ax - ix) * wx, sy + (ay - iy) * wy,
                       min(sr, sx + (ar - ix) * wx), min(sb, sy + (ab - iy) * wy))
                parts.append((layer, ((ar - ax, ab - ay), box, (ax - x0, ay - y0))))
            strip = None
            if math.prod(size) >= 128 * 512:
                rows = preview_grid_rows(previous.size, x, y, scale, spacing, bounds)
                strip = compose_north_up(size, [(layer.image, part) for layer, part in parts], rows)
            if strip is None:
                strip = Image.new("RGB", size, PAPER)
                paint_grid(strip, x, y, scale, 0, spacing, viewport=(previous.size, (x0, y0)))
                for layer, part in parts:
                    layer.paint_resized(strip, *part)
            shifted.paste(strip, (x0, y0))
    return shifted


def clip_layer_area(area, bounds, offset=(0, 0)):
    if area is None:
        return None
    (width, height), _, (left, top) = area
    x, y = left + offset[0], top + offset[1]
    x0, y0, x1, y1 = bounds
    clipped = max(x, x0), max(y, y0), min(x + width, x1), min(y + height, y1)
    if clipped[0] < clipped[2] and clipped[1] < clipped[3]:
        return clipped
    return None


@lru_cache(maxsize=256)
def location_label(name):
    font = map_font()
    width = int(font.getlength(name)) + 8
    chip = Image.new("RGBA", (width + 1, 15))
    draw = ImageDraw.Draw(chip)
    draw.rounded_rectangle((0, 0, width, 14), radius=2, fill=theme.SURFACE)
    draw.text((4, 1), name, font=font, fill=theme.TEXT)
    return chip


def visible_map_labels(points, project, width, height):
    labels = []
    cx, cy = width / 2, height / 2
    for wx, wy, name in points:
        px, py = project(wx, wy)
        if not (12 < px < width - 12 and 16 < py < height - 16) or math.hypot(px - cx, py - cy) < 24:
            continue
        name = name[:28]
        label_width = location_label(name).width - 1
        tx, ty = min(px + 6, width - label_width - 4), py - 7
        if any(abs(tx - lx) < label_width + 20 and abs(ty - ly) < 17 for lx, ly in labels):
            yield px, py, None, tx, ty
        else:
            labels.append((tx, ty))
            yield px, py, name, tx, ty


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


def map_route_options(size, center, scale, rotation):
    w, h = size
    x, y = center
    radius = (math.hypot(w, h) / 2 + 8) / scale
    cosine, sine = abs(math.cos(rotation)), abs(math.sin(rotation))
    horizontal = (w * cosine / 2 + h * sine / 2 + 8) / scale
    vertical = (w * sine / 2 + h * cosine / 2 + 8) / scale
    return {
        "bounds": (x - radius, y - radius, x + radius, y + radius),
        "view_bounds": (x - horizontal, y - vertical, x + horizontal, y + vertical),
        "scale": scale,
    }


def paint_compact_route(image, draw, route, size, center, scale, rotation, guide):
    draw_route(draw, route, map_projection(size, *center, scale, rotation), *size,
               guide, True, None, compact=True, **map_route_options(size, center, scale, rotation))


def draw_map(size, pose, rotation, zoom, scene, roads, trail, metric=True, center=None, route=None, drift_guide=False,
             saved_route=False, selected_waypoint=None, map_preview=False, *, navigation=True, opaque=False,
             compact_route=False, backdrop=None, paint_waypoints=True, route_repair=None, route_worker=None):
    w, h = size
    if pose is None and center is None:
        return Image.new("RGB" if opaque else "RGBA", size, PAPER)
    x, y = center or (pose.x, pose.y)
    scale = min(size) / (zoom * 2)
    at = map_projection(size, x, y, scale, rotation)
    cx, cy = w / 2, h / 2
    if route_repair is None:
        map_image = (backdrop.copy() if backdrop is not None else
                     draw_backdrop(size, x, y, rotation, zoom, scene, roads, map_preview, opaque))
        left, top = 0, 0
        repair = None
    else:
        area, bounds = route_repair
        # Pillow clips wide strokes at the working image's edge. Keep that
        # edge outside the pixels that will be copied back to the preview.
        left, top = max(0, area[0] - 8), max(0, area[1] - 8)
        canvas = left, top, min(w, area[2] + 8), min(h, area[3] + 8)
        map_image = backdrop.crop(canvas)
        repair = bounds, (left, top), area
    draw = ImageDraw.Draw(map_image)
    font = map_font()
    draw_trail(draw, trail, at)
    if scene:
        for px, py, name, tx, ty in visible_map_labels(scene.level.points, at, w, h):
            diamond = ((px, py-4), (px+4, py), (px, py+4), (px-4, py))
            if route_repair is not None:
                diamond = tuple((int(dx) - left, int(dy) - top) for dx, dy in diamond)
            draw.polygon(diamond, fill="#eadab6")
            if name is None:
                continue
            label = location_label(name)
            if opaque:
                map_image.paste(label, (int(tx) - left, int(ty) - top), label)
            else:
                map_image.alpha_composite(label, (int(tx), int(ty)))
    if route and compact_route and saved_route and repair is None:
        paint_route = route_worker.paint_fallback if route_worker is not None else paint_compact_route
        paint_route(map_image, draw, route, size, (x, y), scale, rotation, drift_guide)
    elif route:
        draw_route(draw, route, at, w, h, drift_guide, saved_route, font, selected_waypoint,
                   compact=compact_route, paint_waypoints=paint_waypoints, repair=repair,
                   **map_route_options(size, (x, y), scale, rotation))
    if pose:
        px, py = at(pose.x, pose.y)
        arrow = vehicle_arrow(px, py, pose.heading - rotation)
        draw.polygon(arrow, fill=theme.ACCENT, outline=theme.BG, width=2)
    if route_repair is not None:
        return map_image.crop((area[0] - left, area[1] - top, area[2] - left, area[3] - top))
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


@dataclass
class DrivingTexture:
    size: tuple[int, int]
    left: float
    top: float
    density: float
    backdrop: bytes
    route: bytes | None
    route_box: tuple[int, int, int, int] | None
    grid_spacing: float | None = None
    overlap: "DrivingTextureOverlap | None" = None
    overview: int | None = None
    zoom_key: tuple | None = None
    road_style: tuple | None = None

    def contains(self, x, y, radius):
        return self.covers_view(x, y, radius, radius)

    def covers_view(self, x, y, half_width, half_height):
        width, height = (pixels / self.density for pixels in self.size)
        return (self.left + half_width <= x <= self.left + width - half_width and
                self.top - height + half_height <= y <= self.top - half_height)


@dataclass
class DrivingTextureOverlap:
    previous: DrivingTexture
    image: Image.Image
    source_box: tuple[int, int, int, int]
    destination: tuple[int, int]
    patches: tuple[tuple[tuple[int, int, int, int], bytes], ...]


def driving_texture_overlap(previous, image, left, top, density, spacing):
    if previous is None or spacing is None or previous.grid_spacing != spacing or previous.density != density:
        return None
    dx = (previous.left - left) * density
    dy = (top - previous.top) * density
    sx, sy = round(dx), round(dy)
    if abs(sx - dx) > 1e-6 or abs(sy - dy) > 1e-6:
        return None
    width, height = image.size
    x1, y1 = max(0, sx), max(0, sy)
    x2, y2 = min(width, sx + previous.size[0]), min(height, sy + previous.size[1])
    if x1 >= x2 or y1 >= y2 or (x2 - x1) * (y2 - y1) < width * height // 2:
        return None
    rectangles = ((0, 0, width, y1), (0, y2, width, height),
                  (0, y1, x1, y2), (x2, y1, width, y2))
    patches = tuple((box, pack_pixels(image.crop(box), "BGRX")) for box in rectangles
                    if box[0] < box[2] and box[1] < box[3])
    source_box = x1 - sx, y1 - sy, x2 - sx, y2 - sy
    return DrivingTextureOverlap(previous, image, source_box, (x1, y1), patches)


class CroppedRouteDraw:
    def __init__(self, image, left, top):
        self.draw = ImageDraw.Draw(image)
        self.left, self.top = left, top
        self.points = self.translated = None

    def line(self, points, *, fill, width, joint=None):
        if points is not self.points:
            # Pillow truncates in the original viewport, even for coordinates
            # just past its left or top edge.
            left, top = self.left, self.top
            self.translated = [(int(x) - left, int(y) - top) for x, y in points]
            self.points = points
        self.draw.line(self.translated, fill=fill, width=width, joint=joint)


def driving_route_texture(route, size, left, top, density, scale, drift_guide):
    width, height = size
    bounds = left, top - height / density, left + width / density, top

    def project(wx, wy):
        return (wx - left) * density, (top - wy) * density

    coverage = route.driving_bounds
    if drift_guide and route.driving_guide_bounds is not None:
        from drift import route_bounds

        guide = route.driving_guide_bounds
        coverage = route_bounds((coverage, guide)) if coverage is not None else guide
    if coverage is None:
        return None, None
    west, south, east, north = coverage
    # Leave room for the pen on every side before clipping to the map.
    margin = round(6 * density / scale) + 1
    x0, y0 = project(west, north)
    x1, y1 = project(east, south)
    x0, y0 = max(0, int(x0) - margin), max(0, int(y0) - margin)
    x1, y1 = min(width, int(x1) + margin + 1), min(height, int(y1) + margin + 1)
    if x0 >= x1 or y0 >= y1:
        return None, None
    if (x1 - x0) * (y1 - y0) > width * height * 0.65:
        x0, y0, x1, y1 = 0, 0, width, height
    if len(route.line) > 8192 and has_route_stroke():
        def guide_paths():
            if drift_guide:
                for leg in route.legs:
                    yield from leg.visible_guide_ranges(bounds)

        widths = tuple(round(pixels * density / scale) for pixels in (6, 3, 2))
        raster = (x1 - x0, y1 - y0), (left, top, density), (x0, y0)
        if has_compact_route():
            clip = (route.native_guide_geometry, bounds) if drift_guide and has_guide_clip() else None
            stroked = route_stroke(*raster, None, guide_paths(), widths,
                                   compact=(route.centerline, bounds, 1 / (scale * scale)), clip_guide=clip)
            if stroked is not None:
                return stroked
        paths = list(centerline_ranges(route, bounds, bounds, scale, True))
        if all(not needs_compaction for _, _, _, needs_compaction in paths):
            stroked = route_stroke(*raster, ((line, start, stop) for line, start, stop, _ in paths), guide_paths(), widths)
            if stroked is not None:
                return stroked
    image = Image.new("RGBA", (x1 - x0, y1 - y0))
    draw = CroppedRouteDraw(image, x0, y0) if x0 or y0 else ImageDraw.Draw(image)
    draw_route(draw, route, project, width, height, drift_guide, True, None,
               bounds=bounds, view_bounds=bounds, scale=scale, compact=True, stroke_scale=density / scale)
    box = image.getbbox()
    if box is None:
        return None, None
    a, b, c, d = box
    return pack_pixels(image.crop(box).convert("RGBa"), "BGRa"), (x0 + a, y0 + b, x0 + c, y0 + d)


def prepare_driving_texture(view, scene, roads, route, drift_guide, previous=None, *, route_worker=None):
    """Build a north-up render region and transfer bytes away from Tk."""
    x, y = view.center
    scale = view.scale
    radius = math.hypot(*view.size) / (2 * scale)
    overview = None
    road_style = None
    detailed = roads is not None and roads.covers_view(x, y, *view.world_half_extents)
    if detailed:
        layer = roads.layer
        image = layer.image
        left, top, density = layer.left, layer.top, layer.pixels_per_metre
        spacing = roads.grid_spacing
        if roads.driving_owner is not None:
            road_style = roads.driving_owner, MapLayers.driving_stroke_widths(density, roads.scale)
    else:
        side = math.ceil(2 * radius * scale) + 384
        density = scale
        extent = side / (2 * density)
        atlas = scene.driving_layer if scene is not None else None
        if atlas is None:
            image = draw_backdrop((side, side), x, y, 0, extent, scene, None, False, True)
        else:
            # Use the same immutable layer for the pixels and their cache key.
            overview = id(atlas)
            image = paint_driving_overview((side, side), x, y, 0, side / (extent * 2),
                                           grid_spacing_for(extent), atlas, True)
        left, top = x - extent, y + extent
        spacing = None
    paint_route = driving_route_texture if route_worker is None else route_worker
    route_pixels, route_box = (paint_route(route, image.size, left, top, density, scale, drift_guide)
                               if route is not None else (None, None))
    if previous is not None and previous.road_style != road_style:
        previous = None
    overlap = driving_texture_overlap(previous, image, left, top, density, spacing)
    if overlap is not None:
        pixels = b""
    elif detailed:
        pixels = roads.backdrop_pixels
    else:
        pixels = pack_pixels(image, "BGRX")
    return DrivingTexture(image.size, left, top, density, pixels, route_pixels, route_box, spacing, overlap, overview,
                          road_style=road_style)


def prepare_resume_texture(view, scene, route, drift_guide, *, route_worker=None):
    from windows import set_worker_background

    set_worker_background(True)
    try:
        return prepare_driving_texture(view, scene, None, route, drift_guide, route_worker=route_worker)
    except (ValueError, OSError, MemoryError):
        return None
    finally:
        set_worker_background(False)


class HardwareDrivingMap:
    """Cache the terrain and route on the GPU, with screen-aligned labels and readouts."""

    def __init__(self, canvas, worker, route_worker=None):
        self.widget = tk.Frame(canvas, background=PAPER, borderwidth=0, highlightthickness=0, takefocus=False)
        self.worker = worker
        self.route_worker = route_worker
        self.target = self.region = self.job = self.requested = self.scope = self.last_draw = None
        self.target_job = None
        self.resume_region = None
        self.resume_after = 0.0
        self.backdrop = self.route = None
        self.visible = self.disabled = False
        self.error = None
        self.retry_at = 0.0
        self.sprites = OrderedDict()
        self.native_trail = NativeTrail()
        self.copy_backdrop = True
        self.background = tuple(channel / 255 for channel in ImageColor.getcolor(PAPER, "RGBA"))
        self.widget.bind("<Expose>", lambda event: self.invalidate())

    def invalidate(self):
        self.last_draw = None

    def hide(self):
        if self.visible:
            self.widget.place_forget()
            self.visible = False
            self.invalidate()

    def reset_target(self):
        self.hide()
        if self.job is not None:
            self.job[1].cancel()
            self.job = None
        if self.target is not None:
            self.target.close()
            self.target = None
        pending, self.target_job = self.target_job, None
        if pending is not None and not pending.cancel():
            pending.add_done_callback(self.discard_target)
        self.region = self.scope = self.requested = None
        self.resume_region = None
        self.resume_after = 0.0
        self.backdrop = self.route = None
        self.sprites.clear()

    def close(self):
        self.reset_target()
        if self.widget is not None:
            self.widget.destroy()
            self.widget = None

    def present(self, scope, view, pose, scene, roads, trail, route, drift_guide):
        if self.disabled or (self.retry_at and monotonic() < self.retry_at):
            return False
        try:
            return self._present(scope, view, pose, scene, roads, trail, route, drift_guide)
        except (OSError, MemoryError, ValueError, tk.TclError) as error:
            self.error = error
            self.recover_target(error)
            return False

    def recover_target(self, error):
        now = monotonic()
        # A monitor or adapter transition can invalidate an otherwise usable target.
        if getattr(error, "errno", None) == 0x8899000C and (not self.retry_at or now - self.retry_at > 3):
            self.reset_target()
            self.retry_at = now + 0.5
        else:
            self.disabled = True
            self.close()

    def warm_target(self, size):
        """Start the driver while world data and the window are being prepared."""
        if self.target is not None or self.target_job is not None:
            return
        window = self.widget.winfo_id()
        size = tuple(max(64, dimension) for dimension in size)
        worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="map-gpu-start")
        self.target_job = worker.submit(self.create_target, window, size)
        worker.shutdown(wait=False)

    @staticmethod
    def discard_target(future):
        try:
            target = future.result()
        except (OSError, MemoryError, ValueError):
            return
        target.close()

    def prepare_resume(self, scope, view, scene, route, drift_guide, now):
        """Stage a nearby region without uploading or drawing on a hidden window."""
        if self.disabled or self.target is None or self.region is None or scene.driving_layer is None:
            return
        if self.job is not None and self.job[1].done():
            job_scope, job = self.job
            self.job = None
            if job_scope == scope:
                try:
                    region = job.result()
                except (ValueError, OSError, MemoryError):
                    pass
                else:
                    if region is not None:
                        self.resume_region = scope, region
        radius = math.hypot(*view.size) / (2 * view.scale)
        covered = self.scope == scope and self.region.contains(*view.center, radius)
        if covered:
            return
        prepared = self.resume_region
        if prepared is not None and prepared[0] == scope and prepared[1].contains(*view.center, radius):
            return
        if self.job is None and now >= self.resume_after:
            self.resume_after = now + 0.30
            options = {"route_worker": self.route_worker} if getattr(self, "route_worker", None) else {}
            self.job = scope, self.worker.submit(prepare_resume_texture, view, scene, route, drift_guide, **options)

    def ready_for_display(self, scope, view):
        return True

    def retained_zoom_view(self, scope, view):
        return None

    def remember_unused_zoom(self, scope, ready_scope, job):
        pass

    def reuse_zoom_texture(self, scope, view, roads):
        return False

    def _present(self, scope, view, pose, scene, roads, trail, route, drift_guide):
        x, y = view.center
        half_width, half_height = view.world_half_extents
        radius = math.hypot(*view.size) / (2 * view.scale)
        if self.target is None:
            self.warm_target(view.size)
            if self.target_job.done():
                startup, self.target_job = self.target_job, None
                self.target = startup.result()
        if self.target is not None and self.job is not None and self.job[1].done():
            ready_scope, job = self.job
            self.job = None
            if ready_scope == scope:
                region = job.result()
                if region is not None and region.covers_view(x, y, half_width, half_height):
                    self.upload(scope, view.size, region)
            else:
                self.remember_unused_zoom(scope, ready_scope, job)
        ready = self.scope == scope and self.region.covers_view(x, y, half_width, half_height)
        if not ready:
            ready = self.reuse_zoom_texture(scope, view, roads)
        prepared, self.resume_region = self.resume_region, None
        if not ready and prepared is not None and prepared[0] == scope:
            region = prepared[1]
            if region.covers_view(x, y, half_width, half_height):
                self.upload(scope, view.size, region)
                ready = True
        # A zoom change only invalidates the placement immediately. Keep the
        # exact road and route pixels applicable to the new view while the
        # worker prepares the grid and strokes for the new scale.
        retained_detail = (not ready and self.scope is not None and self.region.grid_spacing is not None
                           and self.scope[:2] == scope[:2] and self.scope[3:] == scope[3:]
                           and self.region.density >= view.scale * 0.999
                           and self.region.covers_view(x, y, half_width, half_height))
        held_view = None if ready or retained_detail else self.retained_zoom_view(scope, view)
        visible_region = ready or retained_detail or held_view is not None
        # Replenish world pixels before crossing the edge of the current region.
        margin = 44 / view.scale
        atlas = scene.driving_layer if scene is not None else None
        refining = (ready and self.region.grid_spacing is None and roads is not None and atlas is not None
                    and atlas.pixels_per_metre < view.scale)
        refined_overview = (ready and atlas is not None and self.region.overview is not None
                            and self.region.overview != id(atlas))
        needs_region = not ready or not self.region.contains(x, y, radius + margin)
        if refining or refined_overview or needs_region:
            if roads is not None:
                # A new view can use a detailed raster that covers its sampling
                # footprint. Keep the larger margins when preparing ahead.
                road_margin = ((16 if refining or refined_overview else 44) / view.scale
                               if ready else 2 / roads.layer.pixels_per_metre)
                if not roads.covers_view(x, y, half_width + road_margin, half_height + road_margin):
                    roads = None
            # Use the same whole-map layer as the software renderer while the
            # detailed road tiles are prepared. A stale detail region must not
            # refresh a fallback that still covers the moving view.
            use_atlas = atlas is not None and (needs_region or refined_overview) and (
                not visible_region or self.region.grid_spacing is None)
            if self.job is None and (roads is not None or use_atlas or not scene or not scene.segments):
                request = ((scope, id(roads)) if roads is not None else
                           (scope, id(atlas), round(x * view.scale / 16), round(y * view.scale / 16)))
                if request != self.requested:
                    self.requested = request
                    previous = None
                    if self.copy_backdrop and self.region is not None and (self.scope == scope or (
                            self.region.road_style is not None and self.scope[:2] == scope[:2])):
                        previous = self.region
                    options = {"route_worker": self.route_worker} if getattr(self, "route_worker", None) else {}
                    future = self.worker.submit(prepare_driving_texture, view, scene, roads, route, drift_guide,
                                                previous, **options)
                    self.job = scope, future
        if visible_region:
            display_view = view if held_view is None else held_view
            display_scope = scope if held_view is None else self.scope
            heading = pose.heading - display_view.rotation
            speed = round(pose.speed * 2.236936)
            stamp = display_view, heading, speed, trail[-1] if trail else None
            if stamp != self.last_draw or not self.visible:
                self.draw(display_view, heading, speed, scene, trail)
                self.last_draw = stamp
            visible_region = self.ready_for_display(display_scope, display_view)
            if visible_region and not self.visible:
                self.widget.place(x=0, y=0, relwidth=1, relheight=1)
                self.widget.lower()
                self.visible = True
        return visible_region

    @staticmethod
    def create_target(window, size):
        from windows import HardwareMapTarget

        # Future completion hands exclusive ownership to the window thread.
        return HardwareMapTarget(window, size)

    def upload(self, scope, size, region):
        target = self.target
        backdrop = self.upload_backdrop(region)
        route = None
        if region.route is not None:
            left, top, right, bottom = region.route_box
            route = target.bitmap((right - left, bottom - top), region.route)
        target.drop(self.backdrop)
        target.drop(self.route)
        self.backdrop, self.route = backdrop, route
        # Release the staging bytes once the Direct2D textures own their pixels.
        region.backdrop = b""
        region.route = None
        region.overlap = None
        self.region, self.scope = region, scope
        self.invalidate()

    def upload_backdrop(self, region):
        target, overlap = self.target, region.overlap
        if overlap is None:
            return target.bitmap(region.size, region.backdrop, alpha=False)
        if overlap.previous is self.region:
            bitmap = target.bitmap(region.size, None, alpha=False)
            try:
                target.copy_bitmap(bitmap, self.backdrop, overlap.destination, overlap.source_box)
                for bounds, pixels in overlap.patches:
                    target.write_bitmap(bitmap, bounds, pixels)
                return bitmap
            except OSError as error:
                target.drop(bitmap)
                if error.errno == 0x8899000C:
                    raise
                self.copy_backdrop = False
        return target.bitmap(region.size, pack_pixels(overlap.image, "BGRX"), alpha=False)

    def draw_sprite(self, key, factory, x, y):
        draw_hardware_sprite(self.target, self.sprites, key, factory, x, y)

    def draw_annotations(self, view, scene, trail, project):
        target = self.target
        width, height = view.size
        cosine = math.cos(view.rotation) * view.scale
        sine = math.sin(view.rotation) * view.scale
        target.transform()
        if not self.native_trail.draw(target, trail, view.center, (cosine, sine), view.size):
            previous = None
            for wx, wy, first in trail:
                point = project(wx, wy)
                if previous is not None and not first:
                    px, py = previous
                    tx, ty = point
                    if (max(px, tx) >= 0 and min(px, tx) <= width and max(py, ty) >= 0 and min(py, ty) <= height):
                        target.trail_segment(previous, point)
                previous = point
        if scene:
            for px, py, name, tx, ty in visible_map_labels(scene.level.points, project, width, height):
                self.draw_sprite("point", poi_diamond, px - 4, py - 4)
                if name is not None:
                    self.draw_sprite(("place", name), lambda: location_label(name), tx, ty)

    def draw(self, view, heading, speed, scene, trail):
        target, region = self.target, self.region
        width, height = view.size
        cx, cy = width / 2, height / 2
        rotation = view.rotation
        ratio = view.scale / region.density
        cosine, sine = math.cos(rotation) * ratio, math.sin(rotation) * ratio
        project = map_projection(view.size, *view.center, view.scale, rotation)
        left, top = project(region.left, region.top)
        terrain_transform = (cosine, -sine, sine, cosine, left, top)
        target.begin(view.size, self.background)
        try:
            target.transform(*terrain_transform)
            target.draw(self.backdrop)
            self.draw_annotations(view, scene, trail, project)
            if self.route is not None:
                target.transform(*terrain_transform)
                target.draw(self.route, region.route_box)
            draw_native_navigation(target, self.sprites, view, (cx, cy), heading, speed)
        finally:
            target.end()


class AnimatedDrivingMap(HardwareDrivingMap):
    """Drive cached world layers while reusing the usual screen-aligned annotations."""

    def __init__(self, canvas, worker, route_worker=None):
        super().__init__(canvas, worker, route_worker)
        self.use_composition = True
        self.motion = self.motion_revision = self.last_prediction = None

    def set_motion(self, stamp, age, sample_interval, pose, rate, camera_age, revision):
        self.motion = stamp, age, sample_interval, pose, rate, camera_age
        self.motion_revision = revision, pose, rate, sample_interval

    def invalidate(self):
        super().invalidate()
        self.last_prediction = None

    def create_target(self, window, size):
        if self.use_composition:
            from animated_hud import AnimatedHudTarget

            try:
                return AnimatedHudTarget(window, size)
            except OSError:
                pass
        return super().create_target(window, size)

    def recover_target(self, error):
        from animated_hud import AnimatedHudTarget

        if isinstance(error, OSError) and isinstance(self.target, AnimatedHudTarget):
            self.use_composition = False
            self.reset_target()
        else:
            super().recover_target(error)

    def upload(self, scope, size, region):
        from animated_hud import AnimatedHudTarget

        if not isinstance(self.target, AnimatedHudTarget):
            return super().upload(scope, size, region)
        self.target.stage(region, self.region)
        region.backdrop = b""
        region.route = region.overlap = None
        self.region, self.scope = region, scope
        self.invalidate()

    def prediction(self, view):
        from region_motion_bounds import covers_motion

        stamp, age, interval, pose, rate, camera_age = self.motion
        horizon = max(0.0, min(0.075, max(0.032, interval * 1.25)) - age)
        if rate and camera_age is not None:
            horizon = min(horizon, max(0.0, 0.075 - camera_age))
        vx, vy = pose.velocity
        if pose.speed < 0.25 or max(abs(vx), abs(vy)) > 5000:
            vx = vy = 0.0
        region = self.region
        d = region.density
        x, y = view.center
        center = (x - region.left) * d, (region.top - y) * d
        if horizon and not covers_motion((0, 0, *region.size), view.size, center, (vx * d, -vy * d),
                                         view.rotation, rate, view.scale / d, horizon):
            horizon = 0
        return stamp, vx, vy, rate, horizon

    def draw(self, view, heading, speed, scene, trail):
        from animated_hud import AnimatedHudTarget

        target = self.target
        if not isinstance(target, AnimatedHudTarget):
            return super().draw(view, heading, speed, scene, trail)
        project = map_projection(view.size, *view.center, view.scale, view.rotation)
        player = tuple(span / 2 for span in view.size)
        combined = target.begin_annotations(view.size)
        if not combined:
            target.begin_layer(0, view.size)
        try:
            self.draw_annotations(view, scene, trail, project)
            if combined:
                target.next_annotation()
                draw_native_navigation(target, self.sprites, view, player, heading, speed)
        finally:
            target.end()
        if not combined:
            target.begin_layer(1, view.size)
            try:
                draw_native_navigation(target, self.sprites, view, player, heading, speed)
            finally:
                target.end()
        stamp, vx, vy, rate, duration = self.prediction(view)
        if duration > 0 and (vx or vy or rate):
            forecast = self.motion_revision, view.size, view.scale
        else:
            forecast = None
        if forecast is not None and forecast == self.last_prediction:
            # Labels and readouts remain current while the previous world transform continues.
            target.commit_layers()
        else:
            target.present_view(view, self.region, stamp, vx, vy, rate, duration)
        self.last_prediction = forecast


def draw_native_navigation(target, sprites, view, player, heading, speed):
    width, height = view.size
    c, s = math.cos(heading), math.sin(heading)
    target.transform(c, s, -s, c, *player)
    draw_hardware_sprite(target, sprites, "player", player_sprite, -14, -14)
    target.transform()
    radius = max(12, min(view.size) / 2 - 47)
    nx = width / 2 - math.sin(view.rotation) * radius - 10
    ny = height / 2 - math.cos(view.rotation) * radius - 10
    draw_hardware_sprite(target, sprites, "north", compass_sprite, nx, ny)
    label, length = map_scale_bar(width, view.scale)
    draw_hardware_sprite(target, sprites, ("scale", label, length), lambda: scale_sprite(label, length), 8, height - 36)
    draw_hardware_sprite(target, sprites, ("speed", speed), lambda: speed_sprite(speed), width - 78, height - 36)


def hardware_sprite(target, sprites, key, factory):
    cached = sprites.get(key)
    if cached is None:
        image = factory()
        pixels = pack_pixels(image.convert("RGBa"), "BGRa")
        cached = target.bitmap(image.size, pixels), image.size
        sprites[key] = cached
        if len(sprites) > 128:
            _, evicted = sprites.popitem(last=False)
            target.drop(evicted[0])
    else:
        sprites.move_to_end(key)
    return cached


def draw_hardware_sprite(target, sprites, key, factory, x, y):
    bitmap, (width, height) = hardware_sprite(target, sprites, key, factory)
    target.draw(bitmap, (x, y, x + width, y + height))


def player_sprite():
    image = Image.new("RGBA", (28, 28))
    ImageDraw.Draw(image).polygon(vehicle_arrow(14, 14, 0), fill=theme.ACCENT, outline=theme.BG, width=2)
    return image


def compass_sprite():
    image = Image.new("RGBA", (20, 20))
    draw = ImageDraw.Draw(image)
    draw.ellipse((1, 1, 19, 19), fill=theme.BG, outline=theme.EDGE)
    draw.text((10, 10), "N", font=map_font(), fill=theme.TEXT, anchor="mm")
    return image


def poi_diamond():
    image = Image.new("RGBA", (9, 9))
    ImageDraw.Draw(image).polygon(((4, 0), (8, 4), (4, 8), (0, 4)), fill="#eadab6")
    return image


def scale_sprite(label, length):
    font = map_font()
    width = math.ceil(14 + max(length, font.getlength(label)))
    image = Image.new("RGBA", (width + 1, 29))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width, 28), fill=theme.BG, outline=theme.DIVIDER)
    draw.text((7, 5), label, font=font, fill=theme.TEXT)
    draw.line((7, 22, 7 + length, 22), fill=theme.MUTED, width=2)
    return image


def speed_sprite(speed):
    image = Image.new("RGBA", (71, 29))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 70, 28), fill=theme.BG, outline=theme.DIVIDER)
    draw.text((35, 14), f"{speed} mph", anchor="mm", font=map_font(), fill=theme.TEXT)
    return image
