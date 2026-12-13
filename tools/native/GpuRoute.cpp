#define NOMINMAX
#include <windows.h>
#include <d3d11.h>
#include <d3d11_4.h>
#include <d3dcompiler.h>
#include <wrl/client.h>
#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>

using Microsoft::WRL::ComPtr;

namespace {
struct Point { double x, y; };
struct Box { int left, top, right, bottom; };
struct Segment {
    float ax, ay, bx, by;
    int left, top, right, bottom;
    unsigned guide, reserved[3];
};
struct Settings { unsigned width, height, outline, line, guide, reserved[3]; };
using Clock = std::chrono::steady_clock;
using Milliseconds = std::chrono::milliseconds;

DWORD remaining(Clock::time_point deadline) {
    const auto left = std::chrono::ceil<Milliseconds>(deadline - Clock::now()).count();
    return left > 0 ? DWORD(left) : 0;
}

constexpr char program[] = R"(
struct Segment { float4 points; int4 bounds; uint4 flags; };
StructuredBuffer<Segment> Segments : register(t0);
RWStructuredBuffer<uint> Road : register(u0);
RWStructuredBuffer<uint> Guide : register(u1);
RWStructuredBuffer<uint> Color : register(u2);
cbuffer Settings : register(b0) {
    uint width, height, outlineWidth, lineWidth;
    uint guideWidth;
};

uint coverage(float squared, uint pen) {
    float inner = max(0., pen * .5 - .5);
    float outer = pen * .5 + .5;
    if (squared >= outer * outer) return 0;
    if (squared <= inner * inner) return 255;
    return (uint)(255. * (outer - sqrt(squared)) + .5);
}

[numthreads(32, 1, 1)]
void Raster(uint3 group : SV_GroupID, uint lane : SV_GroupIndex) {
    Segment segment = Segments[group.x];
    float2 origin = segment.points.xy;
    float2 delta = segment.points.zw - origin;
    float lengthSquared = dot(delta, delta);
    int span = segment.bounds.z - segment.bounds.x;
    uint count = span * (segment.bounds.w - segment.bounds.y);
    for (uint i = lane; i < count; i += 32) {
        int2 pixel = segment.bounds.xy + int2(i % span, i / span);
        uint address = pixel.y * width + pixel.x;
        if (segment.flags.x != 0 ? Guide[address] == 255 : Road[address] == 65535)
            continue;
        precise float2 fromStart = (float2)pixel + .5 - origin;
        float t = lengthSquared > 0 ? saturate(dot(fromStart, delta) / lengthSquared) : 0.;
        precise float2 difference = fromStart - t * delta;
        precise float squared = dot(difference, difference);
        if (segment.flags.x != 0) {
            uint alpha = coverage(squared, guideWidth);
            if (alpha != 0) InterlockedMax(Guide[address], alpha);
        } else {
            uint edge = coverage(squared, outlineWidth);
            if (edge != 0)
                InterlockedMax(Road[address], edge | (coverage(squared, lineWidth) << 8));
        }
    }
}

[numthreads(16, 16, 1)]
void Compose(uint3 pixel : SV_DispatchThreadID) {
    if (pixel.x >= width || pixel.y >= height) return;
    uint address = pixel.y * width + pixel.x;
    uint road = Road[address];
    uint guide = Guide[address];
    uint edge = road & 255;
    uint centerInk = road >> 8;
    uint4 ink = (uint4(55, 36, 16, 255) * (edge - centerInk) + uint4(255, 140, 187, 255) * centerInk + 127) / 255;
    uint4 result = (ink * (255 - guide) + 127) / 255 + (uint4(128, 209, 255, 255) * guide + 127) / 255;
    Color[address] = result.x | (result.y << 8) | (result.z << 16) | (result.w << 24);
}
)";

class Pipeline {
public:
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<ID3D11ComputeShader> raster, compose;
    ComPtr<ID3D11Buffer> road, guide, color, readback, settings, segments;
    ComPtr<ID3D11UnorderedAccessView> road_view, guide_view, color_view;
    ComPtr<ID3D11ShaderResourceView> segments_view;
    ComPtr<ID3D11DeviceContext4> commands;
    ComPtr<ID3D11Fence> completed;
    HANDLE wake = nullptr;
    HANDLE retry_timer = nullptr;
    std::uint64_t sequence = 0;
    unsigned pixels = 0, segment_capacity = 0;

    ~Pipeline() {
        completed.Reset();
        if (wake) CloseHandle(wake);
        if (retry_timer) CloseHandle(retry_timer);
    }

    HRESULT shader(const char* entry, ID3D11ComputeShader** output) {
        ComPtr<ID3DBlob> compiled, errors;
        auto hr = D3DCompile(program, sizeof(program) - 1, "MinimapGpuRoute", nullptr, nullptr, entry, "cs_5_0",
                            D3DCOMPILE_OPTIMIZATION_LEVEL3 | D3DCOMPILE_IEEE_STRICTNESS, 0, &compiled, &errors);
        if (FAILED(hr)) {
            if (errors) std::fprintf(stderr, "%s", static_cast<const char*>(errors->GetBufferPointer()));
            return hr;
        }
        return device->CreateComputeShader(compiled->GetBufferPointer(), compiled->GetBufferSize(), nullptr, output);
    }

    HRESULT start() {
        D3D_FEATURE_LEVEL selected;
        HRESULT hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr, 0, nullptr, 0,
                                       D3D11_SDK_VERSION, &device, &selected, &context);
        if (FAILED(hr)) return hr;
        if (selected < D3D_FEATURE_LEVEL_11_0) return E_NOTIMPL;
        ComPtr<ID3D11Device5> fences;
        if (FAILED(hr = device.As(&fences))) return hr;
        if (FAILED(hr = context.As(&commands))) return hr;
        if (FAILED(hr = fences->CreateFence(0, D3D11_FENCE_FLAG_NONE, IID_PPV_ARGS(&completed)))) return hr;
        wake = CreateEventW(nullptr, FALSE, FALSE, nullptr);
        if (!wake) return HRESULT_FROM_WIN32(GetLastError());
        retry_timer = CreateWaitableTimerExW(nullptr, nullptr, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION,
                                              TIMER_MODIFY_STATE | SYNCHRONIZE);
        if (FAILED(hr = shader("Raster", &raster))) return hr;
        if (FAILED(hr = shader("Compose", &compose))) return hr;
        D3D11_BUFFER_DESC constant{};
        constant.ByteWidth = sizeof(Settings);
        constant.BindFlags = D3D11_BIND_CONSTANT_BUFFER;
        return device->CreateBuffer(&constant, nullptr, &settings);
    }

    HRESULT wait(std::uint64_t value, Clock::time_point deadline) {
        if (!ResetEvent(wake)) return HRESULT_FROM_WIN32(GetLastError());
        auto result = completed->SetEventOnCompletion(value, wake);
        if (FAILED(result)) return result;
        context->Flush();
        for (;;) {
            const auto reached = completed->GetCompletedValue();
            if (reached == UINT64_MAX) return E_FAIL;
            if (reached >= value) return S_OK;
            const auto waited = WaitForSingleObject(wake, remaining(deadline));
            if (waited != WAIT_OBJECT_0)
                return HRESULT_FROM_WIN32(waited == WAIT_FAILED ? GetLastError() : WAIT_TIMEOUT);
            // A previous timed-out submission can still signal this event.
        }
    }

    void pause_for_readback(Clock::time_point deadline) {
        LARGE_INTEGER one_millisecond{};
        one_millisecond.QuadPart = -10000;
        if (retry_timer && SetWaitableTimer(retry_timer, &one_millisecond, 0, nullptr, nullptr, FALSE))
            WaitForSingleObject(retry_timer, remaining(deadline));
        else
            Sleep(1);
    }

    HRESULT make_mask(unsigned size, ID3D11Buffer** buffer, ID3D11UnorderedAccessView** view) {
        D3D11_BUFFER_DESC descriptor{};
        descriptor.ByteWidth = size * sizeof(std::uint32_t);
        descriptor.BindFlags = D3D11_BIND_UNORDERED_ACCESS;
        descriptor.MiscFlags = D3D11_RESOURCE_MISC_BUFFER_STRUCTURED;
        descriptor.StructureByteStride = sizeof(std::uint32_t);
        auto hr = device->CreateBuffer(&descriptor, nullptr, buffer);
        if (FAILED(hr)) return hr;
        D3D11_UNORDERED_ACCESS_VIEW_DESC exposed{};
        exposed.ViewDimension = D3D11_UAV_DIMENSION_BUFFER;
        exposed.Buffer.NumElements = size;
        return device->CreateUnorderedAccessView(*buffer, &exposed, view);
    }

    HRESULT resize(unsigned area, unsigned count) {
        HRESULT hr;
        if (area > pixels) {
            road.Reset(); guide.Reset(); color.Reset(); readback.Reset();
            road_view.Reset(); guide_view.Reset(); color_view.Reset();
            pixels = 0;
            if (FAILED(hr = make_mask(area, &road, &road_view))) return hr;
            if (FAILED(hr = make_mask(area, &guide, &guide_view))) return hr;
            if (FAILED(hr = make_mask(area, &color, &color_view))) return hr;
            D3D11_BUFFER_DESC read{};
            read.ByteWidth = area * sizeof(std::uint32_t);
            read.Usage = D3D11_USAGE_STAGING;
            read.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
            if (FAILED(hr = device->CreateBuffer(&read, nullptr, &readback))) return hr;
            pixels = area;
        }
        if (count > segment_capacity) {
            segments.Reset(); segments_view.Reset();
            segment_capacity = 0;
            D3D11_BUFFER_DESC input{};
            input.ByteWidth = count * sizeof(Segment);
            input.BindFlags = D3D11_BIND_SHADER_RESOURCE;
            input.MiscFlags = D3D11_RESOURCE_MISC_BUFFER_STRUCTURED;
            input.StructureByteStride = sizeof(Segment);
            if (FAILED(hr = device->CreateBuffer(&input, nullptr, &segments))) return hr;
            D3D11_SHADER_RESOURCE_VIEW_DESC srv{};
            srv.ViewDimension = D3D11_SRV_DIMENSION_BUFFER;
            srv.Buffer.NumElements = count;
            if (FAILED(hr = device->CreateShaderResourceView(segments.Get(), &srv, &segments_view))) return hr;
            segment_capacity = count;
        }
        return S_OK;
    }
};

thread_local Pipeline gpu;
thread_local HRESULT last_status = S_OK;
thread_local std::vector<Segment> work;
#ifdef MINIMAP_TEST_GPU_RECOVERY
thread_local bool force_timeout = false;
#endif

int clipped_floor(double x, int limit) { return int(std::clamp(std::floor(x), 0., double(limit))); }
int clipped_ceil(double x, int limit) { return int(std::clamp(std::ceil(x), 0., double(limit))); }
}

extern "C" __declspec(dllexport) long minimap_test_gpu_route_status() { return last_status; }

extern "C" __declspec(dllexport) int minimap_test_gpu_route_initialize() {
    if (!gpu.settings) last_status = gpu.start();
    return gpu.settings ? 1 : 0;
}

extern "C" __declspec(dllexport) int minimap_test_gpu_route_idle() {
    if (!gpu.completed) return -1;
    const auto reached = gpu.completed->GetCompletedValue();
    if (reached == UINT64_MAX || FAILED(gpu.device->GetDeviceRemovedReason())) return -1;
    return reached >= gpu.sequence ? 1 : 0;
}

#ifdef MINIMAP_TEST_GPU_RECOVERY
extern "C" __declspec(dllexport) void minimap_test_gpu_route_timeout_once() { force_timeout = true; }
#endif

extern "C" __declspec(dllexport) long minimap_test_gpu_route_unsignaled_wait() {
    if (!minimap_test_gpu_route_initialize()) return last_status;
    return gpu.wait(gpu.sequence + 1, Clock::now() + Milliseconds(20));
}

extern "C" __declspec(dllexport) int minimap_test_gpu_route(
    unsigned char* output, int width, int height, double left, double top, double density, int crop_x, int crop_y,
    const Point* road, const int* road_ends, int road_paths, int road_count,
    const Point* guide, const int* guide_ends, int guide_paths, int guide_count,
    int outline_width, int line_width, int guide_width, Box* box) {
    last_status = S_OK;
    if (!output || !box || width < 1 || width > 4096 || height < 1 || height > 4096 ||
        width * height > 5 * 1024 * 1024 || !(density > 0) || !std::isfinite(density) ||
        line_width < 1 || outline_width < line_width || outline_width > 32 || guide_width < 1 || guide_width > 32 ||
        road_count < 0 || road_count > 200000 || guide_count < 0 || guide_count > 200000) return -1;
    if (!gpu.settings) {
        last_status = gpu.start();
        if (FAILED(last_status)) return -1;
    }
    work.clear();
    Box region{width, height, 0, 0};
    std::uint64_t candidate_pixels = 0;
    const auto project = [&](Point p) {
        return Point{(p.x - left) * density - crop_x, (top - p.y) * density - crop_y};
    };
    const auto append = [&](const Point* vertices, const int* stops, int paths, int count, int pen, unsigned kind) {
        if (paths < 0 || paths > count / 2 || (paths && (!vertices || !stops))) return false;
        int first = 0;
        for (int path = 0; path < paths; ++path) {
            const int stop = stops[path];
            if (stop < first + 2 || stop > count) return false;
            Point a = project(vertices[first]);
            for (int i = first + 1; i < stop; ++i) {
                Point b = project(vertices[i]);
                if (!std::isfinite(a.x) || !std::isfinite(a.y) || !std::isfinite(b.x) || !std::isfinite(b.y) ||
                    std::max({std::abs(a.x), std::abs(a.y), std::abs(b.x), std::abs(b.y)}) > 2.e4) return false;
                const double pad = pen * .5 + 1.;
                Box clip{clipped_floor(std::min(a.x, b.x) - pad, width),
                         clipped_floor(std::min(a.y, b.y) - pad, height),
                         clipped_ceil(std::max(a.x, b.x) + pad, width),
                         clipped_ceil(std::max(a.y, b.y) + pad, height)};
                if (clip.left < clip.right && clip.top < clip.bottom) {
                    candidate_pixels += std::uint64_t(clip.right - clip.left) * (clip.bottom - clip.top);
                    if (candidate_pixels > 12000000 || work.size() >= 65535) return false;
                    region.left = std::min(region.left, clip.left);
                    region.top = std::min(region.top, clip.top);
                    region.right = std::max(region.right, clip.right);
                    region.bottom = std::max(region.bottom, clip.bottom);
                    work.push_back({float(a.x), float(a.y), float(b.x), float(b.y),
                                    clip.left, clip.top, clip.right, clip.bottom, kind, {}});
                }
                a = b;
            }
            first = stop;
        }
        return first == count;
    };
    if (!append(road, road_ends, road_paths, road_count, outline_width, 0) ||
        !append(guide, guide_ends, guide_paths, guide_count, guide_width, 1)) return -1;
    if (work.empty()) return 0;
    const unsigned w = region.right - region.left, h = region.bottom - region.top;
    const unsigned segment_count = unsigned(work.size());
    const auto origin_x = float(region.left), origin_y = float(region.top);
    for (auto& segment : work) {
        segment.ax -= origin_x; segment.ay -= origin_y;
        segment.bx -= origin_x; segment.by -= origin_y;
        segment.left -= region.left; segment.top -= region.top;
        segment.right -= region.left; segment.bottom -= region.top;
    }

    last_status = gpu.resize(w * h, segment_count);
    if (FAILED(last_status)) return -1;
    auto& context = gpu.context;
    const Settings settings{w, h, unsigned(outline_width), unsigned(line_width), unsigned(guide_width), {}};
    const D3D11_BOX input{0, 0, 0, unsigned(segment_count * sizeof(Segment)), 1, 1};
    context->UpdateSubresource(gpu.segments.Get(), 0, &input, work.data(), 0, 0);
    context->UpdateSubresource(gpu.settings.Get(), 0, nullptr, &settings, 0, 0);
    constexpr UINT zero[4]{};
    context->ClearUnorderedAccessViewUint(gpu.road_view.Get(), zero);
    context->ClearUnorderedAccessViewUint(gpu.guide_view.Get(), zero);
    ID3D11UnorderedAccessView* masks[]{gpu.road_view.Get(), gpu.guide_view.Get(), gpu.color_view.Get()};
    context->CSSetUnorderedAccessViews(0, 3, masks, nullptr);
    context->CSSetShaderResources(0, 1, gpu.segments_view.GetAddressOf());
    context->CSSetConstantBuffers(0, 1, gpu.settings.GetAddressOf());
    context->CSSetShader(gpu.raster.Get(), nullptr, 0);
    context->Dispatch(segment_count, 1, 1);
    context->CSSetShader(gpu.compose.Get(), nullptr, 0);
    context->Dispatch((w + 15) / 16, (h + 15) / 16, 1);
    ID3D11UnorderedAccessView* detached[3]{};
    context->CSSetUnorderedAccessViews(0, 3, detached, nullptr);
    ID3D11ShaderResourceView* no_segments = nullptr;
    context->CSSetShaderResources(0, 1, &no_segments);
    const D3D11_BOX result{0, 0, 0, unsigned(w * h * sizeof(std::uint32_t)), 1, 1};
    context->CopySubresourceRegion(gpu.readback.Get(), 0, 0, 0, 0, gpu.color.Get(), 0, &result);
    const auto deadline = Clock::now() + Milliseconds(20);
    last_status = gpu.commands->Signal(gpu.completed.Get(), ++gpu.sequence);
    if (FAILED(last_status)) return -1;
#ifdef MINIMAP_TEST_GPU_RECOVERY
    if (force_timeout) {
        force_timeout = false;
        last_status = gpu.completed->SetEventOnCompletion(gpu.sequence, gpu.wake);
        if (FAILED(last_status)) return -1;
        context->Flush();
        last_status = HRESULT_FROM_WIN32(WAIT_TIMEOUT);
        return -1;
    }
#endif
    last_status = gpu.wait(gpu.sequence, deadline);
    if (FAILED(last_status)) return -1;
    D3D11_MAPPED_SUBRESOURCE mapped{};
    for (;;) {
        last_status = context->Map(gpu.readback.Get(), 0, D3D11_MAP_READ, D3D11_MAP_FLAG_DO_NOT_WAIT, &mapped);
        if (last_status != DXGI_ERROR_WAS_STILL_DRAWING || remaining(deadline) == 0) break;
        gpu.pause_for_readback(deadline);
    }
    if (FAILED(last_status)) return -1;

    const auto* pixels = static_cast<const std::uint32_t*>(mapped.pData);
    Box ink{int(w), int(h), 0, 0};
    for (unsigned y = 0; y < h; ++y) {
        const auto* row = pixels + y * w;
        int first = 0, last = int(w);
        while (first < last && !row[first]) ++first;
        if (first == last) continue;
        while (!row[last - 1]) --last;
        ink.left = std::min(ink.left, first);
        ink.top = std::min(ink.top, int(y));
        ink.right = std::max(ink.right, last);
        ink.bottom = int(y) + 1;
    }
    const bool painted = ink.left < ink.right;
    if (painted) {
        const std::size_t row_bytes = (ink.right - ink.left) * sizeof(std::uint32_t);
        for (int y = ink.top; y < ink.bottom; ++y, output += row_bytes)
            std::memcpy(output, pixels + y * w + ink.left, row_bytes);
        *box = {region.left + ink.left, region.top + ink.top, region.left + ink.right, region.top + ink.bottom};
    }
    context->Unmap(gpu.readback.Get(), 0);
    return painted ? 1 : 0;
}
