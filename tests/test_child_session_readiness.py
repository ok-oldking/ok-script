"""Check Windows agent readiness at task dispatch without a live desktop."""
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

if sys.platform != 'win32':
    pytest.skip('Windows child session task readiness', allow_module_level=True)

from ok.child_session import host
from ok.child_session.protocol import AgentError


def test_paused_executor_keeps_queued_work_busy_until_cancelled():
    from test_executor_jobs import FakeOnetimeTask, make_test_executor

    executor = make_test_executor(None, None)
    queued = FakeOnetimeTask('queued')
    executor.onetime_tasks.append(queued)
    queued._enabled = True
    assert executor.paused and executor.enqueue_onetime_task(queued)
    assert not host.can_change_permissions(executor)
    queued.disable()
    assert executor.remove_onetime_task(queued)
    assert host.can_change_permissions(executor)


def test_permissions_cannot_change_during_executor_transition():
    from test_executor_jobs import make_test_executor

    executor = make_test_executor(None, None)
    with executor.lock:
        assert not host.can_change_permissions(executor)
    assert host.can_change_permissions(executor)


def test_job_cannot_appear_idle_between_dequeue_and_execution(monkeypatch):
    from test_executor_jobs import make_test_executor

    executor = make_test_executor(None, None)
    dequeued, resume = threading.Event(), threading.Event()
    run_job = executor._run_job
    action = Mock()

    def begin(job):
        dequeued.set()
        assert resume.wait(5)
        run_job(job)

    monkeypatch.setattr(executor, '_run_job', begin)
    monkeypatch.setattr('ok.task.TaskExecutor.prevent_sleeping', Mock())
    job = executor.submit(action)
    try:
        assert dequeued.wait(2)
        assert not host.can_change_permissions(executor)
    finally:
        executor.cancel_job(job)
        resume.set()
        executor.stop()
        executor.thread.join(3)
        assert not executor.thread.is_alive()
    action.assert_not_called()
    assert executor.current_job is None
    assert host.can_change_permissions(executor)


@pytest.fixture
def child_executor():
    from ok.device.interaction_methods.child_session import ChildSessionInteraction
    from test_executor_jobs import make_test_executor

    client = Mock(windows_session=True)
    interaction = Mock(spec=ChildSessionInteraction, client=client)
    return make_test_executor(Mock(), interaction)


def test_stopping_a_child_task_does_not_resume_the_paused_queue(child_executor):
    from ok.task.task import BaseTask

    task = BaseTask(child_executor, SimpleNamespace(tr=str))
    task._paused = True
    task.unpause()
    assert child_executor.paused and not task.paused


@pytest.mark.parametrize('trigger', [False, True])
def test_task_rechecks_windows_agent_on_dispatch(child_executor, trigger):
    client = child_executor.interaction.client
    client.call.side_effect = AgentError('agent no longer ready')
    with pytest.raises(AgentError, match='no longer ready'):
        child_executor._prepare_task_for_run(trigger)
    client.call.assert_called_once_with('ping')
    client.frame.assert_not_called()


@pytest.mark.parametrize('change', ['stable', 'during_ping', 'slow_ping'])
def test_trigger_frame_reuse_requires_same_connection_and_fresh_frame(child_executor, change):
    import numpy as np
    from test_executor_jobs import FakeTriggerTask

    client = child_executor.interaction.client
    client.connection_id = object()
    child_executor.thread = threading.current_thread()
    child_executor.paused = False
    capture = child_executor.method
    clock = Mock()
    clock.time.return_value = 100
    observed = []

    def capture_frame(**kwargs):
        return np.full((20, 20, 3), capture.get_frame.call_count, dtype=np.uint8)

    def ping(cmd):
        if client.call.call_count == 2:
            if change == 'during_ping':
                client.connection_id = object()
            elif change == 'slow_ping':
                clock.time.return_value += 0.3
        return {'ok': True}

    def first():
        observed.append(child_executor.frame[0, 0, 0])
        return False

    def second():
        observed.append(child_executor.frame[0, 0, 0])
        child_executor.exit_event.set()
        return False

    client.call.side_effect = ping
    capture.get_frame.side_effect = capture_frame
    child_executor.trigger_tasks = [FakeTriggerTask('first', first), FakeTriggerTask('second', second)]
    with patch('ok.task.TaskExecutor.time', clock):
        child_executor.execute()
    expected = 1 if change == 'stable' else 2
    assert observed == [1, expected]
    assert capture.get_frame.call_count == expected


@pytest.mark.parametrize('action', ['resume', 'stop', 'exclusive', 'shutdown'])
def test_paused_onetime_task_waits_before_dispatch(child_executor, action):
    import numpy as np
    from ok.task.task import BaseTask

    task = BaseTask(child_executor, SimpleNamespace(tr=str))
    task.config = {}
    task._enabled = True
    child_executor.onetime_tasks = [task]
    child_executor.paused = False
    entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
    ran = []

    def block(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return np.zeros((20, 20, 3), dtype=np.uint8)

    def run():
        ran.append(task.paused)
        waiting.set()

    task.run = run
    child_executor.method.get_frame.return_value = np.zeros((20, 20, 3), dtype=np.uint8)
    operation = child_executor.interaction.client.call
    operation.side_effect = block
    wait = child_executor._wait_for_activity

    def observe_wait(*args):
        if child_executor.current_task is task:
            waiting.set()
            return wait(*args)
        child_executor.exit_event.set()

    child_executor._wait_for_activity = observe_wait
    with patch('ok.task.TaskExecutor.prevent_sleeping'):
        child_executor.thread = threading.Thread(target=child_executor.execute, daemon=True)
        child_executor.thread.start()
        try:
            assert entered.wait(2)
            task.pause()
            release.set()
            assert waiting.wait(2)
            assert not ran
            if action == 'resume':
                task.unpause()
            elif action == 'stop':
                child_executor.stop_current_task()
            elif action == 'exclusive':
                child_executor.acquire_exclusive('other')
            else:
                child_executor.stop()
            child_executor.thread.join(2)
            assert not child_executor.thread.is_alive()
            assert ran == ([False] if action == 'resume' else [])
        finally:
            release.set()
            child_executor.stop()
            child_executor.thread.join(2)


@pytest.mark.parametrize('interrupt', ['disable', 'exclusive'])
def test_cached_trigger_rechecks_permission_after_ping(child_executor, interrupt):
    from ok.task.task import TriggerTask

    task = TriggerTask(child_executor, SimpleNamespace(tr=str))
    task.config = {'_enabled': True}
    task.on_create()
    task.run = Mock(return_value=False)
    child_executor.trigger_tasks = [task]
    child_executor.thread = threading.current_thread()
    child_executor.paused = False
    child_executor._frame = object()
    child_executor.next_frame = Mock()
    child_executor._wait_for_activity = lambda *args: child_executor.exit_event.set()

    def interrupt_ping(cmd):
        assert cmd == 'ping'
        if interrupt == 'disable':
            task.disable()
        else:
            child_executor.acquire_exclusive('other')
        return {'ok': True}

    client = child_executor.interaction.client
    client.call.side_effect = interrupt_ping
    with patch('ok.task.TaskExecutor.time', SimpleNamespace(time=lambda: 100)):
        child_executor._last_frame_time = 100
        child_executor.execute()
    client.call.assert_called_once_with('ping')
    child_executor.next_frame.assert_not_called()
    task.run.assert_not_called()
    assert task.enabled == (interrupt == 'exclusive')
    assert not task.running and child_executor.current_task is None


@pytest.mark.parametrize('action', ['stop', 'exclusive', 'shutdown', 'failure'])
def test_interruption_during_failed_ping_takes_priority_over_exit_on_error(child_executor, action):
    from ok.task.task import BaseTask

    task = BaseTask(child_executor, SimpleNamespace(tr=str))
    task.config = {}
    task._enabled = True
    task.exit_after_task = True
    task.run = Mock()
    child_executor.onetime_tasks = [task]
    child_executor.paused = False
    child_executor.thread = threading.current_thread()
    child_executor.task_exit_code = None
    child_executor.device_manager.request_close_captured_window = Mock()
    child_executor._wait_for_activity = lambda *args: child_executor.exit_event.set()

    def fail_ping(cmd):
        if action == 'stop':
            child_executor.stop_current_task()
        elif action == 'exclusive':
            child_executor.acquire_exclusive('other')
        elif action == 'shutdown':
            child_executor.stop()
        raise AgentError('lost agent')

    client = child_executor.interaction.client
    client.call.side_effect = fail_ping
    with patch('ok.task.TaskExecutor.communicate') as events, patch('ok.task.TaskExecutor.time.sleep'):
        child_executor.execute()
    client.call.assert_called_once_with('ping')
    task.run.assert_not_called()
    assert not task.running and child_executor.current_task is None
    if action == 'failure':
        assert child_executor.task_exit_code == 1
        child_executor.device_manager.request_close_captured_window.assert_called_once()
        events.quit.emit.assert_called_once()
    else:
        assert child_executor.task_exit_code is None
        child_executor.device_manager.request_close_captured_window.assert_not_called()
        events.quit.emit.assert_not_called()


@pytest.mark.parametrize('failed', [False, True])
def test_cancel_during_ping_stops_job_before_interaction(child_executor, failed):
    from ok.task.TaskExecutor import ExecutorJob
    from ok.task.exceptions import TaskDisabledException

    child_executor.thread = threading.current_thread()
    job = child_executor.current_job = ExecutorJob(child_executor, Mock())
    job.future.set_running_or_notify_cancel()

    def ping(cmd):
        job.cancel()
        if failed:
            raise AgentError('lost agent')
        return {'ok': True}

    child_executor.interaction.client.call.side_effect = ping
    with pytest.raises(TaskDisabledException):
        child_executor._prepare_task_for_run(is_trigger_task=False)
    child_executor.interaction.on_run.assert_not_called()


def test_trigger_stays_enabled_and_runs_after_agent_recovers(child_executor):
    from ok.task.task import TriggerTask

    task = TriggerTask(child_executor, SimpleNamespace(tr=str))
    task.config = {'_enabled': True}
    task.on_create()
    task.run = Mock(side_effect=child_executor.exit_event.set)
    child_executor.trigger_tasks = [task]
    child_executor.paused = False
    child_executor.next_frame = Mock()
    client = child_executor.interaction.client
    client.call.side_effect = [AgentError('agent restarting'), {'ok': True}]

    def wait_for_retry(timeout, wake_version):
        assert client.call.call_count == 1
        assert timeout > 0
        assert task.enabled and task.config['_enabled']
        assert not task.running and child_executor.current_task is None
        task.run.assert_not_called()
        child_executor.next_frame.assert_not_called()

    child_executor._wait_for_activity = Mock(side_effect=wait_for_retry)
    child_executor.execute()
    child_executor._wait_for_activity.assert_called_once()
    assert client.call.call_count == 2
    task.run.assert_called_once()
    assert task.enabled and task.config['_enabled']
