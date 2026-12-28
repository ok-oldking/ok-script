from unittest.mock import patch

import cv2
import numpy as np
import pytest

from ok import _native
from ok.feature.Box import Box
from ok.feature.FeatureSet import filter_and_sort_matches
from ok.util.color import calculate_color_percentage


@pytest.mark.parametrize("channels", [3, 4])
@pytest.mark.parametrize("width", [1, 4, 15, 16, 17, 32, 127])
def test_color_count_strides_and_bounds(channels, width):
    native = pytest.importorskip("ok_script_native")
    rng = np.random.default_rng(49)
    pixels = rng.integers(0, 256, (33, width + 3, channels), dtype=np.uint8)
    box = Box(1, 2, width, 30)
    pixels[2, 1, :3] = [1, 25, 0]
    pixels[3, 1, :3] = [201, 128, 255]
    region = pixels[2:32, 1:width+1, :3]
    for lo, hi in [((1, 25, 0), (201, 128, 255)), ((0, 0, 0), (255, 255, 255)),
                   ((200, 50, 20), (1, 2, 3)), ((1, 25, 0), (1, 25, 0))]:
        expected = cv2.countNonZero(cv2.inRange(region, lo, hi))
        assert native.count_color(region[::-1], lo, hi) == expected
        colors = dict(zip("bgr", zip(lo, hi)))
        assert calculate_color_percentage(pixels, colors, box) == expected / (width * 30)
        with patch.object(_native, "count_color", None):
            assert calculate_color_percentage(pixels, colors, box) == expected / (width * 30)


@pytest.mark.parametrize("w,h", [(1, 1), (2, 3), (8, 6), (100, 200)])
def test_nms_exact_order(w, h):
    native = pytest.importorskip("ok_script_native")
    scores = np.random.default_rng(37).integers(0, 6, (24, 31)).astype(np.float32) / 5
    scores[0, :3] = np.nan, np.inf, -np.inf
    for threshold in (0.0, 0.6, 1.0, 2.0):
        with patch.object(_native, "filter_matches", None):
            expected = filter_and_sort_matches(scores, threshold, w, h)
        assert native.filter_matches(scores, threshold, w, h) == expected
        assert filter_and_sort_matches(scores, threshold, w, h) == expected


def test_unsupported_image_layout_falls_back():
    frame = np.arange(300, dtype=np.uint8).reshape(10, 10, 3)[:, ::2]
    colors = {k: (0, 255) for k in 'bgr'}
    with patch.object(_native, "count_color", side_effect=AssertionError):
        assert calculate_color_percentage(frame, colors) == 1
        assert calculate_color_percentage(frame, colors, Box(-1, 0, 1, 1)) == 0
