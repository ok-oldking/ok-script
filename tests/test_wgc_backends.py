"""Backend selection and optional Windows GPU parity checks."""
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest

from ok.capture.windows.python_wgc import PythonHDRSession, PythonWGCSession
from ok.device.capture_methods.windows_graphics import WGC_REQUEST_BORDERLESS, WindowsGraphicsCaptureMethod
from ok.device.capture_methods.windows_graphics_hdr import WindowsGraphicsCaptureHDRMethod
from ok.feature.Box import Box


def window():
    return SimpleNamespace(hwnd=123, exists=True, capture_target_signature=(123, 1),
                           app_exit_event=threading.Event(), width=29, height=19)


def test_auto_without_native_uses_python(monkeypatch):
    monkeypatch.setitem(sys.modules, 'ok_script_native', None)
    with patch.object(WindowsGraphicsCaptureMethod, 'get_capture_hwnd', return_value=123), \
            patch.object(PythonWGCSession, 'start') as start:
        method = WindowsGraphicsCaptureMethod(window(), backend='auto')
        assert type(method.session) is PythonWGCSession
        start.assert_called_once_with(123, False, WGC_REQUEST_BORDERLESS)
        method.close()


def test_auto_falls_back_on_start_error_but_native_does_not(monkeypatch):
    native = Mock()
    native.WGCSession.return_value.start.side_effect = RuntimeError("unsupported device")
    monkeypatch.setitem(sys.modules, 'ok_script_native', native)
    with patch.object(WindowsGraphicsCaptureMethod, 'get_capture_hwnd', return_value=123), \
            patch.object(PythonHDRSession, 'start') as start:
        method = WindowsGraphicsCaptureHDRMethod(window(), backend='auto')
        assert type(method.session) is PythonHDRSession
        native.WGCSession.return_value.start.assert_called_once_with(123, False, WGC_REQUEST_BORDERLESS, True)
        method.close()
        forced = WindowsGraphicsCaptureHDRMethod(window(), backend='native')
        assert not forced.connected()
        start.assert_called_once()


def test_native_crop_reopen_and_close(monkeypatch):
    native = Mock()
    first = Mock(closed=False, stale=False, frame_size=(33, 25))
    second = Mock(closed=False, stale=False, frame_size=None)
    native.WGCSession.side_effect = [first, second]
    monkeypatch.setitem(sys.modules, 'ok_script_native', native)
    monkeypatch.setenv('OK_WGC_BACKEND', 'native')
    target = window()
    with patch.object(WindowsGraphicsCaptureMethod, 'get_capture_hwnd', return_value=123):
        method = WindowsGraphicsCaptureMethod(target)
        source = np.arange(25 * 33 * 3, dtype=np.uint8).reshape(25, 33, 3)
        first.set_crop.assert_called_once_with(2, 4, 29, 19)
        first.wait.return_value = source[4:23, 2:31].copy()
        np.testing.assert_array_equal(method.get_frame(), source[4:23, 2:31])
        first.request.assert_called_once()
        target.capture_target_signature = (123, 2)
        assert method.start_or_stop()
        first.close.assert_called_once()
        assert method.session is second
        second.set_crop.assert_not_called()
        second.wait.return_value = source
        np.testing.assert_array_equal(method.get_frame(), source[4:23, 2:31])
        method.close()
        method.close()
        second.close.assert_called_once()
        assert not method.connected()


def test_custom_crop_and_odd_border_keep_full_frame():
    from ok.device.capture_methods.browser import BrowserWGC
    session = Mock(frame_size=(33, 25))
    browser = object.__new__(BrowserWGC)
    browser._hwnd_window = window()
    browser._configure_native_crop(session)
    session.set_crop.assert_not_called()
    method = object.__new__(WindowsGraphicsCaptureMethod)
    method._hwnd_window = window()
    session.frame_size = (32, 25)
    method._configure_native_crop(session)
    session.set_crop.assert_not_called()


def test_timed_wait_pairs_the_final_image_and_leaves_legacy_sessions_usable(monkeypatch):
    session = Mock(closed=False, stale=False, frame_size=None)
    source = np.ones((25, 33, 3), np.uint8)
    roi = source[2:6, 4:11]
    session.wait_with_timestamp.side_effect = [(None, None), (source, 150), (roi, 250)]
    with patch.object(WindowsGraphicsCaptureMethod, 'get_capture_hwnd', return_value=123), \
            patch.object(WindowsGraphicsCaptureMethod, '_open_session', return_value=session):
        method = WindowsGraphicsCaptureMethod(window())
        seen = []
        method.on_frame_timestamp = lambda frame, ticks: seen.append((frame, ticks))
        with patch('ok.device.capture_methods.windows_graphics.composite_hwnds',
                   side_effect=lambda image, *_: image.copy()):
            full = method.get_frame()
        assert full.shape == (19, 29, 3) and not np.shares_memory(full, source)
        assert method.get_region(Box(4, 2, 7, 4), (29, 19)) is roi
        assert [ticks for _, ticks in seen] == [150, 250]
        assert seen[0][0] is full and seen[1][0] is roi
        del session.wait_with_timestamp
        session.wait.return_value = source
        assert method.get_frame() is not None and len(seen) == 2
        method.close()

    monkeypatch.setitem(sys.modules, 'ok_script_native', SimpleNamespace(WGCSession=object))
    assert not WindowsGraphicsCaptureMethod.supports_native_timestamps()


@pytest.mark.parametrize("ticks", [None, 150], ids=["missing-metadata", "raising-callback"])
def test_timestamp_failures_keep_pixels(ticks):
    session = Mock(closed=False, stale=False, frame_size=None)
    pixels = np.ones((19, 29, 3), np.uint8)
    session.wait_with_timestamp.return_value = (pixels, ticks)
    with patch.object(WindowsGraphicsCaptureMethod, 'get_capture_hwnd', return_value=123), \
            patch.object(WindowsGraphicsCaptureMethod, '_open_session', return_value=session):
        method = WindowsGraphicsCaptureMethod(window())
        method.on_frame_timestamp = Mock(side_effect=ValueError("observer failed"))
        try:
            with patch('ok.device.capture_methods.windows_graphics.logger.exception') as log:
                np.testing.assert_array_equal(method.get_frame(), pixels)
            if ticks is None:
                method.on_frame_timestamp.assert_not_called()
                log.assert_not_called()
            else:
                method.on_frame_timestamp.assert_called_once()
                log.assert_called_once()
        finally:
            method.close()


def test_native_timestamp_read_failure_preserves_pixels():
    native = pytest.importorskip('ok_script_native')
    if not hasattr(native, '_frame_with_failed_timestamp'):
        pytest.skip("Requires native WGC timestamp failure probe")
    image, ticks = native._frame_with_failed_timestamp()
    assert ticks is None
    np.testing.assert_array_equal(image, [[[17, 42, 93]]])


def test_native_cancel_interrupts_wait():
    session = pytest.importorskip('ok_script_native').WGCSession()
    session.request()
    result = []
    worker = threading.Thread(target=lambda: result.append(session.wait(3)))
    worker.start()
    session.cancel()
    worker.join(1)
    assert result == [None]
    if hasattr(session, 'wait_with_timestamp'):
        assert session.wait_with_timestamp(0) == (None, None)
    session.close()
    session.close()
    assert session.closed


@pytest.mark.parametrize("already_closed", [True, False])
def test_native_failure_retires_session_and_recovers_on_next_request(already_closed):
    failed = Mock(closed=False, stale=False, frame_size=None, failure="")
    healthy = Mock(closed=False, stale=False, frame_size=None, failure="")
    pixels = np.ones((19, 29, 3), np.uint8)
    healthy.wait.return_value = pixels
    reason = "GPU readback timed out after 250 ms (device removed 0x887a0005)"

    def fail(_timeout):
        failed.closed = True
        failed.failure = reason
        raise RuntimeError(reason)

    failed.wait.side_effect = fail
    with patch.object(WindowsGraphicsCaptureMethod, 'get_capture_hwnd', return_value=123), \
            patch.object(WindowsGraphicsCaptureMethod, '_open_session', side_effect=[failed, healthy]) as open_session, \
            patch('ok.device.capture_methods.windows_graphics.logger.warning') as warn:
        method = WindowsGraphicsCaptureMethod(window(), backend='native')
        if already_closed:
            failed.closed = True
            failed.failure = reason
            assert not method.connected()
        else:
            assert method.get_frame() is None
        assert method.session is None and method._gpu_failures == 1
        assert reason in warn.call_args.args[0]
        failed.cancel.assert_called_once()
        failed.close.assert_called_once()
        assert not method.connected()
        assert method.get_frame() is None
        assert open_session.call_count == 1
        method._gpu_retry_at = time.monotonic() - .1
        assert method.connected()
        np.testing.assert_array_equal(method.get_frame(), pixels)
        assert method._gpu_failures == 0 and open_session.call_count == 2
        method.close()
        assert not method.connected()


def test_explicit_close_cancels_scheduled_gpu_recovery():
    failed = Mock(closed=True, stale=False, frame_size=None, failure='device reset')
    with patch.object(WindowsGraphicsCaptureMethod, 'get_capture_hwnd', return_value=123), \
            patch.object(WindowsGraphicsCaptureMethod, '_open_session', return_value=failed) as open_session:
        method = WindowsGraphicsCaptureMethod(window(), backend='native')
        assert not method.connected()
        assert method._gpu_retry_at > 0
        method.close()
        assert not method.connected()
        assert method._gpu_retry_at == 0
        open_session.assert_called_once()


def test_native_stall_warning_is_rate_limited_and_keeps_session():
    session = Mock(closed=False, stale=False, frame_size=None, failure="")
    session.wait.return_value = np.ones((19, 29, 3), np.uint8)
    session.take_slow_read.return_value = 90
    with patch.object(WindowsGraphicsCaptureMethod, 'get_capture_hwnd', return_value=123), \
            patch.object(WindowsGraphicsCaptureMethod, '_open_session', return_value=session), \
            patch('ok.device.capture_methods.windows_graphics.logger.warning') as warn:
        method = WindowsGraphicsCaptureMethod(window(), backend='native')
        for _ in range(2):
            assert method.get_frame() is not None
        warn.assert_called_once()
        assert '90 ms' in warn.call_args.args[0]
        session.close.assert_not_called()
        session.wait.side_effect = RuntimeError("unrelated failure")
        with pytest.raises(RuntimeError, match="unrelated failure"):
            method.do_get_frame()
        method.close()


@pytest.mark.skipif(not os.getenv("OK_WGC_TEST_HWND"), reason="Requires a live, updating window")
def test_live_timestamp_belongs_to_consumed_frame():
    native = pytest.importorskip('ok_script_native')
    session = native.WGCSession()
    if not hasattr(session, "wait_with_timestamp"):
        pytest.skip("Requires native WGC timestamp support")
    try:
        session.start(int(os.environ["OK_WGC_TEST_HWND"], 0), False, WGC_REQUEST_BORDERLESS, False)
        previous = 0
        for _ in range(3):
            session.request()
            image, ticks = session.wait_with_timestamp(2)
            assert isinstance(image, np.ndarray)
            assert ticks > previous
            assert abs(time.perf_counter() - ticks / 10_000_000) < 2
            previous = ticks
            assert session.wait_with_timestamp(0) == (None, None)
        width, height = session.frame_size
        session.request_region(width, height, 1, 1, 63, 45)
        region, ticks = session.wait_with_timestamp(2)
        assert region.shape == (45, 63, 3) and ticks > previous
        session.request_recognition(width, height, [(0, 0, 8, 8, 0, 0xFFFFFF)], [])
        answers, ticks = session.wait_with_timestamp(2)
        assert len(answers) == 1
        assert ticks is None
        session.request()
        session.cancel()
        assert session.wait_with_timestamp(0) == (None, None)
    finally:
        session.close()


@pytest.mark.skipif(not os.getenv("OK_WGC_TEST_HWND"), reason="Requires a live, updating window")
def test_live_cancel_never_delivers_full_frame_to_region_request():
    native = pytest.importorskip('ok_script_native')
    session = native.WGCSession()
    if not hasattr(session, "take_slow_read"):
        pytest.skip("Requires native WGC 0.5.1")
    try:
        session.start(int(os.environ["OK_WGC_TEST_HWND"], 0), False, WGC_REQUEST_BORDERLESS, False)
        width, height = session.frame_size
        for i in range(24):
            session.request()
            # Vary cancellation timing across arrival, copy and readback.
            time.sleep((i % 8) * .002)
            session.cancel()
            session.request_region(width, height, 1, 1, 63, 45)
            assert session.wait(2).shape == (45, 63, 3)
        assert not session.failure
        assert session.stats()['readback_timeouts'] == 0
    finally:
        session.close()


@pytest.mark.parametrize('width', [1, 31, 64, 129])
@pytest.mark.parametrize('hdr', [False, True])
def test_shader_matches_python_on_padded_and_aligned_rows(width, hdr):
    native = pytest.importorskip('ok_script_native')
    rng = np.random.default_rng(49)
    shape = (23, width, 4)
    if hdr:
        source = rng.uniform(-1, 6, size=shape).astype(np.float16)
        source[0, 0] = (np.inf, np.nan, -np.inf, 1)
        session = PythonHDRSession()
    else:
        source = rng.integers(0, 256, size=shape, dtype=np.uint8)
        session = PythonWGCSession()
    session.last_size = SimpleNamespace(Height=shape[0], Width=width)
    mapped = SimpleNamespace(pData=source.ctypes.data, RowPitch=source.strides[0])
    expected = session.read_mapped_frame(mapped)[:, :, :3]
    actual = native._convert(source)
    source.fill(0)
    assert actual.flags.c_contiguous and actual.flags.writeable
    assert actual.dtype == np.uint8
    np.testing.assert_allclose(actual, expected, atol=1 if hdr else 0, rtol=0)


@pytest.mark.parametrize('hdr', [False, True])
@pytest.mark.parametrize('crop', [(3, 7, 27, 19), (1, 1, 32, 16), (36, 30, 1, 1)])
def test_gpu_crop_matches_full_frame_slice(hdr, crop):
    native = pytest.importorskip('ok_script_native')
    rng = np.random.default_rng(19)
    source = rng.integers(0, 256, (31, 37, 4), dtype=np.uint8)
    if hdr:
        source = source.astype(np.float16) / 64
    x, y, w, h = crop
    expected = native._convert(source)[y:y + h, x:x + w]
    actual = native._convert(source, *crop)
    assert actual.flags.c_contiguous
    np.testing.assert_array_equal(actual, expected)


def test_invalid_gpu_crop_is_rejected():
    native = pytest.importorskip('ok_script_native')
    source = np.zeros((10, 20, 4), dtype=np.uint8)
    with pytest.raises(ValueError, match="Invalid crop"):
        native._convert(source, 5, 0, 16, 10)


@pytest.mark.skipif(not os.getenv("OK_WGC_TEST_HWND"), reason="Requires a live, updating window")
def test_live_native_pool_respects_retained_slices():
    native = pytest.importorskip('ok_script_native')
    session = native.WGCSession()

    def capture():
        session.request()
        frame = session.wait(2)
        assert frame is not None
        assert frame.shape == (45, 63, 3)
        assert frame.flags.c_contiguous
        return frame

    try:
        session.start(int(os.environ["OK_WGC_TEST_HWND"], 0), False, WGC_REQUEST_BORDERLESS, False)
        session.set_crop(7, 3, 63, 45)
        # Retain only slices and force allocations beyond the pool capacity.
        slices = [capture()[::2, 1::2] for _ in range(5)]
        for index, view in enumerate(slices):
            view.fill(index + 1)
        for index, view in enumerate(slices):
            assert np.all(view == index + 1)
        del view
        assert session.stats()['buffer_allocations'] == 5
        retained = slices[0]
        del slices
        for _ in range(20):
            capture()
        stats = session.stats()
        assert stats['buffer_allocations'] == 5
        assert stats['shader_views'] == 1
        assert stats['readback_bytes'] == 64 * 45 * 3
    finally:
        session.close()
    assert np.all(retained == 1)
