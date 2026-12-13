import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest

from ok import _native
from ok.device.capture_methods import bitblt_utils as blt
from ok.device.capture_methods import desktop_duplication as dxgi


def test_bitblt_reuses_context_and_closes():
    ctx = blt.BitBltCtxDummy()
    with patch.object(_native, "BitBltSession") as create:
        session = create.return_value
        for _ in range(2):
            assert blt.capture_by_bitblt(ctx, 123, 15, 18, 3, 4, False) is session.capture.return_value
        create.assert_called_once()
        session.capture.assert_called_with(123, 3, 4, 15, 18)
        blt.clean_up_bitblt(ctx)
        blt.clean_up_bitblt(ctx)
        session.close.assert_called_once()


def test_desktop_dxgi_bgr_and_fallback(monkeypatch):
    window = SimpleNamespace(hwnd=123, x=-200, y=16, width=8, height=4)
    native = Mock()
    pixels = np.full((4, 8, 4), [1, 2, 3, 255], dtype=np.uint8)
    native.capture.side_effect = [pixels, None, ValueError(), RuntimeError('unsupported adapter')]
    fake = Mock()
    engine = fake.create.return_value
    engine.screenshot.return_value = pixels[:, :, 2::-1].copy()
    monkeypatch.setitem(sys.modules, "d3dshot", fake)
    with patch.object(_native, 'DesktopDuplication', return_value=native), \
            patch.object(dxgi.win32api, 'MonitorFromWindow', return_value=42), \
            patch.object(dxgi, 'find_display', return_value=object()):
        method = dxgi.DesktopDuplicationCaptureMethod(window)
        np.testing.assert_array_equal(method.do_get_frame(), pixels[:, :, :3])
        native.capture.assert_called_once_with(42, -200, 16, 8, 4)
        assert method.do_get_frame() is None
        assert method.do_get_frame() is None
        fake.create.assert_not_called()
        np.testing.assert_array_equal(method.do_get_frame(), pixels[:, :, :3])
        native.close.assert_called_once()
        # During the backoff d3dshot serves frames without touching the native path.
        np.testing.assert_array_equal(method.do_get_frame(), pixels[:, :, :3])
        assert native.capture.call_count == 4
        # After the backoff the native path is retried and d3dshot is released.
        method.native_retry_at = 0.0
        native.capture.side_effect = [pixels]
        np.testing.assert_array_equal(method.do_get_frame(), pixels[:, :, :3])
        assert native.capture.call_count == 5
        engine.stop.assert_called_once()
        method.close()
        engine.stop.assert_called_once()


def test_bitblt_retries_native_after_backoff():
    ctx = blt.BitBltCtxDummy()
    with patch.object(_native, "BitBltSession") as create, \
            patch.object(blt.win32gui, 'GetWindowDC', side_effect=RuntimeError('pywin32 unavailable')):
        session = create.return_value
        session.capture.side_effect = RuntimeError('Cannot acquire source DC')
        assert blt.capture_by_bitblt(ctx, 123, 15, 18, 3, 4, False) is None
        session.close.assert_called_once()
        # The fallback is used during the backoff.
        assert blt.capture_by_bitblt(ctx, 123, 15, 18, 3, 4, False) is None
        assert session.capture.call_count == 1
        ctx._native_retry_at = 0.0
        session.capture.side_effect = None
        assert blt.capture_by_bitblt(ctx, 123, 15, 18, 3, 4, False) is session.capture.return_value
        assert session.capture.call_count == 2


@pytest.fixture
def physical_pixels():
    import ctypes
    set_dpi = ctypes.WinDLL('user32').SetThreadDpiAwarenessContext
    set_dpi.argtypes = [ctypes.c_void_p]
    set_dpi.restype = ctypes.c_void_p
    old = set_dpi(-4)
    assert old
    try:
        yield
    finally:
        set_dpi(old)


@pytest.mark.skipif(os.getenv('OK_DESKTOP_TEST') != '1', reason='Shows a temporary non-activating test window')
def test_native_desktop_pixels(physical_pixels):
    import time
    import win32gui as gui
    import win32con as con
    import win32api as api
    native = pytest.importorskip('ok_script_native')
    wc = gui.WNDCLASS()
    wc.hInstance = api.GetModuleHandle(None)
    wc.lpszClassName = 'OkNativeCaptureCheck'
    wc.lpfnWndProc = gui.DefWindowProc
    atom = gui.RegisterClass(wc)
    hwnd = gui.CreateWindowEx(con.WS_EX_NOACTIVATE | con.WS_EX_TOPMOST | con.WS_EX_TOOLWINDOW,
                              atom, '', con.WS_POPUP, 50, 50, 128, 96, 0, 0, wc.hInstance, None)
    try:
        gui.ShowWindow(hwnd, con.SW_SHOWNOACTIVATE)
        gui.UpdateWindow(hwnd)
        gui.PumpWaitingMessages()
        dc = gui.GetDC(hwnd)
        brush = gui.CreateSolidBrush(api.RGB(25, 111, 197))
        try:
            gui.FillRect(dc, (0, 0, 128, 96), brush)
        finally:
            gui.ReleaseDC(hwnd, dc)
            gui.DeleteObject(brush)
        time.sleep(.15)
        monitor = int(api.MonitorFromWindow(hwnd, 2))
        left, top = gui.ClientToScreen(hwnd, (0, 0))
        for cls, handle, x, y in [(native.BitBltSession, hwnd, 5, 7),
                                  (native.BitBltSession, 0, left + 5, top + 7),
                                  (native.DesktopDuplication, monitor, left + 5, top + 7)]:
            session = cls()
            try:
                a = session.capture(handle, x, y, 65, 41)
                b = session.capture(handle, x, y, 65, 41)
                assert a.shape == (41, 65, 4) and a.flags.c_contiguous
                assert not np.shares_memory(a, b)
                assert np.all(a[:, :, :3] == [197, 111, 25]), (cls, handle, a[0, 0])
                np.testing.assert_array_equal(a, b)
            finally:
                session.close()
                session.close()
    finally:
        gui.DestroyWindow(hwnd)
        gui.UnregisterClass(atom, wc.hInstance)
