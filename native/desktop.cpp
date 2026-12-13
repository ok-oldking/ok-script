#define NOMINMAX
#include <pybind11/numpy.h>
#include <windows.h>
#include <d3d11.h>
#include <dxgi1_2.h>
#include <winrt/base.h>
#include <mutex>

namespace py = pybind11;
using winrt::check_hresult;
using winrt::com_ptr;

static void check_size(int w, int h) {
    if (w <= 0 || h <= 0 || w > D3D11_REQ_TEXTURE2D_U_OR_V_DIMENSION ||
        h > D3D11_REQ_TEXTURE2D_U_OR_V_DIMENSION)
        throw py::value_error("Invalid capture dimensions");
}

class BitBltSession {
    std::mutex mutex;
    HDC memory = nullptr;
    HBITMAP bitmap = nullptr;
    HGDIOBJ previous = nullptr;
    void* pixels = nullptr;
    int width = 0, height = 0;
    HWND window = nullptr;

    void reset() {
        if (previous) SelectObject(memory, previous);
        if (bitmap) DeleteObject(bitmap);
        if (memory) DeleteDC(memory);
        previous = nullptr;
        bitmap = nullptr;
        memory = nullptr;
        pixels = nullptr;
    }

    void resize(HDC source, HWND hwnd, int w, int h) {
        reset();
        memory = CreateCompatibleDC(source);
        BITMAPINFO info{};
        info.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        info.bmiHeader.biWidth = w;
        info.bmiHeader.biHeight = -h;
        info.bmiHeader.biPlanes = 1;
        info.bmiHeader.biBitCount = 32;
        info.bmiHeader.biCompression = BI_RGB;
        bitmap = CreateDIBSection(source, &info, DIB_RGB_COLORS, &pixels, nullptr, 0);
        if (!memory || !bitmap || !(previous = SelectObject(memory, bitmap))) {
            reset();
            throw std::runtime_error("Cannot create BitBlt DIB section");
        }
        window = hwnd;
        width = w;
        height = h;
    }

public:
    ~BitBltSession() { reset(); }
    void close() {
        std::lock_guard lock(mutex);
        reset();
    }

    py::array_t<uint8_t> capture(uintptr_t handle, int x, int y, int w, int h) {
        check_size(w, h);
        py::array_t<uint8_t> result({h, w, 4});
        auto* dst = result.mutable_data();
        {
            py::gil_scoped_release release;
            std::lock_guard lock(mutex);
            auto hwnd = reinterpret_cast<HWND>(handle);
            // Get and release the source DC on the same calling thread.
            struct Source {
                HWND window;
                HDC dc;
                ~Source() { if (dc) ReleaseDC(window, dc); }
            } source{hwnd, hwnd ? GetWindowDC(hwnd) : GetDC(nullptr)};
            if (!source.dc) throw std::runtime_error("Cannot acquire source DC");
            if (!memory || window != hwnd || width != w || height != h)
                resize(source.dc, hwnd, w, h);
            if (!BitBlt(memory, 0, 0, w, h, source.dc, x, y, SRCCOPY) || !GdiFlush())
                throw std::runtime_error("BitBlt failed");
            std::memcpy(dst, pixels, size_t(w) * h * 4);
        }
        return result;
    }
};

class DesktopDuplication {
    std::mutex mutex;
    com_ptr<ID3D11Device> device;
    com_ptr<ID3D11DeviceContext> context;
    com_ptr<IDXGIOutputDuplication> duplication;
    com_ptr<ID3D11Texture2D> staging;
    HMONITOR monitor = nullptr;
    RECT bounds{}, last{};
    bool valid = false;

    void reset() {
        valid = false;
        monitor = nullptr;
        staging = nullptr;
        duplication = nullptr;
        context = nullptr;
        device = nullptr;
    }

    void open(HMONITOR target) {
        reset();
        com_ptr<IDXGIFactory1> factory;
        check_hresult(CreateDXGIFactory1(__uuidof(IDXGIFactory1), factory.put_void()));
        for (UINT i = 0; ; ++i) {
            com_ptr<IDXGIAdapter1> adapter;
            HRESULT hr = factory->EnumAdapters1(i, adapter.put());
            if (hr == DXGI_ERROR_NOT_FOUND) break;
            check_hresult(hr);
            for (UINT j = 0; ; ++j) {
                com_ptr<IDXGIOutput> output;
                hr = adapter->EnumOutputs(j, output.put());
                if (hr == DXGI_ERROR_NOT_FOUND) break;
                check_hresult(hr);
                DXGI_OUTPUT_DESC desc{};
                check_hresult(output->GetDesc(&desc));
                if (!desc.AttachedToDesktop || desc.Monitor != target) continue;
                if (desc.Rotation != DXGI_MODE_ROTATION_IDENTITY)
                    throw std::runtime_error("Use the Python backend for rotated displays");
                check_hresult(D3D11CreateDevice(adapter.get(), D3D_DRIVER_TYPE_UNKNOWN, nullptr,
                    D3D11_CREATE_DEVICE_BGRA_SUPPORT, nullptr, 0, D3D11_SDK_VERSION,
                    device.put(), nullptr, context.put()));
                check_hresult(output.as<IDXGIOutput1>()->DuplicateOutput(device.get(), duplication.put()));
                bounds = desc.DesktopCoordinates;
                monitor = target;
                return;
            }
        }
        throw std::runtime_error("Monitor has no attached DXGI output");
    }

    bool copy(const RECT& area, UINT w, UINT h, uint8_t* dst) {
        if (area.left < bounds.left || area.top < bounds.top ||
            area.right > bounds.right || area.bottom > bounds.bottom)
            throw py::value_error("DXGI capture must fit on one display");
        DXGI_OUTDUPL_FRAME_INFO info{};
        com_ptr<IDXGIResource> resource;
        HRESULT hr = duplication->AcquireNextFrame(100, &info, resource.put());
        if (hr == DXGI_ERROR_WAIT_TIMEOUT) {
            // An unchanged desktop need not produce a new frame.
            if (!valid || !EqualRect(&last, &area)) return false;
        } else {
            check_hresult(hr);
            struct Guard {
                IDXGIOutputDuplication* output;
                ~Guard() { output->ReleaseFrame(); }
            } guard{duplication.get()};
            auto texture = resource.as<ID3D11Texture2D>();
            D3D11_TEXTURE2D_DESC desc{};
            texture->GetDesc(&desc);
            UINT x = UINT(area.left - bounds.left), y = UINT(area.top - bounds.top);
            if (x + w > desc.Width || y + h > desc.Height || desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM)
                throw std::runtime_error("Unexpected DXGI output dimensions or format");
            if (!staging || last.right - last.left != int(w) || last.bottom - last.top != int(h)) {
                desc.Width = w;
                desc.Height = h;
                desc.Usage = D3D11_USAGE_STAGING;
                desc.BindFlags = desc.MiscFlags = 0;
                desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
                staging = nullptr;
                check_hresult(device->CreateTexture2D(&desc, nullptr, staging.put()));
            }
            D3D11_BOX box{x, y, 0, x + w, y + h, 1};
            context->CopySubresourceRegion(staging.get(), 0, 0, 0, 0, texture.get(), 0, &box);
            last = area;
            valid = true;
        }
        D3D11_MAPPED_SUBRESOURCE mapped{};
        check_hresult(context->Map(staging.get(), 0, D3D11_MAP_READ, 0, &mapped));
        for (UINT row = 0; row < h; ++row)
            std::memcpy(dst + size_t(row) * w * 4,
                        static_cast<const uint8_t*>(mapped.pData) + size_t(row) * mapped.RowPitch, size_t(w) * 4);
        context->Unmap(staging.get(), 0);
        return true;
    }

public:
    void close() {
        std::lock_guard lock(mutex);
        reset();
    }

    py::object capture(uintptr_t handle, int x, int y, int w, int h) {
        check_size(w, h);
        if (!handle || x > INT_MAX - w || y > INT_MAX - h)
            throw py::value_error("Invalid monitor or region");
        auto target = reinterpret_cast<HMONITOR>(handle);
        RECT area{x, y, x + w, y + h};
        py::array_t<uint8_t> frame({h, w, 4});
        auto* dst = frame.mutable_data();
        bool ok = false;
        {
            py::gil_scoped_release release;
            std::lock_guard lock(mutex);
            for (int attempt = 0; attempt < 2; ++attempt) {
                try {
                    if (monitor != target) open(target);
                    ok = copy(area, w, h, dst);
                    break;
                } catch (const winrt::hresult_error& error) {
                    reset();
                    if (attempt || (error.code() != DXGI_ERROR_ACCESS_LOST &&
                        error.code() != DXGI_ERROR_DEVICE_REMOVED && error.code() != DXGI_ERROR_DEVICE_RESET))
                        throw;
                }
            }
        }
        if (!ok) return py::none();
        return frame;
    }
};

void bind_desktop(py::module_& m) {
    py::class_<BitBltSession>(m, "BitBltSession")
        .def(py::init<>()).def("capture", &BitBltSession::capture).def("close", &BitBltSession::close);
    py::class_<DesktopDuplication>(m, "DesktopDuplication")
        .def(py::init<>()).def("capture", &DesktopDuplication::capture).def("close", &DesktopDuplication::close);
}
