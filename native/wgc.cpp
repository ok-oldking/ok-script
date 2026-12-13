#define NOMINMAX
#include <pybind11/numpy.h>
#include <windows.h>
#include <d3d11.h>
#include <d3dcompiler.h>
#include <windows.graphics.capture.interop.h>
#include <windows.graphics.directx.direct3d11.interop.h>
#include <winrt/Windows.Foundation.h>
#include <winrt/Windows.Graphics.Capture.h>
#include <winrt/Windows.Graphics.DirectX.Direct3D11.h>
#include <array>
#include <chrono>
#include <condition_variable>
#include <memory>
#include <mutex>
#include "pack.h"

namespace py = pybind11;
namespace cap = winrt::Windows::Graphics::Capture;
namespace dx = winrt::Windows::Graphics::DirectX;
using winrt::check_hresult;
using winrt::com_ptr;
using Clock = std::chrono::steady_clock;
using Size = winrt::Windows::Graphics::SizeInt32;

#include "recognition.h"

// Keep WinRT available even for Python callers without a COM apartment.
struct Apartment {
    CO_MTA_USAGE_COOKIE cookie{};
    Apartment() { check_hresult(CoIncrementMTAUsage(&cookie)); }
    ~Apartment() { CoDecrementMTAUsage(cookie); }
};

using Pixels = std::shared_ptr<uint8_t[]>;

struct Frame {
    Pixels data;
    int height, width;
    Answers answers;
    bool size_changed = false;

    py::object array() {
        if (size_changed) return py::list();
        if (!answers.empty()) return py::cast(answers);
        if (!data) return py::none();
        auto pixels = data.get();
        // A slice can outlive its frame, the session and even the D3D device.
        auto lease = std::make_unique<Pixels>(std::move(data));
        py::capsule owner(lease.get(), [](void* p) { delete static_cast<Pixels*>(p); });
        lease.release();
        return py::array_t<uint8_t>({height, width, 3}, pixels, owner);
    }
};

struct Crop {
    UINT source_width = 0, source_height = 0;
    UINT x = 0, y = 0, width = 0, height = 0;

    bool matches(const D3D11_TEXTURE2D_DESC& desc) const {
        return source_width == desc.Width && source_height == desc.Height;
    }

    void validate() const {
        if (!width || !height || width > source_width || height > source_height ||
            x > source_width - width || y > source_height - height)
            throw py::value_error("Invalid crop");
    }
};

class Converter {
    Recognition recognition;
    uint64_t last_readback = 0;
    com_ptr<ID3D11Device> device;
    com_ptr<ID3D11DeviceContext> context;
    com_ptr<ID3D11ComputeShader> shader;
    com_ptr<ID3D11Buffer> packed, staging;
    com_ptr<ID3D11UnorderedAccessView> output;
    com_ptr<ID3D11Texture2D> input_copy;
    com_ptr<ID3D11ShaderResourceView> input_view;
    std::array<Pixels, 3> buffers{};
    UINT width = 0, height = 0;
    uint64_t allocations = 0, views = 0;

    Pixels acquire_pixels() {
        // Only the callback can hand a new lease to Python. A single owner
        // means the pool holds the last reference, including all NumPy views.
        for (auto& slot : buffers) {
            if (slot.use_count() == 1) return slot;
        }
        ++allocations;
        auto pixels = std::make_shared_for_overwrite<uint8_t[]>(size_t(width) * height * 3);
        for (auto& slot : buffers) {
            if (!slot) {
                slot = pixels;
                break;
            }
        }
        // If callers retain all slots, let their extra frames expire independently.
        return pixels;
    }

    void resize(D3D11_TEXTURE2D_DESC desc, bool copy) {
        buffers = {};
        input_view = nullptr;
        input_copy = nullptr;
        if (copy) {
            desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
            desc.MiscFlags = 0;
            check_hresult(device->CreateTexture2D(&desc, nullptr, input_copy.put()));
            check_hresult(device->CreateShaderResourceView(input_copy.get(), nullptr, input_view.put()));
            ++views;
        }
        D3D11_BUFFER_DESC buf{};
        buf.ByteWidth = ((desc.Width + 3) / 4) * 12 * desc.Height;
        buf.BindFlags = D3D11_BIND_UNORDERED_ACCESS;
        buf.MiscFlags = D3D11_RESOURCE_MISC_BUFFER_ALLOW_RAW_VIEWS;
        output = nullptr;
        packed = nullptr;
        staging = nullptr;
        check_hresult(device->CreateBuffer(&buf, nullptr, packed.put()));
        D3D11_UNORDERED_ACCESS_VIEW_DESC view{};
        view.Format = DXGI_FORMAT_R32_TYPELESS;
        view.ViewDimension = D3D11_UAV_DIMENSION_BUFFER;
        view.Buffer.NumElements = buf.ByteWidth / 4;
        view.Buffer.Flags = D3D11_BUFFER_UAV_FLAG_RAW;
        check_hresult(device->CreateUnorderedAccessView(packed.get(), &view, output.put()));
        buf.Usage = D3D11_USAGE_STAGING;
        buf.BindFlags = buf.MiscFlags = 0;
        buf.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
        check_hresult(device->CreateBuffer(&buf, nullptr, staging.put()));
        width = desc.Width;
        height = desc.Height;
    }

public:
    Crop crop;

    py::dict stats() const {
        py::dict info;
        info["buffer_allocations"] = allocations;
        info["shader_views"] = views;
        info["readback_bytes"] = last_readback;
        return info;
    }

    // Exercise the same shader, staging and row packing on deterministic input.
    static py::object convert(py::array source, UINT x, UINT y, UINT w, UINT h,
                              const std::vector<ColorTest>& colors, const std::vector<TemplateTest>& templates,
                              const std::vector<UINT>& region) {
        if (source.ndim() != 3 || source.shape(2) != 4 || !(source.flags() & py::array::c_style))
            throw py::value_error("Expected contiguous H x W x 4 input");
        if (source.shape(0) <= 0 || source.shape(1) <= 0 ||
            source.shape(0) > 16384 || source.shape(1) > 16384)
            throw py::value_error("Invalid texture size");
        bool hdr = source.dtype().is(py::dtype("float16"));
        if (!hdr && !source.dtype().is(py::dtype::of<uint8_t>()))
            throw py::value_error("Expected BGRA8 or FP16 RGBA");
        Apartment apartment;
        Converter converter;
        converter.initialize(hdr);
        D3D11_TEXTURE2D_DESC desc{};
        desc.Width = UINT(source.shape(1));
        desc.Height = UINT(source.shape(0));
        if (x || y || w || h) {
            converter.crop = {desc.Width, desc.Height, x, y, w, h};
            converter.crop.validate();
        }
        desc.MipLevels = desc.ArraySize = desc.SampleDesc.Count = 1;
        desc.Format = hdr ? DXGI_FORMAT_R16G16B16A16_FLOAT : DXGI_FORMAT_B8G8R8A8_UNORM;
        desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
        D3D11_SUBRESOURCE_DATA pixels{source.data(), UINT(source.strides(0)), 0};
        com_ptr<ID3D11Texture2D> texture;
        check_hresult(converter.device->CreateTexture2D(&desc, &pixels, texture.put()));
        Queries queries{};
        if (!colors.empty() || !templates.empty())
            queries = Queries(w ? w : desc.Width, h ? h : desc.Height, colors, templates);
        Crop roi{};
        if (!region.empty()) {
            if (region.size() != 4 || queries.count)
                throw py::value_error("Expected one client region without recognition queries");
            roi = {w ? w : desc.Width, h ? h : desc.Height, region[0], region[1], region[2], region[3]};
            roi.validate();
        }
        return converter.read(texture.get(), queries, roi).array();
    }

    dx::Direct3D11::IDirect3DDevice initialize(bool hdr) {
        check_hresult(D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr,
            D3D11_CREATE_DEVICE_BGRA_SUPPORT, nullptr, 0, D3D11_SDK_VERSION,
            device.put(), nullptr, context.put()));
        com_ptr<ID3DBlob> bytecode, errors;
        const D3D_SHADER_MACRO macros[] = {{"HDR", "1"}, {nullptr, nullptr}};
        auto result = D3DCompile(pack_shader, sizeof(pack_shader) - 1, "pack.h", hdr ? macros : nullptr,
            nullptr, "main", "cs_5_0", D3DCOMPILE_OPTIMIZATION_LEVEL3, 0, bytecode.put(), errors.put());
        if (FAILED(result) && errors)
            throw std::runtime_error(static_cast<char*>(errors->GetBufferPointer()));
        check_hresult(result);
        check_hresult(device->CreateComputeShader(bytecode->GetBufferPointer(), bytecode->GetBufferSize(),
                                                nullptr, shader.put()));
        com_ptr<::IInspectable> wrapped;
        check_hresult(CreateDirect3D11DeviceFromDXGIDevice(device.as<IDXGIDevice>().get(), wrapped.put()));
        return wrapped.as<dx::Direct3D11::IDirect3DDevice>();
    }

    Frame read(ID3D11Texture2D* texture, const Queries& queries, const Crop& region) {
        D3D11_TEXTURE2D_DESC desc{};
        texture->GetDesc(&desc);
        // Geometry can change before the window tracker refreshes the session.
        // Ignore a stale crop and let the Python wrapper handle the full frame.
        const bool cropping = crop.matches(desc);
        UINT x = 0, y = 0;
        if (cropping) {
            x = crop.x;
            y = crop.y;
            desc.Width = crop.width;
            desc.Height = crop.height;
        }
        if ((queries.count && (desc.Width != queries.width || desc.Height != queries.height)) ||
            (region.width && (!region.matches(desc) || (crop.width && !cropping)))) {
            Frame invalid{};
            invalid.size_changed = true;
            return invalid;
        }
        // Client-relative region is scoped to one request. Never change the session crop.
        if (region.width) {
            x += region.x;
            y += region.y;
            desc.Width = region.width;
            desc.Height = region.height;
        }
        const bool copy = cropping || region.width || !(desc.BindFlags & D3D11_BIND_SHADER_RESOURCE);
        if (width != desc.Width || height != desc.Height || bool(input_copy) != copy)
            resize(desc, copy);
        com_ptr<ID3D11ShaderResourceView> transient;
        auto srv = input_view.get();
        if (input_copy) {
            D3D11_BOX box{x, y, 0, x + width, y + height, 1};
            context->CopySubresourceRegion(input_copy.get(), 0, 0, 0, 0, texture, 0, &box);
        } else {
            // Never retain a view of a borrowed WGC texture after frame.Close().
            check_hresult(device->CreateShaderResourceView(texture, nullptr, transient.put()));
            srv = transient.get();
            ++views;
        }
        auto uav = output.get();
        context->CSSetShader(shader.get(), nullptr, 0);
        context->CSSetShaderResources(0, 1, &srv);
        context->CSSetUnorderedAccessViews(0, 1, &uav, nullptr);
        context->Dispatch((width + 63) / 64, (height + 15) / 16, 1);
        srv = nullptr;
        uav = nullptr;
        context->CSSetShaderResources(0, 1, &srv);
        context->CSSetUnorderedAccessViews(0, 1, &uav, nullptr);
        if (queries.count) {
            Frame summary{};
            summary.answers = recognition.run(device.get(), context.get(), output.get(), queries);
            last_readback = queries.count * 8;
            return summary;
        }
        context->CopyResource(staging.get(), packed.get());

        // Each returned array owns its pixels independently of the staging buffer.
        const size_t row = width * 3, pitch = ((width + 3) / 4) * 12;
        last_readback = pitch * height;
        Frame frame{acquire_pixels(), int(height), int(width)};
        D3D11_MAPPED_SUBRESOURCE map{};
        check_hresult(context->Map(staging.get(), 0, D3D11_MAP_READ, 0, &map));
        if (pitch == row) {
            std::memcpy(frame.data.get(), map.pData, row * height);
        } else {
            for (UINT y = 0; y < height; ++y)
                std::memcpy(frame.data.get() + y * row, static_cast<uint8_t*>(map.pData) + y * pitch, row);
        }
        context->Unmap(staging.get(), 0);
        return frame;
    }
};

class Session : public std::enable_shared_from_this<Session> {
    Apartment apartment;
    Converter converter;
    dx::Direct3D11::IDirect3DDevice device{nullptr};
    cap::GraphicsCaptureItem item{nullptr};
    cap::Direct3D11CaptureFramePool pool{nullptr};
    cap::GraphicsCaptureSession session{nullptr};
    winrt::event_token arrival{}, closure{};
    dx::DirectXPixelFormat format;
    Size size{};
    std::mutex mutex;
    std::condition_variable ready;
    Clock::time_point last = Clock::now();
    bool stopped = false, requested = false;
    Frame result{};
    Queries queries{};
    Crop region{};
    std::string failure;

    void stop() {
        std::lock_guard lock(mutex);
        stopped = true;
        ready.notify_all();
    }

    // Free-threaded WGC events never enter Python, including when idle.
    void arrived() noexcept {
        std::lock_guard lock(mutex);
        if (stopped) return;
        try {
            auto frame = pool.TryGetNextFrame();
            if (!frame) return;
            last = Clock::now();
            if (!requested) {
                frame.Close();
                return;
            }
            auto next = frame.ContentSize();
            if (next.Width != size.Width || next.Height != size.Height) {
                frame.Close();
                if (next.Width > 0 && next.Height > 0) {
                    size = next;
                    pool.Recreate(device, format, 2, size);
                }
                return;
            }
            auto access = frame.Surface().as<::Windows::Graphics::DirectX::Direct3D11::IDirect3DDxgiInterfaceAccess>();
            com_ptr<ID3D11Texture2D> texture;
            check_hresult(access->GetInterface(__uuidof(ID3D11Texture2D), texture.put_void()));
            result = converter.read(texture.get(), queries, region);
            frame.Close();
            requested = false;
        } catch (...) {
            failure = winrt::to_string(winrt::to_message());
            stopped = true;
        }
        ready.notify_all();
    }

public:
    void start(uintptr_t hwnd, bool cursor, bool no_border, bool hdr) {
        if (device || stopped) throw std::logic_error("WGC session already used");
        device = converter.initialize(hdr);
        format = hdr ? dx::DirectXPixelFormat::R16G16B16A16Float
                     : dx::DirectXPixelFormat::B8G8R8A8UIntNormalized;
        auto interop = winrt::get_activation_factory<cap::GraphicsCaptureItem, IGraphicsCaptureItemInterop>();
        check_hresult(interop->CreateForWindow(reinterpret_cast<HWND>(hwnd),
            winrt::guid_of<cap::GraphicsCaptureItem>(), winrt::put_abi(item)));
        size = item.Size();
        pool = cap::Direct3D11CaptureFramePool::CreateFreeThreaded(device, format, 2, size);
        session = pool.CreateCaptureSession(item);
        // Request the source cadence on systems exposing the interval control.
        if (auto timing = session.try_as<cap::IGraphicsCaptureSession5>()) {
            try { timing.MinUpdateInterval(std::chrono::milliseconds(0)); }
            catch (const winrt::hresult_error&) { /* Keep the OS default. */ }
        }
        session.IsCursorCaptureEnabled(cursor);
        if (no_border) session.IsBorderRequired(false);
        closure = item.Closed([weak = weak_from_this()](auto const&, auto const&) {
            if (auto self = weak.lock()) self->stop();
        });
        arrival = pool.FrameArrived([weak = weak_from_this()](auto const&, auto const&) {
            if (auto self = weak.lock()) self->arrived();
        });
        session.StartCapture();
    }

    void close() {
        stop();
        // Revoke outside the callback lock. A late event observes stopped.
        if (pool && arrival.value) pool.FrameArrived(arrival);
        if (item && closure.value) item.Closed(closure);
        if (session) session.Close();
        if (pool) pool.Close();
        session = nullptr;
        pool = nullptr;
        item = nullptr;
    }

    ~Session() {
        try { close(); } catch (...) {}
    }

    py::tuple frame_size() {
        std::lock_guard lock(mutex);
        return py::make_tuple(size.Width, size.Height);
    }

    void set_crop(UINT x, UINT y, UINT w, UINT h) {
        std::lock_guard lock(mutex);
        if (size.Width <= 0 || size.Height <= 0) throw py::value_error("Invalid crop");
        Crop next{UINT(size.Width), UINT(size.Height), x, y, w, h};
        next.validate();
        converter.crop = next;
    }

    py::dict stats() {
        std::lock_guard lock(mutex);
        return converter.stats();
    }

    void request() { submit({}, {}); }

    void request_region(UINT client_w, UINT client_h, UINT x, UINT y, UINT w, UINT h) {
        Crop next{client_w, client_h, x, y, w, h};
        next.validate();
        submit({}, next);
    }

    void submit(Queries next, Crop roi) {
        std::lock_guard lock(mutex);
        queries = std::move(next);
        region = roi;
        result = {};
        requested = true;
    }

    void request_recognition(UINT w, UINT h, const std::vector<ColorTest>& colors,
                             const std::vector<TemplateTest>& templates) {
        submit(Queries(w, h, colors, templates), {});
    }

    void cancel() {
        std::lock_guard lock(mutex);
        requested = false;
        result = {};
        ready.notify_all();
    }

    py::object wait(double seconds) {
        Frame frame{};
        {
            py::gil_scoped_release release;
            std::unique_lock lock(mutex);
            ready.wait_for(lock, std::chrono::duration<double>(seconds),
                           [&] { return stopped || !requested; });
            if (!failure.empty()) throw std::runtime_error(failure);
            if (!stopped) frame = std::move(result);
        }
        return frame.array();
    }

    bool closed() {
        std::lock_guard lock(mutex);
        return stopped;
    }

    bool stale() {
        std::lock_guard lock(mutex);
        return Clock::now() - last > std::chrono::seconds(10);
    }
};

void bind_vision(py::module_&);
void bind_desktop(py::module_&);
void bind_ocr(py::module_&);

PYBIND11_MODULE(ok_script_native, m) {
    bind_vision(m);
    bind_desktop(m);
    bind_ocr(m);
    m.def("_convert", &Converter::convert, py::arg("source"), py::arg("x") = 0, py::arg("y") = 0,
          py::arg("width") = 0, py::arg("height") = 0,
          py::arg("colors") = py::list(), py::arg("templates") = py::list(), py::arg("region") = py::list());
    py::register_local_exception_translator([](std::exception_ptr error) {
        try { std::rethrow_exception(error); }
        catch (const winrt::hresult_error& e) {
            PyErr_SetString(PyExc_RuntimeError, winrt::to_string(e.message()).c_str());
        }
    });
    py::class_<Session, std::shared_ptr<Session>>(m, "WGCSession")
        .def(py::init<>())
        .def("start", &Session::start)
        .def_property_readonly("frame_size", &Session::frame_size)
        .def("set_crop", &Session::set_crop)
        .def("stats", &Session::stats)
        .def("request", &Session::request)
        .def("request_region", &Session::request_region)
        .def("request_recognition", &Session::request_recognition)
        .def("wait", &Session::wait)
        .def("cancel", &Session::cancel)
        .def("close", &Session::close)
        .def_property_readonly("closed", &Session::closed)
        .def_property_readonly("stale", &Session::stale);
}
