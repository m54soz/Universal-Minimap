#define NOMINMAX
#include <windows.h>
#include <d2d1_1.h>
#include <d3d11.h>
#include <dcomp.h>
#include <dcompanimation.h>
#include <dxgi1_2.h>
#include <wrl/client.h>
#include <array>
#include <cmath>
#include <cstdint>
#include <memory>
#include <new>

using Microsoft::WRL::ComPtr;

namespace {
struct RoadPatch {
    RECT rectangle;
    const void* pixels;
};

struct AnimatedHud {
    ComPtr<ID3D11DeviceContext> uploads;
    ComPtr<ID2D1DeviceContext> drawing;
    ComPtr<IDCompositionDevice> compositor;
    ComPtr<IDCompositionTarget> window;
    ComPtr<IDCompositionVisual> root;
    std::array<ComPtr<IDCompositionVisual>, 4> layers;
    ComPtr<IDCompositionVisual> route_image;
    ComPtr<IDCompositionVisual> navigation_image;
    ComPtr<IDCompositionScaleTransform> scale;
    ComPtr<IDCompositionTranslateTransform> pan;
    ComPtr<IDCompositionRotateTransform> heading;
    std::array<ComPtr<IDCompositionSurface>, 2> annotations;
    ComPtr<IDCompositionSurface> combined_annotations;
    ComPtr<IDCompositionSurface> terrain;
    ComPtr<ID3D11Texture2D> road_pixels, spare_road_pixels;
    UINT road_texture_allocations = 0, road_texture_reuses = 0, unchanged_road_regions = 0;
    ComPtr<IDCompositionSurface> route;
    ComPtr<IDCompositionSurface> saved_terrain;
    ComPtr<IDCompositionSurface> saved_route;
    UINT width = 0, height = 0;
    UINT annotation_width = 0, annotation_height = 0;
    float route_x = 0, route_y = 0;
    float saved_route_x = 0, saved_route_y = 0;
    bool pending_region = false;
    bool direct_uploads = true;
    bool combined_initialized = false;
    IDCompositionSurface* painting = nullptr;
    POINT annotation_origin{};
    int annotation_index = -1;

    ~AnimatedHud() {
        if (painting) finish();
        if (window) {
            window->SetRoot(nullptr);
            compositor->Commit();
        }
    }

    HRESULT start(HWND hwnd, D3D_DRIVER_TYPE driver) {
        ComPtr<ID3D11Device> graphics;
        auto result = D3D11CreateDevice(nullptr, driver, nullptr,
            D3D11_CREATE_DEVICE_BGRA_SUPPORT, nullptr, 0, D3D11_SDK_VERSION, &graphics, nullptr, &uploads);
        if (FAILED(result)) return result;
        ComPtr<IDXGIDevice> dxgi;
        if (FAILED(result = graphics.As(&dxgi))) return result;
        ComPtr<ID2D1Factory1> factory;
        result = D2D1CreateFactory(D2D1_FACTORY_TYPE_SINGLE_THREADED, factory.GetAddressOf());
        if (FAILED(result)) return result;
        ComPtr<ID2D1Device> device;
        if (FAILED(result = factory->CreateDevice(dxgi.Get(), &device))) return result;
        if (FAILED(result = device->CreateDeviceContext(D2D1_DEVICE_CONTEXT_OPTIONS_NONE, &drawing))) return result;
        if (FAILED(result = DCompositionCreateDevice(dxgi.Get(), IID_PPV_ARGS(&compositor)))) return result;
        if (FAILED(result = compositor->CreateTargetForHwnd(hwnd, TRUE, &window))) return result;
        if (FAILED(result = compositor->CreateVisual(&root))) return result;
        IDCompositionVisual* below = nullptr;
        for (auto& layer : layers) {
            if (FAILED(result = compositor->CreateVisual(&layer))) return result;
            if (FAILED(result = root->AddVisual(layer.Get(), TRUE, below))) return result;
            below = layer.Get();
        }
        if (FAILED(result = compositor->CreateVisual(&route_image))) return result;
        if (FAILED(result = layers[2]->AddVisual(route_image.Get(), FALSE, nullptr))) return result;
        if (FAILED(result = compositor->CreateVisual(&navigation_image))) return result;
        if (FAILED(result = layers[3]->AddVisual(navigation_image.Get(), TRUE, nullptr))) return result;
        if (FAILED(result = layers[0]->SetBitmapInterpolationMode(DCOMPOSITION_BITMAP_INTERPOLATION_MODE_LINEAR))) return result;
        if (FAILED(result = route_image->SetBitmapInterpolationMode(DCOMPOSITION_BITMAP_INTERPOLATION_MODE_LINEAR))) return result;
        if (FAILED(result = compositor->CreateScaleTransform(&scale))) return result;
        if (FAILED(result = compositor->CreateTranslateTransform(&pan))) return result;
        if (FAILED(result = compositor->CreateRotateTransform(&heading))) return result;
        IDCompositionTransform* transforms[]{scale.Get(), pan.Get(), heading.Get()};
        ComPtr<IDCompositionTransform> group;
        if (FAILED(result = compositor->CreateTransformGroup(transforms, 3, &group))) return result;
        if (FAILED(result = layers[0]->SetTransform(group.Get()))) return result;
        if (FAILED(result = layers[2]->SetTransform(group.Get()))) return result;
        return window->SetRoot(root.Get());
    }

    HRESULT resize(UINT w, UINT h, bool combine = false) {
        if (width == w && height == h && static_cast<bool>(combined_annotations) == combine) return S_OK;
        if (painting) return E_UNEXPECTED;
        std::array<ComPtr<IDCompositionSurface>, 2> next;
        ComPtr<IDCompositionSurface> shared;
        UINT next_width = w, next_height = h;
        // Release the old capacity after a large shrink to bound retained memory.
        const bool reuse = combine && combined_annotations && w <= annotation_width && h <= annotation_height &&
            static_cast<std::uint64_t>(w) * h * 2 >= static_cast<std::uint64_t>(annotation_width) * annotation_height;
        if (combine) {
            if (w > D3D11_REQ_TEXTURE2D_U_OR_V_DIMENSION || h > D3D11_REQ_TEXTURE2D_U_OR_V_DIMENSION / 2)
                return S_FALSE;
            if (reuse) {
                shared = combined_annotations;
            } else {
                if (combined_annotations && (w > annotation_width || h > annotation_height)) {
                    constexpr UINT step = 64;
                    next_width = (w + step - 1) / step * step;
                    next_height = (h + step - 1) / step * step;
                }
                auto created = compositor->CreateSurface(next_width, 2 * next_height, DXGI_FORMAT_B8G8R8A8_UNORM,
                                                         DXGI_ALPHA_MODE_PREMULTIPLIED, &shared);
                if (FAILED(created) && (next_width != w || next_height != h)) {
                    next_width = w;
                    next_height = h;
                    created = compositor->CreateSurface(w, 2 * h, DXGI_FORMAT_B8G8R8A8_UNORM,
                                                        DXGI_ALPHA_MODE_PREMULTIPLIED, shared.ReleaseAndGetAddressOf());
                }
                if (created == E_INVALIDARG || created == E_OUTOFMEMORY) return S_FALSE;
                if (FAILED(created)) return created;
            }
        } else {
            for (auto& surface : next) {
                const auto created = compositor->CreateSurface(w, h, DXGI_FORMAT_B8G8R8A8_UNORM,
                                                               DXGI_ALPHA_MODE_PREMULTIPLIED, &surface);
                if (FAILED(created)) return created;
            }
        }
        const auto clip = D2D1::RectF(0, 0, static_cast<float>(w), static_cast<float>(h));
        auto result = root->SetClip(clip);
        if (FAILED(result)) return result;
        if (FAILED(result = heading->SetCenterX(w / 2.f))) return result;
        if (FAILED(result = heading->SetCenterY(h / 2.f))) return result;
        if (FAILED(result = layers[1]->SetClip(clip))) return result;
        if (FAILED(result = layers[3]->SetClip(clip))) return result;
        // Crop each half of the shared texture in its original position in the layer stack.
        if (!reuse) {
            if (FAILED(result = layers[1]->SetContent(combine ? shared.Get() : next[0].Get()))) return result;
            if (FAILED(result = layers[3]->SetContent(next[1].Get()))) return result;
            if (FAILED(result = navigation_image->SetContent(shared.Get()))) return result;
        }
        if (combine && FAILED(result = navigation_image->SetOffsetY(-static_cast<float>(h)))) return result;
        if (!reuse) {
            annotations = next;
            combined_annotations = shared;
            annotation_width = combine ? next_width : 0;
            annotation_height = combine ? next_height : 0;
            combined_initialized = false;
        }
        width = w;
        height = h;
        return S_OK;
    }

    HRESULT begin(IDCompositionSurface* surface, UINT w, UINT h, D2D1_ALPHA_MODE alpha, POINT* offset,
                  const RECT* area = nullptr) {
        if (painting) return E_UNEXPECTED;
        ComPtr<IDXGISurface> dxgi;
        const auto result = surface->BeginDraw(area, IID_PPV_ARGS(&dxgi), offset);
        if (FAILED(result)) return result;
        return bind_surface(surface, dxgi.Get(), w, h, alpha, *offset);
    }

    HRESULT bind_surface(IDCompositionSurface* surface, IDXGISurface* area, UINT w, UINT h,
                         D2D1_ALPHA_MODE alpha, POINT offset) {
        ComPtr<ID2D1Bitmap1> bitmap;
        const auto format = D2D1::PixelFormat(DXGI_FORMAT_B8G8R8A8_UNORM, alpha);
        const auto properties = D2D1::BitmapProperties1(D2D1_BITMAP_OPTIONS_TARGET | D2D1_BITMAP_OPTIONS_CANNOT_DRAW,
                                                        format, 96, 96);
        const auto result = drawing->CreateBitmapFromDxgiSurface(area, &properties, &bitmap);
        if (FAILED(result)) {
            surface->EndDraw();
            return result;
        }
        painting = surface;
        drawing->SetTarget(bitmap.Get());
        drawing->BeginDraw();
        drawing->SetTransform(D2D1::Matrix3x2F::Identity());
        const float x = static_cast<float>(offset.x), y = static_cast<float>(offset.y);
        drawing->PushAxisAlignedClip(D2D1::RectF(x, y, x + w, y + h), D2D1_ANTIALIAS_MODE_ALIASED);
        if (alpha == D2D1_ALPHA_MODE_PREMULTIPLIED) drawing->Clear(D2D1::ColorF(0, 0, 0, 0));
        return S_OK;
    }

    HRESULT finish() {
        if (!painting) return E_UNEXPECTED;
        if (annotation_index >= 0) {
            drawing->PopAxisAlignedClip();
            annotation_index = -1;
        }
        drawing->PopAxisAlignedClip();
        const auto result = drawing->EndDraw();
        drawing->SetTarget(nullptr);
        const auto end = painting->EndDraw();
        if (painting == combined_annotations.Get() && SUCCEEDED(result) && SUCCEEDED(end)) combined_initialized = true;
        painting = nullptr;
        return FAILED(result) ? result : end;
    }

    void select_annotation(int index, POINT* offset) {
        *offset = annotation_origin;
        if (index == 1) offset->y += static_cast<LONG>(height);
        drawing->SetTransform(D2D1::Matrix3x2F::Identity());
        const float x = static_cast<float>(offset->x);
        const float y = static_cast<float>(offset->y);
        drawing->PushAxisAlignedClip(D2D1::RectF(x, y, x + width, y + height), D2D1_ANTIALIAS_MODE_ALIASED);
        annotation_index = index;
    }

    HRESULT begin_annotations(UINT w, UINT h, POINT* offset) {
        auto result = resize(w, h, true);
        if (result != S_OK) return result;
        // DirectComposition requires a complete first update on newly allocated surfaces.
        const bool partial = combined_initialized && (w != annotation_width || h != annotation_height);
        const RECT area{0, 0, static_cast<LONG>(w), static_cast<LONG>(2 * h)};
        result = begin(combined_annotations.Get(), partial ? w : annotation_width,
                       2 * (partial ? h : annotation_height), D2D1_ALPHA_MODE_PREMULTIPLIED, &annotation_origin,
                       partial ? &area : nullptr);
        if (FAILED(result)) return result;
        select_annotation(0, offset);
        return S_OK;
    }

    HRESULT next_annotation(POINT* offset) {
        if (annotation_index != 0) return E_UNEXPECTED;
        drawing->PopAxisAlignedClip();
        select_annotation(1, offset);
        return S_OK;
    }

    bool composition_texture(IDXGISurface* area, UINT w, UINT h, POINT offset,
                             ID3D11Texture2D** texture, UINT& subresource) {
        ComPtr<IDXGISurface2> view;
        if (FAILED(area->QueryInterface(IID_PPV_ARGS(&view)))) return false;
        ComPtr<ID3D11Texture2D> resource;
        if (FAILED(view->GetResource(IID_PPV_ARGS(&resource), &subresource))) return false;
        DXGI_SURFACE_DESC surface_desc{};
        if (FAILED(area->GetDesc(&surface_desc))) return false;
        D3D11_TEXTURE2D_DESC texture_desc{};
        resource->GetDesc(&texture_desc);
        if (offset.x < 0 || offset.y < 0 || w > surface_desc.Width || h > surface_desc.Height
            || static_cast<UINT>(offset.x) > surface_desc.Width - w
            || static_cast<UINT>(offset.y) > surface_desc.Height - h
            || texture_desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM
            || texture_desc.Usage != D3D11_USAGE_DEFAULT || texture_desc.SampleDesc.Count != 1
            || (texture_desc.BindFlags & D3D11_BIND_DEPTH_STENCIL)) return false;
        *texture = resource.Detach();
        return true;
    }

    bool write_texture(IDXGISurface* area, UINT w, UINT h, POINT offset, const void* pixels) {
        ComPtr<ID3D11Texture2D> texture;
        UINT subresource;
        if (!composition_texture(area, w, h, offset, &texture, subresource)) return false;
        const auto left = static_cast<UINT>(offset.x), top = static_cast<UINT>(offset.y);
        const D3D11_BOX bounds{left, top, 0, left + w, top + h, 1};
        uploads->UpdateSubresource(texture.Get(), subresource, &bounds, pixels, 4 * w, 0);
        return true;
    }

    HRESULT write(IDCompositionSurface* surface, UINT w, UINT h, const void* pixels, D2D1_ALPHA_MODE alpha,
                  const RECT* update = nullptr) {
        if (painting || !pixels) return E_INVALIDARG;
        POINT offset{};
        ComPtr<IDXGISurface> area;
        auto result = surface->BeginDraw(update, IID_PPV_ARGS(&area), &offset);
        if (FAILED(result)) return result;
        if (direct_uploads) {
            if (write_texture(area.Get(), w, h, offset, pixels)) return surface->EndDraw();
            // Older composition surfaces can still be painted by Direct2D.
            direct_uploads = false;
        }
        ComPtr<ID2D1Bitmap1> source;
        const auto properties = D2D1::BitmapProperties1(D2D1_BITMAP_OPTIONS_NONE,
            D2D1::PixelFormat(DXGI_FORMAT_B8G8R8A8_UNORM, alpha), 96, 96);
        result = drawing->CreateBitmap(D2D1::SizeU(w, h), pixels, 4 * w, &properties, &source);
        if (FAILED(result)) {
            surface->EndDraw();
            return result;
        }
        if (FAILED(result = bind_surface(surface, area.Get(), w, h, alpha, offset))) return result;
        const float x = static_cast<float>(offset.x), y = static_cast<float>(offset.y);
        const auto box = D2D1::RectF(x, y, x + w, y + h);
        drawing->DrawBitmap(source.Get(), &box, 1, D2D1_INTERPOLATION_MODE_NEAREST_NEIGHBOR, nullptr, nullptr);
        return finish();
    }

    HRESULT stage(UINT w, UINT h, const void* pixels, bool transparent, IDCompositionSurface** output) {
        const auto alpha = transparent ? D2D1_ALPHA_MODE_PREMULTIPLIED : D2D1_ALPHA_MODE_IGNORE;
        const auto dxgi_alpha = transparent ? DXGI_ALPHA_MODE_PREMULTIPLIED : DXGI_ALPHA_MODE_IGNORE;
        ComPtr<IDCompositionSurface> next;
        auto result = compositor->CreateSurface(w, h, DXGI_FORMAT_B8G8R8A8_UNORM, dxgi_alpha, &next);
        if (FAILED(result)) return result;
        if (FAILED(result = write(next.Get(), w, h, pixels, alpha))) return result;
        *output = next.Detach();
        return S_OK;
    }

    HRESULT stage_road_pixels(ID3D11Texture2D* source, UINT w, UINT h, IDCompositionSurface** output) {
        ComPtr<IDCompositionSurface> next;
        auto result = compositor->CreateSurface(w, h, DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_ALPHA_MODE_IGNORE, &next);
        if (FAILED(result)) return result;
        POINT offset{};
        ComPtr<IDXGISurface> area;
        result = next->BeginDraw(nullptr, IID_PPV_ARGS(&area), &offset);
        if (FAILED(result)) return result;
        ComPtr<ID3D11Texture2D> destination;
        UINT subresource;
        if (!composition_texture(area.Get(), w, h, offset, &destination, subresource)) {
            next->EndDraw();
            return S_FALSE;
        }
        const D3D11_BOX box{0, 0, 0, w, h, 1};
        uploads->CopySubresourceRegion(destination.Get(), subresource, UINT(offset.x), UINT(offset.y),
                                       0, source, 0, &box);
        if (FAILED(result = next->EndDraw())) return result;
        *output = next.Detach();
        return S_OK;
    }

    HRESULT apply_motion(float x, float y, float angle, float vx, float vy, float turn, float ratio,
                         double timestamp, double seconds) {
        HRESULT result;
        if (pending_region) {
            if (FAILED(result = layers[0]->SetContent(terrain.Get()))) return result;
            if (FAILED(result = route_image->SetContent(route.Get()))) return result;
            if (FAILED(result = route_image->SetOffsetX(route_x))) return result;
            if (FAILED(result = route_image->SetOffsetY(route_y))) return result;
        }
        if (FAILED(result = scale->SetScaleX(ratio))) return result;
        if (FAILED(result = scale->SetScaleY(ratio))) return result;
        if (seconds <= 0 || (vx == 0 && vy == 0 && turn == 0)) {
            if (FAILED(result = pan->SetOffsetX(x))) return result;
            if (FAILED(result = pan->SetOffsetY(y))) return result;
            if (FAILED(result = heading->SetAngle(angle))) return result;
        } else {
            LARGE_INTEGER frequency{}, start{};
            QueryPerformanceFrequency(&frequency);
            start.QuadPart = std::llround(timestamp * frequency.QuadPart);
            const auto line = [&](IDCompositionAnimation** data, float position, float velocity) -> HRESULT {
                auto hr = compositor->CreateAnimation(data);
                if (FAILED(hr)) return hr;
                if (FAILED(hr = (*data)->SetAbsoluteBeginTime(start))) return hr;
                if (FAILED(hr = (*data)->AddCubic(0, position, velocity, 0, 0))) return hr;
                return (*data)->End(seconds, position + static_cast<float>(seconds) * velocity);
            };
            ComPtr<IDCompositionAnimation> ax, ay, az;
            if (FAILED(result = line(&ax, x, vx))) return result;
            if (FAILED(result = line(&ay, y, vy))) return result;
            if (FAILED(result = line(&az, angle, turn))) return result;
            if (FAILED(result = pan->SetOffsetX(ax.Get()))) return result;
            if (FAILED(result = pan->SetOffsetY(ay.Get()))) return result;
            if (FAILED(result = heading->SetAngle(az.Get()))) return result;
        }
        result = compositor->Commit();
        if (SUCCEEDED(result)) pending_region = false;
        return result;
    }
};

HRESULT create_animated_hud(HWND hwnd, AnimatedHud** handle, ID2D1DeviceContext** drawing,
                            D3D_DRIVER_TYPE driver) {
    if (!handle || !drawing) return E_POINTER;
    auto hud = std::unique_ptr<AnimatedHud>(new (std::nothrow) AnimatedHud());
    if (!hud) return E_OUTOFMEMORY;
    auto result = hud->start(hwnd, driver);
    if (FAILED(result)) return result;
    *drawing = hud->drawing.Get();
    (*drawing)->AddRef();
    *handle = hud.release();
    return S_OK;
}
}

extern "C" __declspec(dllexport) HRESULT minimap_animated_create(
        HWND hwnd, AnimatedHud** handle, ID2D1DeviceContext** drawing) {
    return create_animated_hud(hwnd, handle, drawing, D3D_DRIVER_TYPE_HARDWARE);
}

extern "C" __declspec(dllexport) HRESULT minimap_animated_create_software(
        HWND hwnd, AnimatedHud** handle, ID2D1DeviceContext** drawing) {
    return create_animated_hud(hwnd, handle, drawing, D3D_DRIVER_TYPE_WARP);
}

extern "C" __declspec(dllexport) HRESULT minimap_animated_stage(
        AnimatedHud* hud, UINT width, UINT height, const void* rgbx, UINT route_width, UINT route_height,
        const void* bgra, UINT route_x, UINT route_y) {
    ComPtr<IDCompositionSurface> terrain = hud->terrain, route;
    HRESULT result;
    if (rgbx) {
        terrain.Reset();
        if (FAILED(result = hud->stage(width, height, rgbx, false, &terrain))) return result;
    } else if (!terrain) {
        return E_UNEXPECTED;
    }
    if (bgra) {
        result = hud->stage(route_width, route_height, bgra, true, &route);
        if (FAILED(result)) return result;
    }
    hud->terrain = terrain;
    hud->route = route;
    hud->road_pixels.Reset();
    hud->spare_road_pixels.Reset();
    hud->route_x = static_cast<float>(route_x);
    hud->route_y = static_cast<float>(route_y);
    hud->pending_region = true;
    return S_OK;
}

extern "C" __declspec(dllexport) HRESULT minimap_animated_stage_road_copy(
        AnimatedHud* hud, UINT width, UINT height, const void* rgbx, const RECT* source, LONG x, LONG y,
        const RoadPatch* patches, UINT count, UINT route_width, UINT route_height,
        const void* bgra, UINT route_x, UINT route_y) {
    constexpr UINT maximum_side = 2048;
    if (!width || !height || width > maximum_side || height > maximum_side || count > 4 ||
        (count && !patches)) return S_FALSE;
    bool unchanged_road = false;
    if (!rgbx) {
        if (!source || !hud->road_pixels) return S_FALSE;
        D3D11_TEXTURE2D_DESC current{};
        hud->road_pixels->GetDesc(&current);
        if (source->left < 0 || source->top < 0 || source->right > LONG(current.Width) ||
            source->bottom > LONG(current.Height) || source->left >= source->right ||
            source->top >= source->bottom || x < 0 || x > LONG(width) || y < 0 || y > LONG(height)) return S_FALSE;
        const LONG r = x + (source->right - source->left), b = y + (source->bottom - source->top);
        if (r > LONG(width) || b > LONG(height)) return S_FALSE;
        const RECT exposed[]{{0, 0, LONG(width), y}, {0, b, LONG(width), LONG(height)},
                             {0, y, x, b}, {r, y, LONG(width), b}};
        UINT needed = 0;
        for (const auto& box : exposed) {
            if (box.left == box.right || box.top == box.bottom) continue;
            if (needed >= count || !patches[needed].pixels) return S_FALSE;
            const auto& patch = patches[needed].rectangle;
            if (patch.left != box.left || patch.top != box.top || patch.right != box.right ||
                patch.bottom != box.bottom) return S_FALSE;
            ++needed;
        }
        if (needed != count) return S_FALSE;
        unchanged_road = count == 0 && source->left == 0 && source->top == 0 &&
                         current.Width == width && current.Height == height && hud->terrain;
    }
    ComPtr<IDCompositionSurface> route;
    HRESULT result = S_OK;
    if (unchanged_road) {
        if (bgra && FAILED(result = hud->stage(route_width, route_height, bgra, true, &route))) return result;
        hud->route = route;
        hud->route_x = static_cast<float>(route_x);
        hud->route_y = static_cast<float>(route_y);
        hud->pending_region = true;
        ++hud->unchanged_road_regions;
        return S_OK;
    }
    ComPtr<ID3D11Device> device;
    hud->uploads->GetDevice(&device);
    const D3D11_TEXTURE2D_DESC description{width, height, 1, 1, DXGI_FORMAT_B8G8R8A8_UNORM,
                                          {1, 0}, D3D11_USAGE_DEFAULT, 0, 0, 0};
    const D3D11_SUBRESOURCE_DATA initial{rgbx, width * 4, 0};
    ComPtr<ID3D11Texture2D> road_pixels;
    if (!rgbx && hud->spare_road_pixels) {
        D3D11_TEXTURE2D_DESC spare{};
        hud->spare_road_pixels->GetDesc(&spare);
        if (spare.Width == width && spare.Height == height) {
            road_pixels = hud->spare_road_pixels;
            ++hud->road_texture_reuses;
        }
    }
    if (!road_pixels) {
        result = device->CreateTexture2D(&description, rgbx ? &initial : nullptr, &road_pixels);
        if (FAILED(result)) return result;
        ++hud->road_texture_allocations;
    }
    if (!rgbx) {
        const D3D11_BOX box{UINT(source->left), UINT(source->top), 0, UINT(source->right), UINT(source->bottom), 1};
        hud->uploads->CopySubresourceRegion(road_pixels.Get(), 0, UINT(x), UINT(y), 0, hud->road_pixels.Get(), 0, &box);
        for (UINT index = 0; index < count; ++index) {
            const auto& patch = patches[index];
            const auto& r = patch.rectangle;
            const D3D11_BOX bounds{UINT(r.left), UINT(r.top), 0, UINT(r.right), UINT(r.bottom), 1};
            hud->uploads->UpdateSubresource(road_pixels.Get(), 0, &bounds, patch.pixels, UINT(r.right - r.left) * 4, 0);
        }
    }
    ComPtr<IDCompositionSurface> terrain;
    result = hud->stage_road_pixels(road_pixels.Get(), width, height, &terrain);
    if (result != S_OK) return result;
    if (bgra && FAILED(result = hud->stage(route_width, route_height, bgra, true, &route))) return result;
    hud->spare_road_pixels.Reset();
    if (hud->road_pixels) {
        D3D11_TEXTURE2D_DESC previous{};
        hud->road_pixels->GetDesc(&previous);
        // The context orders the surface copy before any overwrite of this backing texture.
        // Keep one detached region within a 12 MiB budget.
        if (previous.Width * previous.Height <= 12 * 1024 * 1024 / 4)
            hud->spare_road_pixels = hud->road_pixels;
    }
    hud->road_pixels = road_pixels;
    hud->terrain = terrain;
    hud->route = route;
    hud->route_x = static_cast<float>(route_x);
    hud->route_y = static_cast<float>(route_y);
    hud->pending_region = true;
    return S_OK;
}

extern "C" __declspec(dllexport) void minimap_animated_road_texture_counts(AnimatedHud* hud, UINT counts[3]) {
    counts[0] = hud->road_texture_allocations;
    counts[1] = hud->road_texture_reuses;
    counts[2] = hud->unchanged_road_regions;
}

extern "C" __declspec(dllexport) HRESULT minimap_animated_remember_zoom(AnimatedHud* hud) {
    if (!hud->terrain) return S_FALSE;
    hud->saved_terrain = hud->terrain;
    hud->saved_route = hud->route;
    hud->saved_route_x = hud->route_x;
    hud->saved_route_y = hud->route_y;
    return S_OK;
}

extern "C" __declspec(dllexport) HRESULT minimap_animated_restore_zoom(AnimatedHud* hud) {
    if (!hud->saved_terrain) return S_FALSE;
    hud->terrain.Swap(hud->saved_terrain);
    hud->route.Swap(hud->saved_route);
    hud->road_pixels.Reset();
    hud->spare_road_pixels.Reset();
    std::swap(hud->route_x, hud->saved_route_x);
    std::swap(hud->route_y, hud->saved_route_y);
    hud->pending_region = true;
    return S_OK;
}

extern "C" __declspec(dllexport) void minimap_animated_forget_zoom(AnimatedHud* hud) {
    hud->saved_terrain.Reset();
    hud->saved_route.Reset();
}

extern "C" __declspec(dllexport) HRESULT minimap_animated_scroll(
        AnimatedHud* hud, const RECT* source, int dx, int dy, const RoadPatch* patches, UINT count) {
    if (!hud->terrain) return E_UNEXPECTED;
    // The exact texture in the other zoom must stay intact.
    if (hud->terrain.Get() == hud->saved_terrain.Get()) return E_FAIL;
    hud->road_pixels.Reset();
    hud->spare_road_pixels.Reset();
    auto result = hud->terrain->Scroll(source, nullptr, dx, dy);
    if (FAILED(result)) return result;
    for (UINT index = 0; index < count; ++index) {
        const auto& patch = patches[index];
        const auto& box = patch.rectangle;
        if (FAILED(result = hud->write(hud->terrain.Get(), box.right - box.left, box.bottom - box.top,
                                      patch.pixels, D2D1_ALPHA_MODE_IGNORE, &box))) return result;
    }
    return S_OK;
}

extern "C" __declspec(dllexport) HRESULT minimap_animated_begin(
        AnimatedHud* hud, UINT layer, UINT width, UINT height, POINT* offset) {
    if (layer >= hud->annotations.size()) return E_INVALIDARG;
    const auto result = hud->resize(width, height);
    if (FAILED(result)) return result;
    return hud->begin(hud->annotations[layer].Get(), width, height, D2D1_ALPHA_MODE_PREMULTIPLIED, offset);
}

extern "C" __declspec(dllexport) HRESULT minimap_animated_begin_annotations(
        AnimatedHud* hud, UINT width, UINT height, POINT* offset) {
    if (!offset) return E_INVALIDARG;
    return hud->begin_annotations(width, height, offset);
}

extern "C" __declspec(dllexport) HRESULT minimap_animated_next_annotation(AnimatedHud* hud, POINT* offset) {
    if (!offset) return E_INVALIDARG;
    return hud->next_annotation(offset);
}

extern "C" __declspec(dllexport) HRESULT minimap_animated_finish(AnimatedHud* hud) {
    return hud->finish();
}

extern "C" __declspec(dllexport) HRESULT minimap_animated_present(
        AnimatedHud* hud, float x, float y, float angle, float vx, float vy, float turn, float ratio,
        double timestamp, double seconds) {
    return hud->apply_motion(x, y, angle, vx, vy, turn, ratio, timestamp, seconds);
}

extern "C" __declspec(dllexport) HRESULT minimap_animated_commit(AnimatedHud* hud) {
    return hud->compositor->Commit();
}

extern "C" __declspec(dllexport) void minimap_animated_close(AnimatedHud* hud) {
    delete hud;
}
