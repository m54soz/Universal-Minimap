#define NOMINMAX
#include <windows.h>
#include <dcomp.h>
#include <d3d11.h>
#include <dxgi1_2.h>
#include <wrl/client.h>
#include <array>
#include <cstdint>
#include <memory>
#include <new>

using Microsoft::WRL::ComPtr;

namespace {
constexpr unsigned layer_count = 5;

struct PreviewLayer {
    IDCompositionSurface* bitmap;
    D2D_MATRIX_3X2_F matrix;
};

bool same_matrix(const D2D_MATRIX_3X2_F& a, const D2D_MATRIX_3X2_F& b) {
    return a._11 == b._11 && a._12 == b._12 && a._21 == b._21 &&
           a._22 == b._22 && a._31 == b._31 && a._32 == b._32;
}

struct PreviewComposition {
    ComPtr<ID3D11DeviceContext> uploads;
    ComPtr<IDCompositionDevice> compositor;
    ComPtr<IDCompositionTarget> window;
    ComPtr<IDCompositionVisual> root, paper;
    std::array<ComPtr<IDCompositionVisual>, layer_count> layers;
    std::array<ComPtr<IDCompositionSurface>, layer_count> content;
    std::array<PreviewLayer, layer_count> last{};
    UINT width = 0;
    UINT height = 0;
    unsigned commits = 0;

    ~PreviewComposition() {
        if (window) {
            window->SetRoot(nullptr);
            compositor->Commit();
        }
    }

    HRESULT start(HWND hwnd, D3D_DRIVER_TYPE driver, std::uint32_t background) {
        ComPtr<ID3D11Device> graphics;
        auto result = D3D11CreateDevice(nullptr, driver, nullptr, D3D11_CREATE_DEVICE_BGRA_SUPPORT, nullptr, 0,
                                      D3D11_SDK_VERSION, &graphics, nullptr, &uploads);
        if (FAILED(result)) return result;
        ComPtr<IDXGIDevice> dxgi;
        if (FAILED(result = graphics.As(&dxgi))) return result;
        if (FAILED(result = DCompositionCreateDevice(dxgi.Get(), IID_PPV_ARGS(&compositor)))) return result;
        if (FAILED(result = compositor->CreateTargetForHwnd(hwnd, TRUE, &window))) return result;
        if (FAILED(result = compositor->CreateVisual(&root))) return result;
        if (FAILED(result = compositor->CreateVisual(&paper))) return result;
        if (FAILED(result = root->AddVisual(paper.Get(), FALSE, nullptr))) return result;
        ComPtr<IDCompositionSurface> color;
        if (FAILED(result = make_bitmap(1, 1, &background, false, &color))) return result;
        if (FAILED(result = paper->SetContent(color.Get()))) return result;
        IDCompositionVisual* preceding = paper.Get();
        for (unsigned index = 0; index < layer_count; ++index) {
            auto& layer = layers[index];
            if (FAILED(result = compositor->CreateVisual(&layer))) return result;
            if (FAILED(result = layer->SetBitmapInterpolationMode(DCOMPOSITION_BITMAP_INTERPOLATION_MODE_LINEAR)))
                return result;
            // Fade only the outside of the atlas into the background. Applying
            // that second coverage calculation to the opaque detail introduced
            // a dark line where detail meets the atlas.
            if (index == 0 && FAILED(result = layer->SetBorderMode(DCOMPOSITION_BORDER_MODE_SOFT))) return result;
            if (FAILED(result = root->AddVisual(layer.Get(), TRUE, preceding))) return result;
            preceding = layer.Get();
        }
        return window->SetRoot(root.Get());
    }

    HRESULT write(IDCompositionSurface* surface, UINT w, UINT h, const void* pixels, const RECT* patch) {
        if (!surface || !pixels || !w || !h) return E_INVALIDARG;
        POINT offset{};
        ComPtr<IDXGISurface2> area;
        auto result = surface->BeginDraw(patch, IID_PPV_ARGS(&area), &offset);
        if (FAILED(result)) return result;
        UINT subresource{};
        ComPtr<ID3D11Texture2D> texture;
        result = area->GetResource(IID_PPV_ARGS(&texture), &subresource);
        if (SUCCEEDED(result)) {
            D3D11_TEXTURE2D_DESC description{};
            texture->GetDesc(&description);
            if (offset.x < 0 || offset.y < 0 || w > description.Width || h > description.Height ||
                UINT(offset.x) > description.Width - w || UINT(offset.y) > description.Height - h ||
                description.Format != DXGI_FORMAT_B8G8R8A8_UNORM || description.SampleDesc.Count != 1) {
                result = E_INVALIDARG;
            } else {
                const UINT x = static_cast<UINT>(offset.x), y = static_cast<UINT>(offset.y);
                const D3D11_BOX box{x, y, 0, x + w, y + h, 1};
                uploads->UpdateSubresource(texture.Get(), subresource, &box, pixels, 4 * w, 0);
            }
        }
        const auto end = surface->EndDraw();
        return FAILED(result) ? result : end;
    }

    HRESULT make_bitmap(UINT w, UINT h, const void* pixels, bool alpha, IDCompositionSurface** output) {
        if (!output || !w || !h || w > 8192 || h > 8192) return E_INVALIDARG;
        ComPtr<IDCompositionSurface> surface;
        const auto mode = alpha ? DXGI_ALPHA_MODE_PREMULTIPLIED : DXGI_ALPHA_MODE_IGNORE;
        auto result = compositor->CreateSurface(w, h, DXGI_FORMAT_B8G8R8A8_UNORM, mode, &surface);
        if (FAILED(result)) return result;
        if (FAILED(result = write(surface.Get(), w, h, pixels, nullptr))) return result;
        *output = surface.Detach();
        return S_OK;
    }

    HRESULT present(UINT w, UINT h, const PreviewLayer* next) {
        if (!next || !w || !h || w > 8192 || h > 8192) return E_INVALIDARG;
        HRESULT result;
        if (width != w || height != h) {
            const D2D_RECT_F clip{0.f, 0.f, float(w), float(h)};
            const D2D_MATRIX_3X2_F fill{float(w) + 2, 0, 0, float(h) + 2, -1, -1};
            if (FAILED(result = root->SetClip(clip))) return result;
            if (FAILED(result = paper->SetTransform(fill))) return result;
            width = w;
            height = h;
        }
        for (unsigned index = 0; index < layer_count; ++index) {
            if (last[index].bitmap != next[index].bitmap) {
                if (FAILED(result = layers[index]->SetContent(next[index].bitmap))) return result;
                content[index] = next[index].bitmap;
            }
            if (next[index].bitmap &&
                (last[index].bitmap == nullptr || !same_matrix(last[index].matrix, next[index].matrix))) {
                if (FAILED(result = layers[index]->SetTransform(next[index].matrix))) return result;
            }
            last[index] = next[index];
        }
        result = compositor->Commit();
        if (SUCCEEDED(result)) ++commits;
        return result;
    }
};
}

extern "C" __declspec(dllexport) HRESULT minimap_preview_create(
        HWND window, BOOL software, std::uint32_t background, PreviewComposition** output) {
    if (!window || !output) return E_INVALIDARG;
    auto preview = std::unique_ptr<PreviewComposition>(new (std::nothrow) PreviewComposition());
    if (!preview) return E_OUTOFMEMORY;
    const auto result = preview->start(window, software ? D3D_DRIVER_TYPE_WARP : D3D_DRIVER_TYPE_HARDWARE,
                                       background);
    if (FAILED(result)) return result;
    *output = preview.release();
    return S_OK;
}

extern "C" __declspec(dllexport) HRESULT minimap_preview_bitmap(
        PreviewComposition* preview, UINT width, UINT height, const void* pixels, BOOL alpha,
        IDCompositionSurface** output) {
    return preview->make_bitmap(width, height, pixels, alpha != FALSE, output);
}

extern "C" __declspec(dllexport) HRESULT minimap_preview_patch(
        PreviewComposition* preview, IDCompositionSurface* bitmap, const RECT* patch, const void* pixels) {
    if (!patch || patch->left < 0 || patch->top < 0 || patch->right <= patch->left || patch->bottom <= patch->top)
        return E_INVALIDARG;
    return preview->write(bitmap, patch->right - patch->left, patch->bottom - patch->top, pixels, patch);
}

extern "C" __declspec(dllexport) void minimap_preview_drop(IDCompositionSurface* bitmap) {
    if (bitmap) bitmap->Release();
}

extern "C" __declspec(dllexport) HRESULT minimap_preview_present(
        PreviewComposition* preview, UINT width, UINT height, const PreviewLayer* layers) {
    return preview->present(width, height, layers);
}

extern "C" __declspec(dllexport) unsigned minimap_preview_commits(const PreviewComposition* preview) {
    return preview->commits;
}

extern "C" __declspec(dllexport) void minimap_preview_close(PreviewComposition* preview) {
    delete preview;
}
