#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <emmintrin.h>
#include <memory>
#include <new>

#ifdef UMM_ROUTE_PHASES
#define NOMINMAX
#include <windows.h>

namespace {
thread_local std::uint64_t route_phase_cycles[4]{};

std::uint64_t route_cycles() {
    ULONG64 count = 0;
    QueryThreadCycleTime(GetCurrentThread(), &count);
    return count;
}
}

extern "C" __declspec(dllexport) void minimap_test_route_phases(std::uint64_t* phases) {
    std::memcpy(phases, route_phase_cycles, sizeof(route_phase_cycles));
}
#endif

namespace {

struct Point { double x, y; };
struct Box { int left, top, right, bottom; };

struct Pen {
    double inside, outside, inner_square, outer_square;

    explicit Pen(double radius) : inside(std::max(0., radius - .5)), outside(radius + .5),
        inner_square(inside * inside), outer_square(outside * outside) {}

    unsigned char coverage(double squared) const {
        if (squared >= outer_square) return 0;
        if (squared <= inner_square) return 255;
        return static_cast<unsigned char>(255 * (outside - std::sqrt(squared)) + .5);
    }
};

template<bool transpose>
void short_segment(Point a, Point b, int width, int height, const Pen& outer, const Pen* inner,
                   unsigned char* edge, unsigned char* center, Box& bounds) {
    const auto x0 = transpose ? std::min(a.y, b.y) : a.x;
    const auto x1 = transpose ? std::max(a.y, b.y) : b.x;
    const auto y0 = transpose ? a.x : std::min(a.y, b.y);
    const auto y1 = transpose ? b.x : std::max(a.y, b.y);
    const auto margin = outer.outside + .5;
    const int left = static_cast<int>(std::clamp(std::floor(x0 - margin), 0., double(width)));
    const int right = static_cast<int>(std::clamp(std::ceil(x1 + margin), 0., double(width)));
    const int top = static_cast<int>(std::clamp(std::floor(y0 - margin), 0., double(height)));
    const int bottom = static_cast<int>(std::clamp(std::ceil(y1 + margin), 0., double(height)));
    const auto dx = b.x - a.x, dy = b.y - a.y;
    const auto length_sq = dx * dx + dy * dy;
    const auto reciprocal = length_sq > 0 ? 1. / length_sq : 0.;
    const auto y_offset = .5 - a.y;

    // Short capsules fit in a small rectangle. Walk their output rows in
    // memory order, retaining the same projection and edge coverage.
    for (int y = top; y < bottom; ++y) {
        const auto across = transpose ? y + .5 - a.x : y + y_offset;
        auto index = y * width + left;
        int ink_low = right, ink_high = left;
        for (int x = left; x < right; ++x, ++index) {
            if (edge[index] == 255 && (!inner || center[index] == 255)) continue;
            const auto px = transpose ? across : x + .5 - a.x;
            const auto py = transpose ? x + y_offset : across;
            const auto t = std::clamp((px * dx + py * dy) * reciprocal, 0., 1.);
            const auto ex = px - t * dx, ey = py - t * dy;
            const auto distance = ex * ex + ey * ey;
            const auto coverage = outer.coverage(distance);
            if (coverage == 0) continue;
            edge[index] = std::max(coverage, edge[index]);
            if (inner) center[index] = std::max(inner->coverage(distance), center[index]);
            ink_low = std::min(ink_low, x);
            ink_high = x + 1;
        }
        if (ink_low >= ink_high) continue;
        bounds.left = std::min(bounds.left, ink_low);
        bounds.right = std::max(bounds.right, ink_high);
        bounds.top = std::min(bounds.top, y);
        bounds.bottom = std::max(bounds.bottom, y + 1);
    }
}

// A stroke is the union of its round-ended segments. Scan across the dominant
// axis so a long diagonal visits only the narrow band around the segment.
template<bool short_rows>
void segment(Point a, Point b, int width, int height, const Pen& outer, const Pen* inner,
             unsigned char* edge, unsigned char* center, Box& bounds) {
    const bool transpose = std::abs(b.y - a.y) > std::abs(b.x - a.x);
    if (transpose) {
        std::swap(a.x, a.y);
        std::swap(b.x, b.y);
    }
    if (a.x > b.x) std::swap(a, b);
    const int along_size = transpose ? height : width;
    const int across_size = transpose ? width : height;
    const auto dx = b.x - a.x, dy = b.y - a.y;
    const auto margin = outer.outside + 1.;
    if (b.x < -margin || a.x > along_size + margin ||
        std::max(a.y, b.y) < -margin || std::min(a.y, b.y) > across_size + margin) return;
    if constexpr (short_rows) {
        if (dx <= std::min(6., outer.outside)) {
            if (transpose) short_segment<true>(a, b, width, height, outer, inner, edge, center, bounds);
            else short_segment<false>(a, b, width, height, outer, inner, edge, center, bounds);
            return;
        }
    }
    const int first = static_cast<int>(std::clamp(std::floor(a.x - margin), 0., double(along_size)));
    const int last = static_cast<int>(std::clamp(std::ceil(b.x + margin), 0., double(along_size)));
    const double slope = dx > 0 ? dy / dx : 0.;
    const double normal_sq = 1. + slope * slope;
    const double reach = outer.outside * std::sqrt(normal_sq) + .5;
    const double normal_reciprocal = 1. / normal_sq;
    const double length_sq = dx * dx + dy * dy;
    const double reciprocal = length_sq > 0 ? 1. / length_sq : 0.;
    const int stride = transpose ? 1 : width;
    const int across_stride = transpose ? width : 1;

    for (int x = first; x < last; ++x) {
        const auto px = x + .5 - a.x;
        const auto midpoint = a.y + std::clamp(px, 0., dx) * slope;
        const auto middle = px >= margin && px <= dx - margin;
        const auto line_offset = .5 - (middle ? midpoint : a.y);
        const auto projection_x = px * dx;
        const int low = static_cast<int>(std::clamp(std::floor(midpoint - reach), 0., double(across_size)));
        const int high = static_cast<int>(std::clamp(std::ceil(midpoint + reach), 0., double(across_size)));
        int index = x * across_stride + low * stride;
        int ink_low = high, ink_high = low;
        for (int y = low; y < high; ++y, index += stride) {
            if (edge[index] == 255 && (!inner || center[index] == 255)) continue;
            const auto py = y + line_offset;
            double distance;
            if (middle) {
                distance = py * py * normal_reciprocal;
            } else {
                const auto t = std::clamp((projection_x + py * dy) * reciprocal, 0., 1.);
                const auto ex = px - t * dx, ey = py - t * dy;
                distance = ex * ex + ey * ey;
            }
            const auto coverage = outer.coverage(distance);
            if (coverage == 0) continue;
            edge[index] = std::max(coverage, edge[index]);
            if (inner) center[index] = std::max(inner->coverage(distance), center[index]);
            ink_low = std::min(y, ink_low);
            ink_high = y + 1;
        }
        if (ink_low >= ink_high) continue;
        bounds.left = std::min(bounds.left, transpose ? ink_low : x);
        bounds.top = std::min(bounds.top, transpose ? x : ink_low);
        bounds.right = std::max(bounds.right, transpose ? ink_high : x + 1);
        bounds.bottom = std::max(bounds.bottom, transpose ? x + 1 : ink_high);
    }
}

struct Projection {
    double left, top, density;
    int crop_x, crop_y;

    Point operator()(Point point) const {
        return {(point.x - left) * density - crop_x, (top - point.y) * density - crop_y};
    }
};

template<bool short_rows>
bool paint_stroke(const Point* points, const int* stops, int paths, int count, const Projection& project,
                  int width, int height, const Pen& outer, const Pen* inner,
                  unsigned char* edge, unsigned char* center, Box& bounds) {
    int start = 0;
    for (int path = 0; path < paths; ++path) {
        const int end = stops[path];
        if (end < start + 2 || end > count) return false;
        auto a = project(points[start]);
        if (!std::isfinite(a.x) || !std::isfinite(a.y) ||
            std::max(std::abs(a.x), std::abs(a.y)) > 100000000.) return false;
        for (int i = start + 1; i < end; ++i) {
            const auto b = project(points[i]);
            if (!std::isfinite(b.x) || !std::isfinite(b.y) ||
                std::max(std::abs(b.x), std::abs(b.y)) > 100000000.) return false;
            segment<short_rows>(a, b, width, height, outer, inner, edge, center, bounds);
            a = b;
        }
        start = end;
    }
    return start == count;
}

bool stroke(const Point* points, const int* stops, int paths, int count, const Projection& project,
            int width, int height, const Pen& outer, const Pen* inner,
            unsigned char* edge, unsigned char* center, Box& bounds) {
    // The row pass is faster on lightly populated crops. The band pass
    // visits fewer saturated pixels on dense courses.
    const auto paint = count <= 4096 ? paint_stroke<true> : paint_stroke<false>;
    return paint(points, stops, paths, count, project, width, height, outer, inner, edge, center, bounds);
}

constexpr unsigned alpha_multiply(unsigned value, unsigned alpha) {
    return (value * alpha + 127) / 255;
}

constexpr unsigned edge_bgr[]{0x37, 0x24, 0x10};
constexpr unsigned line_bgr[]{0xff, 0x8c, 0xbb};
constexpr unsigned guide_bgr[]{0x80, 0xd1, 0xff};

constexpr std::uint32_t base_route_color(unsigned edge, unsigned line) {
    std::uint32_t packed = edge << 24;
    for (int channel = 0; channel < 3; ++channel) {
        const auto value = (edge_bgr[channel] * (edge - line) + line_bgr[channel] * line + 127) / 255;
        packed |= value << (8 * channel);
    }
    return packed;
}

constexpr auto route_colors() {
    std::array<std::array<std::uint32_t, 256>, 3> colors{};
    for (unsigned coverage = 0; coverage < 256; ++coverage) {
        colors[0][coverage] = base_route_color(coverage, 0);
        colors[1][coverage] = base_route_color(255, coverage);
        colors[2][coverage] = (coverage << 24) |
            (alpha_multiply(guide_bgr[2], coverage) << 16) |
            (alpha_multiply(guide_bgr[1], coverage) << 8) | alpha_multiply(guide_bgr[0], coverage);
    }
    return colors;
}

constexpr auto route_palette = route_colors();

std::uint32_t route_pixel(unsigned edge, unsigned line, unsigned guide) {
    if (guide == 255 || edge == 0) return route_palette[2][guide];
    const auto base = line == 0 ? route_palette[0][edge] :
        edge == 255 ? route_palette[1][line] : base_route_color(edge, line);
    if (!guide) return base;

    // Round a product of two bytes divided by 255, for all four channels.
    const auto value = _mm_unpacklo_epi8(_mm_cvtsi32_si128(static_cast<int>(base)), _mm_setzero_si128());
    const auto remaining = _mm_set1_epi16(static_cast<short>(255 - guide));
    const auto product = _mm_add_epi16(_mm_mullo_epi16(value, remaining), _mm_set1_epi16(128));
    const auto rounded = _mm_srli_epi16(_mm_add_epi16(product, _mm_srli_epi16(product, 8)), 8);
    const auto attenuated = static_cast<std::uint32_t>(_mm_cvtsi128_si32(_mm_packus_epi16(rounded, rounded)));
    // Each rounded channel can add at most 255 - guide and guide respectively.
    return attenuated + route_palette[2][guide];
}

#ifdef UMM_ROUTE_PHASES
std::uint32_t reference_route_pixel(unsigned edge, unsigned line, unsigned guide) {
    std::uint32_t packed = (alpha_multiply(edge, 255 - guide) + guide) << 24;
    for (int channel = 0; channel < 3; ++channel) {
        const auto base = (edge_bgr[channel] * (edge - line) + line_bgr[channel] * line + 127) / 255;
        const auto composed = alpha_multiply(base, 255 - guide) + alpha_multiply(guide_bgr[channel], guide);
        packed |= composed << (8 * channel);
    }
    return packed;
}
#endif

bool transparent_route_span(const unsigned char* edge, const unsigned char* guide) {
    const auto read = [](const unsigned char* p) { return _mm_loadu_si128(reinterpret_cast<const __m128i*>(p)); };
    const auto edges = read(edge);
    const auto coverage = guide ? _mm_or_si128(edges, read(guide)) : edges;
    return _mm_movemask_epi8(_mm_cmpeq_epi8(coverage, _mm_setzero_si128())) == 0xffff;
}

bool has_long_transparent_runs(const Box& box, int width, const unsigned char* edge, const unsigned char* guide) {
    const auto w = box.right - box.left, h = box.bottom - box.top;
    if (w < 64 || h < 64) return false;
    // Only use the batch loop on mostly transparent layouts. The per-span checks
    // still inspect every byte of the actual coverage masks before skipping.
    int blank = 0;
    for (int y = 0; y < 10; ++y) {
        const auto row = (box.top + (2 * y + 1) * h / 20) * width;
        for (int x = 0; x < 10; ++x) {
            const auto i = row + box.left + (2 * x + 1) * w / 20;
            blank += edge[i] == 0 && (!guide || guide[i] == 0);
        }
    }
    return blank >= 90;
}

template<bool batch_empty>
void store_route(unsigned char* output, const Box& bounds, int width, const unsigned char* edge,
                 const unsigned char* center, const unsigned char* guide) {
    for (int y = bounds.top; y < bounds.bottom; ++y) {
        auto index = y * width + bounds.left;
        const auto end = y * width + bounds.right;
        if constexpr (batch_empty) {
            for (; index + 16 <= end; index += 16, output += 64) {
                if (!edge[index] && (!guide || !guide[index]) &&
                    transparent_route_span(edge + index, guide ? guide + index : nullptr)) {
                    std::memset(output, 0, 64);
                } else {
                    for (int offset = 0; offset < 16; ++offset) {
                        const auto i = index + offset;
                        const auto packed = route_pixel(edge[i], center[i], guide ? guide[i] : 0);
                        std::memcpy(output + offset * 4, &packed, sizeof(packed));
                    }
                }
            }
        }
        for (; index < end; ++index, output += 4) {
            const auto packed = route_pixel(edge[index], center[index], guide ? guide[index] : 0);
            std::memcpy(output, &packed, sizeof(packed));
        }
    }
}

bool intersects(const Point* points, int start, int stop, const double* bounds) {
    double west = points[start].x, east = west;
    double south = points[start].y, north = south;
    for (int i = start + 1; i < stop; ++i) {
        west = std::min(west, points[i].x);
        east = std::max(east, points[i].x);
        south = std::min(south, points[i].y);
        north = std::max(north, points[i].y);
    }
    return west <= bounds[2] && east >= bounds[0] && south <= bounds[3] && north >= bounds[1];
}

int prepare_route_geometry(
    const Point* input, int count, const int* ranges, int path_count, const double* bounds,
    double minimum, Point* scratch, Point* output, int* stops, int* totals) {
    if (!input || !bounds || !output || !stops || !totals || count < 2 || count > 200000 ||
        path_count < 0 || path_count > count / 2 || (path_count && !ranges) ||
        !std::isfinite(minimum) || minimum < 0. || (minimum > 0. && !scratch)) return 0;
    const auto epsilon = minimum * 1e-8;
    int written = 0, runs = 0, prior_stop = 0;
    const auto append = [&](const Point* selected, int start, int stop) {
        const auto length = stop - start;
        if (length < 2 || length > count - written || runs >= count / 2) return false;
        std::memcpy(output + written, selected + start, sizeof(Point) * length);
        written += length;
        stops[runs++] = written;
        return true;
    };
    for (int path = 0; path < path_count; ++path) {
        const auto start = ranges[2 * path], stop = ranges[2 * path + 1];
        if (start < prior_stop || start >= count || stop > count || stop <= start + 1) return 0;
        prior_stop = stop;
        const Point* selected = input + start;
        int kept = stop - start;
        if (minimum > 0.) {
            auto last = input[start];
            scratch[0] = last;
            kept = 1;
            for (int i = start + 1; i < stop; ++i) {
                const auto point = input[i];
                const auto dx = point.x - last.x, dy = point.y - last.y;
                const auto squared = dx * dx + dy * dy;
                // Retain the original projected fallback for uncertain ties.
                if (!std::isfinite(squared) || std::abs(squared - minimum) <= epsilon) return 0;
                if (squared >= minimum) {
                    scratch[kept++] = point;
                    last = point;
                }
            }
            const auto final = input[stop - 1];
            if (final.x != last.x || final.y != last.y) scratch[kept++] = final;
            selected = scratch;
        }
        // These are the same overlapping 65-point sections used in Polyline.
        int first = -1, end = 0;
        for (int section = 0; section + 1 < kept; section += 64) {
            const auto last_point = std::min(kept, section + 65);
            if (intersects(selected, section, last_point, bounds)) {
                if (first < 0) first = section;
                end = last_point;
            } else if (first >= 0) {
                if (!append(selected, first, end)) return 0;
                first = -1;
            }
        }
        if (first >= 0 && !append(selected, first, end)) return 0;
    }
    totals[0] = written;
    totals[1] = runs;
    return 1;
}

}  // namespace

extern "C" __declspec(dllexport) int minimap_compact_route(
    const Point* input, int count, const int* ranges, int path_count, const double* bounds,
    double minimum, Point* scratch, Point* output, int* stops, int* totals) {
    return prepare_route_geometry(input, count, ranges, path_count, bounds, minimum, scratch, output, stops, totals);
}

extern "C" __declspec(dllexport) int minimap_clip_route(
    const Point* input, int count, const int* ranges, int path_count, const double* bounds,
    Point* output, int* stops, int* totals) {
    return prepare_route_geometry(input, count, ranges, path_count, bounds, 0., nullptr, output, stops, totals);
}

#ifdef UMM_ROUTE_PHASES
extern "C" __declspec(dllexport) int minimap_test_exact_route_blend() {
    for (unsigned edge = 0; edge < 256; ++edge)
        for (unsigned line = 0; line <= edge; ++line)
            for (unsigned guide = 0; guide < 256; ++guide)
                if (route_pixel(edge, line, guide) != reference_route_pixel(edge, line, guide))
                    return 0;
    return 1;
}
#endif

extern "C" __declspec(dllexport) int minimap_route_stroke(
    unsigned char* output, int width, int height, double left, double top, double density, int crop_x, int crop_y,
    const Point* road, const int* road_stops, int road_paths, int road_count,
    const Point* guide, const int* guide_stops, int guide_paths, int guide_count,
    int outline_width, int line_width, int guide_width, Box* box) {
    if (!output || !box || width < 1 || height < 1 || width > 4096 || height > 4096 ||
        width * height > 5 * 1024 * 1024 || density <= 0 || !std::isfinite(density) ||
        !(outline_width >= line_width && line_width >= 1 && outline_width <= 32 &&
          guide_width >= 1 && guide_width <= 32) || road_count < 0 || road_count > 200000 ||
        guide_count < 0 || guide_count > 200000 || road_paths < 0 || road_paths > road_count / 2 ||
        guide_paths < 0 || guide_paths > guide_count / 2 ||
        (road_paths && (!road || !road_stops)) || (guide_paths && (!guide || !guide_stops))) return -1;
#ifdef UMM_ROUTE_PHASES
    const auto tick0 = route_cycles();
#endif
    const auto area = width * height;
    const auto bytes = (guide_count ? 3 : 2) * std::size_t(area);
    std::unique_ptr<unsigned char[]> mask(new (std::nothrow) unsigned char[bytes]{});
    if (!mask) return -1;
    auto edge = mask.get(), center = edge + area, arrow = center + area;
    const Projection projection{left, top, density, crop_x, crop_y};
    const Pen outer(outline_width * .5), inner(line_width * .5), guide_pen(guide_width * .5);
    Box bounds{width, height, 0, 0};
#ifdef UMM_ROUTE_PHASES
    const auto tick1 = route_cycles();
#endif
    if (!stroke(road, road_stops, road_paths, road_count, projection, width, height, outer, &inner,
                edge, center, bounds)) return -1;
#ifdef UMM_ROUTE_PHASES
    const auto tick2 = route_cycles();
#endif
    if (!stroke(guide, guide_stops, guide_paths, guide_count, projection, width, height, guide_pen, nullptr,
                arrow, nullptr, bounds)) return -1;
#ifdef UMM_ROUTE_PHASES
    const auto tick3 = route_cycles();
#endif
    if (bounds.left >= bounds.right) return 0;
    *box = bounds;
    const auto guide_mask = guide_count ? arrow : nullptr;
    if (has_long_transparent_runs(bounds, width, edge, guide_mask)) {
        store_route<true>(output, bounds, width, edge, center, guide_mask);
    } else {
        store_route<false>(output, bounds, width, edge, center, guide_mask);
    }
#ifdef UMM_ROUTE_PHASES
    route_phase_cycles[0] = tick1 - tick0;
    route_phase_cycles[1] = tick2 - tick1;
    route_phase_cycles[2] = tick3 - tick2;
    route_phase_cycles[3] = route_cycles() - tick3;
#endif
    return 1;
}
