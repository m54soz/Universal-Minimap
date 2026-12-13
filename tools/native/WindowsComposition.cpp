#define NOMINMAX
#include <windows.h>
#include <d2d1_1.h>
#include <d3d11.h>
#include <dcomp.h>
#include <dxgi1_3.h>
#include <wrl/client.h>
#include <memory>
#include <new>

using Microsoft::WRL::ComPtr;

namespace {
struct DrivingComposition {
    ComPtr<IDXGISwapChain2> swap;
    ComPtr<ID2D1DeviceContext> drawing;
    ComPtr<ID2D1Bitmap1> bitmap;
    ComPtr<IDCompositionDevice> compositor;
    ComPtr<IDCompositionTarget> target;
    ComPtr<IDCompositionVisual> visual;
    HANDLE frame_ready = nullptr;

    ~DrivingComposition() {
        if (target) {
            target->SetRoot(nullptr);
            compositor->Commit();
        }
        if (drawing) drawing->SetTarget(nullptr);
        if (frame_ready) CloseHandle(frame_ready);
    }

    HRESULT bind_buffer() {
        ComPtr<IDXGISurface> surface;
        auto result = swap->GetBuffer(0, IID_PPV_ARGS(&surface));
        if (FAILED(result)) return result;
        const auto properties = D2D1::BitmapProperties1(
            D2D1_BITMAP_OPTIONS_TARGET | D2D1_BITMAP_OPTIONS_CANNOT_DRAW,
            D2D1::PixelFormat(DXGI_FORMAT_B8G8R8A8_UNORM, D2D1_ALPHA_MODE_IGNORE), 96, 96);
        result = drawing->CreateBitmapFromDxgiSurface(surface.Get(), &properties, &bitmap);
        if (SUCCEEDED(result)) drawing->SetTarget(bitmap.Get());
        return result;
    }

    HRESULT start(HWND window, UINT width, UINT height) {
        ComPtr<ID3D11Device> graphics;
        auto result = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr,
            D3D11_CREATE_DEVICE_BGRA_SUPPORT, nullptr, 0, D3D11_SDK_VERSION, &graphics, nullptr, nullptr);
        if (FAILED(result)) return result;
        ComPtr<IDXGIDevice> dxgi;
        if (FAILED(result = graphics.As(&dxgi))) return result;
        ComPtr<IDXGIAdapter> adapter;
        if (FAILED(result = dxgi->GetAdapter(&adapter))) return result;
        ComPtr<IDXGIFactory2> factory;
        if (FAILED(result = adapter->GetParent(IID_PPV_ARGS(&factory)))) return result;

        DXGI_SWAP_CHAIN_DESC1 description{};
        description.Width = width;
        description.Height = height;
        description.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        description.SampleDesc.Count = 1;
        description.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT;
        description.BufferCount = 2;
        description.Scaling = DXGI_SCALING_STRETCH;
        description.SwapEffect = DXGI_SWAP_EFFECT_FLIP_SEQUENTIAL;
        description.AlphaMode = DXGI_ALPHA_MODE_IGNORE;
        description.Flags = DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT;
        ComPtr<IDXGISwapChain1> created;
        result = factory->CreateSwapChainForComposition(graphics.Get(), &description, nullptr, &created);
        if (FAILED(result)) return result;
        if (FAILED(result = created.As(&swap))) return result;
        if (FAILED(result = swap->SetMaximumFrameLatency(1))) return result;
        frame_ready = swap->GetFrameLatencyWaitableObject();
        if (!frame_ready) return E_FAIL;

        ComPtr<ID2D1Factory1> direct2d;
        result = D2D1CreateFactory(D2D1_FACTORY_TYPE_SINGLE_THREADED, direct2d.GetAddressOf());
        if (FAILED(result)) return result;
        ComPtr<ID2D1Device> device;
        if (FAILED(result = direct2d->CreateDevice(dxgi.Get(), &device))) return result;
        result = device->CreateDeviceContext(D2D1_DEVICE_CONTEXT_OPTIONS_NONE, &drawing);
        if (FAILED(result)) return result;
        if (FAILED(result = bind_buffer())) return result;
        if (FAILED(result = DCompositionCreateDevice(dxgi.Get(), IID_PPV_ARGS(&compositor)))) return result;
        if (FAILED(result = compositor->CreateTargetForHwnd(window, TRUE, &target))) return result;
        if (FAILED(result = compositor->CreateVisual(&visual))) return result;
        if (FAILED(result = visual->SetContent(swap.Get()))) return result;
        if (FAILED(result = target->SetRoot(visual.Get()))) return result;
        return compositor->Commit();
    }
};
}

extern "C" __declspec(dllexport) HRESULT minimap_composition_create(
        HWND window, UINT width, UINT height, DrivingComposition** handle, ID2D1DeviceContext** drawing) {
    auto state = std::unique_ptr<DrivingComposition>(new (std::nothrow) DrivingComposition());
    if (!state) return E_OUTOFMEMORY;
    const auto result = state->start(window, width, height);
    if (FAILED(result)) return result;
    *drawing = state->drawing.Get();
    (*drawing)->AddRef();
    *handle = state.release();
    return S_OK;
}

extern "C" __declspec(dllexport) HRESULT minimap_composition_resize(
        DrivingComposition* state, UINT width, UINT height) {
    state->drawing->SetTarget(nullptr);
    state->bitmap.Reset();
    auto result = state->swap->ResizeBuffers(0, width, height, DXGI_FORMAT_UNKNOWN,
                                             DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT);
    if (FAILED(result)) return result;
    return state->bind_buffer();
}

extern "C" __declspec(dllexport) HRESULT minimap_composition_ready(DrivingComposition* state) {
    const auto status = WaitForSingleObject(state->frame_ready, 0);
    if (status == WAIT_FAILED) return HRESULT_FROM_WIN32(GetLastError());
    return status == WAIT_OBJECT_0 ? S_OK : S_FALSE;
}

extern "C" __declspec(dllexport) HRESULT minimap_composition_present(DrivingComposition* state) {
    DXGI_PRESENT_PARAMETERS damage{};
    const auto result = state->swap->Present1(0, DXGI_PRESENT_DO_NOT_WAIT, &damage);
    if (result == DXGI_ERROR_WAS_STILL_DRAWING) return S_FALSE;
    return result;
}

extern "C" __declspec(dllexport) void minimap_composition_close(DrivingComposition* state) {
    delete state;
}
