from unittest.mock import patch

import cv2
import numpy as np
import pytest

from ok import _native
from ok.feature.Feature import Feature
from ok.feature.FeatureSet import FeatureSet
from ok.feature.Box import Box, sort_boxes


def scene():
    frame = np.random.default_rng(17).integers(0, 256, (240, 320, 3), dtype=np.uint8)
    features = FeatureSet(False, '', .1, .1)
    features.width, features.height = 320, 240
    for name, x, y in [('a', 34, 26), ('b', 142, 88), ('c', 216, 170)]:
        features.feature_dict[name] = Feature(frame[y:y+24, x:x+30].copy(), x, y)
    return frame, features


def describe(boxes):
    return [(b.name, b.x, b.y, b.width, b.height, float(b.confidence)) for b in boxes]


@pytest.mark.parametrize('options', [
    dict(limit=1), dict(use_gray_scale=True), dict(canny_lower=100, canny_higher=200, threshold=.6),
    dict(use_gray_scale=True, target_height=120, limit=1),
    dict(match_method=cv2.TM_CCORR_NORMED, limit=2),
    dict(limit=1, threshold=0.9, box=Box(8, 6, 300, 220))])
def test_batch_matches_sequential_calls(options):
    frame, features = scene()
    names = ['c', 'a', 'b', 'a']
    if 'box' not in options:
        options.update(x=0, y=0, to_x=1, to_y=1)
    with patch.object(_native, "filter_matches", None), patch.object(_native, "best_match", None):
        expected = sort_boxes([b for name in names for b in features.find_one_feature(frame, name, **options)])
    assert expected
    actual = features.find_feature(frame, names, **options)
    assert describe(actual) == describe(expected)


def test_shared_preprocessing_lasts_one_call():
    frame, features = scene()
    options = dict(box=Box(0, 0, 320, 240), use_gray_scale=True, limit=1)
    with patch.object(cv2, 'cvtColor', wraps=cv2.cvtColor) as convert:
        boxes = features.find_feature(frame, ['a', 'b', 'c'], **options)
        assert len(boxes) == 3
        assert convert.call_count == 4
        assert not features.find_feature(np.zeros_like(frame), ['a', 'b', 'c'], **options)
        assert convert.call_count == 5


def test_separate_regions_and_callback_order():
    frame, features = scene()
    names = ['b', 'a', 'c']
    normal = features.find_feature(frame, names, limit=1, use_gray_scale=True)
    calls = []
    def processor(region):
        calls.append(region.copy())
        return region
    actual = features.find_feature(frame, names, limit=1, use_gray_scale=True, frame_processor=processor)
    assert len(calls) == 3
    assert describe(normal) == describe(actual)
    assert [(b.name, b.x, b.y) for b in actual] == [('a', 34, 26), ('b', 142, 88), ('c', 216, 170)]


def test_best_score_sanitizes_nonfinite_and_keeps_first_maximum():
    native = pytest.importorskip('ok_script_native')
    scores = np.array([[np.inf, np.nan, -1], [.5, .5, -np.inf]], dtype=np.float32)
    assert native.best_match(scores, .5) == [((0, 1), .5)]
    assert native.best_match(scores, .6) == []
    assert native.best_match(scores[:1], 0) == [((0, 0), 0)]
