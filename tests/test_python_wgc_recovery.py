"""Exercise Windows graphics capture without a GPU, desktop or user input."""
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

if sys.platform != 'win32':
    pytest.skip('Windows graphics capture', allow_module_level=True)

import cv2
import numpy as np

from ok.capture.windows import python_wgc
from ok.capture.windows.python_wgc import PythonWGCSession
from ok.device.capture_methods import windows_graphics
from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod


def make_session():
    session = PythonWGCSession()
    session.frame_pool = Mock()
    session.frame_pool.TryGetNextFrame.side_effect = Mock
    return session


def no_memory():
    error = cv2.error("StsNoMem")
    error.code = -4
    return error


@pytest.mark.parametrize("failure", [MemoryError, no_memory])
def test_transient_allocation_failure_drops_frames_until_retry(failure):
    s = make_session()
    fresh = object()
    s.convert_dx_frame = Mock(side_effect=[failure(), fresh])
    with patch.object(python_wgc.time, "monotonic", return_value=10) as clock:
        s.request()
        s.frame_arrived_callback()
        clock.return_value = 10.1
        s.frame_arrived_callback()
        assert s.convert_dx_frame.call_count == 1
        assert s.wait(0) is None
        clock.return_value = 10.3
        s.frame_arrived_callback()
        assert s.wait(0) is fresh
        assert not s.closed
        assert s.wait(0) is None


def test_failed_conversion_wakes_waiter_for_session_recovery():
    s = make_session()
    frames = [Mock(), Mock(), Mock()]
    s.frame_pool.TryGetNextFrame.side_effect = frames
    s.convert_dx_frame = Mock(side_effect=MemoryError)
    s.request()
    with patch.object(python_wgc.time, "monotonic", return_value=10) as clock:
        for when in (10, 10.1, 10.3):
            clock.return_value = when
            s.frame_arrived_callback()
    assert s.closed and s.failure
    assert s.frame_event.is_set() and not s.frame_requested.is_set()
    assert s.wait(0) is None
    assert s.convert_dx_frame.call_count == 2
    for frame in frames:
        frame.Close.assert_called_once()
    s.frame_pool.Close.assert_not_called()  # The owner retires it outside the callback.


def test_unrequested_arrival_cannot_refresh_stale_pixels():
    s = make_session()
    s.convert_dx_frame = Mock(return_value=object())
    with patch.object(python_wgc.time, "monotonic", return_value=10) as clock:
        s.request()
        s.frame_arrived_callback()
        clock.return_value = 40
        s.frame_arrived_callback()
        assert s.wait(0) is None
        assert s.frame_requested.is_set()
        fresh = object()
        s.convert_dx_frame.return_value = fresh
        s.frame_arrived_callback()
        assert s.wait(0) is fresh


def test_empty_callbacks_do_not_refresh_liveness():
    s = make_session()
    s.frame_pool.TryGetNextFrame.side_effect = lambda: None
    s.request()
    with patch.object(python_wgc.time, "time", return_value=s.last_frame_time + 11):
        s.frame_arrived_callback()
        assert s.stale and s.wait(0) is None


@pytest.mark.parametrize("cause", ["exit", "lost", "retarget", "late", "cancel"])
def test_composition_discards_frame_after_owner_change(cause):
    window = SimpleNamespace(hwnd=7, exists=True, capture_target_signature=(7, 1),
                             app_exit_event=threading.Event(), width=32, height=16)
    session = Mock(closed=False, stale=False)
    session.wait.return_value = np.zeros((16, 32, 3), dtype=np.uint8)
    with patch.object(WindowsGraphicsCaptureMethod, "get_capture_hwnd", return_value=7), \
            patch.object(WindowsGraphicsCaptureMethod, "_open_session", return_value=session), \
            patch.object(windows_graphics.time, "monotonic", return_value=10) as clock:
        method = WindowsGraphicsCaptureMethod(window)
        method.crop_image = lambda image: image

        def compose(frame, *_):
            if cause == "exit":
                method.exit_event.set()
            elif cause == "lost":
                window.exists = False
            elif cause == "retarget":
                window.capture_target_signature = (7, 2)
            elif cause == "late":
                clock.return_value = 20
            else:
                method.close()
            return frame

        with patch.object(windows_graphics, "composite_hwnds", side_effect=compose):
            assert method.do_get_frame() is None
        method.close()



def test_reader_reopens_after_allocation_failure_backoff():
    window = SimpleNamespace(hwnd=7, exists=True, capture_target_signature=(7, 1),
                             app_exit_event=threading.Event(), width=32, height=16)
    session = make_session()
    session.convert_dx_frame = Mock(side_effect=MemoryError)
    fresh = np.zeros((16, 32, 3), dtype=np.uint8)
    recovered = Mock(closed=False, stale=False)
    recovered.wait.return_value = fresh
    with patch.object(WindowsGraphicsCaptureMethod, "get_capture_hwnd", return_value=7), \
            patch.object(WindowsGraphicsCaptureMethod, "_open_session", side_effect=[session, recovered]) as start, \
            patch.object(windows_graphics.time, "monotonic", return_value=10) as clock, \
            patch.object(windows_graphics, "composite_hwnds", side_effect=lambda frame, *_: frame):
        def produce(_):
            clock.return_value += 0.3
            session.frame_arrived_callback()
            return session.frame_event.is_set()

        session.frame_event.wait = produce
        method = WindowsGraphicsCaptureMethod(window)
        method.crop_image = lambda image: image
        assert method.do_get_frame() is None
        assert session.closed and method.session is None
        assert not method.connected() and start.call_count == 1
        clock.return_value += 0.51
        assert method.connected() and start.call_count == 2
        assert method.do_get_frame() is fresh
        method.close()
