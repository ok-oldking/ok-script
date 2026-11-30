import threading
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from ok import App, HeadlessApp, _OverlayController, og
from ok.core.events import communicate, set_event_dispatcher
from ok.device.DeviceManager import DeviceManager
from ok.device.capture_methods.browser import BrowserCaptureMethod
from ok.device.capture_methods.child_session import ChildSessionCaptureMethod, ChildSessionWindow
from ok.ui.overlay import Win32GdiOverlay
from ok.util.handler import ExitEvent


@pytest.fixture
def make_app(monkeypatch):
    monkeypatch.setattr(og, "device_manager", None)
    exit_event = ExitEvent()

    def create(app_type, *, use_overlay=False, blur=False):
        app = object.__new__(app_type)
        app.config = {"blur_area": (lambda *_: None) if blur else None}
        app.ok_config = {"use_overlay": use_overlay}
        app.exit_event = exit_event
        app._overlay_controller = _OverlayController(app.config, app.ok_config, exit_event)
        return app

    yield create
    exit_event.set()


def test_blur_initializes_overlay_without_debug_boxes(monkeypatch, make_app):
    monkeypatch.setattr(og, "executor", SimpleNamespace(basic_options={"Enable Blur": True}), raising=False)
    overlay = Mock(closed=False)
    factory = Mock(return_value=overlay)
    monkeypatch.setattr("ok.ui.overlay.Win32GdiOverlay", factory)
    app = make_app(HeadlessApp, blur=True)

    app.sync_overlay_source()
    assert app.overlay_window is overlay

    factory.assert_called_once()
    assert factory.call_args.kwargs["boxes_enabled"] is False
    overlay.sync_source_window.assert_not_called()
    overlay.set_boxes_enabled.assert_not_called()


def test_blur_event_creates_overlay_after_live_setting_change(monkeypatch, make_app):
    options = {"Enable Blur": False}
    monkeypatch.setattr(og, "executor", SimpleNamespace(basic_options=options), raising=False)
    app = make_app(App, blur=True)
    overlay = Mock(closed=False)
    factory = Mock(return_value=overlay)
    monkeypatch.setattr("ok.ui.overlay.Win32GdiOverlay", factory)
    patches = [object()]

    communicate.blur_overlay.emit(patches)
    factory.assert_not_called()
    options["Enable Blur"] = True
    communicate.clear_blur_overlay.emit()
    factory.assert_not_called()
    communicate.blur_overlay.emit(patches)

    assert app.overlay_window is overlay
    factory.assert_called_once()
    overlay.update_blur_patches.assert_called_once_with(patches)


def test_queued_blur_reaches_overlay_created_by_earlier_window_event(monkeypatch, make_app):
    monkeypatch.setattr(og, "executor", SimpleNamespace(basic_options={"Enable Blur": True}))
    monkeypatch.setattr("ok.ui.overlay.Win32GdiOverlay", partial(Win32GdiOverlay, native=False))
    source = SimpleNamespace(hwnd=111, visible=True, get_capture_origin=lambda: (10, 20), width=100, height=80)
    monkeypatch.setattr(og, "device_manager", SimpleNamespace(get_local_overlay_source=lambda: source))
    app = make_app(App, blur=True)
    queued = []
    set_event_dispatcher(lambda cb, args, kwargs: queued.append((cb, args, kwargs)))
    try:
        communicate.window.emit(True, 10, 20, 100, 80, 100, 80, 1)
        communicate.blur_overlay.emit([(0, 0, 1, 1, np.zeros((1, 1, 3), dtype=np.uint8))])
        assert app.overlay_window is None

        for callback, args, kwargs in queued:
            callback(*args, **kwargs)
    finally:
        set_event_dispatcher(None)

    assert app.overlay_window.isVisible()


def test_window_update_creates_overlay_only_when_enabled(monkeypatch, make_app):
    options = {"Enable Blur": False}
    monkeypatch.setattr(og, "executor", SimpleNamespace(basic_options=options))
    app = make_app(App, blur=True)
    overlay = Mock(closed=False)
    factory = Mock(return_value=overlay)
    monkeypatch.setattr("ok.ui.overlay.Win32GdiOverlay", factory)

    app.update_overlay(True, 1, 2, 100, 80, 100, 80, 1)
    factory.assert_not_called()

    options["Enable Blur"] = True
    app.update_overlay(True, 1, 2, 100, 80, 100, 80, 1)
    assert app.overlay_window is overlay
    overlay.update_overlay.assert_called_once_with(True, 1, 2, 100, 80, 100, 80, 1)


def test_disabling_debug_boxes_preserves_active_blur(monkeypatch, make_app):
    monkeypatch.setattr(og, "executor", SimpleNamespace(basic_options={"Enable Blur": True}), raising=False)
    app = make_app(HeadlessApp, use_overlay=True, blur=True)
    overlay = Mock(closed=False)
    monkeypatch.setattr("ok.ui.overlay.Win32GdiOverlay", Mock(return_value=overlay))
    app.sync_overlay_source()
    assert app.overlay_window is overlay

    app.set_overlay_setting("boxes", False)

    overlay.close.assert_not_called()
    assert app.overlay_window is overlay
    overlay.sync_source_window.assert_not_called()
    overlay.set_boxes_enabled.assert_called_once_with(False)


def test_clearing_last_blur_hides_and_keeps_shared_window(monkeypatch, make_app):
    options = {"Enable Blur": True}
    monkeypatch.setattr(og, "executor", SimpleNamespace(basic_options=options), raising=False)
    monkeypatch.setattr("ok.ui.overlay.Win32GdiOverlay", partial(Win32GdiOverlay, native=False))
    source = SimpleNamespace(hwnd=111, visible=True, get_capture_origin=lambda: (10, 20), width=100, height=80)
    monkeypatch.setattr(og, "device_manager", SimpleNamespace(get_local_overlay_source=lambda: source))
    app = make_app(HeadlessApp, blur=True)
    app.sync_overlay_source()
    overlay = app.overlay_window
    communicate.blur_overlay.emit([(0, 0, 1, 1, np.zeros((1, 1, 3), dtype=np.uint8))])
    assert overlay.isVisible()

    options["Enable Blur"] = False
    communicate.clear_blur_overlay.emit()
    communicate.adb_devices.emit(True)

    assert app.overlay_window is overlay and not overlay.isVisible()


def test_explicit_overlay_request_supports_custom_only_drawing(monkeypatch, make_app):
    options = {"Enable Blur": False}
    monkeypatch.setattr(og, "executor", SimpleNamespace(basic_options=options))
    monkeypatch.setattr("ok.ui.overlay.Win32GdiOverlay", partial(Win32GdiOverlay, native=False))
    source = SimpleNamespace(hwnd=111, visible=True, get_capture_origin=lambda: (10, 20), width=100, height=80)
    get_source = Mock(return_value=source)
    monkeypatch.setattr(og, "device_manager", SimpleNamespace(get_local_overlay_source=get_source))
    app = make_app(App, blur=True)

    app.sync_overlay_source()
    communicate.window.emit(True, 10, 20, 100, 80, 100, 80, 1)
    communicate.adb_devices.emit(True)
    assert app.overlay_window is None

    overlay = app.get_overlay_view()
    assert not overlay.isVisible()
    overlay.draw("custom", lambda canvas, _overlay: canvas.rectangle(1, 1, 5, 5))
    assert overlay.isVisible()

    app.set_overlay_setting("boxes", True)
    options["Enable Blur"] = True
    communicate.blur_overlay.emit([(0, 0, 1, 1, np.zeros((1, 1, 3), dtype=np.uint8))])
    assert overlay.blur_images and "custom" in overlay.custom_painters
    options["Enable Blur"] = False
    app.set_overlay_setting("boxes", False)
    communicate.clear_blur_overlay.emit()
    assert app.overlay_window is overlay and overlay.isVisible() and not overlay.blur_images

    source.visible = False
    communicate.window.emit(False, 10, 20, 100, 80, 100, 80, 1)
    assert not overlay.isVisible()
    source.visible = True
    get_source.return_value = None
    communicate.overlay_source_changed.emit()
    assert not overlay.isVisible()
    get_source.return_value = source
    communicate.overlay_source_changed.emit()
    assert overlay.isVisible()

    overlay.clear_draw("custom")
    assert app.overlay_window is overlay and not overlay.isVisible()


def test_queued_stale_window_event_does_not_overwrite_new_source(monkeypatch, make_app):
    source_a = SimpleNamespace(hwnd=111, visible=True)
    source_b = SimpleNamespace(hwnd=222, visible=True)
    device_manager = SimpleNamespace(get_local_overlay_source=Mock(return_value=source_a))
    monkeypatch.setattr(og, "device_manager", device_manager)
    monkeypatch.setattr(og, "executor", SimpleNamespace(basic_options={}), raising=False)

    overlay = Mock()
    overlay.closed = False
    factory = Mock(return_value=overlay)
    monkeypatch.setattr("ok.ui.overlay.Win32GdiOverlay", factory)

    app = make_app(App, use_overlay=True)
    queued = []
    set_event_dispatcher(lambda cb, args, kwargs: queued.append((cb, args, kwargs)))
    try:
        communicate.window.emit(True, 0, 0, 100, 100, 100, 100, 1.0)
        device_manager.get_local_overlay_source.return_value = source_b
        app.sync_overlay_source()
        for cb, args, kwargs in queued:
            cb(*args, **kwargs)
    finally:
        set_event_dispatcher(None)

    assert factory.call_args.args[0] is source_b
    overlay.sync_source_window.assert_called_once_with(source_b)


def test_local_overlay_source_filters_browser_and_child_session():
    dm = object.__new__(DeviceManager)
    dm.capture_method = object()
    local_hwnd = SimpleNamespace(hwnd=100)
    dm.hwnd_window = local_hwnd

    assert dm.get_local_overlay_source() is local_hwnd

    dm.capture_method = object.__new__(BrowserCaptureMethod)
    assert dm.get_local_overlay_source() is None

    dm.capture_method = object.__new__(ChildSessionCaptureMethod)
    assert dm.get_local_overlay_source() is None

    dm.capture_method = object()
    dm.hwnd_window = object.__new__(ChildSessionWindow)
    assert dm.get_local_overlay_source() is None

    dm.hwnd_window = SimpleNamespace(hwnd=0, is_child_session=True)
    assert dm.get_local_overlay_source() is None


def test_on_closed_clears_matching_overlay_and_prevents_rebuild_after_exit(monkeypatch, make_app):
    first = Mock(closed=False)
    second = Mock(closed=False)
    factory = Mock(side_effect=[first, second])
    monkeypatch.setattr("ok.ui.overlay.Win32GdiOverlay", factory)

    app = make_app(App, use_overlay=True)

    assert app.get_overlay_view() is first
    on_closed = factory.call_args.kwargs["on_closed"]
    on_closed(Mock())
    assert app.overlay_window is first

    on_closed(first)
    assert app.overlay_window is None

    # A closed overlay is not rebuilt right away, so a failing window cannot loop.
    app.sync_overlay_source()
    assert app.overlay_window is None
    assert factory.call_count == 1

    app._overlay_controller._overlay_closed_at -= 5.0
    app.sync_overlay_source()
    assert app.overlay_window is second

    app.exit_event.set()
    assert app.overlay_window is None
    assert app.get_overlay_view() is None
    assert factory.call_count == 2


def test_stopping_overlay_releases_lock_before_calling_close(monkeypatch, make_app):
    monkeypatch.setattr(og, "executor", SimpleNamespace(basic_options={}), raising=False)

    app = make_app(App, use_overlay=True)
    worker_done = threading.Event()

    overlay = Mock(closed=False)
    factory = Mock(return_value=overlay)
    monkeypatch.setattr("ok.ui.overlay.Win32GdiOverlay", factory)
    app.sync_overlay_source()
    assert app.overlay_window is overlay
    on_closed = factory.call_args.kwargs["on_closed"]

    def close_and_callback(wait=True):
        def notify():
            on_closed(overlay)
            worker_done.set()

        worker = threading.Thread(target=notify, daemon=True)
        worker.start()
        assert worker_done.wait(0.5), "stop held the controller lock during overlay.close()"
        worker.join()

    overlay.close.side_effect = close_and_callback

    app._overlay_controller.stop()
    assert app.overlay_window is None


@pytest.mark.parametrize("launch_fails", [False, True])
def test_browser_switch_notifies_overlay_without_changing_device_events(monkeypatch, launch_fails):
    events = []

    class FakeBrowserCapture:
        def __init__(self, *_args, **_kwargs):
            self._connected = False

        def close(self):
            pass

        def connected(self):
            return self._connected

        def start_browser(self):
            events.append("start_browser")
            if launch_fails:
                raise RuntimeError("browser launch failed")
            self._connected = True

    class FakeBrowserInteraction:
        def __init__(self, capture):
            self.capture = capture

    monkeypatch.setattr("ok.device.DeviceManager.BrowserCaptureMethod", FakeBrowserCapture)
    monkeypatch.setattr("ok.device.DeviceManager.BrowserInteraction", FakeBrowserInteraction)

    dm = object.__new__(DeviceManager)
    dm.device_dict = {"browser": {"device": "browser", "imei": "browser"}}
    dm.config = {"preferred": "browser"}
    dm.browser_config = {"url": "https://example.com"}
    dm.exit_event = ExitEvent()
    dm.global_config = None
    dm.capture_method = None
    dm.interaction = None
    dm._pc_hwnd_window = None
    dm.child_session_config = None
    dm.hwnd_window = SimpleNamespace(hwnd=123)

    on_devices = lambda finished: events.append(("adb_devices", finished))
    on_overlay_source = lambda: events.append("overlay_source_changed")
    with communicate.adb_devices.subscribed(on_devices), communicate.overlay_source_changed.subscribed(on_overlay_source):
        if launch_fails:
            with pytest.raises(RuntimeError, match="browser launch failed"):
                dm.do_start()
        else:
            dm.do_start()

    expected = ["overlay_source_changed", "start_browser"]
    if not launch_fails:
        expected.append(("adb_devices", True))
    assert events == expected
