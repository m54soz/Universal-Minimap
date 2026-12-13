#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <intrin.h>
#include <memory>
#include <new>

extern "C" void blur_tile_512(const std::uint8_t* padded, std::uint8_t* output);

namespace {

constexpr int samples_per_axis = 4;
constexpr int samples_per_pixel = samples_per_axis * samples_per_axis;
constexpr int block_pixels = 8;

struct Point { double x, y; };

struct RoadSegment {
    Point corners[4];
    Point start, end;
    double altitude, grip;
};

struct Tile {
    unsigned char* samples;
    int width, height;
    int top, bottom;
    std::array<std::uint64_t, 512> touched{};

    Tile(unsigned char* pixels, int w, int h) : samples(pixels), width(w), height(h),
        top(h), bottom(0) {}

    static int first_sample(double edge, int limit) {
        return static_cast<int>(std::clamp(std::ceil(edge - .5), 0., double(limit)));
    }

    void row(int y, double west, double east, unsigned char color) {
        const int from = first_sample(west, width);
        const int to = first_sample(east, width);
        if (from >= to) return;
        std::memset(samples + y * width + from, color, to - from);
        constexpr int samples_per_block = samples_per_axis * block_pixels;
        const auto first_block = from / samples_per_block;
        const auto last_block = (to - 1) / samples_per_block;
        constexpr auto all = ~std::uint64_t{0};
        touched[y / samples_per_axis] |= (all << first_block) & (all >> (63 - last_block));
        top = std::min(top, y);
        bottom = std::max(bottom, y + 1);
    }

    void quad(const std::array<Point, 4>& vertices, unsigned char color) {
        struct Edge {
            double top, x, slope;
            int first, past;

            double at(double sample) const { return x + (sample - top) * slope; }
        };
        std::array<Edge, 4> edges;
        int count = 0;
        int first_row = height, past_row = 0;
        for (size_t i = 0; i < vertices.size(); ++i) {
            auto a = vertices[i], b = vertices[(i + 1) % vertices.size()];
            if (a.y == b.y) continue;
            if (a.y > b.y) std::swap(a, b);
            const int first = first_sample(a.y, height);
            const int past = first_sample(b.y, height);
            if (first == past) continue;
            edges[count++] = {a.y, a.x, (b.x - a.x) / (b.y - a.y), first, past};
            first_row = std::min(first_row, first);
            past_row = std::max(past_row, past);
        }
        // The active edges change at vertex boundaries. Reuse them across each band of subpixel rows.
        for (int from = first_row; from < past_row;) {
            int to = past_row;
            const Edge* active[4];
            int used = 0;
            for (int i = 0; i < count; ++i) {
                const auto& edge = edges[i];
                if (from < edge.first) {
                    to = std::min(to, edge.first);
                } else if (from < edge.past) {
                    active[used++] = &edge;
                    to = std::min(to, edge.past);
                }
            }
            if (used == 2) {
                const auto& a = *active[0];
                const auto& b = *active[1];
                for (int y = from; y < to; ++y) {
                    const auto x1 = a.at(y + .5), x2 = b.at(y + .5);
                    row(y, std::min(x1, x2), std::max(x1, x2), color);
                }
            } else if (used == 4) {
                for (int y = from; y < to; ++y) {
                    double intersections[4];
                    for (int edge = 0; edge < used; ++edge) intersections[edge] = active[edge]->at(y + .5);
                    std::sort(intersections, intersections + 4);
                    row(y, intersections[0], intersections[1], color);
                    row(y, intersections[2], intersections[3], color);
                }
            }
            from = to;
        }
    }

    void disk(Point position, double radius, unsigned char color) {
        const int from = first_sample(position.y - radius, height);
        const int to = first_sample(position.y + radius, height);
        for (int y = from; y < to; ++y) {
            const auto dy = y + .5 - position.y;
            const auto reach = std::sqrt(std::max(0., radius * radius - dy * dy));
            row(y, position.x - reach, position.x + reach, color);
        }
    }

    void line(Point a, Point b, double radius, unsigned char color) {
        if (std::max(a.x, b.x) < -radius || std::min(a.x, b.x) > width + radius ||
            std::max(a.y, b.y) < -radius || std::min(a.y, b.y) > height + radius) return;
        const auto dx = b.x - a.x, dy = b.y - a.y;
        const auto length = std::sqrt(dx * dx + dy * dy);
        if (length > 0.) {
            const auto ux = -dy * radius / length, uy = dx * radius / length;
            quad({{{a.x + ux, a.y + uy}, {b.x + ux, b.y + uy},
                   {b.x - ux, b.y - uy}, {a.x - ux, a.y - uy}}}, color);
            disk(b, radius, color);
        }
        disk(a, radius, color);
    }
};

struct Projection {
    double left, top, density;

    Point operator()(Point point) const {
        return {(point.x * density - left) * samples_per_axis,
                (-point.y * density - top) * samples_per_axis};
    }
};

bool valid(Point point) {
    return std::isfinite(point.x) && std::isfinite(point.y) &&
           std::max(std::abs(point.x), std::abs(point.y)) < 100000000.;
}

struct ProjectedRoad {
    std::array<Point, 4> corners;
    Point start, end;
    double altitude;
    unsigned char color;
};

struct RoadSamples {
    std::unique_ptr<unsigned char[]> data;
    std::size_t capacity = 0;

    unsigned char* prepare(std::size_t size) {
        if (size > capacity) {
            auto replacement = std::unique_ptr<unsigned char[]>(new (std::nothrow) unsigned char[size]);
            if (!replacement) return nullptr;
            data = std::move(replacement);
            capacity = size;
        }
        std::memset(data.get(), 0, size);
        return data.get();
    }
};

using Color = std::uint32_t;

std::uint64_t color_lanes(Color color) {
    return (color & 0xffu) |
           (std::uint64_t{color & 0x00ff00u} << 4) |
           (std::uint64_t{color & 0xff0000u} << 8);
}

void resolve(const Tile& tile, Color* output, int output_width, const Color* palette) {
    if (tile.top >= tile.bottom) return;
    std::array<std::uint64_t, 5> lanes{
        0, color_lanes(palette[0]), color_lanes(palette[1]),
        color_lanes(palette[2]), color_lanes(palette[3])
    };
    for (int y = tile.top / samples_per_axis; y <= (tile.bottom - 1) / samples_per_axis; ++y) {
        auto blocks = tile.touched[y];
        while (blocks) {
            unsigned long next;
            _BitScanForward64(&next, blocks);
            blocks &= blocks - 1;
            const int start = static_cast<int>(next) * block_pixels;
            const int end = std::min(start + block_pixels, output_width);
            for (int x = start; x < end; ++x) {
                const auto index = y * output_width + x;
                auto pixel = tile.samples + (y * tile.width + x) * samples_per_axis;
                std::array<std::uint32_t, samples_per_axis> words;
                for (int row = 0; row < samples_per_axis; ++row) {
                    std::memcpy(&words[row], pixel + row * tile.width, sizeof(words[row]));
                }
                const auto first = words[0] & 255;
                if (words[0] == words[1] && words[0] == words[2] && words[0] == words[3] &&
                    words[0] == first * 0x01010101) {
                    if (first) output[index] = palette[first - 1];
                    continue;
                }
                // Sixteen samples plus rounding fit independently in each 12-bit channel.
                constexpr std::uint64_t rounding = (1ull | (1ull << 12) | (1ull << 24)) * (samples_per_pixel / 2);
                auto sum = rounding;
                lanes[0] = color_lanes(output[index]);
                for (const auto word : words) {
                    sum += lanes[word & 255] + lanes[(word >> 8) & 255] +
                           lanes[(word >> 16) & 255] + lanes[word >> 24];
                }
                output[index] = 0xff000000 | static_cast<Color>(((sum >> 4) & 0xff) |
                    ((sum >> 8) & 0xff00) | ((sum >> 12) & 0xff0000));
            }
        }
    }
}

}  // namespace

extern "C" __declspec(dllexport) int minimap_road_tile(
    const Color* background, Color* output, int width, int height, const RoadSegment* segments, size_t segment_count,
    const std::uint32_t* ids, size_t count, int left, int top, double density, int outline, int center,
    const Color* palette) {
    if (!background || !output || !segments || !ids || !palette || count > 100000 ||
        width < 1 || width > 512 || height < 1 || height > 512 ||
        !std::isfinite(density) || density <= 0. || outline < 1 || outline > 12 || center < 1 || center > 12) return 0;
    auto roads = std::unique_ptr<ProjectedRoad[]>(new (std::nothrow) ProjectedRoad[count]);
    // The road worker draws tiles serially. Keep one reusable allocation per calling thread.
    thread_local RoadSamples scratch;
    auto* samples = scratch.prepare(width * height * samples_per_pixel);
    if (!roads || !samples) return 0;
    Tile tile(samples, width * samples_per_axis, height * samples_per_axis);
    const Projection project{double(left), double(top), density};
    for (size_t i = 0; i < count; ++i) {
        if (ids[i] >= segment_count) return 0;
        const auto& source = segments[ids[i]];
        auto& road = roads[i];
        road.altitude = source.altitude;
        road.color = source.grip >= .9 ? 2 : source.grip >= .25 ? 3 : 4;
        road.start = project(source.start);
        road.end = project(source.end);
        for (int j = 0; j < 4; ++j) road.corners[j] = project(source.corners[j]);
        if (!(valid(road.start) && valid(road.end) && std::isfinite(road.altitude) &&
              std::all_of(road.corners.begin(), road.corners.end(), valid))) return 0;
    }
    try {
        std::stable_sort(roads.get(), roads.get() + count,
                         [](const auto& a, const auto& b) { return a.altitude < b.altitude; });
    } catch (const std::bad_alloc&) {
        return 0;
    }
    for (size_t from = 0; from < count;) {
        auto to = from + 1;
        while (to < count && roads[to].altitude == roads[from].altitude) ++to;
        for (auto i = from; i < to; ++i) {
            const auto& road = roads[i];
            tile.line(road.corners[0], road.corners[1], outline * (samples_per_axis / 2.), 1);
            tile.line(road.corners[2], road.corners[3], outline * (samples_per_axis / 2.), 1);
        }
        for (auto i = from; i < to; ++i) {
            const auto& road = roads[i];
            tile.quad(road.corners, road.color);
            tile.line(road.start, road.end, center * (samples_per_axis / 2.), road.color);
        }
        from = to;
    }
    if (output != background) std::memcpy(output, background, width * height * sizeof(Color));
    resolve(tile, output, width, palette);
    return 1;
}

extern "C" __declspec(dllexport) int minimap_blur_and_road_tile(
    const std::uint8_t* padded, Color* output, const RoadSegment* segments, size_t segment_count,
    const std::uint32_t* ids, size_t count, int left, int top, double density, int outline, int center,
    const Color* palette) {
    if (!padded || !output) return 0;
    // The tile filter applies identical weights to each component, so the
    // packed BGR pixels can be used directly by the road coverage compositor.
    blur_tile_512(padded, reinterpret_cast<std::uint8_t*>(output));
    return minimap_road_tile(output, output, 512, 512, segments, segment_count, ids, count,
                             left, top, density, outline, center, palette);
}
