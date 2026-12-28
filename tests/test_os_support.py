import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from ok.util import os_support
from ok.util.os_support import PlatformNotSupportedError, unsupported_class, unsupported_function

# Simulates a host without Win32: Windows-only modules cannot be imported,
# ctypes has no windll, and sys.platform is 'linux'. Standard library and
# third-party modules are loaded first under the real platform.
_SIMULATE_NON_WINDOWS = r'''
import ctypes, sys
import asyncio, concurrent.futures, json, logging.handlers, shlex, subprocess, tempfile, webbrowser
import cv2, numpy, psutil
for name in ('win32api', 'win32con', 'win32gui', 'win32process', 'win32ui', 'win32clipboard', 'win32event',
             'win32file', 'win32com', 'win32com.client', 'win32crypt', 'win32ts', 'win32security',
             'pywintypes', 'pythoncom', 'pydirectinput', 'pycaw', 'comtypes', 'mouse', 'd3dshot',
             'winreg', 'ctypes.wintypes'):
    sys.modules[name] = None
for name in ('windll', 'WinDLL', 'WINFUNCTYPE', 'oledll', 'WinError'):
    if hasattr(ctypes, name):
        delattr(ctypes, name)
sys.platform = 'linux'
'''

# The platform-neutral core: everything a headless task run, the CLI and the
# MCP server load. Windows back ends must stay out of their import graph.
CORE_MODULES = (
    'ok',
    'ok.cli',
    'ok.core.mcp_server',
    'ok.core.start_controller',
    'ok.core.task_manager',
    'ok.device.DeviceManager',
    'ok.device.capture',
    'ok.device.interaction',
    'ok.feature.FeatureSet',
    'ok.notification',
    'ok.task.TaskExecutor',
    'ok.task.task',
    'ok.util.GlobalConfig',
    'ok.util.process',
    'ok.util.window',
)


class TestOsDetection(unittest.TestCase):
    def detect(self, platform, android=False):
        with patch.object(os_support.sys, 'platform', platform):
            if android:
                with patch.object(os_support.sys, 'getandroidapilevel', create=True, new=lambda: 34):
                    return os_support._detect()
            return os_support._detect()

    def test_platform_names(self):
        self.assertEqual(os_support.WINDOWS, self.detect('win32'))
        self.assertEqual(os_support.MACOS, self.detect('darwin'))
        self.assertEqual(os_support.ANDROID, self.detect('android'))
        self.assertEqual(os_support.IOS, self.detect('ios'))

    def test_embedded_android_reports_linux_with_api_level(self):
        self.assertEqual(os_support.ANDROID, self.detect('linux', android=True))

    def test_current_flags_match(self):
        self.assertEqual(sys.platform == 'win32', os_support.IS_WINDOWS)


class TestUnsupportedStandIns(unittest.TestCase):
    def test_class_keeps_isinstance_and_refuses_instances(self):
        placeholder = unsupported_class('HwndWindow', 'Windows window capture')
        self.assertFalse(isinstance(object(), placeholder))
        with self.assertRaises(PlatformNotSupportedError) as raised:
            placeholder(1, 2, key=3)
        self.assertIn('Windows window capture', str(raised.exception))
        self.assertIsInstance(raised.exception, NotImplementedError)

    def test_function_raises(self):
        with self.assertRaises(PlatformNotSupportedError):
            unsupported_function('update_capture_method')()

    def test_require_os(self):
        os_support.require_os('anything', os_support.CURRENT_OS)
        other = os_support.LINUX if os_support.IS_WINDOWS else os_support.WINDOWS
        with self.assertRaises(PlatformNotSupportedError):
            os_support.require_os('anything', other)


@unittest.skipUnless(sys.platform == 'win32', 'compares with pywin32')
class TestVirtualKeyCodes(unittest.TestCase):
    def test_codes_match_win32con(self):
        import win32con
        from ok.device.interaction_methods import vk_codes
        names = [name for name in dir(vk_codes) if name.startswith('VK_')]
        self.assertTrue(names)
        for name in names:
            self.assertEqual(getattr(win32con, name), getattr(vk_codes, name), name)


class TestCoreImportsWithoutWin32(unittest.TestCase):
    def run_simulated(self, body):
        return subprocess.run(
            [sys.executable, '-c', _SIMULATE_NON_WINDOWS + body],
            cwd=os.path.dirname(os.path.dirname(__file__)),
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_core_modules_import(self):
        result = self.run_simulated(
            'import importlib\n'
            f'for name in {CORE_MODULES!r}:\n'
            '    importlib.import_module(name)\n'
            'from ok.util.os_support import CURRENT_OS\n'
            'assert CURRENT_OS == "linux", CURRENT_OS\n'
        )
        self.assertEqual(0, result.returncode, result.stderr[-3000:])

    def test_windows_back_ends_become_stand_ins(self):
        result = self.run_simulated(
            'from ok.device.capture import HwndWindow, ADBCaptureMethod, ImageCaptureMethod\n'
            'from ok.device.interaction import PostMessageInteraction, ADBInteraction\n'
            'from ok.util.os_support import PlatformNotSupportedError\n'
            'from ok.util import window\n'
            'assert window.find_hwnd("t", None, 0, 0)[1] == 0\n'
            'assert window.windows_graphics_available() is False\n'
            'assert window.WINDOWS_BUILD_NUMBER == -1\n'
            'assert not isinstance(object(), HwndWindow)\n'
            'try:\n'
            '    PostMessageInteraction(None, None)\n'
            'except PlatformNotSupportedError:\n'
            '    pass\n'
            'else:\n'
            '    raise AssertionError("PostMessageInteraction should be unsupported")\n'
        )
        self.assertEqual(0, result.returncode, result.stderr[-3000:])


if __name__ == '__main__':
    unittest.main()
