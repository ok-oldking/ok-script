import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest

from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
from ok.feature.Box import Box
from ok.task.TaskExecutor import TaskExecutor
from ok.task.task import OCR


@pytest.mark.parametrize('hdr', [False, True])
def test_native_region_is_relative_to_client_and_handles_odd_pitch(hdr):
    native = pytest.importorskip('ok_script_native')
    source = np.random.default_rng(7).integers(0, 256, (70, 111, 4), np.uint8)
    if hdr:
        source = source.astype(np.float16) / 64
    client = (4, 7, 103, 59)
    full = native._convert(source, *client)
    for x, y, w, h in [(66, 40, 37, 19), (0, 0, 1, 1), (5, 6, 32, 16)]:
        actual = native._convert(source, *client, region=(x, y, w, h))
        np.testing.assert_array_equal(actual, full[y:y+h, x:x+w])
    session = native.WGCSession()
    with pytest.raises(ValueError):
        session.request_region(103, 59, 102, 0, 2, 5)
    with pytest.raises(ValueError):
        session.request_region(103, 59, 0, 0, 0, 5)


def test_region_session_resize_cancellation_and_fallback():
    window = SimpleNamespace(width=400, height=300, app_exit_event=threading.Event())
    with patch.object(WindowsGraphicsCaptureMethod, 'start_or_stop', return_value=True):
        method = WindowsGraphicsCaptureMethod(window)
        method.session = session = Mock(closed=False)
        box = Box(7, 8, 10, 20)
        session.wait.return_value = np.zeros((20, 10, 3), np.uint8)
        assert method.get_region(box, (400, 300)) is session.wait.return_value
        session.request_region.assert_called_once_with(400, 300, 7, 8, 10, 20)
        session.cancel.assert_called_once()
        assert method._size == (0, 0)
        session.wait.return_value = []
        assert method.get_region(box, (400, 300)) is NotImplemented
        assert method.get_region(box, (400, 300), timeout=0) is None
        assert session.cancel.call_count == 3
        assert method.get_region(box, (401, 300)) is NotImplemented
        assert method.get_region(Box(395, 0, 10, 10), (400, 300)) is NotImplemented
        window.hwnds = [1, 2]
        assert method.region_size is None
        window.hwnds = []
        method.session = SimpleNamespace()
        assert method.get_region(box, (400, 300)) is NotImplemented


@pytest.fixture
def task():
    operation = OCR.__new__(OCR)
    operation.ocr_default_threshold = 0.2
    operation.log_debug = False
    method = Mock(region_size=(400, 300))
    engine = Mock()
    engine.ocr.return_value = [[([[2, 4], [8, 4], [8, 10], [2, 10]], ('test', 0.9))]]
    operation._executor = SimpleNamespace(
        method=method, check_enabled=Mock(), can_capture=lambda: True,
        frame=np.zeros((300, 400, 3), np.uint8), blocked_by_pause=lambda: False,
        config={'ocr': {'default': {'lib': 'onnxocr'}}}, ocr_lib=lambda _: engine,
        ocr_po_translation=None, text_fix={})
    with patch('ok.task.task.communicate'):
        yield operation, method, engine.ocr


def test_fresh_ocr_preserves_cache_scale_and_absolute_coordinates(task):
    op, method, read = task
    cached = op.executor.frame
    method.get_region.return_value = np.full((60, 100, 3), 42, np.uint8)
    boxes = op.ocr(x=.25, y=.2, width=.25, height=.2, target_height=150, fresh_region=True)
    op.executor.check_enabled.assert_called_once()
    method.get_frame.assert_not_called()
    box, size = method.get_region.call_args.args
    assert size == (400, 300)
    assert (box.x, box.y, box.width, box.height) == (100, 60, 100, 60)
    image = read.call_args.args[0]
    assert image.shape == (30, 50, 3) and image.min() == 42
    assert (boxes[0].x, boxes[0].y, boxes[0].width, boxes[0].height) == (104, 68, 12, 12)
    assert op.executor.frame is cached and not cached.any()


def test_fallback_uses_actual_dimensions_and_timeout_does_not_recapture(task):
    op, method, read = task
    method.get_region.return_value = NotImplemented
    method.get_frame.return_value = np.ones((600, 800, 3), np.uint8)
    boxes = op.ocr(x=.25, y=.2, width=.25, height=.2, fresh_region=True)
    assert read.call_args.args[0].shape == (120, 200, 3)
    assert (boxes[0].x, boxes[0].y) == (202, 124)
    method.get_region.return_value = None
    assert op.ocr(box=Box(4, 5, 20, 20), fresh_region=True) == []
    method.get_frame.assert_called_once()
    # Waits briefly for another capture's request instead of failing at once.
    assert method.get_frame.call_args.kwargs['busy_wait'] > 0
    read.assert_called_once()


def test_cached_and_explicit_frames_are_never_recaptured(task):
    op, method, read = task
    box = Box(10, 20, 50, 40)
    op.ocr(box=box)
    assert np.shares_memory(read.call_args.args[0], op.executor.frame)
    frame = np.ones_like(op.executor.frame)
    op.ocr(box=box, frame=frame, fresh_region=True)
    assert np.shares_memory(read.call_args.args[0], frame)
    method.get_frame.assert_not_called()
    method.get_region.assert_not_called()


def test_wait_ocr_skips_preliminary_capture_and_resolves_named_box_from_size(task):
    op, method, read = task
    executor = op.executor
    executor.wait_condition = TaskExecutor.wait_condition.__get__(executor)
    executor.exit_event = threading.Event()
    executor.next_frame = Mock()
    executor.reset_scene = Mock()
    executor.feature_set = Mock()
    executor.feature_set.get_box_for_size.return_value = Box(50, 60, 100, 20)
    method.get_region.return_value = np.ones((20, 100, 3), np.uint8)
    read.side_effect = [[[]], read.return_value]
    boxes = op.wait_ocr(box='timer', time_out=2, settle_time=0, fresh_region=True)
    assert (boxes[0].x, boxes[0].y) == (52, 64)
    executor.feature_set.get_box_for_size.assert_called_with(400, 300, 'timer')
    executor.next_frame.assert_not_called()
    method.get_frame.assert_not_called()
    assert method.get_region.call_count == 2


def test_fresh_region_checks_task_state_and_handles_no_capture(task):
    op, method, read = task
    op.executor.can_capture = lambda: False
    assert op.ocr(box=Box(10, 20, 50, 40), fresh_region=True) == []
    op.executor.check_enabled.side_effect = RuntimeError('cancelled')
    with pytest.raises(RuntimeError, match='cancelled'):
        op.ocr(box=Box(10, 20, 50, 40), fresh_region=True)
    method.get_region.assert_not_called()
    method.get_frame.assert_not_called()
    read.assert_not_called()


def test_recognition_only_uses_original_region_after_resizing(task):
    op, method, read = task
    method.get_region.return_value = np.full((40, 100, 3), 128, np.uint8)
    read.return_value = [[(' 24 ', .97)]]
    area = Box(20, 60, 100, 40)
    result = op.ocr(box=area, det=False, fresh_region=True, target_height=150,
                    use_grayscale=True, match='24')
    assert read.call_args.kwargs == {'det': False, 'cls': False}
    assert read.call_args.args[0][0].shape == (20, 50, 3)
    assert len(result) == 1
    assert (result[0].name, result[0].confidence) == ('24', .97)
    assert (result[0].x, result[0].y, result[0].width, result[0].height) == (20, 60, 100, 40)
    method.get_frame.assert_not_called()


def test_batch_uses_one_frame_and_preserves_missing_slots_and_order(task):
    op, method, read = task
    op.executor.feature_set = Mock()
    op.executor.feature_set.get_box_for_size.return_value = Box(3, 4, 14, 10)
    op.executor.text_fix = {'l0': '10'}
    regions = [Box(25, 110, 48, 18), Box(40, 25, 60, 15), 'timer', Box(0, 0, 24, 12)]
    read.return_value = [[('l0', .95), ('other', .95), ('10', .2), ('  ', .99)]]
    image = np.ones((160, 230, 3), np.uint8)
    results = op.ocr_batch(regions, match='10', threshold=.5, frame=image)
    assert results[0].name == '10' and results[0].y == 110
    assert results[1:] == [None, None, None]
    read.assert_called_once()
    crops = read.call_args.args[0]
    assert [crop.shape[1] for crop in crops] == [48, 60, 14, 24]
    assert all(np.shares_memory(crop, image) for crop in crops)
    op.executor.feature_set.get_box_for_size.assert_called_once_with(230, 160, 'timer')
    method.get_frame.assert_not_called()


def test_batch_checks_regions_frames_and_backend(task):
    op, method, read = task
    assert op.ocr_batch([]) == []
    with pytest.raises(ValueError, match='outside'):
        op.ocr_batch([Box(-5, 0, 10, 10)])
    op.executor.config['ocr']['default']['lib'] = 'rapidocr'
    with pytest.raises(ValueError, match='OnnxOCR'):
        op.ocr_batch([Box(10, 10, 15, 12)])
    op.executor.frame = None
    assert op.ocr_batch([Box(10, 10, 15, 12)]) == [None]
    read.assert_not_called()
