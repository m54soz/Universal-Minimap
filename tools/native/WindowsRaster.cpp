#define NOMINMAX
#include <algorithm>
#include <array>
#include <cstdint>
#include <emmintrin.h>
#include <initializer_list>
#include <cmath>
#include <cstring>
#include <d2d1.h>
#include <intrin.h>
#include <smmintrin.h>
#include <vector>

struct TrailPoint {
    double x;
    double y;
    double start;
};

extern "C" __declspec(dllexport) void draw_driving_trail(
    ID2D1RenderTarget* target, ID2D1Brush* brush, const TrailPoint* trail, int count,
    double x, double y, double cosine, double sine, double width, double height) {
    if (count < 2) return;
    const auto project = [=](const TrailPoint& point, double& px, double& py) {
        const auto dx = point.x - x;
        const auto dy = point.y - y;
        px = width / 2 + dx * cosine - dy * sine;
        py = height / 2 - dx * sine - dy * cosine;
    };
    double previous_x, previous_y;
    project(trail[0], previous_x, previous_y);
    for (int i = 1; i < count; ++i) {
        double next_x, next_y;
        project(trail[i], next_x, next_y);
        if (!trail[i].start &&
            std::max(previous_x, next_x) >= 0 && std::min(previous_x, next_x) <= width &&
            std::max(previous_y, next_y) >= 0 && std::min(previous_y, next_y) <= height) {
            target->DrawLine({static_cast<float>(previous_x), static_cast<float>(previous_y)},
                             {static_cast<float>(next_x), static_cast<float>(next_y)}, brush, 2.0f, nullptr);
        }
        previous_x = next_x;
        previous_y = next_y;
    }
}

namespace {
// Reproduce Pillow's RGBa -> RGBA conversion followed by a masked paste.
// Cache the straight-channel contribution before rounding the final mix.
const auto alpha_contribution = [] {
    std::array<std::uint16_t, 65536> table{};
    for (int alpha = 1; alpha < 255; ++alpha) {
        for (int value = 0; value < 256; ++value) {
            table[256 * alpha + value] = std::min(255, 255 * value / alpha) * alpha;
        }
    }
    return table;
}();

inline unsigned int blend_channel(unsigned int background, unsigned int value, unsigned int alpha) {
    const auto sum = background * (255 - alpha) + alpha_contribution[256 * alpha + value] + 128;
    return (sum + (sum >> 8)) >> 8;
}

inline void paste_rgba_pixel(std::uint32_t pixel, std::uint32_t& target) {
    const auto alpha = pixel >> 24;
    if (alpha == 0) {
        return;
    }
    if (alpha == 255) {
        target = pixel;
        return;
    }
    unsigned int result = 0xff000000u;
    for (unsigned int shift = 0; shift < 24; shift += 8) {
        result |= blend_channel((target >> shift) & 255, (pixel >> shift) & 255, alpha) << shift;
    }
    target = result;
}
}

extern "C" __declspec(dllexport) void paste_rgba_exact(const std::uint32_t* source, int width, int height,
                                                       std::uint32_t* target, int stride) {
    const auto high_mask = _mm_set1_epi32(static_cast<int>(0xff000000u));
    const auto zero = _mm_setzero_si128();
    for (int y = 0; y < height; ++y, source += width, target += stride) {
        int x = 0;
        for (; x + 4 <= width; x += 4) {
            const auto pixels = _mm_loadu_si128(reinterpret_cast<const __m128i*>(source + x));
            const auto alpha = _mm_and_si128(pixels, high_mask);
            const auto empty = _mm_cmpeq_epi32(alpha, zero);
            const auto full = _mm_cmpeq_epi32(alpha, high_mask);
            if (_mm_movemask_epi8(empty) == 0xffff) {
                continue;
            }
            if (_mm_movemask_epi8(full) == 0xffff) {
                _mm_storeu_si128(reinterpret_cast<__m128i*>(target + x), pixels);
            } else if (_mm_movemask_epi8(_mm_or_si128(empty, full)) == 0xffff) {
                const auto background = _mm_loadu_si128(reinterpret_cast<const __m128i*>(target + x));
                const auto mixed = _mm_or_si128(_mm_and_si128(pixels, full), _mm_and_si128(background, empty));
                _mm_storeu_si128(reinterpret_cast<__m128i*>(target + x), mixed);
            } else {
                for (int i = x; i < x + 4; ++i) {
                    paste_rgba_pixel(source[i], target[i]);
                }
            }
        }
        for (; x < width; ++x) {
            paste_rgba_pixel(source[x], target[x]);
        }
    }
}

namespace {
__m128i channels(std::uint32_t pixel) {
    const auto zero = _mm_setzero_si128();
    return _mm_unpacklo_epi16(_mm_unpacklo_epi8(_mm_cvtsi32_si128(pixel), zero), zero);
}

__m128i bilinear_half(__m128i a, __m128i b, __m128i c, __m128i d, __m128d x, __m128d y) {
    const auto top_left = _mm_cvtepi32_pd(a);
    const auto bottom_left = _mm_cvtepi32_pd(c);
    const auto top = _mm_add_pd(top_left, _mm_mul_pd(_mm_sub_pd(_mm_cvtepi32_pd(b), top_left), x));
    const auto bottom = _mm_add_pd(bottom_left, _mm_mul_pd(_mm_sub_pd(_mm_cvtepi32_pd(d), bottom_left), x));
    return _mm_cvttpd_epi32(_mm_add_pd(top, _mm_mul_pd(_mm_sub_pd(bottom, top), y)));
}

std::uint32_t pack(__m128i values) {
    const auto zero = _mm_setzero_si128();
    const auto wide = _mm_packs_epi32(values, zero);
    return static_cast<std::uint32_t>(_mm_cvtsi128_si32(_mm_packus_epi16(wide, zero)));
}

std::uint32_t sample(std::uint32_t p, std::uint32_t q, std::uint32_t r, std::uint32_t s, double px, double py) {
    if (p == q && p == r && p == s) {
        return p;
    }
    const auto a = channels(p), b = channels(q), c = channels(r), d = channels(s);
    const auto fx = _mm_set1_ps(static_cast<float>(px)), fy = _mm_set1_ps(static_cast<float>(py));
    const auto a_float = _mm_cvtepi32_ps(a), c_float = _mm_cvtepi32_ps(c);
    const auto top = _mm_add_ps(a_float, _mm_mul_ps(_mm_sub_ps(_mm_cvtepi32_ps(b), a_float), fx));
    const auto bottom = _mm_add_ps(c_float, _mm_mul_ps(_mm_sub_ps(_mm_cvtepi32_ps(d), c_float), fx));
    const auto color = _mm_add_ps(top, _mm_mul_ps(_mm_sub_ps(bottom, top), fy));
    const auto truncated = _mm_cvttps_epi32(color);
    const auto fraction = _mm_sub_ps(color, _mm_cvtepi32_ps(truncated));
    const auto near_integer = _mm_or_ps(_mm_cmplt_ps(fraction, _mm_set1_ps(1.0f / 1024)),
                                       _mm_cmpgt_ps(fraction, _mm_set1_ps(1.0f - 1.0f / 1024)));
    // Recompute the RGB channels at an integer boundary in double precision.
    if ((_mm_movemask_ps(near_integer) & 7) == 0) {
        return pack(truncated);
    }
    const auto x = _mm_set1_pd(px), y = _mm_set1_pd(py);
    const auto rg = bilinear_half(a, b, c, d, x, y);
    const auto ba = bilinear_half(_mm_srli_si128(a, 8), _mm_srli_si128(b, 8),
                                  _mm_srli_si128(c, 8), _mm_srli_si128(d, 8), x, y);
    return pack(_mm_unpacklo_epi64(rg, ba));
}

__m128i blur_values(__m128i a, __m128i b, __m128i c) {
    const auto rounded = _mm_add_epi16(_mm_add_epi16(_mm_add_epi16(a, c), _mm_slli_epi16(b, 1)),
                                       _mm_set1_epi16(2));
    return _mm_srli_epi16(rounded, 2);
}

__m128i blur_pixels(__m128i a, __m128i b, __m128i c) {
    const auto zero = _mm_setzero_si128();
    const auto low = blur_values(_mm_unpacklo_epi8(a, zero), _mm_unpacklo_epi8(b, zero),
                                 _mm_unpacklo_epi8(c, zero));
    const auto high = blur_values(_mm_unpackhi_epi8(a, zero), _mm_unpackhi_epi8(b, zero),
                                  _mm_unpackhi_epi8(c, zero));
    return _mm_packus_epi16(low, high);
}

void blur_tile_row(const std::uint8_t* src, __m128i* dest) {
    const auto load = [](const std::uint8_t* bytes) {
        return _mm_loadu_si128(reinterpret_cast<const __m128i*>(bytes));
    };
    for (int x = 0; x < 512 * 4; x += 16) {
        *dest++ = blur_pixels(load(src + x - 4), load(src + x), load(src + x + 4));
    }
}
}

namespace {
template <bool interior>
void project_rows(const std::uint32_t* source, int source_width, int source_height,
                  std::uint32_t* output, int width, int height, const double* matrix) {
    const double a = matrix[0], b = matrix[1], c = matrix[2];
    const double d = matrix[3], e = matrix[4], f = matrix[5];
    for (int y = 0; y < height; ++y) {
        const double scan_y = y + 0.5;
        const double u_row = b * scan_y;
        const double v_row = e * scan_y;
        for (int x = 0; x < width; ++x) {
            const double scan_x = x + 0.5;
            const double u = a * scan_x + u_row + c;
            const double v = d * scan_x + v_row + f;
            if constexpr (!interior) {
                if (!(u >= 0 && v >= 0 && u < source_width && v < source_height)) {
                    *output++ = 0;
                    continue;
                }
            }
            const double sx = u - 0.5, sy = v - 0.5;
            if constexpr (interior) {
                const int ix = static_cast<int>(sx), iy = static_cast<int>(sy);
                const auto* pixel = source + iy * source_width + ix;
                *output++ = sample(pixel[0], pixel[1], pixel[source_width], pixel[source_width + 1],
                                   sx - ix, sy - iy);
            } else {
                const int ix = sx < 0 ? -1 : static_cast<int>(sx);
                const int iy = sy < 0 ? -1 : static_cast<int>(sy);
                const int x0 = std::max(0, ix), x1 = std::min(source_width - 1, ix + 1);
                const int y0 = std::max(0, iy), y1 = std::min(source_height - 1, iy + 1);
                *output++ = sample(source[y0 * source_width + x0], source[y0 * source_width + x1],
                                   source[y1 * source_width + x0], source[y1 * source_width + x1], sx - ix, sy - iy);
            }
        }
    }
}

bool has_interior_coverage(int source_width, int source_height, int width, int height, const double* matrix) {
    // Affine extrema occur at the corners. Leave a full pixel on each side
    // so every bilinear sample can read both neighbors without edge handling.
    for (const double x : {0.5, width - 0.5}) {
        for (const double y : {0.5, height - 0.5}) {
            const double u = matrix[0] * x + matrix[1] * y + matrix[2];
            const double v = matrix[3] * x + matrix[4] * y + matrix[5];
            if (!(u >= 1 && v >= 1 && u < source_width - 1 && v < source_height - 1)) {
                return false;
            }
        }
    }
    return true;
}
}

extern "C" __declspec(dllexport) void rgb_affine(const std::uint32_t* source, int source_width, int source_height,
                                                std::uint32_t* output, int width, int height, const double* matrix) {
    if (has_interior_coverage(source_width, source_height, width, height, matrix)) {
        project_rows<true>(source, source_width, source_height, output, width, height, matrix);
    } else {
        project_rows<false>(source, source_width, source_height, output, width, height, matrix);
    }
}

namespace {
std::uint32_t filter_pixel(const std::uint32_t* source, int stride, int wx, int wy) {
    const auto zero = _mm_setzero_si128();
    const auto half = _mm_set1_epi16(128);
    const auto across = _mm_set1_epi16(static_cast<short>(wx));
    const auto down = _mm_set1_epi16(static_cast<short>(wy));
    const auto above = _mm_loadl_epi64(reinterpret_cast<const __m128i*>(source));
    const auto below = _mm_loadl_epi64(reinterpret_cast<const __m128i*>(source + stride));
    const auto left = _mm_unpacklo_epi8(_mm_unpacklo_epi32(above, below), zero);
    const auto right = _mm_unpacklo_epi8(_mm_unpacklo_epi32(
        _mm_srli_si128(above, 4), _mm_srli_si128(below, 4)), zero);
    const auto rows = _mm_srli_epi16(_mm_add_epi16(_mm_add_epi16(
        _mm_slli_epi16(left, 8), _mm_mullo_epi16(_mm_sub_epi16(right, left), across)), half), 8);
    const auto next_row = _mm_srli_si128(rows, 8);
    const auto color = _mm_srli_epi16(_mm_add_epi16(_mm_add_epi16(
        _mm_slli_epi16(rows, 8), _mm_mullo_epi16(_mm_sub_epi16(next_row, rows), down)), half), 8);
    return static_cast<std::uint32_t>(_mm_cvtsi128_si32(_mm_packus_epi16(color, zero))) | 0xff000000u;
}

namespace north_up_filter {
constexpr int fraction_bits = 20;
constexpr int weight_shift = fraction_bits - 8;
constexpr std::uint32_t unit = 1u << fraction_bits;
constexpr auto half_weight = 1u << (weight_shift - 1);

__m128i blend(__m128i a, __m128i b, int weight) {
    const auto half = _mm_set1_epi16(128);
    const auto scaled = _mm_mullo_epi16(_mm_sub_epi16(b, a), _mm_set1_epi16(static_cast<short>(weight)));
    return _mm_srli_epi16(_mm_add_epi16(_mm_add_epi16(_mm_slli_epi16(a, 8), scaled), half), 8);
}

std::uint32_t interpolate(std::uint64_t above, std::uint64_t below, int x, int y) {
    auto pixels = _mm_unpacklo_epi64(_mm_cvtsi64_si128(static_cast<std::int64_t>(above)),
                                    _mm_cvtsi64_si128(static_cast<std::int64_t>(below)));
    pixels = _mm_shuffle_epi32(pixels, _MM_SHUFFLE(3, 1, 2, 0));
    const auto zero = _mm_setzero_si128();
    const auto rows = blend(_mm_unpacklo_epi8(pixels, zero), _mm_unpackhi_epi8(pixels, zero), x);
    const auto color = blend(rows, _mm_srli_si128(rows, 8), y);
    return static_cast<std::uint32_t>(_mm_cvtsi128_si32(_mm_packus_epi16(color, zero))) | 0xff000000u;
}

__m128i blend_packed(__m128i a, __m128i b, int weight) {
    const auto mask = _mm_set1_epi32(0x00ff00ff);
    const auto low = blend(_mm_and_si128(a, mask), _mm_and_si128(b, mask), weight);
    const auto high = blend(_mm_srli_epi16(a, 8), _mm_srli_epi16(b, 8), weight);
    return _mm_or_si128(low, _mm_slli_epi16(high, 8));
}

int filter_axis_rgbx(const std::uint32_t* source, int stride, std::uint32_t* output,
                     int width, int height, const double* matrix) {
    const auto dx = static_cast<std::uint32_t>(std::llround(matrix[0] * unit));
    const auto start_x = static_cast<std::uint32_t>(std::llround((matrix[0] * 0.5 + matrix[2] - 0.5) * unit));
    // Negative and fractional scales use the same fixed-point locations.
    // The table is reused for every row in this north-up viewport.
    struct Column { std::uint16_t index, weight; };
    Column columns[4096];
    for (int x = 0; x < width; ++x) {
        const std::uint32_t coordinate = start_x + x * dx;
        columns[x] = {static_cast<std::uint16_t>(coordinate >> fraction_bits),
                      static_cast<std::uint16_t>(((coordinate & (unit - 1)) + half_weight) >> weight_shift)};
    }
    for (int y = 0; y < height; ++y) {
        const auto sy = std::llround((matrix[4] * (y + 0.5) + matrix[5] - 0.5) * unit);
        const auto* row = source + (sy >> fraction_bits) * stride;
        const auto wy = static_cast<int>(((sy & (unit - 1)) + half_weight) >> weight_shift);
        int x = 0;
        if (dx == unit) {
            const auto wx = columns[0].weight;
            for (; x <= width - 4; x += 4) {
                const auto* at = row + columns[0].index + x;
                const auto p = _mm_loadu_si128(reinterpret_cast<const __m128i*>(at));
                const auto q = _mm_loadu_si128(reinterpret_cast<const __m128i*>(at + 1));
                const auto r = _mm_loadu_si128(reinterpret_cast<const __m128i*>(at + stride));
                const auto s = _mm_loadu_si128(reinterpret_cast<const __m128i*>(at + stride + 1));
                const auto equal = _mm_and_si128(_mm_cmpeq_epi32(p, q),
                    _mm_and_si128(_mm_cmpeq_epi32(p, r), _mm_cmpeq_epi32(p, s)));
                auto color = p;
                if (_mm_movemask_epi8(equal) != 0xffff) {
                    const auto alpha = _mm_set1_epi32(static_cast<int>(0xff000000u));
                    const auto rgb = blend_packed(blend_packed(p, q, wx), blend_packed(r, s, wx), wy);
                    color = _mm_or_si128(_mm_and_si128(equal, p), _mm_andnot_si128(equal, _mm_or_si128(rgb, alpha)));
                }
                _mm_storeu_si128(reinterpret_cast<__m128i*>(output + x), color);
            }
        }
        for (; x < width; ++x) {
            const auto [index, wx] = columns[x];
            const auto* at = row + index;
            std::uint64_t above, below;
            std::memcpy(&above, at, sizeof(above));
            std::memcpy(&below, at + stride, sizeof(below));
            const auto p = static_cast<std::uint32_t>(above);
            output[x] = (above == below && p == above >> 32) ? p : interpolate(above, below, wx, wy);
        }
        output += width;
    }
    return 1;
}
}
}

extern "C" __declspec(dllexport) int filter_interior_rgbx(const std::uint32_t* source, int source_width,
                                                         int source_height, std::uint32_t* output,
                                                         int width, int height, const double* matrix) {
    if (width <= 0 || height <= 0 || width > 4096 || height > 4096 ||
        !has_interior_coverage(source_width, source_height, width, height, matrix)) {
        return 0;
    }
    // The north-up view can reuse the same horizontal coordinates on every row.
    if (matrix[1] == 0 && matrix[3] == 0 && source_width <= 4096 && source_height <= 4096) {
        return north_up_filter::filter_axis_rgbx(source, source_width, output, width, height, matrix);
    }
    // Fixed-point coordinates let a covered viewport advance a row at a time.
    // The coverage test leaves more room than the maximum accumulated rounding error.
    constexpr int fraction_bits = 20;
    constexpr int weight_shift = fraction_bits - 8;
    constexpr std::int64_t unit = 1LL << fraction_bits;
    constexpr auto half_weight = 1LL << (weight_shift - 1);
    const auto dx = std::llround(matrix[0] * unit);
    const auto dy = std::llround(matrix[3] * unit);
    for (int y = 0; y < height; ++y) {
        const auto scan_y = y + 0.5;
        auto u = std::llround((matrix[0] * 0.5 + matrix[1] * scan_y + matrix[2] - 0.5) * unit);
        auto v = std::llround((matrix[3] * 0.5 + matrix[4] * scan_y + matrix[5] - 0.5) * unit);
        for (int x = 0; x < width; ++x, u += dx, v += dy) {
            const auto* pixel = source + (v >> fraction_bits) * source_width + (u >> fraction_bits);
            const auto p = pixel[0], q = pixel[1], r = pixel[source_width], s = pixel[source_width + 1];
            if (p == q && p == r && p == s) {
                *output++ = p;
                continue;
            }
            const auto wx = static_cast<int>(((u & (unit - 1)) + half_weight) >> weight_shift);
            const auto wy = static_cast<int>(((v & (unit - 1)) + half_weight) >> weight_shift);
            *output++ = filter_pixel(pixel, source_width, wx, wy);
        }
    }
    return 1;
}

extern "C" __declspec(dllexport) void blur_tile_512(const std::uint8_t* padded, std::uint8_t* output) {
    constexpr int input_stride = 518 * 4;
    constexpr int output_stride = 512 * 4;
    alignas(16) __m128i horizontal[3][output_stride / 16];
    padded += 2 * input_stride + 3 * 4;
    blur_tile_row(padded, horizontal[0]);
    blur_tile_row(padded + input_stride, horizontal[1]);
    for (int row = 0; row < 512; ++row) {
        const auto* above = horizontal[row % 3];
        const auto* middle = horizontal[(row + 1) % 3];
        auto* below = horizontal[(row + 2) % 3];
        blur_tile_row(padded + (row + 2) * input_stride, below);
        for (int x = 0; x < output_stride / 16; ++x) {
            _mm_storeu_si128(reinterpret_cast<__m128i*>(output + x * 16),
                             blur_pixels(above[x], middle[x], below[x]));
        }
        output += output_stride;
    }
}

namespace {
// Match the fixed-point bilinear filter used for the Pillow fallback.
constexpr int precision = 22;
constexpr int unit = 1 << precision;

struct Sample {
    int first;
    int count;
};

struct Axis {
    int stride;
    std::vector<Sample> samples;
    std::vector<int> weights;
};

Axis coefficients(int input, int output, float start, float end) {
    const double scale = static_cast<double>(end - start) / output;
    const double support = std::max(1.0, scale);
    const double inverse_support = 1 / support;
    const int stride = static_cast<int>(std::ceil(support)) * 2 + 1;
    Axis axis{stride, std::vector<Sample>(output), std::vector<int>(output * stride)};
    std::vector<double> weights(stride);
    for (int pos = 0; pos < output; ++pos) {
        const double center = start + (pos + 0.5) * scale;
        const int first = std::max(0, static_cast<int>(center - support + 0.5));
        const int last = std::min(input, static_cast<int>(center + support + 0.5));
        double total = 0;
        for (int i = first; i < last; ++i) {
            const double distance = std::abs((i - center + 0.5) * inverse_support);
            const double weight = distance < 1 ? 1 - distance : 0;
            weights[i - first] = weight;
            total += weight;
        }
        axis.samples[pos] = {first, last - first};
        for (int i = 0; i < last - first; ++i) {
            axis.weights[pos * stride + i] = static_cast<int>(weights[i] / total * unit + 0.5);
        }
    }
    return axis;
}

inline std::uint32_t round_resize_pixel(__m128i color) {
    color = _mm_srli_epi32(color, precision);
    color = _mm_packus_epi32(color, color);
    return static_cast<std::uint32_t>(_mm_cvtsi128_si32(_mm_packus_epi16(color, color)));
}

inline __m128i expanded(std::uint32_t pixel) {
    return _mm_cvtepu8_epi32(_mm_cvtsi32_si128(pixel));
}

inline std::uint32_t two(std::uint32_t a, std::uint32_t b, int wa, int wb) {
    if (a == b && wa + wb == unit) {
        return a;
    }
    const auto weighted = _mm_add_epi32(_mm_mullo_epi32(expanded(a), _mm_set1_epi32(wa)),
                                        _mm_mullo_epi32(expanded(b), _mm_set1_epi32(wb)));
    return round_resize_pixel(_mm_add_epi32(weighted, _mm_set1_epi32(unit / 2)));
}

template <typename Source>
std::uint32_t blend(Source source, int count, const int* weights) {
    auto result = _mm_set1_epi32(unit / 2);
    for (int i = 0; i < count; ++i) {
        result = _mm_add_epi32(result, _mm_mullo_epi32(expanded(source(i)), _mm_set1_epi32(weights[i])));
    }
    return round_resize_pixel(result);
}
}

extern "C" __declspec(dllexport) int resize_supported() {
    static const bool sse41 = []() {
        int cpu[4];
        __cpuid(cpu, 1);
        return (cpu[2] & (1 << 19)) != 0;
    }();
    return sse41;
}

extern "C" __declspec(dllexport) int resize_exact(const std::uint32_t* source, int sw, int sh,
                                                   std::uint32_t* dest, int dw, int dh, const float* box) {
    if (!resize_supported() || sw <= 0 || sh <= 0 || dw <= 0 || dh <= 0 ||
        static_cast<std::int64_t>(dw) * sh > 16'000'000 ||
        !(box[0] >= 0 && box[0] < box[2] && box[2] <= sw &&
          box[1] >= 0 && box[1] < box[3] && box[3] <= sh)) {
        return 0;
    }
    try {
        const Axis horizontal = coefficients(sw, dw, box[0], box[2]);
        const Axis vertical = coefficients(sh, dh, box[1], box[3]);
        const int y_start = vertical.samples.front().first;
        const auto last = vertical.samples.back();
        const int y_end = last.first + last.count;
        std::vector<std::uint32_t> intermediate((y_end - y_start) * dw);
        for (int y = y_start; y < y_end; ++y) {
            const auto* prior = source + y * sw;
            auto* row = intermediate.data() + (y - y_start) * dw;
            for (int x = 0; x < dw; ++x) {
                const auto sample = horizontal.samples[x];
                const auto* values = prior + sample.first;
                const int* weights = horizontal.weights.data() + x * horizontal.stride;
                row[x] = sample.count == 2 ? two(values[0], values[1], weights[0], weights[1])
                       : blend([values](int i) { return values[i]; }, sample.count, weights);
            }
        }
        for (int y = 0; y < dh; ++y) {
            const auto sample = vertical.samples[y];
            const auto* row = intermediate.data() + (sample.first - y_start) * dw;
            const int* weights = vertical.weights.data() + y * vertical.stride;
            auto* output = dest + y * dw;
            if (sample.count == 2) {
                const int a = weights[0], b = weights[1];
                for (int x = 0; x < dw; ++x) {
                    output[x] = two(row[x], row[dw + x], a, b);
                }
            } else if (sample.count == 1 && weights[0] == unit) {
                std::memcpy(output, row, dw * sizeof(std::uint32_t));
            } else {
                for (int x = 0; x < dw; ++x) {
                    output[x] = blend([row, x, dw](int i) { return row[i * dw + x]; }, sample.count, weights);
                }
            }
        }
    } catch (...) {
        return 0;
    }
    return 1;
}
