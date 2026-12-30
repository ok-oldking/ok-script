import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

import ok.task.TaskExecutor as task_executor_module
from ok import App
from ok.task.TaskExecutor import TaskExecutor, error_screenshot_name
from ok.task.exceptions import CannotFindException, FinishedException, TaskDisabledException


class DailyTask:
    """Stands in for a game task whose display name has an emoji."""

    def __init__(self, run):
        self.name = '📅 Daily Task'
        self.start_time = None
        self.running = False
        self.exit_after_task = False
        self.config = {}
        self.run = run
        self.disable = Mock()
        self.info_set = Mock()
        self.on_destroy = Mock()
        self._app = SimpleNamespace(tr=lambda text: text)


class TestErrorScreenshot(unittest.TestCase):
    def make_executor(self):
        executor = TaskExecutor.__new__(TaskExecutor)
        executor.lock = threading.Lock()
        executor._wake_condition = threading.Condition()
        executor._wake_version = 0
        executor.exit_event = threading.Event()
        executor.current_task = None
        executor.onetime_tasks = []
        executor.onetime_task_queue = []
        executor.trigger_tasks = []
        executor.trigger_task_index = -1
        executor.current_job = None
        executor._job_queue = []
        executor._exclusive_owner = None
        executor.thread = None
        executor.debug_mode = False
        executor.paused = False
        executor._frame = None
        executor._last_frame = None
        executor._last_frame_time = time.time()
        executor._snapshot_enabled = False
        executor.scene = None
        executor.check_enabled = lambda check_pause=True: None
        executor.device_manager = SimpleNamespace(interaction=SimpleNamespace(on_run=Mock()))
        return executor

    def run_task(self, executor, task):
        calls = iter([(task, False, False)])
        executor.next_task = lambda: next(calls, (None, False, False))
        executor._wait_for_activity = lambda *args: executor.exit_event.set()
        with patch.object(task_executor_module.communicate.task, 'emit'), \
                patch.object(task_executor_module.communicate.notification, 'emit'), \
                patch.object(task_executor_module.communicate.screenshot, 'emit') as screenshot, \
                patch.object(task_executor_module, 'prevent_sleeping'):
            executor.execute()
        return screenshot

    def test_exit_after_task_only_treats_explicit_false_as_failure(self):
        for result in (True, None, False, 0):
            for cli_exit, config_exit in ((True, False), (False, True), (False, False)):
                with self.subTest(result=result, cli_exit=cli_exit, config_exit=config_exit):
                    executor = self.make_executor()
                    executor.task_exit_code = 0
                    executor.next_frame = Mock(return_value=None)
                    executor.device_manager.stop_hwnd = Mock()
                    executor.device_manager.request_close_captured_window = Mock()
                    executor.device_manager.interaction.on_destroy = Mock()
                    task = DailyTask(Mock(return_value=result))
                    task.exit_after_task = cli_exit
                    task.config = {'Exit After Task': config_exit}
                    exiting = cli_exit or config_exit
                    with patch.object(task_executor_module, 'communicate') as events, \
                            patch.object(task_executor_module, 'alert_info') as alert, \
                            patch.object(task_executor_module.time, 'sleep'):
                        self.run_task(executor, task)
                    events.task_done.emit.assert_called_once_with(task)
                    self.assertEqual(executor.task_exit_code, int(exiting and result is False))
                    self.assertEqual(events.quit.emit.call_count, int(exiting))
                    self.assertEqual(executor.device_manager.stop_hwnd.call_count, int(exiting))
                    executor.device_manager.request_close_captured_window.assert_not_called()
                    self.assertEqual(alert.call_count, int(exiting and result is not False))

    def run_failure(self, *, cli_exit=True, config_exit=False, trigger=False, error=None, close_error=None):
        executor = self.make_executor()
        executor.task_exit_code = 0
        executor.device_manager.stop_hwnd = Mock()
        executor.device_manager.request_close_captured_window = Mock(side_effect=close_error)
        executor.device_manager.interaction.on_destroy = Mock()
        frame = np.ones((20, 20, 3), np.uint8)
        executor._frame = frame
        task = DailyTask(Mock(side_effect=error or RuntimeError('backpack did not open')))
        task.exit_after_task = cli_exit
        task.config = {'Exit After Task': config_exit}
        tasks = iter([(task, False, trigger)])
        executor.next_task = Mock(side_effect=lambda: next(tasks, (None, False, False)))
        # Avoid hanging the test if the executor goes back to waiting for work.
        executor._wait_for_activity = Mock(side_effect=lambda *args: executor.exit_event.set())
        with patch.object(task_executor_module, 'communicate') as events, \
                patch.object(task_executor_module, 'prevent_sleeping'), \
                patch.object(task_executor_module, 'alert_info') as alert, \
                patch.object(task_executor_module.time, 'time', return_value=executor._last_frame_time), \
                patch.object(task_executor_module.time, 'sleep'):
            # Qt may not deliver quit until after the worker returns from emit().
            events.attach_mock(executor.device_manager.request_close_captured_window, 'close_window')
            executor.execute()
        alert.assert_not_called()
        executor.device_manager.stop_hwnd.assert_not_called()
        events.task_done.emit.assert_not_called()
        task.run.assert_called_once()
        return executor, events, frame

    def test_cli_exit_on_failure_preserves_error_and_quits_with_failure(self):
        for close_error in (None, RuntimeError('window already gone')):
            with self.subTest(close_error=close_error):
                executor, events, frame = self.run_failure(close_error=close_error)
                events.notification.emit.assert_called_once()
                events.screenshot.emit.assert_called_once()
                self.assertIs(events.screenshot.emit.call_args.args[0], frame)
                self.assertEqual(executor.task_exit_code, 1)
                executor.device_manager.request_close_captured_window.assert_called_once()
                events.quit.emit.assert_called_once()
                order = [call[0] for call in events.mock_calls]
                self.assertLess(order.index('screenshot.emit'), order.index('close_window'))
                self.assertLess(order.index('close_window'), order.index('quit.emit'))
                executor.next_task.assert_called_once_with()
                executor._wait_for_activity.assert_not_called()

    def test_failed_task_exit_status_reaches_app_exit(self):
        executor, _, _ = self.run_failure()
        app = SimpleNamespace(app=Mock(), task_executor=executor)
        app.app.exec.return_value = 0
        with patch.dict('sys.modules', {'PySide6.QtCore': SimpleNamespace(QTimer=Mock())}), \
                patch('signal.signal'), patch('ok.util.process.start_exit_watchdog') as watchdog, \
                self.assertRaises(SystemExit) as stopped:
            App.exec(app)
        self.assertEqual(stopped.exception.code, 1)
        watchdog.assert_called_once_with(exit_code=1)

    def test_failure_without_cli_exit_and_control_flow_do_not_quit(self):
        for options in ({'cli_exit': False}, {'cli_exit': False, 'config_exit': True},
                        {'trigger': True}, {'error': TaskDisabledException()}, {'error': FinishedException()}):
            with self.subTest(options=options):
                executor, events, _ = self.run_failure(**options)
                self.assertEqual(executor.task_exit_code, 0)
                executor.device_manager.request_close_captured_window.assert_not_called()
                events.quit.emit.assert_not_called()

    def test_error_after_sleep_saves_last_frame_in_error_folder(self):
        executor = self.make_executor()
        frame = np.ones((20, 20, 3), np.uint8)

        def next_frame(time_out=None):
            executor._frame = frame
            executor._last_frame = frame
            return frame

        executor.next_frame = next_frame

        def run():
            # Like wait_combat(): sleep() clears the scene, then the task raises.
            executor.reset_scene(check_enabled=False)
            raise CannotFindException('cant find the f to enter')

        screenshot = self.run_task(executor, DailyTask(run))

        screenshot.assert_called_once()
        saved_frame, name, show_box, _ = screenshot.call_args.args
        self.assertIs(saved_frame, frame)
        self.assertEqual('error/error_DailyTask_CannotFindException', name)
        self.assertTrue(show_box)

    def test_frame_from_previous_task_is_not_used(self):
        executor = self.make_executor()
        executor._last_frame = np.ones((20, 20, 3), np.uint8)
        executor.next_frame = lambda time_out=None: None

        def run():
            raise Exception('boom')

        screenshot = self.run_task(executor, DailyTask(run))

        screenshot.assert_not_called()

    def test_reset_scene_keeps_last_frame(self):
        executor = self.make_executor()
        frame = np.ones((20, 20, 3), np.uint8)
        executor._frame = frame
        executor._last_frame = frame

        executor.reset_scene(check_enabled=False)

        self.assertIsNone(executor._frame)
        self.assertIs(executor._last_frame, frame)

    def test_error_screenshot_name_is_ascii(self):
        task = DailyTask(Mock())

        self.assertEqual('error/error_DailyTask_Exception', error_screenshot_name(task, Exception('x')))


if __name__ == '__main__':
    unittest.main()
