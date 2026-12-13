"""Backend selection and optional Windows GPU parity checks."""
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest

from ok.capture.windows.python_wgc import PythonHDRSession, PythonWGCSession
from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
from ok.device.capture_methods.windows_graphics_hdr import WindowsGraphicsCaptureHDRMethod


def window():
    return SimpleNamespace(hwnd=123, exists=True, capture_target_signature=(123, 1),
                           app_exit_event=threading.Event(), width=29, height=19)


def test_auto_without_native_uses_python(monkeypatch):
    monkeypatch.setitem(sys.modules, 'ok_script_native', None)
    with patch.object(WindowsGraphicsCaptureMethod, 'get_capture_hwnd', return_value=123), \
            patch.object(PythonWGCSession, 'start') as start:
        method = WindowsGraphicsCaptureMethod(window(), backend='auto')
        assert type(method.session) is PythonWGCSession
        start.assert_called_once()
        method.close()


def test_auto_falls_back_on_start_error_but_native_does_not(monkeypatch):
    native = Mock()
    native.WGCSession.return_value.start.side_effect = RuntimeError("unsupported device")
    monkeypatch.setitem(sys.modules, 'ok_script_native', native)
    with patch.object(WindowsGraphicsCaptureMethod, 'get_capture_hwnd', return_value=123), \
            patch.object(PythonHDRSession, 'start') as start:
        method = WindowsGraphicsCaptureHDRMethod(window(), backend='auto')
        assert type(method.session) is PythonHDRSession
        assert native.WGCSession.return_value.start.call_args.args[-1] is True
        method.close()
        forced = WindowsGraphicsCaptureHDRMethod(window(), backend='native')
        assert not forced.connected()
        start.assert_called_once()


def test_native_crop_reopen_and_close(monkeypatch):
    native = Mock()
    first = Mock(closed=False, stale=False)
    second = Mock(closed=False, stale=False)
    native.WGCSession.side_effect = [first, second]
    monkeypatch.setitem(sys.modules, 'ok_script_native', native)
    monkeypatch.setenv('OK_WGC_BACKEND', 'native')
    target = window()
    with patch.object(WindowsGraphicsCaptureMethod, 'get_capture_hwnd', return_value=123):
        method = WindowsGraphicsCaptureMethod(target)
        source = np.arange(25 * 33 * 3, dtype=np.uint8).reshape(25, 33, 3)
        first.wait.return_value = source
        np.testing.assert_array_equal(method.get_frame(), source[4:23, 2:31])
        first.request.assert_called_once()
        target.capture_target_signature = (123, 2)
        assert method.start_or_stop()
        first.close.assert_called_once()
        assert method.session is second
        method.close()
        method.close()
        second.close.assert_called_once()
        assert not method.connected()


def test_native_cancel_interrupts_wait():
    session = pytest.importorskip('ok_script_native').WGCSession()
    session.request()
    result = []
    worker = threading.Thread(target=lambda: result.append(session.wait(3)))
    worker.start()
    session.cancel()
    worker.join(1)
    assert result == [None]
    session.close()
    session.close()
    assert session.closed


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
