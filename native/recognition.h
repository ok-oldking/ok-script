#pragma once

#include <pybind11/stl.h>
#include <vector>

// First pass reduces candidate pixels to 128 partial results per query.
// The second pass reduces those partials to a single (value, index) pair.
// Reads the packed BGR output directly, including its four-pixel row padding.
constexpr char recognition_shader[] = R"hlsl(
RWByteAddressBuffer pixels : register(u0);
Buffer<uint> queries : register(t0);
RWBuffer<uint> partial : register(u1);
RWBuffer<uint> result : register(u2);
groupshared uint values[128];
groupshared uint indices[128];

uint3 unpack(uint p) {
    return uint3(p, p >> 8, p >> 16) & 255;
}

uint3 pixel(uint x, uint y, uint pitch) {
    uint offset = x * 3;
    uint address = y * pitch + (offset & ~3u);
    uint shift = (offset & 3) * 8;
    uint p = pixels.Load(address) >> shift;
    if (shift > 8) p |= pixels.Load(address + 4) << (32 - shift);
    return unpack(p);
}

bool better(uint v, uint i, uint best, uint pos) {
    return v < best || (v == best && i < pos);
}

[numthreads(128, 1, 1)]
void main(uint3 group : SV_GroupID, uint lane : SV_GroupIndex) {
    uint q = group.y * 10;
    uint tw = queries[q + 6];
    uint tile = (group.y * 128 + group.x) * 2;
    uint best = tw ? 0xffffffff : 0;
    uint pos = 0xffffffff;
#ifdef REDUCE
    uint part = (group.y * 128 + lane) * 2;
    best = partial[part];
    pos = partial[part + 1];
#else
    uint x0 = queries[q], y0 = queries[q + 1];
    uint w = queries[q + 2], h = queries[q + 3];
    uint th = queries[q + 7], start = queries[q + 8], pitch = queries[q + 9];
    uint cols = tw ? w - tw + 1 : w;
    uint rows = tw ? h - th + 1 : h;
    uint3 low = unpack(queries[q + 4]), high = unpack(queries[q + 5]);
    for (uint index = group.x * 128 + lane; index < cols * rows; index += 16384) {
        uint x = x0 + index % cols, y = y0 + index / cols;
        if (!tw) {
            uint3 color = pixel(x, y, pitch);
            best += all(color >= low) && all(color <= high) ? 1 : 0;
        } else {
            uint error = 0;
            [loop] for (uint v = 0; v < th && error <= best; ++v) {
                [loop] for (uint u = 0; u < tw; ++u) {
                    int3 d = int3(pixel(x + u, y + v, pitch)) - int3(unpack(queries[start + v * tw + u]));
                    error += d.x * d.x + d.y * d.y + d.z * d.z;
                }
            }
            if (better(error, index, best, pos)) { best = error; pos = index; }
        }
    }
#endif
    values[lane] = best;
    indices[lane] = pos;
    GroupMemoryBarrierWithGroupSync();
    [unroll] for (uint stride = 64; stride > 0; stride >>= 1) {
        if (lane < stride) {
            uint other = values[lane + stride], otherPos = indices[lane + stride];
            if (!tw) values[lane] += other;
            else if (better(other, otherPos, values[lane], indices[lane])) {
                values[lane] = other;
                indices[lane] = otherPos;
            }
        }
        GroupMemoryBarrierWithGroupSync();
    }
    if (lane == 0) {
#ifdef REDUCE
        result[group.y * 2] = values[0];
        result[group.y * 2 + 1] = indices[0];
#else
        partial[tile] = values[0];
        partial[tile + 1] = indices[0];
#endif
    }
}
)hlsl";

using Region = std::array<UINT, 4>;
using ColorTest = std::array<UINT, 6>;
using TemplateTest = std::pair<Region, py::array>;
using Answers = std::vector<std::array<UINT, 2>>;

struct Queries {
    UINT width, height, count;
    std::vector<UINT> words;

    Queries() = default;
    Queries(UINT w, UINT h, const std::vector<ColorTest>& colors,
            const std::vector<TemplateTest>& templates) : width(w), height(h) {
        if (w == 0 || h == 0 || w > 16384 || h > 16384 ||
            colors.size() + templates.size() > 128 || colors.size() + templates.size() == 0)
            throw py::value_error("Expected 1 to 128 recognition queries on a valid frame");
        count = UINT(colors.size() + templates.size());
        words.resize(count * 10);
        UINT i = 0;
        uint64_t work = 0;
        auto add = [&](UINT x, UINT y, UINT rw, UINT rh, UINT lo, UINT hi, UINT tw, UINT th) {
            if (!rw || !rh || rw > w || rh > h || x > w - rw || y > h - rh || tw > rw || th > rh)
                throw py::value_error("Query or template outside its search area");
            // Exact uint32 squared differences and bounded work per dispatch.
            work += tw ? uint64_t(rw - tw + 1) * (rh - th + 1) * tw * th : uint64_t(rw) * rh;
            if (work > 128ull * 1024 * 1024)
                throw py::value_error("Reduce the template search area or split the GPU batch");
            const UINT fields[] = {x, y, rw, rh, lo, hi, tw, th, UINT(words.size()), ((w + 3) / 4) * 12};
            std::copy_n(fields, 10, words.begin() + i * 10);
            ++i;
        };
        for (auto c : colors) add(c[0], c[1], c[2], c[3], c[4], c[5], 0, 0);
        for (auto& [r, image] : templates) {
            if (image.ndim() != 3 || image.shape(2) != 3 || !image.dtype().is(py::dtype::of<uint8_t>()) ||
                image.shape(0) < 1 || image.shape(1) < 1 || image.shape(0) > 128 || image.shape(1) > 128)
                throw py::value_error("Expected a uint8 BGR template up to 128 x 128");
            add(r[0], r[1], r[2], r[3], 0, 0, UINT(image.shape(1)), UINT(image.shape(0)));
            auto t = image.unchecked<uint8_t, 3>();
            for (int y = 0; y < t.shape(0); ++y)
                for (int x = 0; x < t.shape(1); ++x)
                    words.push_back(t(y, x, 0) | (t(y, x, 1) << 8) | (t(y, x, 2) << 16));
        }
    }
};

class Recognition {
    com_ptr<ID3D11ComputeShader> scan, reduce;
    com_ptr<ID3D11Buffer> params, partial, result, staging;
    com_ptr<ID3D11ShaderResourceView> input;
    com_ptr<ID3D11UnorderedAccessView> tiles, output;
    UINT size = 0, count = 0;

    static void compile(ID3D11Device* device, bool final_pass, com_ptr<ID3D11ComputeShader>& shader) {
        const D3D_SHADER_MACRO macros[] = {{"REDUCE", "1"}, {nullptr, nullptr}};
        com_ptr<ID3DBlob> code, errors;
        auto hr = D3DCompile(recognition_shader, sizeof(recognition_shader) - 1, "recognition.h",
            final_pass ? macros : nullptr, nullptr, "main", "cs_5_0", D3DCOMPILE_OPTIMIZATION_LEVEL3,
            0, code.put(), errors.put());
        if (FAILED(hr) && errors) throw std::runtime_error(static_cast<char*>(errors->GetBufferPointer()));
        check_hresult(hr);
        check_hresult(device->CreateComputeShader(code->GetBufferPointer(), code->GetBufferSize(),
                                                  nullptr, shader.put()));
    }

    static void buffer(ID3D11Device* device, UINT words, UINT flags, com_ptr<ID3D11Buffer>& target,
                       com_ptr<ID3D11UnorderedAccessView>* view = nullptr) {
        D3D11_BUFFER_DESC desc{};
        desc.ByteWidth = words * 4;
        desc.BindFlags = flags;
        if (!flags) {
            desc.Usage = D3D11_USAGE_STAGING;
            desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
        }
        target = nullptr;
        check_hresult(device->CreateBuffer(&desc, nullptr, target.put()));
        if (view) {
            *view = nullptr;
            D3D11_UNORDERED_ACCESS_VIEW_DESC uav{};
            uav.ViewDimension = D3D11_UAV_DIMENSION_BUFFER;
            uav.Format = DXGI_FORMAT_R32_UINT;
            uav.Buffer.NumElements = words;
            check_hresult(device->CreateUnorderedAccessView(target.get(), &uav, view->put()));
        }
    }

public:
    Answers run(ID3D11Device* device, ID3D11DeviceContext* context,
                ID3D11UnorderedAccessView* pixels, const Queries& q) {
        if (!scan) compile(device, false, scan);
        if (!reduce) compile(device, true, reduce);
        if (size != q.words.size()) {
            UINT n = UINT(q.words.size());
            buffer(device, n, D3D11_BIND_SHADER_RESOURCE, params);
            D3D11_SHADER_RESOURCE_VIEW_DESC srv{};
            srv.ViewDimension = D3D11_SRV_DIMENSION_BUFFER;
            srv.Format = DXGI_FORMAT_R32_UINT;
            srv.Buffer.NumElements = n;
            input = nullptr;
            check_hresult(device->CreateShaderResourceView(params.get(), &srv, input.put()));
            size = n;
        }
        if (count != q.count) {
            buffer(device, q.count * 256, D3D11_BIND_UNORDERED_ACCESS, partial, &tiles);
            buffer(device, q.count * 2, D3D11_BIND_UNORDERED_ACCESS, result, &output);
            buffer(device, q.count * 2, 0, staging);
            count = q.count;
        }
        context->UpdateSubresource(params.get(), 0, nullptr, q.words.data(), 0, 0);
        auto srv = input.get();
        ID3D11UnorderedAccessView* uavs[] = {pixels, tiles.get(), output.get()};
        context->CSSetShaderResources(0, 1, &srv);
        context->CSSetUnorderedAccessViews(0, 3, uavs, nullptr);
        context->CSSetShader(scan.get(), nullptr, 0);
        context->Dispatch(128, count, 1);
        context->CSSetShader(reduce.get(), nullptr, 0);
        context->Dispatch(1, count, 1);
        srv = nullptr;
        ID3D11UnorderedAccessView* empty[3]{};
        context->CSSetShaderResources(0, 1, &srv);
        context->CSSetUnorderedAccessViews(0, 3, empty, nullptr);
        context->CopyResource(staging.get(), result.get());
        Answers answers(count);
        D3D11_MAPPED_SUBRESOURCE mapped{};
        check_hresult(context->Map(staging.get(), 0, D3D11_MAP_READ, 0, &mapped));
        std::memcpy(answers.data(), mapped.pData, count * 8);
        context->Unmap(staging.get(), 0);
        return answers;
    }
};
