import os
import unittest
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from ok.ui.qt.tasks.config_editors import ConfigEditor, NumberEditor
from ok.ui.qt.tasks.config_form import ConfigForm
from ok.util.config import Config


class MemoryConfig(Config):
    def __init__(self, **values):
        dict.__init__(self, values)
        self.default = values.copy()
        self.validator = None

    def save_file(self):
        pass


class TestConfigEditorFactory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def form(self, config, types):
        form = ConfigForm(None, config, config.default, {}, types)
        self.addCleanup(form.deleteLater)
        return form

    def test_custom_editor_uses_form_config_and_controls_sub_rows(self):
        class Editor(ConfigEditor):
            def on_form_ready(self, form):
                self.child = form.config_widget_by_key["count"]

        def create(form, key, value):
            self.assertEqual((key, value), ("enabled", False))
            return Editor(form.config_description, form.config, key)

        types = {"enabled": {"editor_factory": create, "sub_configs": {True: ["count"]}}}
        first = self.form(MemoryConfig(enabled=False, count=2), types)
        second = self.form(MemoryConfig(enabled=False, count=3), types)
        editor = first.config_widget_by_key["enabled"]
        self.assertTrue(editor.child.isHidden())
        editor.update_config(True)
        self.assertFalse(editor.child.isHidden())
        self.assertFalse(second.config["enabled"])
        first.config["enabled"] = False
        first.update_config()
        self.assertTrue(editor.child.isHidden())

    def test_none_uses_default_and_hidden_factory_is_skipped(self):
        hidden = Mock()
        form = self.form(MemoryConfig(x=1, y=2), {
            "x": {"editor_factory": lambda *args: None},
            "y": {"editor_factory": hidden, "hidden": True},
        })
        self.assertIsInstance(form.config_widget_by_key["x"], NumberEditor)
        hidden.assert_not_called()

    def test_invalid_editor_has_field_specific_error(self):
        with self.assertRaisesRegex(TypeError, "editor_factory for 'x'"):
            self.form(MemoryConfig(x=1), {"x": {"editor_factory": lambda *args: object()}})
