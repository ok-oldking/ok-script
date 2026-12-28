import threading
import unittest
from unittest.mock import MagicMock, patch

from ok.device.capture_methods.hwnd_window import HwndWindow
from ok.device.DeviceManager import DeviceManager
from ok.util.handler import ExitEvent, Handler


class TestHwndWindowUpdateWindow(unittest.TestCase):
    def test_update_window_sets_hwnd_classes_before_refresh(self):
        win = object.__new__(HwndWindow)
        win.frame_width = 0
        win.frame_height = 0
        win.frame_aspect_ratio = 0
        win.hwnd = 123
        win.hwnd_class = 'UnrealWindow'
        win.top_hwnd_class = None

        seen = {}

        def fake_do_update_window_size():
            seen['exe_names'] = list(win.exe_names)
            seen['hwnd_class'] = win.hwnd_class
            seen['top_hwnd_class'] = win.top_hwnd_class
            seen['hwnd_before_find'] = win.hwnd

        win.do_update_window_size = fake_do_update_window_size

        win.update_window(
            title=None,
            exe_name=['NTEGame.exe'],
            frame_width=0,
            frame_height=0,
            player_id=-1,
            hwnd_class='Qt51517QWindowOwnDC',
            top_hwnd_class=['Qt51517QWindowToolSaveBitsOwnDC'],
        )

        self.assertEqual(seen['exe_names'], ['NTEGame.exe'])
        self.assertEqual(seen['hwnd_class'], 'Qt51517QWindowOwnDC')
        self.assertEqual(seen['top_hwnd_class'], ['Qt51517QWindowToolSaveBitsOwnDC'])
        self.assertEqual(seen['hwnd_before_find'], 0)


class TestDeviceManagerEnsureCaptureSync(unittest.TestCase):
    def test_ensure_capture_waits_for_do_start_on_handler_thread(self):
        exit_event = ExitEvent()
        handler = Handler(exit_event, name='TestRefreshAdb', daemon=True)
        try:
            dm = object.__new__(DeviceManager)
            dm.exit_event = exit_event
            dm.handler = handler
            dm.config = {'selected_hwnd': 0, 'preferred': '', 'pc_full_path': '', 'capture': 'WGC', 'interaction': ''}
            dm.device_dict = {}
            dm.resolution_dict = {}
            dm._device = None
            dm.windows_capture_config = {
                'exe': ['HTGame.exe'],
                'hwnd_class': 'UnrealWindow',
                'capture_method': ['WGC', 'BitBlt_RenderFull'],
                'interaction': ['PostMessage'],
            }
            dm.child_session_config = None
            dm.in_child_session = False
            dm.hwnd_window = MagicMock(width=1280, height=720)

            started_on_handler = []

            def fake_update_pc_device():
                dm.device_dict['pc_999'] = {
                    'imei': 'pc_999',
                    'device': 'windows',
                    'connected': True,
                    'real_hwnd': 999,
                    'exe': ['NTEGame.exe'],
                }
                return 'pc_999'

            def fake_do_start(notify=True):
                started_on_handler.append(
                    (
                        threading.current_thread() is handler.thread,
                        dm.config.get('preferred'),
                        dm.windows_capture_config.get('hwnd_class'),
                    )
                )

            dm.update_pc_device = fake_update_pc_device
            dm.do_start = fake_do_start

            dm.ensure_capture({
                'windows': {
                    'exe': ['NTEGame.exe'],
                    'hwnd_class': 'Qt51517QWindowOwnDC',
                    'top_hwnd_class': ['Qt51517QWindowToolSaveBitsOwnDC'],
                    'interaction': 'PostMessage',
                    'capture_method': 'WGC',
                }
            })

            self.assertTrue(started_on_handler)
            self.assertEqual(
                started_on_handler[-1],
                (True, 'pc_999', 'Qt51517QWindowOwnDC'),
            )
            dm.hwnd_window.do_update_window_size.assert_called()
        finally:
            exit_event.set()
            handler.join(timeout=2)


if __name__ == '__main__':
    unittest.main()
