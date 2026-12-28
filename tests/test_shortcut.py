import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pyappify

from ok.util import shortcut
from ok.util.GlobalConfig import CREATE_DESKTOP_SHORTCUT, CREATE_START_MENU_SHORTCUT


class TestShortcutNotification(unittest.TestCase):
    def test_http_setup_keeps_nsis_shortcuts_while_zip_can_create_its_own(self):
        from ok.util.GlobalConfig import shortcut_supported
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(os.environ, {'OK_DISABLE_PYAPPIFY': '0'}), \
                patch.object(pyappify, 'app_json_path', os.path.join(folder, 'app.json'), create=True), \
                patch.object(shortcut, 'sys', SimpleNamespace(modules={})), \
                patch.object(shortcut, 'create_and_notify') as create:
            open(os.path.join(folder, 'pyappify-package.json'), 'w').close()
            self.assertEqual(os.name == 'nt', shortcut_supported())
            open(os.path.join(folder, 'pyappify-http-setup.json'), 'w').close()
            self.assertFalse(shortcut_supported())
            self.assertIsNone(shortcut.create_app_shortcut())
            create.assert_not_called()

    def test_manager_disables_shortcuts_for_headless_tasks(self):
        with patch.dict(os.environ, {'OK_DISABLE_PYAPPIFY': '1'}), \
                patch.object(shortcut, 'sys', SimpleNamespace(modules={})), \
                patch.object(pyappify, 'create_shortcut', create=True) as create:
            self.assertIsNone(shortcut.create_app_shortcut({CREATE_DESKTOP_SHORTCUT: True,
                                                            CREATE_START_MENU_SHORTCUT: True}))
            create.assert_not_called()

    def test_startup_respects_setup_and_preserves_legacy_shortcut_preferences(self):
        for version, exe, portable, start_menu, desktop, expected in (
            ('2.0.0-beta.2', 'app.exe', False, True, True, (True, False)),
            ('2.0.0', 'app.exe', False, False, True, None),
            ('1.2.9', 'app.exe', False, True, True, (True, True)),
            (None, None, False, False, True, (False, True)),
            (None, None, True, True, False, (True, False)),
            ('2.0.0', 'app.exe', True, True, True, (True, True)),
        ):
            config = {CREATE_START_MENU_SHORTCUT: start_menu, CREATE_DESKTOP_SHORTCUT: desktop}
            with self.subTest(version=version, portable=portable, config=config), \
                    patch.object(shortcut, 'sys', SimpleNamespace(modules={})), \
                    patch('ok.util.GlobalConfig.shortcut_supported', return_value=True), \
                    patch.object(pyappify, 'pyappify_version', version, create=True), \
                    patch.object(pyappify, 'pyappify_executable', exe, create=True), \
                    patch.object(pyappify, 'is_package_install', return_value=portable, create=True), \
                    patch.object(shortcut, 'create_and_notify') as create:
                worker = shortcut.create_app_shortcut(config)
                if expected is None:
                    self.assertIsNone(worker)
                    create.assert_not_called()
                else:
                    worker.join(1)
                    create.assert_called_once_with(*expected)
                self.assertEqual(config[CREATE_DESKTOP_SHORTCUT], desktop)

    def test_notifies_with_the_changed_paths(self):
        paths = [r"C:\Start Menu\Demo.lnk", r"C:\Desktop\Demo.lnk"]
        with patch.object(pyappify, "create_shortcut", return_value=paths) as create, \
                patch("ok.core.events.communicate.notification") as notification:
            self.assertEqual(paths, shortcut.create_and_notify(True, False))
        create.assert_called_once_with(start_menu=True, desktop=False)
        notification.emit.assert_called_once_with(
            shortcut.SHORTCUTS_CHANGED_MESSAGE, shortcut.SHORTCUTS_CHANGED_TITLE, False, True, None,
            {"paths": ", ".join(paths)}, None)

    def test_up_to_date_shortcuts_do_not_notify(self):
        with patch.object(pyappify, "create_shortcut", return_value=[]), \
                patch("ok.core.events.communicate.notification") as notification:
            self.assertEqual([], shortcut.create_and_notify(True, True))
        notification.emit.assert_not_called()

    def test_failure_does_not_notify(self):
        with patch.object(pyappify, "create_shortcut", side_effect=OSError("boom")), \
                patch("ok.core.events.communicate.notification") as notification:
            self.assertEqual([], shortcut.create_and_notify(True, True))
        notification.emit.assert_not_called()

    def test_message_is_translated_with_its_placeholder(self):
        from PySide6.QtCore import QCoreApplication, QTranslator
        app = QCoreApplication.instance() or QCoreApplication([])
        import ok.ui.qt.resources  # noqa: F401  registers :/i18n, as the app does
        translator = QTranslator()
        self.assertTrue(translator.load("zh_CN", ":/i18n"))
        app.installTranslator(translator)
        try:
            text = QCoreApplication.translate("app", shortcut.SHORTCUTS_CHANGED_MESSAGE)
            self.assertNotEqual(shortcut.SHORTCUTS_CHANGED_MESSAGE, text)
            self.assertIn("a.lnk", text.format(paths="a.lnk"))
        finally:
            app.removeTranslator(translator)


if __name__ == "__main__":
    unittest.main()
