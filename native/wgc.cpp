#define NOMINMAX
#include <pybind11/numpy.h>
#include <windows.h>
#include <d3d11.h>
#include <dxgi1_2.h>
#include <d3dcompiler.h>
#include <windows.graphics.capture.interop.h>
#include <windows.graphics.directx.direct3d11.interop.h>
#include <winrt/Windows.Foundation.h>
#include <winrt/Windows.Graphics.Capture.h>
#include <winrt/Windows.Graphics.DirectX.Direct3D11.h>
#include <array>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <memory>
#include <mutex>
#include <sstream>
#include "pack.h"

namespace py = pybind11;
namespace cap = winrt::Windows::Graphics::Capture;
namespace dx = winrt::Windows::Graphics::DirectX;
using winrt::check_hresult;
using winrt::com_ptr;
using Clock = std::chrono::steady_clock;
using namespace std::chrono_literals;
using Size = winrt::Windows::Graphics::SizeInt32;

#include "recognition.h"

// Keep WinRT available even for Python callers without a COM apartment.
struct Apartment {
    CO_MTA_USAGE_COOKIE cookie{};
    Apartment() { check_hresult(CoIncrementMTAUsage(&cookie)); }
    ~Apartment() { CoDecrementMTAUsage(cookie); }
};

using Pixels = std::shared_ptr<uint8_t[]>;

template<class ReadTicks>
int64_t optional_timestamp(ReadTicks read_ticks) {
    try {
        return read_ticks();
    } catch (const winrt::hresult_error&) {
        return 0;  // Missing metadata must not discard usable pixels.
    }
}

struct Frame {
    Pixels data;
    int height, width;
    Answers answers;
    bool size_changed = false;
    int64_t system_relative_time = 0;

    py::tuple with_timestamp() {
        if (!data || system_relative_time <= 0)
            return py::make_tuple(array(), py::none());
        return py::make_tuple(array(), system_relative_time);
    }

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

// A request can be cancelled or superseded while the callback owns the GPU.
// The callback must never publish that request's pixels to a later waiter.
struct Ticket {
    const std::atomic<uint64_t>* generation = nullptr;
    uint64_t value = 0;
    bool cancelled() const { return generation && generation->load() != value; }
};

class Converter {
    Recognition recognition;
    std::atomic<uint64_t> last_readback = 0, slow_reads = 0, timeouts = 0;
    std::atomic<int64_t> slow_ms = 0;
    com_ptr<ID3D11Device> device;
    com_ptr<IDXGIDevice2> dxgi;
    com_ptr<ID3D11DeviceContext> context;
    com_ptr<ID3D11ComputeShader> shader;
    com_ptr<ID3D11Buffer> packed, staging;
    com_ptr<ID3D11UnorderedAccessView> output;
    com_ptr<ID3D11Texture2D> input_copy;
    com_ptr<ID3D11ShaderResourceView> input_view;
    std::array<Pixels, 3> buffers{};
    UINT width = 0, height = 0;
    std::atomic<uint64_t> allocations = 0, views = 0;

    bool map_read(ID3D11Buffer* source, D3D11_MAPPED_SUBRESOURCE& map, Ticket ticket) {
        const auto start = Clock::now();
        const auto deadline = start + 250ms;
        // A fresh event prevents a late signal from a cancelled request from
        // satisfying the next one. EnqueueSetEvent also flushes the copy.
        winrt::handle event;
        while (!ticket.cancelled()) {
            if (Clock::now() >= deadline) {
                ++timeouts;
                throw std::runtime_error("GPU readback timed out after 250 ms");
            }
            HRESULT hr = context->Map(source, 0, D3D11_MAP_READ, D3D11_MAP_FLAG_DO_NOT_WAIT, &map);
            if (hr != DXGI_ERROR_WAS_STILL_DRAWING) {
                check_hresult(hr);
                auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now() - start);
                if (elapsed >= 50ms) {
                    ++slow_reads;
                    slow_ms = elapsed.count();
                }
                return true;
            }
            if (!event) event.attach(winrt::check_pointer(CreateEventW(nullptr, FALSE, FALSE, nullptr)));
            check_hresult(dxgi->EnqueueSetEvent(event.get()));
            while (!ticket.cancelled() && Clock::now() < deadline) {
                DWORD status = WaitForSingleObject(event.get(), 5);
                if (status == WAIT_OBJECT_0) break;
                if (status == WAIT_FAILED) winrt::throw_last_error();
            }
        }
        return false;
    }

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

    void resize(D3D11_TEXTURE2D_DESC desc) {
        buffers = {};
        input_view = nullptr;
        input_copy = nullptr;
        desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
        desc.MiscFlags = 0;
        check_hresult(device->CreateTexture2D(&desc, nullptr, input_copy.put()));
        check_hresult(device->CreateShaderResourceView(input_copy.get(), nullptr, input_view.put()));
        ++views;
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
    int64_t take_slow_read() { return slow_ms.exchange(0); }

    std::string failure_message() const {
        std::ostringstream message;
        message << winrt::to_string(winrt::to_message()) << " (HRESULT 0x"
                << std::hex << unsigned(winrt::to_hresult().value);
        if (device) {
            auto reason = device->GetDeviceRemovedReason();
            if (FAILED(reason)) message << ", device removed 0x" << unsigned(reason);
        }
        message << ")";
        return message.str();
    }

    py::dict stats() const {
        py::dict info;
        info["buffer_allocations"] = allocations.load();
        info["shader_views"] = views.load();
        info["readback_bytes"] = last_readback.load();
        info["slow_readbacks"] = slow_reads.load();
        info["readback_timeouts"] = timeouts.load();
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
        Crop crop{};
        if (x || y || w || h) {
            crop = {desc.Width, desc.Height, x, y, w, h};
            crop.validate();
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
        if (!converter.copy_input(texture.get(), crop, queries, roi)) return py::list();
        return converter.read(queries, {}).array();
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
        dxgi = device.as<IDXGIDevice2>();
        com_ptr<::IInspectable> wrapped;
        check_hresult(CreateDirect3D11DeviceFromDXGIDevice(device.as<IDXGIDevice>().get(), wrapped.put()));
        return wrapped.as<dx::Direct3D11::IDirect3DDevice>();
    }

    bool copy_input(ID3D11Texture2D* texture, const Crop& crop, const Queries& queries, const Crop& region) {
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
            return false;
        }
        // Client-relative region is scoped to one request. Never change the session crop.
        if (region.width) {
            x += region.x;
            y += region.y;
            desc.Width = region.width;
            desc.Height = region.height;
        }
        if (width != desc.Width || height != desc.Height)
            resize(desc);
        D3D11_BOX box{x, y, 0, x + width, y + height, 1};
        context->CopySubresourceRegion(input_copy.get(), 0, 0, 0, 0, texture, 0, &box);
        return true;
    }

    Frame read(const Queries& queries, Ticket ticket) {
        auto srv = input_view.get();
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
            auto source = recognition.dispatch(device.get(), context.get(), output.get(), queries);
            summary.answers.resize(queries.count);
            D3D11_MAPPED_SUBRESOURCE map{};
            if (!map_read(source, map, ticket)) return {};
            std::memcpy(summary.answers.data(), map.pData, queries.count * 8);
            context->Unmap(source, 0);
            last_readback = queries.count * 8;
            return summary;
        }
        context->CopyResource(staging.get(), packed.get());

        // Each returned array owns its pixels independently of the staging buffer.
        const size_t row = width * 3, pitch = ((width + 3) / 4) * 12;
        last_readback = pitch * height;
        Frame frame{acquire_pixels(), int(height), int(width)};
        D3D11_MAPPED_SUBRESOURCE map{};
        if (!map_read(staging.get(), map, ticket)) return {};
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
    // Only callbacks touch the immediate context. The state mutex is never
    // held across WinRT calls, shader dispatch, readback or CPU pixel copies.
    std::mutex processing, lifecycle;
    std::mutex mutex;
    std::atomic<uint64_t> generation{0};
    std::condition_variable ready;
    Clock::time_point last = Clock::now();
    bool stopped = false, requested = false;
    Frame result{};
    Queries queries{};
    Crop crop{}, region{};
    std::string failure;

    void stop() {
        std::lock_guard lock(mutex);
        stopped = true;
        ++generation;
        ready.notify_all();
    }

    // Free-threaded WGC events never enter Python, including when idle.
    void arrived() noexcept {
        std::lock_guard callback(processing);
        Ticket ticket;
        bool wanted;
        Size previous;
        {
            std::lock_guard lock(mutex);
            if (stopped) return;
            ticket = {&generation, generation.load()};
            wanted = requested;
            previous = size;
        }
        try {
            auto frame = pool.TryGetNextFrame();
            if (!frame) return;
            {
                std::lock_guard lock(mutex);
                last = Clock::now();
            }
            if (!wanted || ticket.cancelled()) {
                frame.Close();
                return;
            }
            auto next = frame.ContentSize();
            if (next.Width != previous.Width || next.Height != previous.Height) {
                frame.Close();
                if (next.Width > 0 && next.Height > 0) {
                    pool.Recreate(device, format, 2, next);
                    std::lock_guard lock(mutex);
                    size = next;
                }
                return;
            }
            Queries work{};
            Crop client{}, roi{};
            {
                std::lock_guard lock(mutex);
                if (!ticket.cancelled()) {
                    work = std::move(queries);
                    client = crop;
                    roi = region;
                }
            }
            Frame output{};
            int64_t timestamp = 0;
            if (!ticket.cancelled()) {
                if (!work.count) {
                    timestamp = optional_timestamp([&] { return frame.SystemRelativeTime().count(); });
                }
                auto access = frame.Surface().as<::Windows::Graphics::DirectX::Direct3D11::IDirect3DDxgiInterfaceAccess>();
                com_ptr<ID3D11Texture2D> texture;
                check_hresult(access->GetInterface(__uuidof(ID3D11Texture2D), texture.put_void()));
                output.size_changed = !converter.copy_input(texture.get(), client, work, roi);
            }
            // Return the borrowed texture before any packing or GPU waits.
            frame.Close();
            if (ticket.cancelled()) return;
            if (!output.size_changed) {
                output = converter.read(work, ticket);
                if (output.data) output.system_relative_time = timestamp;
            }
            std::lock_guard lock(mutex);
            if (ticket.cancelled()) return;
            result = std::move(output);
            requested = false;
        } catch (...) {
            auto message = converter.failure_message();
            std::lock_guard lock(mutex);
            failure = std::move(message);
            stopped = true;
        }
        ready.notify_all();
    }

public:
    void start(uintptr_t hwnd, bool cursor, bool no_border, bool hdr) {
        std::lock_guard guard(lifecycle);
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
        std::lock_guard guard(lifecycle);
        stop();
        // Revoke outside the callback lock. A late event observes stopped.
        if (pool && arrival.value) pool.FrameArrived(arrival);
        if (item && closure.value) item.Closed(closure);
        // Drain the current callback. Late callbacks exit on stopped before
        // touching the pool. Never hold processing while closing WinRT objects.
        { std::lock_guard drain(processing); }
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
        crop = next;
    }

    py::dict stats() { return converter.stats(); }

    int64_t take_slow_read() { return converter.take_slow_read(); }

    std::string last_failure() {
        std::lock_guard lock(mutex);
        return failure;
    }

    void request() { submit({}, {}); }

    void request_region(UINT client_w, UINT client_h, UINT x, UINT y, UINT w, UINT h) {
        Crop next{client_w, client_h, x, y, w, h};
        next.validate();
        submit({}, next);
    }

    void submit(Queries next, Crop roi) {
        std::lock_guard lock(mutex);
        ++generation;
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
        ++generation;
        requested = false;
        result = {};
        ready.notify_all();
    }

    Frame wait_result(double seconds) {
        Frame frame{};
        {
            py::gil_scoped_release release;
            std::unique_lock lock(mutex);
            ready.wait_for(lock, std::chrono::duration<double>(seconds),
                           [&] { return stopped || !requested; });
            if (!failure.empty()) throw std::runtime_error(failure);
            if (!stopped) frame = std::move(result);
        }
        return frame;
    }

    py::object wait(double seconds) {
        return wait_result(seconds).array();
    }

    py::tuple wait_with_timestamp(double seconds) {
        return wait_result(seconds).with_timestamp();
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

PYBIND11_MODULE(ok_script_native, m) {
    bind_vision(m);
    bind_desktop(m);
    // Exercise the WinRT failure path without a window or GPU.
    m.def("_frame_with_failed_timestamp", [] {
        Frame frame{};
        frame.system_relative_time = optional_timestamp([]() -> int64_t {
            throw winrt::hresult_error(E_FAIL);
        });
        frame.height = frame.width = 1;
        frame.data = Pixels(new uint8_t[3]{17, 42, 93});
        return frame.with_timestamp();
    });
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
        .def("take_slow_read", &Session::take_slow_read)
        .def_property_readonly("failure", &Session::last_failure)
        .def("request", &Session::request)
        .def("request_region", &Session::request_region)
        .def("request_recognition", &Session::request_recognition)
        .def("wait", &Session::wait)
        .def("wait_with_timestamp", &Session::wait_with_timestamp,
             "Consume a result like wait(), returning (result, SystemRelativeTime in 100 ns ticks). "
             "Only pixel results with available timing metadata have a timestamp; otherwise it is None.")
        .def("cancel", &Session::cancel)
        .def("close", &Session::close, py::call_guard<py::gil_scoped_release>())
        .def_property_readonly("closed", &Session::closed)
        .def_property_readonly("stale", &Session::stale);
}
