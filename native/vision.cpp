#include <pybind11/numpy.h>
#include <pybind11/stl.h>
#include <algorithm>
#include <array>
#include <bit>
#include <cmath>
#include <cstdint>
#include <vector>
#if defined(_M_X64)
#include <emmintrin.h>
#endif

namespace py = pybind11;
using Color = std::array<uint8_t, 3>;

static size_t count_color(const py::array& image, Color low, Color high) {
    if (!image.dtype().is(py::dtype::of<uint8_t>()) || image.ndim() != 3 ||
        image.shape(2) < 3 || image.strides(2) != 1 ||
        (image.strides(1) != 3 && image.strides(1) != 4))
        throw py::value_error("Expected interleaved BGR or BGRA bytes");
    const auto rows = image.shape(0), cols = image.shape(1);
    const auto step = image.strides(0), pixel = image.strides(1);
    auto data = static_cast<const uint8_t*>(image.data());
    py::gil_scoped_release release;
    size_t count = 0;
#if defined(_M_X64)
    // Sixteen BGR pixels span three SSE2 registers. The comparison mask
    // preserves byte order, so adjacent channel flags can be ANDed together.
    alignas(16) uint8_t lo[48], hi[48];
    for (int i = 0; i < 48; ++i) {
        int channel = i % pixel;
        lo[i] = channel == 3 ? 0 : low[channel];
        hi[i] = channel == 3 ? 255 : high[channel];
    }
    auto flags = [&](const uint8_t* p, int offset) -> uint64_t {
        auto v = _mm_loadu_si128(reinterpret_cast<const __m128i*>(p + offset));
        auto l = _mm_load_si128(reinterpret_cast<const __m128i*>(lo + offset));
        auto h = _mm_load_si128(reinterpret_cast<const __m128i*>(hi + offset));
        auto outside = _mm_or_si128(_mm_subs_epu8(l, v), _mm_subs_epu8(v, h));
        return _mm_movemask_epi8(_mm_cmpeq_epi8(outside, _mm_setzero_si128()));
    };
#endif
    for (py::ssize_t y = 0; y < rows; ++y) {
        auto p = data + y * step;
        py::ssize_t x = 0;
#if defined(_M_X64)
        if (pixel == 3) {
            for (; x + 16 <= cols; x += 16, p += 48) {
                uint64_t m = flags(p, 0) | (flags(p, 16) << 16) | (flags(p, 32) << 32);
                count += std::popcount(m & (m >> 1) & (m >> 2) & 0x249249249249ULL);
            }
        } else {
            for (; x + 4 <= cols; x += 4, p += 16) {
                unsigned m = unsigned(flags(p, 0));
                count += std::popcount(m & (m >> 1) & (m >> 2) & 0x1111u);
            }
        }
#endif
        for (; x < cols; ++x, p += pixel)
            count += p[0] >= low[0] && p[0] <= high[0] && p[1] >= low[1] &&
                     p[1] <= high[1] && p[2] >= low[2] && p[2] <= high[2];
    }
    return count;
}

using Match = std::pair<std::pair<int, int>, float>;

static std::vector<Match> filter_matches(const py::array_t<float, py::array::c_style>& scores,
                                         float threshold, int w, int h) {
    if (scores.ndim() != 2 || w < 1 || h < 1 || scores.size() > INT_MAX)
        throw py::value_error("Invalid score map or template dimensions");
    const int rows = int(scores.shape(0)), cols = int(scores.shape(1));
    const float* data = scores.data();
    py::gil_scoped_release release;
    std::vector<int> candidates;
    for (int i = 0; i < rows * cols; ++i)
        if (data[i] >= threshold) candidates.push_back(i);
    if (candidates.empty()) return {};
    // Stable ordering keeps the first row-major match on equal confidence.
    std::stable_sort(candidates.begin(), candidates.end(),
                     [&](int a, int b) { return data[a] > data[b]; });
    std::vector<uint8_t> covered(size_t(rows) * cols);
    std::vector<Match> output;
    for (int i : candidates) {
        if (covered[i]) continue;
        int x = i % cols, y = i / cols;
        output.push_back({{x, y}, data[i]});
        int left = std::max(0, x - w + 1), right = x + std::min(w, cols - x);
        int bottom = y + std::min(h, rows - y);
        for (int row = std::max(0, y - h + 1); row < bottom; ++row)
            std::fill_n(covered.data() + row * cols + left, right - left, uint8_t(1));
    }
    return output;
}

void bind_vision(py::module_& m) {
    m.def("count_color", &count_color);
    m.def("filter_matches", &filter_matches);
    // Consume OpenCV's fresh float map without allocating nan_to_num masks.
    // A strict comparison preserves minMaxLoc's first maximum on ties.
    m.def("best_match", [](const py::array_t<float, py::array::c_style>& scores, double threshold) {
        if (scores.ndim() != 2 || scores.size() > INT_MAX)
            throw py::value_error("Expected a two-dimensional score map");
        const auto* values = scores.data();
        int count = int(scores.size()), width = int(scores.shape(1));
        py::gil_scoped_release release;
        float best = -std::numeric_limits<float>::infinity();
        int index = -1;
        for (int i = 0; i < count; ++i) {
            const float score = std::isfinite(values[i]) ? values[i] : 0.f;
            if (score > best) {
                index = i;
                best = score;
            }
        }
        std::vector<Match> result;
        if (index >= 0 && best >= threshold)
            result.push_back({{index % width, index / width}, best});
        return result;
    });
}
