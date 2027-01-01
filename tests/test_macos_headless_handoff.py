"""Run the real upstream StartController handoff without native input."""
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import ok.core.start_controller as module
from ok.core.start_controller import StartController


class FakeTask:
    def __init__(self):
        self._enabled = False
        self._paused = False
        self.exit_after_task = False
        self.config = {'Preparation Seconds': 0}
        self.name = 'test'
        self.executor = None
        self.ensure_device_capabilities = Mock()
        self.info_clear = Mock()

    @property
    def enabled(self):
        return self._enabled

    @property
    def paused(self):
        return self._paused


def setup(monkeypatch):
    controller = StartController.__new__(StartController)
    controller.exit_event = threading.Event()
    controller.start_timeout = 1
    controller.starting = False
    controller.config = {'macos': {}}
    controller.check_device_error = Mock(return_value=None)
    target = SimpleNamespace(is_foreground=Mock(return_value=True))
    gate = SimpleNamespace(lock=threading.RLock(), is_open=False)
    def check():
        if not gate.is_open or not target.is_foreground():
            raise RuntimeError('not frontmost')
    gate.check = Mock(side_effect=check)
    interaction = SimpleNamespace(guard=gate)
    interaction.on_run = Mock(side_effect=lambda: setattr(gate, 'is_open', True))
    interaction.invalidate = Mock(side_effect=lambda *_: setattr(gate, 'is_open', False))
    manager = SimpleNamespace(macos_window_config={}, window_target=target,
        get_preferred_device=lambda: {'device': 'macos'}, interaction=interaction,
        prepare_macos_capture=Mock())
    task = FakeTask()
    executor = SimpleNamespace(get_all_tasks=lambda: [task], current_task=None, paused=False,
        exclusive_owner=None, enqueue_onetime_task=Mock(), remove_onetime_task=Mock(), start=Mock())
    task.executor = executor
    monkeypatch.setattr(module, 'og', SimpleNamespace(device_manager=manager, executor=executor))
    monkeypatch.setattr(module, 'communicate', SimpleNamespace(
        task=SimpleNamespace(emit=Mock()), starting_emulator=SimpleNamespace(emit=Mock())))
    return controller, target, interaction, manager, task, executor


@pytest.mark.parametrize("start_exe", [True, False])
def test_child_task_uses_only_the_macos_device_path(monkeypatch, start_exe):
    controller, _, interaction, manager, task, executor = setup(monkeypatch)
    monkeypatch.setattr(module, "IS_WINDOWS", False)
    controller.start_exe = start_exe
    controller.check_auto_hdr = controller._start_gpu_driver_post_processing_check = Mock()
    controller.resize_to_requested_size = Mock()
    manager.child_session_config = {"agent_uid": 502}
    manager.uses_child_session = lambda: True
    manager.do_refresh = manager.do_start = Mock()
    manager.child_session_client = Mock()
    agent = manager.child_session_client.return_value
    agent.call.side_effect = [{"ok": True}, {"ok": True, "foreground": True}]
    assert controller.do_start(task)
    assert task.enabled
    executor.start.assert_called_once()
    manager.prepare_macos_capture.assert_not_called()
    interaction.on_run.assert_not_called()
    if start_exe:
        assert [call.args[0] for call in agent.call.call_args_list] == ["ping", "window_info"]
        agent.frame.assert_called_once()
    else:
        manager.child_session_client.assert_not_called()


def test_headless_start_preflights_before_queueing_and_never_activates(monkeypatch):
    controller, target, interaction, manager, task, executor = setup(monkeypatch)
    assert controller.do_start(task)
    manager.prepare_macos_capture.assert_called_once_with(timeout=8.0)
    interaction.on_run.assert_called_once()
    executor.enqueue_onetime_task.assert_called_once_with(task)
    executor.start.assert_called_once()
    assert task.enabled and interaction.guard.is_open
    assert not controller.starting


@pytest.mark.parametrize('failure', ['readiness', 'focus', 'capabilities', 'arm', 'late-focus'])
def test_failed_start_never_runs_task_and_releases_input(monkeypatch, failure):
    controller, target, interaction, manager, task, executor = setup(monkeypatch)
    if failure == 'readiness':
        manager.prepare_macos_capture.side_effect = RuntimeError('stale frame')
    elif failure == 'focus':
        target.is_foreground.side_effect = [True, False]
    elif failure == 'capabilities':
        task.ensure_device_capabilities.side_effect = RuntimeError('unsupported input')
    elif failure == 'arm':
        interaction.on_run.side_effect = RuntimeError('stale frame')
    elif failure == 'late-focus':
        interaction.guard.check.side_effect = RuntimeError('focus lost')
    assert not controller.do_start(task)
    assert not task.enabled and not interaction.guard.is_open
    executor.start.assert_not_called()
    if failure in ('capabilities', 'arm', 'late-focus'):
        interaction.invalidate.assert_called()


def test_cancelled_pending_task_never_arms(monkeypatch):
    controller, target, interaction, manager, task, executor = setup(monkeypatch)
    controller._add_pending(task)
    controller.cancel_start()
    assert not controller.do_start(task, from_queue=True)
    manager.prepare_macos_capture.assert_not_called()
    interaction.on_run.assert_not_called()
    executor.start.assert_not_called()


def test_existing_other_task_never_rebinds_or_touches_input(monkeypatch):
    controller, target, interaction, manager, task, executor = setup(monkeypatch)
    executor.current_task = FakeTask()
    assert not controller.do_start(task)
    manager.prepare_macos_capture.assert_not_called()
    interaction.on_run.assert_not_called()
    interaction.invalidate.assert_not_called()
    executor.start.assert_not_called()


def test_resume_unpauses_only_after_successful_guarded_start(monkeypatch):
    controller, target, interaction, manager, task, executor = setup(monkeypatch)
    executor.current_task = task
    task._enabled = True
    task._paused = True
    executor.start.side_effect = RuntimeError('start failed')
    assert not controller.do_start(task)
    assert task.enabled and task.paused
    executor.start.side_effect = None
    assert controller.do_start(task)
    assert not task.paused


def test_other_enabled_trigger_does_not_get_interrupted_between_ticks(monkeypatch):
    controller, target, interaction, manager, task, executor = setup(monkeypatch)
    other = FakeTask()
    other._enabled = True
    interaction.guard.is_open = True
    executor.get_all_tasks = lambda: [task, other]
    assert not controller.do_start(task)
    manager.prepare_macos_capture.assert_not_called()
    interaction.invalidate.assert_not_called()
    assert interaction.guard.is_open and other.enabled


def test_restart_of_running_task_never_touches_its_open_gate(monkeypatch):
    controller, target, interaction, manager, task, executor = setup(monkeypatch)
    executor.current_task = task
    task._enabled = True
    interaction.guard.is_open = True
    assert not controller.do_start(task)
    manager.prepare_macos_capture.assert_not_called()
    interaction.invalidate.assert_not_called()
    assert task.enabled and interaction.guard.is_open


def test_prepare_only_succeeds_without_arming_or_starting_executor(monkeypatch):
    controller, target, interaction, manager, task, executor = setup(monkeypatch)
    # Preparation with no task needs no delay or input handoff.
    executor.get_all_tasks = lambda: []
    controller._cancel_requested.wait = lambda _: None
    monkeypatch.setattr(module.time, 'monotonic', Mock(side_effect=[0, 0, 9]))
    assert controller.do_start()
    manager.prepare_macos_capture.assert_called_once()
    interaction.on_run.assert_not_called()
    executor.start.assert_not_called()
    assert not interaction.guard.is_open
