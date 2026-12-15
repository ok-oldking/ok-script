import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import cv2
import numpy as np
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication

import ok.task.TaskExecutor as task_executor_module
from ok.core.events import communicate
from ok.device.capture_methods.image import ImageCaptureMethod
from ok.device.interaction_methods.do_nothing import DoNothingInteraction
from ok.task.TaskExecutor import TaskExecutor
from ok.ui.qt.MainWindow import MainWindow
from ok.ui.qt.debug.RunCodeTab import RunCodeTab
from ok.ui.qt.tasks.code_editor import CodeEditor
from ok.util.config import Config
from qt_helpers import key_click

class _SampleTask:
    name = "Sample"

    def __init__(self, executor=None):
        self.executor = executor

    def answer(self):
        print("thinking")
        return 42

    def on_destroy(self):
        pass


def _make_executor():
    capture = SimpleNamespace(
        name="device",
        connected=lambda: True,
        get_frame=lambda busy_wait=0: np.zeros((20, 20, 3), np.uint8),
    )
    interaction = SimpleNamespace(
        name="device",
        should_capture=lambda: True,
        on_run=Mock(),
        on_destroy=Mock(),
    )
    executor = TaskExecutor.__new__(TaskExecutor)
    executor.lock = threading.Lock()
    executor._wake_condition = threading.Condition()
    executor._wake_version = 0
    executor._destroy_lock = threading.Lock()
    executor._destroyed = False
    executor.exit_event = threading.Event()
    executor.current_task = None
    executor.current_job = None
    executor._job_queue = []
    executor._exclusive_owner = None
    executor.onetime_tasks = []
    executor.onetime_task_queue = []
    executor.trigger_tasks = []
    executor.trigger_task_index = -1
    executor.thread = None
    executor.paused = True
    executor.pause_start = time.time()
    executor.pause_end_time = time.time()
    executor.debug_mode = False
    executor._frame = None
    executor._last_frame_time = 0
    executor.scene = None
    executor.blur_overlay_processor = None
    executor.basic_options = {"Trigger Interval": 0}
    executor.device_manager = SimpleNamespace(
        capture_method=capture,
        interaction=interaction,
        get_preferred_device=lambda: {"imei": "device"},
    )
    return executor


class TestCodeEditor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication([])

    def tearDown(self):
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def _make_editor(self, text=""):
        editor = CodeEditor()
        editor.setPlainText(text)
        self.addCleanup(editor.deleteLater)
        return editor

    def test_ctrl_slash_toggles_comments_and_preserves_selection(self):
        editor = self._make_editor("alpha\n    beta\ngamma")
        cursor = editor.textCursor()
        cursor.setPosition(2)
        cursor.setPosition(14, QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cursor)

        key_click(editor, Qt.Key.Key_Slash, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual("# alpha\n    # beta\ngamma", editor.toPlainText())
        self.assertEqual("pha\n    # beta", editor.textCursor().selectedText().replace("\u2029", "\n"))

        key_click(editor, Qt.Key.Key_Slash, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual("alpha\n    beta\ngamma", editor.toPlainText())
        self.assertEqual("pha\n    beta", editor.textCursor().selectedText().replace("\u2029", "\n"))

    def test_tab_and_shift_tab_indent_and_unindent(self):
        editor = self._make_editor("ab")
        cursor = editor.textCursor()
        cursor.setPosition(2)
        editor.setTextCursor(cursor)
        key_click(editor, Qt.Key.Key_Tab)
        self.assertEqual("ab  ", editor.toPlainText())

        editor.setPlainText("one\ntwo\nthree")
        cursor = editor.textCursor()
        cursor.setPosition(0)
        cursor.setPosition(7, QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cursor)

        key_click(editor, Qt.Key.Key_Tab)
        self.assertEqual("    one\n    two\nthree", editor.toPlainText())
        self.assertEqual("one\n    two", editor.textCursor().selectedText().replace("\u2029", "\n"))

        key_click(editor, Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual("one\ntwo\nthree", editor.toPlainText())

    def test_readonly_editor_ignores_editing_shortcuts(self):
        editor = self._make_editor("alpha")
        editor.setReadOnly(True)
        key_click(editor, Qt.Key.Key_Slash, Qt.KeyboardModifier.ControlModifier)
        key_click(editor, Qt.Key.Key_Tab)
        self.assertEqual("alpha", editor.toPlainText())


class TestRunCodeTab(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        config_patcher = patch.object(Config, "config_folder", self.temp_dir.name)
        config_patcher.start()
        self.addCleanup(config_patcher.stop)

        sleep_patcher = patch.object(task_executor_module, "prevent_sleeping")
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

        self.executor = _make_executor()
        self.task = _SampleTask(self.executor)
        self.executor.onetime_tasks = [self.task]

    def tearDown(self):
        self.executor.stop()
        if self.executor.thread is not None:
            self.executor.thread.join(2)
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def _make_tab(self, executor=None):
        tab = RunCodeTab(executor=self.executor if executor is None else executor)

        def cleanup():
            tab.dispose()
            tab.deleteLater()

        self.addCleanup(cleanup)
        return tab

    @staticmethod
    def _process_until(predicate, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            QApplication.processEvents()
            if predicate():
                return True
            time.sleep(0.01)
        QApplication.processEvents()
        return bool(predicate())

    def test_executes_code_with_task_self_and_persists_session(self):
        tab = self._make_tab()
        tab.task_selector.setCurrentIndex(1)
        tab.editor.setPlainText("counter = 10\nprint(task is self, task.name)\nself.answer()")

        tab.run_code()
        self.assertTrue(
            self._process_until(lambda: tab.current_job is None and ">>> 42" in tab.output.toPlainText())
        )
        output = tab.output.toPlainText()
        self.assertIn("True Sample\nthinking\n\n>>> 42\n", output)
        self.assertEqual("_SampleTask", tab.config["target_task"])
        self.assertIn("counter = 10", tab.config["code"])

        tab.editor.setPlainText("counter + 5")
        tab.run_code()
        self.assertTrue(
            self._process_until(lambda: tab.current_job is None and ">>> 15" in tab.output.toPlainText())
        )

        tab.reset_session()
        self.assertNotIn("counter", tab.session.namespace)
        self.assertEqual("Session reset", tab.output_status.text())

    def test_task_reload_updates_selector_and_evicts_stale_bindings(self):
        tab = self._make_tab()
        tab.task_selector.setCurrentIndex(1)
        tab.editor.setPlainText("1")
        tab.run_code()
        self.assertTrue(self._process_until(lambda: tab.current_job is None))
        self.assertIs(tab.session.namespace["task"], self.task)
        self.assertIs(tab.session.namespace["self"], self.task)

        replacement = _SampleTask(self.executor)
        self.executor.onetime_tasks = [replacement]
        communicate.task_list_updated.emit()

        self.assertIs(tab.task_selector.currentData(), replacement)
        self.assertNotIn("task", tab.session.namespace)
        self.assertNotIn("self", tab.session.namespace)

        tab.dispose()
        second = _SampleTask(self.executor)
        self.executor.onetime_tasks = [second]
        communicate.task_list_updated.emit()
        self.assertIs(tab.task_selector.currentData(), replacement)

    def test_dispose_during_screenshot_preparation_ignores_result(self):
        image_path = os.path.join(self.temp_dir.name, "frame.png")
        cv2.imwrite(image_path, np.zeros((16, 24, 3), np.uint8))

        for path in (image_path, os.path.join(self.temp_dir.name, "missing.png")):
            with self.subTest(path=path):
                tab = self._make_tab()
                tab.selected_images = [path]
                # Hold the worker until disposal, then deliver its result through Qt.
                with patch.object(threading.Thread, "start", autospec=True) as start:
                    tab.run_code()
                worker = start.call_args.args[0]
                tab.dispose()
                status = tab.output_status.text()
                with (
                    patch.object(tab.session, "submit") as submit,
                    patch("ok.ui.qt.debug.RunCodeTab.show_toast") as toast,
                ):
                    worker.start()
                    worker.join(2)
                    self.assertFalse(worker.is_alive())
                    QApplication.processEvents()
                    submit.assert_not_called()
                    toast.assert_not_called()
                    self.assertEqual(status, tab.output_status.text())

    def test_screenshot_replay_and_cancel_run(self):
        image_path = os.path.join(self.temp_dir.name, "frame.png")
        cv2.imwrite(image_path, np.full((16, 24, 3), 128, dtype=np.uint8))

        tab = self._make_tab()
        with patch("ok.ui.qt.debug.RunCodeTab.QFileDialog.getOpenFileNames", return_value=([image_path], "")):
            tab.select_screenshots()

        self.assertEqual([image_path], tab.selected_images)
        self.assertEqual("1 screenshots", tab.select_screenshots_button.text())
        self.assertFalse(tab.clear_screenshots_button.isHidden())

        tab.editor.setPlainText(
            "print(type(executor.current_job.capture).__name__, "
            "type(executor.current_job.interaction).__name__)\n"
            "executor.current_job.capture.get_frame().shape"
        )
        tab.run_code()
        self.assertTrue(
            self._process_until(
                lambda: tab.current_job is None and ">>> (16, 24, 3)" in tab.output.toPlainText()
            )
        )
        self.assertIn(
            f"{ImageCaptureMethod.__name__} {DoNothingInteraction.__name__}",
            tab.output.toPlainText(),
        )

        tab.clear_screenshots()
        self.assertEqual([], tab.selected_images)
        self.assertTrue(tab.clear_screenshots_button.isHidden())

        tab.editor.setPlainText("executor.sleep(5)")
        tab.run_code()
        self.assertTrue(self._process_until(lambda: tab.current_job is not None))
        tab.stop_run()
        self.assertTrue(self._process_until(lambda: tab.current_job is None))
        self.assertEqual("Cancelled", tab.output_status.text())
        self.assertIn("Run cancelled.", tab.output.toPlainText())


class TestRunCodeTabIntegration(unittest.TestCase):
    def test_navigate_tab_switches_to_run_code_tab(self):
        run_code_tab = object()
        harness = SimpleNamespace(
            run_bar=SimpleNamespace(open_popover=Mock()),
            switch_to=Mock(),
            tasks_page=None,
            schedule_tab=None,
            log_page=None,
            diagnosis_page=None,
            run_code_tab=run_code_tab,
            about_tab=None,
            child_session_tab=None,
        )

        MainWindow.navigate_tab(harness, "run_code")
        harness.switch_to.assert_called_once_with(run_code_tab)

if __name__ == "__main__":
    unittest.main()
