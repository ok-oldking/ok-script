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
