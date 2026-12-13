#include <pybind11/numpy.h>
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <vector>
#if defined(_M_X64)
#include <emmintrin.h>
#endif

namespace py = pybind11;

namespace {
using Table = std::array<std::array<float, 256>, 3>;

// Preserve the order of the float32 operations in both PP-OCR pipelines.
Table normalization(bool detector) {
    constexpr float mean[] = {0.485f, 0.456f, 0.406f};
    constexpr float stddev[] = {0.229f, 0.224f, 0.225f};
    Table table{};
    for (int c = 0; c < 3; ++c) {
        for (int v = 0; v < 256; ++v) {
            float scaled = v * (1.f / 255.f);
            table[c][v] = detector ? (scaled - mean[c]) / stddev[c] : (v / 255.f - .5f) / .5f;
        }
    }
    return table;
}

// OpenCV's uint8 INTER_LINEAR uses half-pixel centers and 11-bit weights.
// At a vertical boundary both taps point at the same row but the weights
// still matter because the vertical products are truncated separately.
struct Taps {
    int first, second, weight;
};

Taps taps(int i, int count, double scale, bool horizontal) {
    float p = static_cast<float>((i + 0.5) * scale - 0.5);
    if (horizontal) p = std::clamp(p, 0.f, float(count - 1));
    int start = int(std::floor(p));
    return {std::max(0, start), std::min(count - 1, start + 1),
            int(std::nearbyint((p - start) * 2048.f))};
}

inline int sample(int a, int b, int c, int d, int wx, int wy) {
    int top = (a * (2048 - wx) + b * wx) >> 4;
    int bottom = (c * (2048 - wx) + d * wx) >> 4;
    return (((top * (2048 - wy)) >> 16) + ((bottom * wy) >> 16) + 2) >> 2;
}

#if defined(_M_X64)
// Compute B, G and R in parallel. Each loaded pair is two adjacent pixels
// (or the first tap alone when the right tap's weight is zero).
template<int pixel>
inline __m128i horizontal(const uint8_t* p, __m128i weights) {
    auto bytes = _mm_loadl_epi64(reinterpret_cast<const __m128i*>(p));
    auto words = _mm_unpacklo_epi8(bytes, _mm_setzero_si128());
    auto pairs = _mm_unpacklo_epi16(words, _mm_srli_si128(words, 2 * pixel));
    return _mm_srli_epi32(_mm_madd_epi16(pairs, weights), 4);
}

template<int pixel>
void interpolate(const uint8_t* top, const uint8_t* bottom, const Taps* columns,
                 int count, int wy, float* blue, float* green, float* red, const Table& lut) {
    auto vertical = _mm_unpacklo_epi64(_mm_set1_epi16(short(2048 - wy)), _mm_set1_epi16(short(wy)));
    for (int x = 0; x < count; ++x) {
        int i = columns[x].first, wx = columns[x].weight;
        auto weights = _mm_set1_epi32((wx << 16) | (2048 - wx));
        auto rows = _mm_packs_epi32(horizontal<pixel>(top + i, weights),
                                    horizontal<pixel>(bottom + i, weights));
        auto products = _mm_mulhi_epu16(rows, vertical);
        auto sum = _mm_add_epi16(products, _mm_srli_si128(products, 8));
        auto rgb = _mm_srli_epi16(_mm_add_epi16(sum, _mm_set1_epi16(2)), 2);
        blue[x] = lut[0][_mm_extract_epi16(rgb, 0)];
        green[x] = lut[1][_mm_extract_epi16(rgb, 1)];
        red[x] = lut[2][_mm_extract_epi16(rgb, 2)];
    }
}
#endif

// Write straight to one caller-owned CHW slot. No temporary resized image,
// intermediate float HWC tensor or transpose is needed.
void preprocess(const py::array& image, py::array& out, int resized_width, bool detector) {
    if (image.ndim() != 3 || image.shape(2) != 3 || !image.dtype().is(py::dtype::of<uint8_t>()) ||
        image.strides(2) != 1 || (image.strides(1) != 3 && image.strides(1) != 4) ||
        image.strides(0) < image.shape(1) * image.strides(1))
        throw py::value_error("Expected interleaved uint8 BGR input");
    if (out.ndim() != 3 || out.shape(0) != 3 || !out.dtype().is(py::dtype::of<float>()) ||
        !(out.flags() & py::array::c_style) || !out.writeable() ||
        reinterpret_cast<uintptr_t>(out.data()) % alignof(float))
        throw py::value_error("Expected writable, contiguous float32 CHW output");
    for (auto n : {image.shape(0), image.shape(1), out.shape(1), out.shape(2)}) {
        if (n <= 0 || n > 65536) throw py::value_error("Invalid OCR image size");
    }
    if (resized_width < 1 || resized_width > out.shape(2))
        throw py::value_error("Invalid resized width");
    const auto src = static_cast<const uint8_t*>(image.data());
    auto dst = static_cast<float*>(out.mutable_data());
    const int src_h = int(image.shape(0)), src_w = int(image.shape(1));
    const int h = int(out.shape(1)), w = int(out.shape(2)), pixel = int(image.strides(1));
    const auto stride = image.strides(0);
    const size_t plane = size_t(w) * h;
    const auto a = reinterpret_cast<uintptr_t>(src), b = reinterpret_cast<uintptr_t>(dst);
    if (a < b + out.nbytes() && b < a + size_t(src_h - 1) * stride + src_w * pixel)
        throw py::value_error("OCR input and output must not overlap");

    py::gil_scoped_release release;
    static const Table det = normalization(true), rec = normalization(false);
    const Table& lut = detector ? det : rec;
    const bool same = h == src_h && resized_width == src_w;
    const double sx = 1. / (double(resized_width) / src_w);
    const double sy = 1. / (double(h) / src_h);
    std::vector<Taps> columns;
    int vector_width = 0;
    if (!same) {
        columns.reserve(resized_width);
        for (int x = 0; x < resized_width; ++x) {
            auto t = taps(x, src_w, sx, true);
            columns.push_back({t.first * pixel, t.second * pixel, t.weight});
        }
#if defined(_M_X64)
        // Stay inside the last valid channel even on a tightly packed ROI.
        const int row_bytes = (src_w - 1) * pixel + 3;
        while (vector_width < resized_width && columns[vector_width].first + 8 <= row_bytes)
            ++vector_width;
#endif
    }
    for (int y = 0; y < h; ++y) {
        auto blue = dst + size_t(y) * w;
        auto green = blue + plane;
        auto red = green + plane;
        if (same) {
            const auto row = src + y * stride;
            for (int x = 0; x < resized_width; ++x) {
                blue[x] = lut[0][row[x * pixel]];
                green[x] = lut[1][row[x * pixel + 1]];
                red[x] = lut[2][row[x * pixel + 2]];
            }
        } else {
            auto t = taps(y, src_h, sy, false);
            const auto top = src + t.first * stride;
            const auto bottom = src + t.second * stride;
#if defined(_M_X64)
            auto kernel = pixel == 3 ? interpolate<3> : interpolate<4>;
            kernel(top, bottom, columns.data(), vector_width, t.weight, blue, green, red, lut);
#endif
            for (int x = vector_width; x < resized_width; ++x) {
                auto [i, j, wx] = columns[x];
                auto value = [&](int c) {
                    return lut[c][sample(top[i+c], top[j+c], bottom[i+c], bottom[j+c], wx, t.weight)];
                };
                blue[x] = value(0);
                green[x] = value(1);
                red[x] = value(2);
            }
        }
        if (resized_width < w) {
            std::fill(blue + resized_width, blue + w, 0.f);
            std::fill(green + resized_width, green + w, 0.f);
            std::fill(red + resized_width, red + w, 0.f);
        }
    }
}
} // namespace

void bind_ocr(py::module_& m) {
    m.def("ocr_preprocess", &preprocess, py::arg("image").noconvert(),
          py::arg("out").noconvert(), py::arg("resized_width"), py::arg("detector"));
}
