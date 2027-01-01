"""Test delivery after a blocking capture, without a live device."""
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from ok.task.TaskExecutor import TaskExecutor
from ok.task.exceptions import FinishedException, TaskDisabledException


def executor():
    owner = TaskExecutor.__new__(TaskExecutor)
    owner.thread = threading.current_thread()
    owner.lock = threading.Lock()
    owner.current_job = SimpleNamespace(cancel_requested=False, ignore_pause=False,
                                        capture=Mock(), interaction=Mock())
    owner.current_task = SimpleNamespace(_enabled=True, paused=False)
    owner.exit_event = threading.Event()
    owner.paused = owner.debug_mode = False
    owner._exclusive_owner = owner.scene = owner.blur_overlay_processor = None
    owner._frame = owner._last_frame = None
    owner.can_capture = lambda: True
    return owner


def stop(owner, how):
    if how == "exit":
        owner.exit_event.set()
    elif how == "job":
        owner.current_job.cancel_requested = True
    else:
        owner.current_task._enabled = False


@pytest.mark.parametrize("how", ["job", "task", "exit"])
@pytest.mark.parametrize("empty", [True, False])
def test_cancel_while_capture_waits(how, empty):
    owner = executor()
    entered, release = threading.Event(), threading.Event()

    def get_frame(**_):
        entered.set()
        assert release.wait(3)
        return None if empty else np.zeros((16, 32, 3), dtype=np.uint8)

    owner.method.get_frame.side_effect = get_frame
    owner.sleep = Mock(side_effect=AssertionError("must not retry after cancellation"))

    def cancel():
        if entered.wait(3):
            stop(owner, how)
        release.set()

    thread = threading.Thread(target=cancel)
    thread.start()
    try:
        with pytest.raises(FinishedException if how == "exit" else TaskDisabledException):
            owner.next_frame()
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert owner._frame is None and owner._last_frame is None


@pytest.mark.parametrize("how", ["job", "task", "exit"])
def test_discard_unpublished_cache_when_overlay_loses_owner(how):
    owner = executor()
    owner._snapshot_enabled = True
    owner.method._frame_cancel_generation = 0
    owner.method.get_frame.return_value = np.ones((16, 32, 3), dtype=np.uint8)

    owner.blur_overlay_processor = SimpleNamespace(next_frame=lambda _: stop(owner, how))
    with pytest.raises(FinishedException if how == "exit" else TaskDisabledException):
        owner.next_frame()
    assert owner._frame is None and owner._last_frame is None
    assert not getattr(owner, "_frame_snapshot", None)


@pytest.mark.parametrize("replace", [True, False])
def test_replaced_capture_discards_old_pixels(replace):
    owner = executor()
    second = np.ones((16, 32, 3), dtype=np.uint8)

    owner.method._frame_cancel_generation = 0
    owner.method.get_frame.side_effect = [np.zeros_like(second), second]

    def invalidate(frame):
        if frame is not second:
            if replace:
                owner.current_job.capture = Mock()
                owner.method.get_frame.return_value = second
            else:
                owner.method._frame_cancel_generation += 1

    owner.blur_overlay_processor = SimpleNamespace(next_frame=invalidate)
    assert owner.next_frame() is second


def test_snapshot_is_preserved_before_overlay():
    owner = executor()
    owner._snapshot_enabled = True
    image = np.ones((16, 32, 3), dtype=np.uint8)
    owner.method.get_frame.return_value = image
    owner.blur_overlay_processor = SimpleNamespace(next_frame=lambda frame: frame.fill(0))
    assert owner.next_frame() is image and not image.any()
    assert owner._frame_snapshot[0].all()


@pytest.mark.parametrize("resume", [True, False])
def test_reset_during_overlay_does_not_republish_frame(resume):
    owner = executor()
    owner._snapshot_enabled = True
    owner.method.get_frame.return_value = np.zeros((16, 32, 3), dtype=np.uint8)

    def interrupt(_):
        owner.paused = True
        owner.reset_scene(check_enabled=False)
        if resume:
            owner.paused = False

    owner.blur_overlay_processor = SimpleNamespace(next_frame=interrupt)
    assert owner.next_frame() is None
    assert owner._frame is None and owner._last_frame is None
    assert not getattr(owner, "_frame_snapshot", None)


def test_overlay_error_drops_only_its_own_frame():
    owner = executor()
    owner.method.get_frame.return_value = np.zeros((16, 32, 3), dtype=np.uint8)
    owner.blur_overlay_processor = SimpleNamespace(next_frame=Mock(side_effect=RuntimeError()))
    with pytest.raises(RuntimeError):
        owner.next_frame()
    assert owner._frame is None and owner._last_frame is None
