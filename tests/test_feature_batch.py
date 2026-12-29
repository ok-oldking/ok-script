from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
import pytest

from ok import _native
from ok.feature.Feature import Feature
from ok.feature.FeatureSet import FeatureSet
from ok.feature.Box import Box, sort_boxes
from ok.task.task import FindFeature


def scene():
    frame = np.random.default_rng(17).integers(0, 256, (240, 320, 3), dtype=np.uint8)
    features = FeatureSet(False, '', .1, .1)
    features.width, features.height = 320, 240
    for name, x, y in [('a', 34, 26), ('b', 142, 88), ('c', 216, 170)]:
        features.feature_dict[name] = Feature(frame[y:y+24, x:x+30].copy(), x, y)
    return frame, features


def describe(boxes):
    return [(b.name, b.x, b.y, b.width, b.height, float(b.confidence)) for b in boxes]


@pytest.fixture
def fresh_task():
    frame, features = scene()
    method = Mock(region_size=(320, 240))
    method.get_frame.return_value = frame
    method.get_region.side_effect = lambda r, size: frame[r.y:r.y + r.height, r.x:r.x + r.width]
    op = FindFeature.__new__(FindFeature)
    op._executor = SimpleNamespace(method=method, feature_set=features, check_enabled=Mock(),
                                   can_capture=lambda: True, frame=np.zeros_like(frame))
    return op, method, frame


@pytest.mark.parametrize('options', [
    {}, dict(use_gray_scale=True, target_height=120),
    dict(box=Box(-10, 8, 310, 205)), dict(x=.05, y=.05, to_x=.95, to_y=.95),
    dict(horizontal_variance=.02, vertical_variance=.04, canny_lower=50, canny_higher=100, threshold=.5)])
def test_fresh_templates_share_one_capture_and_keep_absolute_results(fresh_task, options):
    op, method, frame = fresh_task
    names = ['a', 'c', 'b']
    expected = op.find_feature(names, frame=frame, fresh_region=True, limit=1, **options)
    method.get_region.assert_not_called()
    assert len(expected) == 3
    result = op.find_feature(names, fresh_region=True, limit=1, **options)
    assert describe(result) == describe(expected)
    method.get_region.assert_called_once()
    method.get_frame.assert_not_called()
    assert not op.executor.frame.any() and op.executor.feature_set.height == 240


def test_fresh_feature_wait_click_uses_named_region_without_full_refresh(fresh_task):
    op, method, _ = fresh_task
    op.executor.feature_set.box_dict['area'] = Box(100, 50, 100, 120)
    op.wait_until = Mock(side_effect=lambda condition, **kw: condition())
    op.click_box = Mock()
    assert op.wait_click_feature('b', box='area', fresh_region=True)
    assert op.wait_until.call_args.kwargs['refresh_frame'] is False
    area, size = method.get_region.call_args.args
    assert (area.x, area.y, area.width, area.height, size) == (100, 50, 100, 120, (320, 240))
    hit = op.click_box.call_args.args[0]
    assert (hit.x, hit.y) == (142, 88)
    method.get_frame.assert_not_called()


def test_wait_feature_uses_one_read_per_attempt_and_preserves_legacy_overrides(fresh_task):
    op, method, frame = fresh_task
    op.wait_until = Mock(side_effect=lambda condition, **kw: condition())
    assert op.wait_feature('a', fresh_region=True).x == 34
    assert op.wait_until.call_args.kwargs['refresh_frame'] is False
    method.get_region.assert_called_once()
    method.get_frame.assert_not_called()
    op.executor.frame = frame
    op.find_one = Mock(wraps=op.find_one)
    assert op.wait_feature('a').x == 34
    assert 'fresh_region' not in op.find_one.call_args.kwargs
    assert 'refresh_frame' not in op.wait_until.call_args.kwargs


def test_fresh_template_fallback_cancellation_and_cached_default(fresh_task):
    op, method, frame = fresh_task
    assert not op.find_one('a')
    method.get_region.assert_not_called()
    method.get_region.side_effect = [None, NotImplemented]
    assert op.find_one('a', fresh_region=True) is None
    method.get_frame.assert_not_called()
    assert op.find_one('a', fresh_region=True).x == 34
    method.get_frame.assert_called_once()
    method.region_size = None
    assert op.find_one(template=frame[26:50, 34:64], fresh_region=True).y == 26
    assert method.get_frame.call_count == 2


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
