import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ok import App, OK, _OverlayController, og
from ok.core.events import communicate
from ok.device.DeviceManager import DeviceManager
from ok.util.GlobalConfig import basic_options
from ok.util.handler import ExitEvent


class FakeGlobalConfig:
    def __init__(self, auto_start=False):
        self.options = {"Auto Start Game When App Starts": auto_start}

    def get_config(self, option):
        assert option is basic_options
        return self.options


class FakeDeviceManager:
    def __init__(self):
        self.refresh_count = 0

    def refresh(self):
        self.refresh_count += 1
        return True


class FakeStartController:
    def __init__(self):
        self.calls = []

    def start(self, task=None, exit_after=False):
        self.calls.append((task, exit_after))


def make_runtime(*, auto_start=False, task=0, exit_after=False):
    runtime = object.__new__(OK)
    runtime._runtime_start_lock = threading.Lock()
    runtime._runtime_started = False
    runtime.args = {"headless": True, "task": task, "exit": exit_after}
    runtime.config = {"use_gui": False}
    runtime.global_config = FakeGlobalConfig(auto_start)
    runtime.device_manager = FakeDeviceManager()
    controller = FakeStartController()
    runtime._headless_app = SimpleNamespace(
        start_controller=controller,
        sync_overlay_source=lambda: setattr(runtime, 'overlay_source_synced', True),
    )
    runtime.overlay_source_synced = False
    runtime._app = None
    return runtime, controller


def test_start_runtime_refreshes_devices_once_and_emits_start_success():
    runtime, controller = make_runtime()
    events = []
    on_start = lambda: events.append(True)
    communicate.start_success.connect(on_start)
    try:
        assert runtime.start_runtime() is True
        assert runtime.start_runtime() is False
    finally:
        communicate.start_success.disconnect(on_start)

    assert runtime.device_manager.refresh_count == 1
    assert controller.calls == []
    assert events == [True]
    assert runtime.overlay_source_synced is True


def test_start_runtime_uses_core_auto_start_instead_of_ui_logic():
    runtime, controller = make_runtime(auto_start=True)

    assert runtime.start_runtime() is True

    assert runtime.device_manager.refresh_count == 0
    assert controller.calls == [(None, False)]


def test_start_runtime_applies_task_arguments_before_auto_start():
    runtime, controller = make_runtime(auto_start=True, task=3, exit_after=True)

    assert runtime.start_runtime() is True

    assert runtime.device_manager.refresh_count == 0
    assert controller.calls == [(2, True)]


def test_device_refresh_always_publishes_completion_event():
    start_calls = []
    manager = SimpleNamespace(
        refresh_emulators=lambda current: None,
        refresh_phones=lambda current: None,
        update_pc_device=lambda: None,
        update_browser_device=lambda: None,
        exit_event=SimpleNamespace(is_set=lambda: False),
        do_start=lambda notify=True: start_calls.append(notify),
        device_dict={},
    )
    events = []
    on_devices = lambda finished: events.append(finished)
    communicate.adb_devices.connect(on_devices)
    try:
        DeviceManager.do_refresh(manager)
    finally:
        communicate.adb_devices.disconnect(on_devices)

    assert start_calls == [False]
    assert events == [True]


def test_headless_mcp_waits_for_agent_without_starting_regular_tasks():
    runtime, _ = make_runtime(auto_start=True)
    runtime.config['mcp'] = {'enabled': True}
    runtime._mcp_server = None
    runtime.exit_event = threading.Event()
    runtime.task_executor = Mock(task_exit_code=0)
    runtime.wait_task = runtime.exit_event.set
    with patch('ok.core.mcp_server.LocalMcpServer') as server_class:
        runtime.start()
    server_class.return_value.start.assert_called_once_with()
    runtime.task_executor.start.assert_not_called()
    assert runtime.overlay_source_synced is True
    assert runtime.exit_event.is_set()


def test_headless_idle_start_initializes_overlay_and_runs_executor():
    runtime, _ = make_runtime(auto_start=False)
    runtime._mcp_server = None
    runtime.init_error = None
    runtime.exit_event = threading.Event()
    runtime.task_executor = Mock(task_exit_code=0)
    runtime.wait_task = runtime.exit_event.set
    runtime.start()
    assert runtime.overlay_source_synced is True
    runtime.task_executor.start.assert_called_once_with()


@pytest.mark.parametrize("qt_code, task_code, expected", [(0, 1, 1), (0, 0, 0), (7, 1, 7)])
def test_task_exit_code_reaches_qt_exit_and_watchdog(qt_code, task_code, expected):
    app = App.__new__(App)
    app.app = Mock()
    app.app.exec.return_value = qt_code
    app.task_executor = SimpleNamespace(task_exit_code=task_code)
    with patch("signal.signal"), patch("PySide6.QtCore.QTimer"), \
            patch("ok.util.process.start_exit_watchdog") as watchdog, pytest.raises(SystemExit) as error:
        app.exec()
    assert error.value.code == expected
    watchdog.assert_called_once_with(exit_code=expected)


def test_headless_run_task_returns_failure_to_cli():
    runtime, controller = make_runtime()
    runtime.task_executor = SimpleNamespace(task_exit_code=1)
    controller.do_start = Mock(return_value=True)
    runtime.wait_task = Mock()
    task = SimpleNamespace(name="DailyTask")
    assert runtime.run_onetime_task(task, exit_after=True) is False
    runtime.wait_task.assert_called_once_with(task)


def test_headless_task_failure_exits_from_main_thread():
    runtime, _ = make_runtime(task=1, exit_after=True)
    runtime.task_executor = SimpleNamespace(task_exit_code=1)
    runtime.start_mcp_server = Mock()
    runtime.run_task = Mock()
    runtime.quit = Mock()
    with patch("ok.util.shortcut.create_app_shortcut"), pytest.raises(SystemExit) as error:
        runtime.start()
    runtime.run_task.assert_called_once_with(1, exit_after=True)
    runtime.quit.assert_called_once_with()
    assert error.value.code == 1


def test_headless_task_completion_stops_overlay_and_disconnects_events(monkeypatch):
    runtime, _ = make_runtime()
    runtime.exit_event = ExitEvent()
    runtime.task_executor = SimpleNamespace(current_task=None, thread=None)
    monkeypatch.setattr(og, "device_manager", None)
    overlay = Mock(closed=False)
    monkeypatch.setattr("ok.ui.overlay.Win32GdiOverlay", Mock(return_value=overlay))
    controller = _OverlayController(runtime.config, {"use_overlay": True}, runtime.exit_event)
    subscriptions = (
        (communicate.window, controller.sync_overlay_source),
        (communicate.adb_devices, controller.sync_overlay_source),
        (communicate.overlay_source_changed, controller.sync_overlay_source),
        (communicate.blur_overlay, controller._on_blur_patches),
        (communicate.clear_blur_overlay, controller._on_clear_blur_patches),
    )
    try:
        assert all(callback in signal._subscribers for signal, callback in subscriptions)
        controller.sync_overlay_source()
        assert controller.overlay_window is overlay

        runtime.wait_task(SimpleNamespace(name="Done", enabled=False))

        assert runtime.exit_event.is_set()
        assert controller.overlay_window is None
        assert all(callback not in signal._subscribers for signal, callback in subscriptions)
        controller.stop()
        assert all(callback not in signal._subscribers for signal, callback in subscriptions)
        overlay.close.assert_called_once_with(wait=False)
    finally:
        runtime.exit_event.set()
