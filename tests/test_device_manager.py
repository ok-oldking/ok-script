import subprocess
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok.device.DeviceManager import DeviceManager, resolve_emulator_window_exe
from ok.util.config import Config


class TestCloseCapturedWindow(unittest.TestCase):
    def test_only_requests_close_on_verified_local_capture(self):
        path = r'C:\Game\client.exe'
        for scenario in ('current', 'lost', 'changed', 'other capture', 'remote', 'switched', 'recaptured'):
            with self.subTest(scenario=scenario):
                window = SimpleNamespace(hwnd=23, exe_full_path=path)
                manager = Mock()
                manager.hwnd_window = window
                manager.capture_method.hwnd_window = window
                if scenario == 'lost':
                    window.hwnd = 0
                elif scenario == 'other capture':
                    manager.capture_method.hwnd_window = SimpleNamespace(hwnd=42, exe_full_path=path)
                elif scenario == 'remote':
                    manager.hwnd_window = manager.capture_method.hwnd_window = Mock(hwnd=23, exe_full_path=path)

                def lookup(hwnd):
                    if scenario == 'switched':
                        window.hwnd = 42
                    if scenario == 'recaptured':
                        manager.capture_method.hwnd_window = SimpleNamespace(hwnd=42, exe_full_path=path)
                    return '', 'other.exe' if scenario == 'changed' else path, ''

                gui = Mock()
                with patch('ok.device.DeviceManager.IS_WINDOWS', True), \
                        patch('ok.device.DeviceManager.HwndWindow', SimpleNamespace), \
                        patch('ok.util.window.get_exe_by_hwnd', side_effect=lookup), \
                        patch('ok.device.DeviceManager.kill_exe') as kill, \
                        patch.dict('sys.modules', win32gui=gui, win32con=SimpleNamespace(WM_CLOSE=16)):
                    DeviceManager.request_close_captured_window(manager)
                kill.assert_not_called()
                if scenario == 'current':
                    gui.PostMessage.assert_called_once_with(23, 16, 0, 0)
                else:
                    gui.PostMessage.assert_not_called()


class TestEmulatorWindowExe(unittest.TestCase):
    def test_resolves_mumu_15_instance_window(self):
        launcher = r'C:\Program Files\Netease\MuMu\nx_main\MuMuNxMain.exe'

        result = resolve_emulator_window_exe(launcher, 'MuMuPlayer-15.0-1')

        self.assertEqual(
            r'C:\Program Files\Netease\MuMu\nx_device\15.0\shell\MuMuNxDevice.exe',
            result)

    def test_resolves_mumu_12_instance_window(self):
        launcher = r'C:\MuMu\nx_main\MuMuNxMain.exe'

        result = resolve_emulator_window_exe(launcher, 'MuMuPlayer-12.0-0')

        self.assertEqual(
            r'C:\MuMu\nx_device\12.0\shell\MuMuNxDevice.exe', result)

    def test_keeps_other_emulator_executable(self):
        executable = r'C:\LDPlayer\dnplayer.exe'

        self.assertEqual(
            executable,
            resolve_emulator_window_exe(executable, 'leidian0'))


class TestPreferredCapture(unittest.TestCase):
    def _manager(self, kind, capture, methods):
        manager = Mock()
        manager.config = {'capture': capture}
        manager.windows_capture_config = {'capture_method': methods}
        manager.get_preferred_device.return_value = {'device': kind}
        manager.available_capture_methods = (
            lambda device=None: DeviceManager.available_capture_methods(manager, device))
        return manager

    def test_falls_back_when_saved_capture_belongs_to_another_device(self):
        manager = self._manager('windows', 'browser', ['WGC', 'BitBlt'])
        self.assertEqual('WGC', DeviceManager.get_preferred_capture(manager))

    def test_keeps_saved_capture_when_available(self):
        manager = self._manager('windows', 'BitBlt', ['WGC', 'BitBlt'])
        self.assertEqual('BitBlt', DeviceManager.get_preferred_capture(manager))

    def test_browser_device_reports_browser_capture(self):
        manager = self._manager('browser', 'WGC', [])
        self.assertEqual('browser', DeviceManager.get_preferred_capture(manager))

    def test_unavailable_wgc_is_removed_logged_and_reflected_in_preferred_capture(self):
        import ok as ok_module
        windows_config = {'capture_method': ['WGC', 'WGC_HDR', 'BitBlt_RenderFull']}
        wgc_check = Mock(return_value=False)

        with patch.object(ok_module.logger, 'warning') as warning:
            available = ok_module._filter_windows_capture_methods(windows_config, wgc_check)

        self.assertEqual(['BitBlt_RenderFull'], available)
        self.assertEqual(['BitBlt_RenderFull'], windows_config['capture_method'])
        wgc_check.assert_called_once_with()
        warning.assert_called_once()
        self.assertIn('WGC', warning.call_args.args[0])
        self.assertIn('BitBlt_RenderFull', warning.call_args.args[0])

        manager = self._manager('windows', 'WGC', windows_config['capture_method'])
        self.assertEqual('BitBlt_RenderFull', DeviceManager.get_preferred_capture(manager))

    def test_available_wgc_is_kept_without_warning(self):
        import ok as ok_module
        windows_config = {'capture_method': ['WGC', 'BitBlt_RenderFull']}

        with patch.object(ok_module.logger, 'warning') as warning:
            available = ok_module._filter_windows_capture_methods(windows_config, lambda: True)

        self.assertEqual(['WGC', 'BitBlt_RenderFull'], available)
        self.assertEqual(['WGC', 'BitBlt_RenderFull'], windows_config['capture_method'])
        warning.assert_not_called()


class TestPreferredDevice(unittest.TestCase):
    missing_window = (None, 0, None, 0, 0, 0, 0, [])

    def setUp(self):
        class FakeBrowserCapture:
            start_browser = Mock()

            def __init__(self, *args, **kwargs):
                pass

            def connected(self):
                return False

        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(Config, 'config_folder', folder))
        self.enterContext(patch('ok.device.DeviceManager.IS_WINDOWS', True))
        self.enterContext(patch('ok.device.DeviceManager._running_in_child_session', return_value=False))
        self.enterContext(patch('ok.device.DeviceManager.HwndWindow'))
        self.enterContext(patch('ok.device.DeviceManager.Handler'))
        self.enterContext(patch('ok.device.DeviceManager.BrowserCaptureMethod', FakeBrowserCapture))
        self.start_browser = FakeBrowserCapture.start_browser
        self.update_capture = self.enterContext(patch('ok.device.DeviceManager.update_capture_method'))
        self.update_capture.return_value.connected.return_value = False
        self.wgc_available = self.enterContext(
            patch('ok.device.DeviceManager.windows_graphics_available', return_value=True))
        self.find_hwnd = self.enterContext(patch('ok.device.DeviceManager.find_hwnd'))
        self.find_hwnd.return_value = self.missing_window

    def make_manager(self, capture_mode=None):
        browser = {'nick': 'Cloud'}
        if capture_mode is not None:
            browser['capture'] = capture_mode
        manager = DeviceManager({'windows': {'exe': 'game.exe'}, 'browser': browser},
                                exit_event=threading.Event())
        manager.interaction = Mock(spec=manager.win_interaction_class)
        return manager

    def show_window(self, hwnd):
        self.find_hwnd.return_value = ('Game', hwnd, r'C:\Game\game.exe', 0, 0, 1920, 1080, [])

    def test_no_preference_defaults_to_pc_even_if_browser_was_found_first(self):
        manager = self.make_manager()
        manager.update_browser_device()
        manager.do_refresh(current=True)
        manager.do_start()

        self.assertEqual('pc', manager.config['preferred'])
        self.start_browser.assert_not_called()

    def test_adb_timeout_does_not_hide_pc_or_browser(self):
        manager = self.make_manager()
        manager.adb_capture_config = {}
        manager._adb = Mock()
        manager._adb.iter_device.side_effect = subprocess.TimeoutExpired('adb start-server', 20)
        self.show_window(101)

        with patch.object(manager, 'refresh_emulators'), patch('ok.device.DeviceManager.logger.error') as error:
            manager.do_refresh(current=True)

        manager._adb.iter_device.assert_called_once_with()
        error.assert_called_once()
        self.assertIn('browser', manager.device_dict)
        self.assertTrue(manager.device_dict['pc_101']['connected'])
        self.assertEqual('pc_101', manager.get_preferred_device()['imei'])

    def test_adb_timeout_does_not_hide_macos_target(self):
        manager = self.make_manager()
        manager.adb_capture_config = {}
        manager._adb = Mock()
        manager._adb.iter_device.side_effect = subprocess.TimeoutExpired('adb start-server', 20)
        manager.macos_window_config = {'bundle_identifiers': ['com.kurogame.mingchao']}
        manager.child_session_config = {'nick': 'Wuthering Waves (Child Session)'}

        def fake_report(entry):
            entry['connected'] = True
            entry['width'] = 1920
            entry['height'] = 1080
            entry['window_id'] = 42

        with patch.object(manager, 'refresh_emulators'), \
                patch.object(manager, '_active_capture', return_value='ChildSession'), \
                patch.object(manager, '_report_child_session_window', side_effect=fake_report), \
                patch('ok.device.DeviceManager.logger.error') as error:
            manager.do_refresh(current=True)

        manager._adb.iter_device.assert_called_once_with()
        error.assert_called_once()
        self.assertIn('macos', manager.device_dict)
        self.assertTrue(manager.device_dict['macos']['connected'])
        self.assertTrue(manager.device_dict['macos']['target_bound'])
        self.assertEqual(42, manager.device_dict['macos']['window_id'])

    def test_pc_relaunch_keeps_new_window_while_capture_is_disconnected(self):
        from ok.device.capture_methods.child_session import ChildSessionCaptureMethod

        manager = self.make_manager()
        self.show_window(101)
        manager.do_refresh()
        self.find_hwnd.return_value = self.missing_window
        manager.do_refresh(current=True)
        self.assertEqual('pc', manager.config['preferred'])

        self.show_window(202)
        # The desktop HWND can change while the child session still has no window.
        capture = Mock(spec=ChildSessionCaptureMethod)
        capture.hwnd_window = Mock(exists=False)
        with patch.object(manager, 'capture_method', capture), \
                patch.object(manager, '_active_capture', return_value='ChildSession'):
            manager.do_refresh(current=True)
        self.assertFalse(manager.device_dict['pc_202']['connected'])
        manager.do_start()

        self.assertEqual('pc_202', manager.config['preferred'])
        self.assertEqual(202, manager.config['selected_hwnd'])
        self.start_browser.assert_not_called()

    def test_window_loss_with_browser_first_persists_pc_across_restart(self):
        manager = self.make_manager()
        self.show_window(101)
        manager.do_refresh()
        self.assertEqual('pc_101', manager.config['preferred'])

        self.find_hwnd.return_value = self.missing_window
        manager.do_refresh(current=True)
        self.assertEqual(['browser', 'pc'], list(manager.device_dict))
        self.assertFalse(any(d['connected'] for d in manager.get_devices()))
        self.assertEqual('pc', manager.config['preferred'])
        manager.do_start()  # Run the follow-up normally queued on the handler.
        self.update_capture.assert_called_once()
        self.start_browser.assert_not_called()

        restarted = self.make_manager()
        self.assertEqual('pc', restarted.config['preferred'])
        restarted.do_refresh()
        self.assertIs(self.update_capture.return_value, restarted.capture_method)
        self.start_browser.assert_not_called()

        self.show_window(202)
        restarted.do_refresh()
        self.assertEqual('pc_202', restarted.config['preferred'])
        self.assertEqual(202, restarted.config['selected_hwnd'])

    def test_restart_with_missing_window_and_pc_first(self):
        self.show_window(101)
        self.make_manager().do_refresh()
        self.find_hwnd.return_value = self.missing_window
        manager = self.make_manager()
        self.assertEqual('pc_101', manager.config['preferred'])
        self.assertEqual(101, manager.config['selected_hwnd'])
        manager.do_refresh()
        self.assertEqual(['pc', 'browser'], list(manager.device_dict))
        self.assertFalse(any(d['connected'] for d in manager.get_devices()))
        self.assertEqual('pc', manager.config['preferred'])

    def test_refresh_replaces_stale_hwnd_without_an_intermediate_disconnect(self):
        manager = self.make_manager()
        self.show_window(101)
        manager.do_refresh()
        self.show_window(202)
        manager.do_refresh()
        self.assertEqual(101, self.find_hwnd.call_args.kwargs['selected_hwnd'])
        self.assertNotIn('pc_101', manager.device_dict)
        self.assertEqual('pc_202', manager.get_preferred_device()['imei'])
        restarted = self.make_manager()
        self.assertEqual('pc_202', restarted.config['preferred'])
        self.assertEqual(202, restarted.config['selected_hwnd'])

    def test_explicit_browser_selection_survives_restart(self):
        manager = self.make_manager()
        self.show_window(101)
        manager.do_refresh()
        manager.set_preferred_device(index=1)
        self.assertEqual('browser', manager.config['preferred'])

        restarted = self.make_manager()
        self.show_window(202)
        restarted.do_refresh()
        self.assertEqual('browser', restarted.config['preferred'])
        self.start_browser.assert_called_once_with()

    def test_webrtc_browser_device_is_listed_without_wgc(self):
        self.wgc_available.return_value = False
        manager = self.make_manager('webrtc')
        manager.update_browser_device()
        self.assertEqual('Cloud', manager.device_dict['browser']['nick'])

    def test_webrtc_still_requires_windows_for_browser_window_discovery(self):
        manager = self.make_manager('webrtc')
        with patch('ok.device.DeviceManager.IS_WINDOWS', False):
            manager.update_browser_device()
        self.assertNotIn('browser', manager.device_dict)

    def test_browser_discovery_tracks_wgc_availability(self):
        for mode in (None, 'wgc'):
            with self.subTest(mode=mode):
                manager = self.make_manager(mode)
                for available in (False, True, False):
                    self.wgc_available.return_value = available
                    manager.update_browser_device()
                    self.assertEqual(available, 'browser' in manager.device_dict)

    def test_connected_device_beats_disconnected_pc_fallback(self):
        manager = self.make_manager()
        manager.config['preferred'] = 'pc_101'
        manager.update_browser_device()
        manager.device_dict['browser']['connected'] = True
        manager.update_pc_device()
        manager.set_preferred_device()
        self.assertEqual('browser', manager.config['preferred'])

    def test_missing_phone_keeps_first_disconnected_device(self):
        manager = self.make_manager()
        manager.config['preferred'] = 'old_phone'
        manager.update_browser_device()
        manager.update_pc_device()
        manager.set_preferred_device()
        self.assertEqual('browser', manager.config['preferred'])

    def test_missing_handle_without_pc_placeholder_uses_available_device(self):
        manager = self.make_manager()
        manager.config['preferred'] = 'pc_101'
        manager.update_browser_device()
        manager.set_preferred_device()
        self.assertEqual('browser', manager.config['preferred'])

    def test_multiple_windows_keep_selected_handle(self):
        manager = self.make_manager()
        for hwnd in (101, 202):
            imei = f'pc_{hwnd}'
            manager.device_dict[imei] = {'imei': imei, 'device': 'windows', 'connected': True,
                                         'real_hwnd': hwnd, 'exe': 'game.exe'}
        manager.config['preferred'] = 'pc_999'
        manager.set_preferred_device()
        self.assertEqual('pc_202', manager.config['preferred'])

        manager.set_preferred_device(index=0)
        manager.set_preferred_device()
        self.assertEqual('pc_101', manager.config['preferred'])
        self.assertEqual(101, manager.config['selected_hwnd'])


class TestDeviceManagerPcWindows(unittest.TestCase):
    def make_manager(self):
        manager = DeviceManager.__new__(DeviceManager)
        manager.windows_capture_config = {
            'title': 'Game',
            'exe': ['game.exe'],
        }
        manager.config = {
            'selected_exe': '',
            'selected_hwnd': 0,
            'pc_full_path': '',
        }
        manager.device_dict = {
            'phone': {'imei': 'phone', 'device': 'adb'},
            'pc_101': {'imei': 'pc_101', 'device': 'windows', 'real_hwnd': 101},
        }
        return manager

    def test_update_pc_device_replaces_window_with_new_hwnd(self):
        manager = self.make_manager()
        found_window = ('Game', 202, r'C:\Game\game.exe', 0, 0, 1920, 1080, [])

        with patch('ok.device.DeviceManager.find_hwnd', return_value=found_window):
            manager.update_pc_device()

        self.assertEqual({'phone', 'pc_202'}, set(manager.device_dict))
        self.assertEqual(202, manager.device_dict['pc_202']['real_hwnd'])

    def test_update_pc_device_removes_old_hwnd_when_window_closes(self):
        manager = self.make_manager()
        missing_window = (None, 0, None, 0, 0, 0, 0, [])

        with patch('ok.device.DeviceManager.find_hwnd', return_value=missing_window):
            manager.update_pc_device()

        self.assertEqual({'phone', 'pc'}, set(manager.device_dict))
        self.assertFalse(manager.device_dict['pc']['connected'])

    def test_get_exe_path_uses_calculated_path_when_saved_path_is_empty(self):
        manager = self.make_manager()
        calculate = Mock(return_value=r'C:\Game\game.exe')
        manager.windows_capture_config['calculate_pc_exe_path'] = calculate
        device = {'device': 'windows', 'full_path': ''}

        with patch('ok.device.DeviceManager.os.path.exists', return_value=True):
            with patch('ok.device.DeviceManager.logger.info') as log:
                path = manager.get_exe_path(device)

        calculate.assert_called_once_with(None)
        log.assert_any_call(
            r'calculate_pc_exe_path caller path None, result C:\Game\game.exe')
        self.assertEqual(r'C:\Game\game.exe', path)

    def test_get_exe_path_returns_none_when_calculated_path_does_not_exist(self):
        manager = self.make_manager()
        calculate = Mock(return_value=r'C:\Game\missing.exe')
        manager.windows_capture_config['calculate_pc_exe_path'] = calculate
        device = {'device': 'windows', 'full_path': None}

        with patch('ok.device.DeviceManager.os.path.exists', return_value=False):
            path = manager.get_exe_path(device)

        calculate.assert_called_once_with(None)
        self.assertIsNone(path)

    def test_get_exe_path_returns_none_when_calculation_raises(self):
        manager = self.make_manager()
        calculate = Mock(side_effect=RuntimeError('registry lookup failed'))
        manager.windows_capture_config['calculate_pc_exe_path'] = calculate
        device = {'device': 'windows', 'full_path': None}

        path = manager.get_exe_path(device)

        calculate.assert_called_once_with(None)
        self.assertIsNone(path)


class TestStopHwndChildSessionFallback(unittest.TestCase):
    def test_windows_child_window_with_legacy_agent_preserves_kill_exe_fallback(self):
        import socket
        from ok.child_session import protocol
        from ok.child_session.client import AgentClient
        from ok.device.capture_methods.child_session import ChildSessionWindow

        received_cmds = []
        stop = threading.Event()
        with tempfile.TemporaryDirectory() as project:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind((protocol.HOST, 0))
            port = srv.getsockname()[1]
            srv.listen(2)
            srv.settimeout(0.2)
            token = 'legacy-win-token'
            protocol.write_json(
                protocol.agent_file(project),
                {'port': port, 'token': token, 'pid': 99999, 'session': 2, 'elevated': False, 'version': 1},
            )

            def serve():
                try:
                    while not stop.is_set():
                        try:
                            conn, _ = srv.accept()
                        except socket.timeout:
                            continue
                        with conn:
                            reader = conn.makefile('rb')
                            while not stop.is_set():
                                try:
                                    req, _ = protocol.read_message(reader)
                                except Exception:
                                    break
                                cmd = req.get('cmd')
                                received_cmds.append(cmd)
                                if cmd == 'hello':
                                    protocol.send_message(
                                        conn,
                                        {'ok': True, 'version': 1, 'session': 2, 'elevated': False},
                                    )
                                else:
                                    protocol.send_message(conn, {'error': f'unknown command {cmd}'})
                finally:
                    srv.close()

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            client = AgentClient(project)
            try:
                window = ChildSessionWindow(client, threading.Event())
                window.exe_full_path = r'C:\Game\game.exe'
                manager = DeviceManager.__new__(DeviceManager)
                manager.hwnd_window = window
                manager.child_session_client = lambda: client

                with patch('ok.device.DeviceManager.kill_exe') as kill_exe:
                    manager.stop_hwnd()

                self.assertEqual(['hello'], received_cmds)
                self.assertFalse(client.supports('quit_game'))
                kill_exe.assert_called_once_with(abs_path=r'C:\Game\game.exe')
            finally:
                stop.set()
                client.close()
                thread.join(timeout=2.0)

    def test_stop_hwnd_falls_back_when_agent_rejects_quit_game(self):
        from ok.device.capture_methods.child_session import ChildSessionWindow

        client = Mock()
        client.supports.return_value = True
        client.try_call.return_value = None
        window = ChildSessionWindow(client, threading.Event())
        window.exe_full_path = r'C:\Game\game.exe'
        manager = DeviceManager.__new__(DeviceManager)
        manager.hwnd_window = window
        manager.child_session_client = lambda: client

        with patch('ok.device.DeviceManager.kill_exe') as kill_exe:
            manager.stop_hwnd()

        client.supports.assert_called_once_with('quit_game')
        client.try_call.assert_called_once_with('quit_game', force=True)
        kill_exe.assert_called_once_with(abs_path=r'C:\Game\game.exe')

    def test_stop_hwnd_returns_after_capable_agent_accepts_quit_game(self):
        from ok.device.capture_methods.child_session import ChildSessionWindow

        client = Mock()
        client.supports.return_value = True
        client.try_call.return_value = {'ok': True, 'terminated': True}
        window = ChildSessionWindow(client, threading.Event())
        window.exe_full_path = r'C:\Game\game.exe'
        manager = DeviceManager.__new__(DeviceManager)
        manager.hwnd_window = window
        manager.child_session_client = lambda: client
        guard_states = []
        manager.set_macos_guard_game_active = lambda active: guard_states.append(active)

        with patch('ok.device.DeviceManager.kill_exe') as kill_exe:
            manager.stop_hwnd()

        client.supports.assert_called_once_with('quit_game')
        client.try_call.assert_called_once_with('quit_game', force=True)
        kill_exe.assert_not_called()
        self.assertEqual([False], guard_states)


if __name__ == '__main__':
    unittest.main()
