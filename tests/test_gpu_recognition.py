import os
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest

from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
from ok.device.capture_methods.windows_graphics_hdr import WindowsGraphicsCaptureHDRMethod
from ok.feature.Box import Box
from ok.task.task import ExecutorOperation


def test_task_gpu_request_checks_cancellation_and_keeps_cached_frame():
    frame = object()
    capture = Mock()
    executor = SimpleNamespace(method=capture, frame=frame, check_enabled=Mock())
    task = ExecutorOperation.__new__(ExecutorOperation)
    task._executor = executor
    colors = [(Box(2, 3, 4, 5), {k: (0, 255) for k in 'bgr'})]
    assert task.recognize_gpu(colors=colors, timeout=.5) is capture.recognize_gpu.return_value
    capture.recognize_gpu.assert_called_once_with(colors=colors, templates=(), timeout=.5)
    assert executor.frame is frame
    executor.check_enabled.side_effect = RuntimeError('cancelled')
    with pytest.raises(RuntimeError, match='cancelled'):
        task.recognize_gpu(colors=colors)
    capture.recognize_gpu.assert_called_once()
    executor.method = object()
    with pytest.raises(NotImplementedError):
        task.recognize_gpu(colors=colors)


@pytest.mark.parametrize("hdr", [False, True])
def test_gpu_recognition_matches_exhaustive_search(hdr):
    native = pytest.importorskip('ok_script_native')
    rng = np.random.default_rng(518)
    image = rng.integers(0, 256, (240, 330, 4), dtype=np.uint8)
    if hdr:
        image = image.astype(np.float16) / 64
    crop = (3, 1, 323, 229)
    bgr = native._convert(image, *crop)
    exact = bgr[180:191, 216:233]
    noisy = bgr[12:15, 15:21].copy()
    noisy[0, 0, 0] ^= 3
    colors = [(0, 0, 323, 229, 0, 0xffffff), (2, 1, 321, 228, 0x302010, 0xe0c0b0)]
    templates = [((0, 0, 323, 229), exact), ((4, 5, 31, 27), noisy)]
    answers = native._convert(image, *crop, colors=colors, templates=templates)
    area = bgr[1:, 2:]
    assert answers[0][0] == bgr.shape[0] * bgr.shape[1]
    assert answers[1][0] == np.count_nonzero(np.all((area >= [16, 32, 48]) & (area <= [176, 192, 224]), axis=2))
    assert answers[2] == [0, 180 * (323 - 17 + 1) + 216]
    scores = []
    for y in range(5, 5 + 27 - 3 + 1):
        for x in range(4, 4 + 31 - 6 + 1):
            diff = bgr[y:y + 3, x:x + 6].astype(np.int32) - noisy
            scores.append(np.sum(diff ** 2))
    assert answers[3] == [min(scores), np.argmin(scores)]


def test_gpu_ties_and_uint32_range():
    native = pytest.importorskip('ok_script_native')
    frame = np.zeros((132, 131, 4), np.uint8)
    white = np.full((128, 128, 3), 255, np.uint8)
    result = native._convert(frame, templates=[((0, 0, 131, 132), white)])
    assert result == [[128 * 128 * 3 * 255 ** 2, 0]]


def test_gpu_limits_and_invalid_requests():
    session = pytest.importorskip('ok_script_native').WGCSession()
    with pytest.raises(ValueError):
        session.request_recognition(20, 20, [], [])
    with pytest.raises(ValueError):
        session.request_recognition(20, 20, [(1, 1, 20, 20, 0, 1)], [])
    with pytest.raises(ValueError):
        session.request_recognition(20, 20, [], [((0, 0, 1, 1), np.zeros((2, 2, 3), np.uint8))])
    with pytest.raises(ValueError):
        session.request_recognition(1920, 1080, [], [((0, 0, 1920, 1080), np.zeros((32, 32, 3), np.uint8))])
    session.close()


def test_recognition_coordinates_cancellation_and_unsupported_backend():
    window = SimpleNamespace(hwnd=123, width=40, height=30, exists=True, app_exit_event=threading.Event())
    session = Mock(closed=False)
    session.wait.return_value = [[20, 0], [12, 10]]
    with patch.object(WindowsGraphicsCaptureMethod, 'start_or_stop', return_value=True):
        capture = WindowsGraphicsCaptureMethod(window)
        capture.session = session
        box = Box(4, 5, 10, 8)
        template = np.ones((2, 2, 3), np.uint8)
        queries = dict(colors=[(box, {k: (1, 2) for k in 'bgr'})], templates=[(box, template)])
        ratios, matches = capture.recognize_gpu(**queries)
        assert ratios == [.25]
        assert (matches[0].x, matches[0].y) == (5, 6)
        assert matches[0].confidence == pytest.approx(254 / 255)
        session.cancel.assert_called_once()
        # No queries never reaches the session, which would return full pixels.
        assert capture.recognize_gpu() == ([], [])
        session.request_recognition.assert_called_once()
        assert capture.recognize_gpu(**queries, timeout=0) is None
        assert session.cancel.call_count == 2
        window.hwnds = [1, 2]
        with pytest.raises(NotImplementedError):
            capture.recognize_gpu(**queries)
        window.hwnds = []
        capture.session = Mock(spec=[])
        with pytest.raises(NotImplementedError):
            capture.recognize_gpu(**queries)


@pytest.mark.skipif(not os.getenv("OK_WGC_TEST_HWND"), reason="Requires a live, updating window")
@pytest.mark.parametrize('capture_type', [WindowsGraphicsCaptureMethod, WindowsGraphicsCaptureHDRMethod])
def test_live_gpu_then_full_frame(capture_type):
    from benchmarks.wgc import enable_physical_pixels
    import win32gui
    import ctypes
    previous = ctypes.windll.user32.GetThreadDpiAwarenessContext
    previous.restype = ctypes.c_void_p
    old = previous()
    enable_physical_pixels()
    try:
        hwnd = int(os.environ['OK_WGC_TEST_HWND'], 0)
        _, _, w, h = win32gui.GetClientRect(hwnd)
        window = SimpleNamespace(hwnd=hwnd, width=w, height=h, exists=True, capture_target_signature=hwnd,
                                 app_exit_event=threading.Event())
        method = capture_type(window, backend='native')
        try:
            ratios, matches = method.recognize_gpu(
                colors=[(Box(0, 0, w, h), {k: (0, 255) for k in 'bgr'})],
                templates=[(Box(0, 0, 30, 20), np.zeros((4, 6, 3), np.uint8))])
            assert ratios == [1.]
            assert 0 <= matches[0].x <= 24 and 0 <= matches[0].y <= 16
            assert method.session.stats()['readback_bytes'] == 16
            assert method.session.stats()['buffer_allocations'] == 0
            region = method.get_region(Box(1, 2, 17, 13), (w, h))
            assert region.shape == (13, 17, 3)
            assert method.session.stats()['readback_bytes'] == 20 * 13 * 3
            retained = region.copy()
            assert method.get_frame().shape == (h, w, 3)
            assert method.session.stats()['buffer_allocations'] == 2
            np.testing.assert_array_equal(region, retained)
        finally:
            method.close()
    finally:
        ctypes.windll.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(old))
