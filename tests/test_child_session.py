import os
import socket
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import numpy as np

from ok.child_session import host, protocol
from ok.device.DeviceManager import DeviceManager
from ok.util.handler import ExitEvent


class FakeClient:
    """Records agent calls and returns canned replies."""

    def __init__(self, replies=None):
        self.connection_id = object()
        self.calls = []
        self.replies = replies or {}

    def window_info_with_connection(self):
        return self.call('window_info'), self.connection_id

    def call(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        return self.replies.get(cmd, {'ok': True})


class TestProtocol(unittest.TestCase):
    def test_launch_wait_requires_a_new_elevated_instance_in_the_target_session(self):
        old = dict(session=42, elevated=True, instance='old')
        states = [old, None, old, dict(old, instance=1), dict(old, elevated=False, instance='ordinary'),
                  dict(old, session=43, instance='other'), dict(old, instance='new')]
        with patch.object(protocol, 'agent_file', return_value='unused'), patch.object(protocol, 'time') as clock, \
                patch.object(protocol, 'read_json', side_effect=states) as read:
            clock.monotonic.return_value = 0
            protocol.wait_for_publication('project', 42, previous_instance='old')
            self.assertEqual(len(states), read.call_count)
            self.assertEqual(len(states) - 1, clock.sleep.call_count)

    def test_cancelled_or_expired_launch_wait_skips_polling(self):
        with patch.object(protocol, 'published_instance') as read, patch.object(protocol, 'time') as clock:
            clock.monotonic.side_effect = [0, 0, 0, 16]
            protocol.wait_for_publication('project', 42, previous_instance=None, cancelled=lambda: True)
            protocol.wait_for_publication('project', 42, previous_instance=None)
            read.assert_not_called()

    def test_launch_lock_is_scoped_by_project_and_session_and_allows_publication(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(protocol, 'state_dir', return_value=folder), \
                protocol.launch_lock('project', 42), protocol.launch_lock('other', 42), \
                protocol.launch_lock('project', 43), protocol.config_lock('project'), \
                patch.object(protocol, 'time') as clock:
            clock.monotonic.side_effect = [0, 46]
            with self.assertRaises(PermissionError), protocol.launch_lock('project', 42):
                self.fail('two launchers entered the same project and session')

    def test_config_lock_serializes_writes_only_for_the_same_project(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(protocol, 'state_dir', return_value=folder):
            host.write_agent_config('a', {}, [], elevate=False)
            with protocol.config_lock('a'):
                host.write_agent_config('b', {}, [], elevate=True)
                with patch.object(protocol, 'time') as clock, self.assertRaises(PermissionError):
                    clock.monotonic.side_effect = [0, 1]
                    host.write_agent_config('a', {}, [], elevate=True)
                self.assertFalse(protocol.read_json(protocol.config_file('a'))['elevate'])
            host.write_agent_config('a', {}, [], elevate=True)
            self.assertTrue(protocol.read_json(protocol.config_file('a'))['elevate'])

    def test_agent_state_permission_error_logs_integrity_without_token(self):
        from ok.child_session.agent_server import Agent
        agent = Mock(project_dir='project', session=42, elevated=True, token='private-token')
        with patch('socket.socket') as server, patch.object(protocol, 'agent_file', return_value='agent.json'), \
                patch.object(protocol, 'write_json', side_effect=PermissionError('denied')), \
                patch('ok.child_session.win_api.process_integrity_sid', return_value='S-1-16-4096'):
            with self.assertRaises(PermissionError):
                Agent._listen(agent)
        server.return_value.close.assert_called_once()
        message = agent.log.call_args.args[0]
        self.assertIn('S-1-16-4096', message)
        self.assertNotIn(agent.token, message)

    def test_agent_mutex_can_be_reacquired_after_duplicate_exits(self):
        from ok.child_session.agent_server import _already_starting, _single_instance
        with tempfile.TemporaryDirectory() as project:
            self.assertFalse(_already_starting(project))
            owner = _single_instance(project)
            try:
                self.assertTrue(_already_starting(project))
                self.assertIsNone(_single_instance(project))
            finally:
                owner.Close()
            replacement = _single_instance(project)
            self.assertIsNotNone(replacement)
            replacement.Close()

    def test_agent_publishes_actual_privilege_before_cleanup_and_removes_state_on_exit(self):
        from ok.child_session import agent_server, win_api
        with tempfile.TemporaryDirectory() as folder, patch.object(protocol, 'state_dir', return_value=folder), \
                patch.object(win_api, 'in_child_session', return_value=(True, 'test')), \
                patch.object(win_api, 'current_session_id', return_value=42), \
                patch.object(win_api, 'is_elevated') as admin, patch('ok.child_session.agent_input.Input'), \
                patch.object(agent_server, 'threading') as threads, patch('socket.socket') as server:
            server.return_value.getsockname.return_value = (protocol.HOST, 12345)
            state_path = protocol.agent_file(folder)
            for required, actual in ((False, False), (False, True), (True, True)):
                with self.subTest(required=required, actual=actual):
                    admin.return_value = actual
                    host.write_agent_config(folder, {'exe': 'app.exe'}, ['Chat.exe'], elevate=required)
                    snapshots = []

                    def on_start():
                        snapshots.append(protocol.read_json(state_path))

                    threads.Thread.return_value.start.side_effect = on_start
                    threads.Event.return_value.is_set.return_value = True
                    result = agent_server.run(folder, elevated_relaunch=required, no_elevate=not required)
                    self.assertEqual(0, result)
                    self.assertEqual(2, len(snapshots))
                    for state in snapshots:
                        self.assertIs(actual, state['elevated'])
                        self.assertEqual(42, state['session'])
                    self.assertFalse(os.path.exists(state_path))

    def test_message_with_payload_round_trips(self):
        left, right = socket.socketpair()
        try:
            payload = np.arange(24, dtype=np.uint8).tobytes()
            protocol.send_message(left, {'ok': True, 'w': 4, 'h': 2}, payload)
            message, received = protocol.read_message(right.makefile('rb'))
            self.assertEqual(len(payload), message['len'])
            self.assertEqual(payload, received)
            self.assertEqual(4, message['w'])
        finally:
            left.close()
            right.close()

    def test_message_without_payload(self):
        left, right = socket.socketpair()
        try:
            protocol.send_message(left, {'cmd': 'ping'})
            message, payload = protocol.read_message(right.makefile('rb'))
            self.assertEqual({'cmd': 'ping'}, message)
            self.assertEqual(b'', payload)
        finally:
            left.close()
            right.close()

    def test_project_key_is_stable_and_case_insensitive(self):
        self.assertEqual(protocol.project_key(r'C:\Games\Project'), protocol.project_key(r'c:\games\project'))
        self.assertNotEqual(protocol.project_key(r'C:\Games\A'), protocol.project_key(r'C:\Games\B'))


class TestHost(unittest.TestCase):
    def test_window_spec_normalizes_exe(self):
        spec = host.window_spec({'exe': 'Game.exe', 'hwnd_class': 'UnrealWindow', 'title': None})
        self.assertEqual({'exe': ['Game.exe'], 'hwnd_class': 'UnrealWindow', 'title': None,
                          'top_hwnd_class': None}, spec)

    def test_window_spec_sends_top_hwnd_class_as_json(self):
        import json
        import re
        spec = host.window_spec({'exe': 'Game.exe', 'top_hwnd_class': [re.compile('CLoginDlg_P_'), '#32770']})
        sent = json.loads(json.dumps(spec))
        self.assertEqual([{'regex': 'CLoginDlg_P_'}, '#32770'], sent['top_hwnd_class'])
        patterns = protocol.class_patterns_from_json(sent['top_hwnd_class'])
        self.assertEqual('CLoginDlg_P_', patterns[0].pattern)
        self.assertEqual('#32770', patterns[1])

    def test_window_spec_ignores_regex_title(self):
        import re
        spec = host.window_spec({'exe': ['a.exe'], 'title': re.compile('x')})
        self.assertIsNone(spec['title'])

    def test_autostart_command_runs_agent_for_project(self):
        command = host.autostart_command(r'E:\proj')
        self.assertIn('agent.py', command)
        self.assertIn(r'--project "E:\proj"', command)
        self.assertTrue(host.autostart_name(r'E:\proj').startswith('ok-script-child-session-'))

    def test_autostart_is_current_only_for_this_command(self):
        command = host.autostart_command(r'E:\proj')
        with patch.object(host, 'autostart_value', return_value=command):
            self.assertTrue(host.is_autostart_installed(r'E:\proj'))
        with patch.object(host, 'autostart_value', return_value='"old.exe" agent.py'):
            self.assertFalse(host.is_autostart_installed(r'E:\proj'))
        with patch.object(host, 'autostart_value', return_value=None):
            self.assertFalse(host.is_autostart_installed(r'E:\proj'))

    def test_shortcut_lives_in_startup_folder(self):
        with patch.object(host, 'startup_folder', return_value=r'C:\Startup'):
            path = host.shortcut_path(r'E:\proj')
        self.assertTrue(path.startswith('C:\\Startup\\ok-script-child-session-'))
        self.assertTrue(path.endswith('.lnk'))

    def test_write_agent_config_drops_empty_names(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(protocol, 'state_dir', return_value=folder), \
                patch.object(protocol, 'write_json') as write:
            data = host.write_agent_config(r'E:\proj', {'exe': 'g.exe'}, ['QQ.exe', ' ', ''], elevate=False)
        self.assertEqual(['QQ.exe'], data['close_apps'])
        self.assertFalse(data['elevate'])
        write.assert_called_once()

    def test_invalid_setting_cannot_grant_ordinary_access(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(protocol, 'state_dir', return_value=folder):
            for value in (None, 0, ''):
                with self.subTest(value=value):
                    self.assertIs(True, host.write_agent_config(folder, {}, [], elevate=value)['elevate'])


class TestChildSessionInteraction(unittest.TestCase):
    def make(self):
        from ok.device.interaction_methods.child_session import ChildSessionInteraction
        client = FakeClient()
        return ChildSessionInteraction(Mock(), client=client), client

    def test_client_comes_from_child_session_capture(self):
        from ok.device.interaction_methods.child_session import ChildSessionInteraction
        capture = Mock()
        capture.client = FakeClient()
        interaction = ChildSessionInteraction(capture, Mock())
        interaction.move(5, 6)
        self.assertEqual(('move', {'x': 5, 'y': 6}), capture.client.calls[-1])

    def test_click_is_forwarded_with_client_coordinates(self):
        interaction, client = self.make()
        interaction.click(100.6, 200.2, key='right', down_time=0.1)
        self.assertEqual(('click', {'x': 100, 'y': 200, 'key': 'right', 'down_time': 0.1}), client.calls[-1])

    def test_swipe_converts_milliseconds_to_seconds(self):
        interaction, client = self.make()
        interaction.swipe(1, 2, 3, 4, 500, settle_time=0.2)
        cmd, kwargs = client.calls[-1]
        self.assertEqual('swipe', cmd)
        self.assertAlmostEqual(0.5, kwargs['duration'])
        self.assertAlmostEqual(0.2, kwargs['settle_time'])

    def test_keys_are_forwarded(self):
        interaction, client = self.make()
        interaction.send_key_down('lshift')
        interaction.send_key_up('lshift')
        interaction.back()
        self.assertEqual(['key_down', 'key_up', 'send_key'], [cmd for cmd, _ in client.calls])
        self.assertEqual('esc', client.calls[-1][1]['key'])

    def test_agent_error_does_not_raise_into_tasks(self):
        from ok.child_session.protocol import AgentError
        interaction, client = self.make()
        client.call = Mock(side_effect=AgentError('not running'))
        interaction.click(1, 2)


class TestChildSessionWindow(unittest.TestCase):
    def test_window_cache_expires_on_connection_change_and_session_loss(self):
        from ok.device.capture_methods.child_session import ChildSessionWindow
        client = Mock(connection_id=object())
        client.call.side_effect = [dict(width=100), dict(width=200), dict(width=300)]
        client.window_info_with_connection.side_effect = lambda: FakeClient.window_info_with_connection(client)
        window = ChildSessionWindow(client, Mock())
        self.assertEqual(100, window.width)
        client.connection_id = object()
        self.assertEqual(200, window.width)
        window.invalidate()
        self.assertEqual(300, window.width)

    def test_window_cache_expires_on_connection_change(self):
        from ok.device.capture_methods.child_session import ChildSessionWindow
        client = FakeClient({'window_info': {'exists': False}})
        client.connection_id = object()
        window = ChildSessionWindow(client, Mock())
        self.assertFalse(window.exists)
        client.replies['window_info'] = {'exists': True}
        self.assertFalse(window.exists)
        client.connection_id = object()
        self.assertTrue(window.exists)
        self.assertEqual(2, len(client.calls))

    def test_host_handle_is_zero_and_state_comes_from_agent(self):
        from ok.device.capture_methods.child_session import ChildSessionWindow
        client = FakeClient({'window_info': {'exists': True, 'hwnd': 1234, 'width': 1920, 'height': 1080,
                                             'title': 'Game', 'foreground': True}})
        window = ChildSessionWindow(client, Mock())
        self.assertEqual(0, window.hwnd)
        self.assertTrue(window.exists)
        self.assertEqual((1920, 1080), (window.width, window.height))
        self.assertEqual('Game', window.hwnd_title)
        self.assertTrue(window.is_child_session)

    def test_unreachable_agent_means_no_window(self):
        from ok.child_session.protocol import AgentError
        from ok.device.capture_methods.child_session import ChildSessionWindow
        client = Mock()
        client.window_info_with_connection.side_effect = AgentError('not running')
        window = ChildSessionWindow(client, Mock())
        self.assertFalse(window.exists)
        self.assertEqual(0, window.width)


class FakeDesktop:
    """Window state for agent_input: game window 1 (pid 10), other apps' windows."""

    def __init__(self, foreground, under_point=1, comes_front=True):
        self.foreground = foreground
        self.under_point = under_point
        self.comes_front = comes_front
        self.pids = {1: 10, 2: 10, 50: 20, 60: 30}
        self.classes = {1: 'UnrealWindow', 2: 'UnrealWindow', 50: '#32770', 60: 'Chrome_WidgetWin_1'}
        self.closed = []
        self.raised = []

    def set_foreground(self, hwnd):
        if self.comes_front:
            self.foreground = hwnd

    def post(self, hwnd, msg, *_):
        import win32con
        if msg == win32con.WM_CLOSE:
            self.closed.append(hwnd)
            if self.under_point == hwnd:
                self.under_point = 1

    def set_pos(self, hwnd, after, *_):
        self.raised.append(after)
        if self.comes_front:
            self.under_point = hwnd

    def patches(self):
        return [
            patch('win32gui.GetForegroundWindow', lambda: self.foreground),
            patch('win32gui.SetForegroundWindow', self.set_foreground),
            patch('win32gui.BringWindowToTop', lambda h: None),
            patch('win32gui.IsIconic', lambda h: False),
            patch('win32gui.IsWindowVisible', lambda h: True),
            patch('win32gui.GetClassName', lambda h: self.classes.get(h, '')),
            patch('win32gui.GetWindowText', lambda h: f'window {h}'),
            patch('win32gui.WindowFromPoint', lambda p: self.under_point),
            patch('win32gui.GetAncestor', lambda h, flag: h),
            patch('win32gui.PostMessage', self.post),
            patch('win32gui.SetWindowPos', self.set_pos),
            patch('win32gui.ClientToScreen', lambda h, p: p),
            patch('win32process.GetWindowThreadProcessId', lambda h: (0, self.pids.get(h, 0))),
            patch('ok.child_session.agent_input.FRONT_SETTLE', 0),
            patch('ok.child_session.agent_input.HOVER_SETTLE', 0),
        ]


class FakeOverlayWindow:
    """The agent's GameWindow with game window 1 and an overlay (login dialog) 70."""

    hwnd = 1

    def __init__(self, overlays=(70,)):
        self.overlays = list(overlays)

    def game_windows(self):
        return {1, *self.overlays}

    def front_window(self):
        return self.overlays[0] if self.overlays else 1


class TestAgentInputFront(unittest.TestCase):
    def make_input(self, window=None):
        from ok.child_session.agent_input import Input
        inp = Input.__new__(Input)
        inp.mouse = Mock()
        inp.keyboard = Mock()
        inp._mouse_module = Mock()
        inp._keyboard_module = Mock()
        inp._log = Mock()
        inp.window = window
        return inp

    def login_desktop(self, **kwargs):
        # The login dialog 70 is a #32770 of a helper process (pid 40), not of the game.
        desktop = FakeDesktop(**kwargs)
        desktop.pids[70] = 40
        desktop.classes[70] = '#32770'
        return desktop

    def test_overlay_in_front_counts_as_game(self):
        desktop = self.login_desktop(foreground=70, under_point=70)
        inp = self.make_input(FakeOverlayWindow())
        self.assertTrue(self.run_with(desktop, lambda: inp.bring_to_front(1, (5, 5))))
        self.assertEqual([], desktop.closed)
        inp.keyboard.press.assert_not_called()

    def test_without_overlay_config_a_helper_dialog_is_still_dismissed(self):
        desktop = self.login_desktop(foreground=70, under_point=70)
        inp = self.make_input()
        self.run_with(desktop, lambda: inp.bring_to_front(1, (5, 5)))
        self.assertEqual([70], desktop.closed)

    def test_overlay_is_brought_front_instead_of_the_game(self):
        desktop = self.login_desktop(foreground=60, under_point=60)
        inp = self.make_input(FakeOverlayWindow())
        self.assertTrue(self.run_with(desktop, lambda: inp.bring_to_front(1, (5, 5))))
        self.assertEqual(70, desktop.foreground)
        self.assertEqual([], desktop.closed)

    def run_with(self, desktop, fn):
        patches = desktop.patches()
        for p in patches:
            p.start()
        try:
            return fn()
        finally:
            for p in reversed(patches):
                p.stop()

    def test_game_in_front_sends_no_extra_input(self):
        desktop = FakeDesktop(foreground=1)
        inp = self.make_input()
        self.assertTrue(self.run_with(desktop, lambda: inp.bring_to_front(1, (5, 5))))
        inp.keyboard.press.assert_not_called()
        self.assertEqual([], desktop.closed)

    def test_game_own_popup_counts_as_game(self):
        desktop = FakeDesktop(foreground=2, under_point=2)
        self.assertTrue(self.run_with(desktop, lambda: self.make_input().bring_to_front(1, (5, 5))))

    def test_dialog_popup_is_dismissed_and_game_brought_front(self):
        desktop = FakeDesktop(foreground=50, under_point=50)
        inp = self.make_input()
        self.assertTrue(self.run_with(desktop, lambda: inp.bring_to_front(1, (5, 5))))
        self.assertEqual([50], desktop.closed)
        self.assertEqual(1, desktop.foreground)

    def test_other_app_window_is_not_closed_game_is_raised_over_it(self):
        import win32con
        desktop = FakeDesktop(foreground=1, under_point=60)
        self.assertTrue(self.run_with(desktop, lambda: self.make_input().bring_to_front(1, (5, 5))))
        self.assertEqual([], desktop.closed)
        self.assertEqual([win32con.HWND_TOPMOST, win32con.HWND_NOTOPMOST], desktop.raised[:2])

    def test_click_is_not_sent_when_game_cannot_come_front(self):
        from ok.child_session.agent_input import NotInFront
        desktop = FakeDesktop(foreground=60, comes_front=False)
        inp = self.make_input()
        with self.assertRaises(NotInFront):
            self.run_with(desktop, lambda: inp.click(1, 5, 5))
        inp.mouse.press.assert_not_called()

    def test_click_goes_out_once_game_is_front(self):
        desktop = FakeDesktop(foreground=60)
        inp = self.make_input()
        self.run_with(desktop, lambda: inp.click(1, 5, 5))
        inp.mouse.press.assert_called_once()


class TestAgentGameWindowOverlays(unittest.TestCase):
    def make_window(self, overlays, log=None):
        from ok.child_session.agent_server import GameWindow
        from ok.util.win32_window import HwndInfo
        window = GameWindow(Mock(), log)
        window.configure({'exe': ['Game.exe'], 'hwnd_class': 'UnrealWindow',
                          'top_hwnd_class': [{'regex': 'CLoginDlg_P_'}, 'Button']})
        window._hwnd = 1
        main = HwndInfo(1, r'C:\Game\Game.exe', 1920, 1080, 0, 0, 'Game', 'UnrealWindow', 1.0)
        calls = []

        def find_overlay_hwnds(main_info, top_hwnd_class):
            calls.append((main_info, top_hwnd_class))
            return list(overlays) + [main_info]

        patches = [patch('ok.util.win32_window.find_overlay_hwnds', find_overlay_hwnds),
                   patch('ok.util.win32_window.hwnd_info', lambda h, path=None: main._replace(full_path=path)),
                   patch('ok.util.win32_window.get_exe_by_hwnd', lambda h: ('Game.exe', main.full_path, [])),
                   patch('win32gui.IsWindow', lambda h: True),
                   patch('win32gui.IsWindowVisible', lambda h: True),
                   patch('win32gui.GetAncestor', lambda h, flag: {80: 70}.get(h, h))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return window, calls, main

    def overlay(self, hwnd, class_name):
        from ok.util.win32_window import HwndInfo
        return HwndInfo(hwnd, r'C:\Game\login.exe', 400, 300, 10, 10, '', class_name, 1.0)

    def test_overlays_of_the_game_window_are_listed(self):
        log = Mock()
        button, dialog = self.overlay(80, 'Button'), self.overlay(70, 'CLoginDlg_P_1')
        window, calls, main = self.make_window([button, dialog], log)
        self.assertEqual([button, dialog, main], window.refresh_overlays())
        main_info, patterns = calls[0]
        self.assertEqual(main, main_info)
        self.assertEqual('CLoginDlg_P_', patterns[0].pattern)
        self.assertEqual({1, 70, 80}, window.game_windows())
        # The Button child control is listed first; its dialog takes the foreground.
        self.assertEqual(70, window.front_window())
        log.assert_called_with("overlay windows: [(80, 'Button'), (70, 'CLoginDlg_P_1')]")

    def test_without_overlays_the_game_takes_the_foreground(self):
        window, _, main = self.make_window([])
        self.assertEqual([main], window.refresh_overlays())
        self.assertEqual(1, window.front_window())
        self.assertEqual({1}, window.game_windows())

    def test_lookup_is_throttled(self):
        window, calls, _ = self.make_window([])
        window.refresh_overlays()
        window.refresh_overlays()
        self.assertEqual(1, len(calls))
        window.refresh_overlays(force=True)
        self.assertEqual(2, len(calls))

    def test_no_lookup_without_top_hwnd_class(self):
        window, calls, _ = self.make_window([])
        window.configure({'exe': ['Game.exe']})
        window._hwnd = 1
        self.assertIsNone(window.refresh_overlays())
        self.assertEqual([], calls)


class TestDeviceManagerChildSession(unittest.TestCase):
    def make_manager(self, child=True):
        manager = DeviceManager.__new__(DeviceManager)
        manager.windows_capture_config = {'exe': ['Game.exe'], 'capture_method': ['WGC', 'BitBlt'],
                                          'interaction': ['PostMessage', 'Pynput']}
        manager.child_session_config = {'resolution': (1920, 1080)} if child else None
        manager.capture_method = None
        manager.interaction = None
        manager.device_dict = {}
        manager.config = {'capture': 'WGC', 'interaction': 'PostMessage', 'preferred': 'pc'}
        manager.start = Mock()
        return manager

    def test_signs_out_the_child_session_it_started_only_once(self):
        manager = self.make_manager()
        manager.mark_child_session_started()
        with patch('ok.child_session.win_api.child_session_id', return_value=12), \
                patch('ok.child_session.win_api.logoff') as logoff:
            manager.end_child_session()
            manager.end_child_session()
        logoff.assert_called_once_with(12, wait=False)

    def test_child_session_is_a_pc_capture_and_interaction(self):
        manager = self.make_manager()
        device = {'device': 'windows'}
        self.assertEqual(['WGC', 'BitBlt', 'ChildSession'], DeviceManager.available_capture_methods(manager, device))
        self.assertEqual(['PostMessage', 'Pynput'], DeviceManager.available_interaction_methods(manager, device))
        manager.config['capture'] = 'ChildSession'
        self.assertEqual(['ChildSession'], DeviceManager.available_interaction_methods(manager, device))

    def test_child_session_capture_refuses_other_interactions(self):
        from ok.device.interaction_methods.child_session import ChildSessionInteraction
        manager = self.make_manager()
        manager.set_capture('ChildSession')
        manager.start.reset_mock()
        manager.set_interaction('Pynput')
        self.assertEqual('ChildSession', manager.config['interaction'])
        self.assertIs(ChildSessionInteraction, manager.win_interaction_class)
        manager.start.assert_not_called()

    def test_not_offered_without_config(self):
        manager = self.make_manager(child=False)
        device = {'device': 'windows'}
        self.assertNotIn('ChildSession', DeviceManager.available_capture_methods(manager, device))
        self.assertNotIn('ChildSession', DeviceManager.available_interaction_methods(manager, device))

    def test_selecting_child_session_capture_pairs_the_interaction(self):
        from ok.device.interaction_methods.child_session import ChildSessionInteraction
        manager = self.make_manager()
        manager.set_capture('ChildSession')
        self.assertEqual('ChildSession', manager.config['interaction'])
        self.assertIs(ChildSessionInteraction, manager.win_interaction_class)
        manager.set_capture('WGC')
        self.assertEqual('PostMessage', manager.config['interaction'])

    def test_uses_child_session(self):
        manager = self.make_manager()
        manager.device_dict = {'pc': {'device': 'windows'}}
        self.assertFalse(manager.uses_child_session())
        manager.config['capture'] = 'ChildSession'
        self.assertTrue(manager.uses_child_session())

    def test_child_session_capture_swaps_window_tracker(self):
        from ok.device.capture_methods.child_session import ChildSessionCaptureMethod, ChildSessionWindow
        manager = self.make_manager()
        pc_window = Mock()
        manager.hwnd_window = pc_window
        manager.exit_event = Mock()
        manager._pc_hwnd_window = None
        manager._child_session_client = FakeClient()
        manager.config['capture'] = 'ChildSession'
        manager.use_windows_capture()
        self.assertIsInstance(manager.capture_method, ChildSessionCaptureMethod)
        self.assertIsInstance(manager.hwnd_window, ChildSessionWindow)
        manager._leave_child_session()
        self.assertIs(pc_window, manager.hwnd_window)

    def _init_manager(self, saved_config, in_child, app_config=None):
        saved = dict(saved_config)
        saved_writes = []

        class RecordingConfig(dict):
            def __setitem__(self, key, value):
                saved_writes.append((key, value))
                super().__setitem__(key, value)

            def save_file(self):
                saved_writes.append(('save_file', None))

        cfg = RecordingConfig(saved)
        app_cfg = app_config or {
            'windows': {
                'exe': ['Game.exe'],
                'capture_method': ['WGC', 'BitBlt'],
                'interaction': ['PostMessage', 'Pynput'],
            },
            'child_session': {'resolution': (1920, 1080)},
        }
        with patch('ok.child_session.win_api.in_child_session', return_value=(in_child, 'test')), \
                patch('ok.device.DeviceManager.Config', return_value=cfg), \
                patch('ok.device.DeviceManager.HwndWindow', return_value=Mock()), \
                patch('ok.device.DeviceManager.Handler', return_value=Mock()):
            manager = DeviceManager(app_cfg, exit_event=Mock())
        manager.start = Mock()
        return manager, cfg, saved_writes

    def test_app_in_child_session_uses_temp_defaults_and_disables_child_session(self):
        from ok.device.interaction import PostMessageInteraction, PynputInteraction
        from ok.ui.qt.shell import connection

        saved = {'preferred': 'pc', 'capture': 'ChildSession', 'interaction': 'ChildSession'}
        manager, cfg, writes = self._init_manager(saved, in_child=True)
        manager.device_dict = {'pc': {'device': 'windows'}}

        self.assertTrue(manager.in_child_session)
        self.assertIsNone(manager.child_session_config)
        self.assertFalse(manager.uses_child_session())
        self.assertEqual(['WGC', 'BitBlt'], manager.available_capture_methods({'device': 'windows'}))
        self.assertEqual(['PostMessage', 'Pynput'], manager.available_interaction_methods({'device': 'windows'}))
        self.assertEqual('WGC', manager.get_preferred_capture())
        self.assertEqual('PostMessage', manager.get_preferred_interaction())
        self.assertIs(PostMessageInteraction, manager.win_interaction_class)
        # Saved config is untouched (temporary change only).
        self.assertEqual('ChildSession', cfg['capture'])
        self.assertEqual('ChildSession', cfg['interaction'])
        self.assertEqual([], writes)

        # UI options reflect the disabled ChildSession and temporary defaults.
        _, cap_index, cap_names = connection.capture_options(manager, {'device': 'windows'})
        _, int_index, int_names = connection.interaction_options(manager, {'device': 'windows'})
        self.assertEqual(['WGC', 'BitBlt'], cap_names)
        self.assertEqual(0, cap_index)
        self.assertEqual(['PostMessage', 'Pynput'], int_names)
        self.assertEqual(0, int_index)

        # Attempting to select ChildSession is ignored.
        manager.set_capture('ChildSession')
        manager.set_interaction('ChildSession')
        manager.start.assert_not_called()
        self.assertEqual('WGC', manager.get_preferred_capture())
        self.assertEqual('PostMessage', manager.get_preferred_interaction())

        # Picking another available option stays temporary without mutating saved config.
        manager.set_capture('BitBlt')
        manager.set_interaction('Pynput')
        self.assertEqual('BitBlt', manager.get_preferred_capture())
        self.assertEqual('Pynput', manager.get_preferred_interaction())
        self.assertIs(PynputInteraction, manager.win_interaction_class)
        self.assertEqual('ChildSession', cfg['capture'])
        self.assertEqual('ChildSession', cfg['interaction'])
        self.assertEqual([], writes)

    def test_app_in_child_session_resets_non_default_saved_selection_temporarily(self):
        from ok.device.interaction import PostMessageInteraction

        saved = {'preferred': 'pc', 'capture': 'BitBlt', 'interaction': 'Pynput'}
        manager, cfg, writes = self._init_manager(saved, in_child=True)
        manager.device_dict = {'pc': {'device': 'windows'}}

        self.assertEqual('WGC', manager.get_preferred_capture())
        self.assertEqual('PostMessage', manager.get_preferred_interaction())
        self.assertIs(PostMessageInteraction, manager.win_interaction_class)
        self.assertEqual('BitBlt', cfg['capture'])
        self.assertEqual('Pynput', cfg['interaction'])
        self.assertEqual([], writes)

    def test_app_in_child_session_keeps_custom_default_when_pynput_is_available(self):
        from ok.device.interaction import PostMessageInteraction

        class CustomInteraction(PostMessageInteraction):
            pass

        app_cfg = {
            'windows': {
                'exe': ['Game.exe'],
                'capture_method': ['WGC', 'BitBlt'],
                'interaction': [CustomInteraction, 'Pynput'],
            },
        }
        saved = {'preferred': 'pc', 'capture': 'WGC', 'interaction': 'CustomInteraction'}
        manager, cfg, writes = self._init_manager(saved, in_child=True, app_config=app_cfg)
        manager.device_dict = {'pc': {'device': 'windows'}}

        self.assertEqual(['CustomInteraction', 'Pynput'], manager.available_interaction_methods({'device': 'windows'}))
        self.assertEqual('CustomInteraction', manager.get_preferred_interaction())
        self.assertIs(CustomInteraction, manager.win_interaction_class)
        self.assertEqual('CustomInteraction', cfg['interaction'])
        self.assertEqual([], writes)

    def test_app_in_child_session_allows_pynput_as_default_or_fallback(self):
        from ok.device.interaction import PynputInteraction

        for interaction in (['Pynput', 'PostMessage'], 'Pynput', []):
            with self.subTest(interaction=interaction):
                app_config = {'windows': {'exe': ['Game.exe'], 'interaction': interaction}}
                saved = {'preferred': 'pc', 'interaction': 'PostMessage'}
                manager, cfg, writes = self._init_manager(saved, in_child=True, app_config=app_config)
                manager.device_dict = {'pc': {'device': 'windows'}}
                self.assertEqual('Pynput', manager.get_preferred_interaction())
                self.assertIs(PynputInteraction, manager.win_interaction_class)
                self.assertEqual('PostMessage', cfg['interaction'])
                self.assertEqual([], writes)

    def test_pynput_interaction_keeps_game_on_top_in_child_session(self):
        from ok.device.interaction_methods.pynput import PynputInteraction

        state = {'foreground': False}
        hwnd = Mock()
        hwnd.exists = True
        hwnd.device_manager = Mock(in_child_session=True)
        hwnd.is_foreground.side_effect = lambda: state['foreground']

        def bring_front():
            state['foreground'] = True
            return True

        hwnd.bring_to_front.side_effect = bring_front

        with patch('ok.device.interaction_methods.pynput.is_admin', return_value=True):
            interaction = PynputInteraction(Mock(foreground_only=False), hwnd)

        self.assertTrue(interaction.keep_on_top)
        # Capturing does not raise the game: WGC and BitBlt_RenderFull work while it is covered,
        # so the user can use the app's own window while tasks only watch the screen.
        self.assertTrue(interaction.should_capture())
        hwnd.bring_to_front.assert_not_called()

        # Input does: it raises the game right before it goes out.
        self.assertTrue(interaction.clickable())
        hwnd.bring_to_front.assert_called_once()

        # Already foreground: no extra bring_to_front call.
        self.assertTrue(interaction.clickable())
        hwnd.bring_to_front.assert_called_once()

        # A capture that reads the screen still needs the game in front to get a frame.
        state['foreground'] = False
        screen_capture = Mock(foreground_only=True)
        with patch('ok.device.interaction_methods.pynput.is_admin', return_value=True):
            screen_interaction = PynputInteraction(screen_capture, hwnd)
        self.assertTrue(screen_interaction.should_capture())
        self.assertEqual(2, hwnd.bring_to_front.call_count)

        # Outside a child session, clickable() does not steal focus.
        hwnd_host = Mock()
        hwnd_host.exists = True
        hwnd_host.device_manager = Mock(in_child_session=False)
        hwnd_host.is_foreground.return_value = False
        with patch('ok.device.interaction_methods.pynput.is_admin', return_value=True):
            host_interaction = PynputInteraction(Mock(), hwnd_host)
        self.assertFalse(host_interaction.keep_on_top)
        self.assertFalse(host_interaction.clickable())
        hwnd_host.bring_to_front.assert_not_called()

    def test_pynput_interaction_throttles_failed_bring_to_front(self):
        from ok.device.interaction_methods.pynput import PynputInteraction

        hwnd = Mock()
        hwnd.exists = True
        hwnd.device_manager = Mock(in_child_session=True)
        hwnd.is_foreground.return_value = False
        hwnd.bring_to_front.return_value = False

        with patch('ok.device.interaction_methods.pynput.is_admin', return_value=True), \
                patch('ok.device.interaction_methods.pynput.time.monotonic', side_effect=[10.0, 10.1, 10.6]):
            interaction = PynputInteraction(Mock(), hwnd)
            self.assertFalse(interaction.clickable())
            self.assertFalse(interaction.clickable())
            self.assertFalse(interaction.clickable())

        self.assertEqual(2, hwnd.bring_to_front.call_count)

    def test_hwnd_window_does_not_raise_game_while_watching_it_in_child_session(self):
        import time
        from ok.device.capture_methods.hwnd_window import HwndWindow

        def make_window(in_child=True, device_kind='windows', paused=False, current_job=None):
            win = HwndWindow.__new__(HwndWindow)
            win.title = 'Game'
            win.exe_names = ['Game.exe']
            win.frame_width = 0
            win.frame_height = 0
            win.player_id = -1
            win.hwnd_class = None
            win.top_hwnd_class = None
            win.hwnd = 100
            win.top_hwnd = 100
            win.hwnds = [(100, 'Game', 0, 0, 0, 0, 1280, 720)]
            win.visible = False
            win.exists = True
            win.x = 0
            win.y = 0
            win.window_width = 1280
            win.window_height = 720
            win.client_width = 1280
            win.client_height = 720
            win.width = 1280
            win.height = 720
            win.scaling = 1.0
            win.frame_aspect_ratio = 0
            win.real_x_offset = 0
            win.real_y_offset = 0
            win.real_width = 1280
            win.real_height = 720
            win.pos_valid = True
            win.monitors_bounds = [(0, 0, 1920, 1080)]
            win.visible_monitors = []
            win.last_mute_check = time.time()
            win.to_handle_mute = False
            win.mute_option = {}
            win.global_config = Mock()
            win._hwnd_title = ''
            dm = Mock()
            dm.in_child_session = in_child
            dm.capture_method = None
            dm.config = {'selected_exe': '', 'selected_hwnd': 0}
            dm.get_preferred_device.return_value = {'device': device_kind}
            dm.executor = Mock(paused=paused, current_job=current_job, current_task=None)
            win.device_manager = dm
            return win

        win = make_window(in_child=True, device_kind='windows', paused=False)
        state = {'fg': False}
        win.is_foreground = Mock(side_effect=lambda: state['fg'])

        def fake_front():
            state['fg'] = True
            return True

        win.bring_to_front = Mock(side_effect=fake_front)

        with patch('ok.device.capture_methods.hwnd_window.find_hwnd',
                   return_value=('Game', 100, 'Game.exe', 0, 0, 1280, 720, [(100, 'Game', 0, 0, 0, 0, 1280, 720)])), \
                patch('ok.device.capture_methods.hwnd_window.win32gui.IsWindow', return_value=True), \
                patch('ok.device.capture_methods.hwnd_window.get_window_bounds',
                      return_value=(0, 0, 1280, 720, 1280, 720, 1.0)), \
                patch('ok.device.capture_methods.hwnd_window.communicate'):
            win.do_update_window_size()

        # Only input raises the game (see PynputInteraction.clickable); watching it does not,
        # so the user can work in the app's own window while tasks wait.
        win.bring_to_front.assert_not_called()
        self.assertFalse(win.visible)

    def test_hwnd_window_activate_falls_back_when_set_foreground_fails(self):
        from ok.device.capture_methods.hwnd_window import HwndWindow

        win = HwndWindow.__new__(HwndWindow)
        win.hwnd = 100
        win.top_hwnd = 100
        win.hwnds = []
        win.is_foreground = Mock(return_value=False)

        with patch('ok.device.capture_methods.hwnd_window.win32gui.IsWindow', return_value=True), \
                patch('ok.device.capture_methods.hwnd_window.win32gui.IsIconic', return_value=False), \
                patch('ok.device.capture_methods.hwnd_window.win32gui.BringWindowToTop') as bring_top, \
                patch('ok.device.capture_methods.hwnd_window.win32gui.SetForegroundWindow',
                      side_effect=[RuntimeError('denied'), None]) as set_fg, \
                patch('ok.device.capture_methods.hwnd_window.win32gui.SetWindowPos') as set_pos, \
                patch('ok.device.capture_methods.hwnd_window.win32api.keybd_event') as keybd:
            self.assertTrue(win.bring_to_front())

        self.assertEqual(2, set_fg.call_count)
        self.assertEqual(2, bring_top.call_count)
        self.assertEqual(2, set_pos.call_count)
        self.assertEqual(2, keybd.call_count)

    def test_app_outside_child_session_keeps_child_session_enabled(self):
        from ok.device.interaction_methods.child_session import ChildSessionInteraction

        saved = {'preferred': 'pc', 'capture': 'ChildSession', 'interaction': 'ChildSession'}
        manager, cfg, _writes = self._init_manager(saved, in_child=False)
        manager.device_dict = {'pc': {'device': 'windows'}}

        self.assertFalse(manager.in_child_session)
        self.assertIsNotNone(manager.child_session_config)
        self.assertTrue(manager.uses_child_session())
        self.assertEqual('ChildSession', manager.get_preferred_capture())
        self.assertEqual('ChildSession', manager.get_preferred_interaction())
        self.assertIs(ChildSessionInteraction, manager.win_interaction_class)


class TestPcDeviceStatus(unittest.TestCase):
    def test_pc_device_reports_the_child_session_window(self):
        from ok.device.capture_methods.child_session import ChildSessionCaptureMethod, ChildSessionWindow
        manager = TestDeviceManagerChildSession().make_manager()
        manager.config['capture'] = 'ChildSession'
        client = FakeClient({'window_info': {'exists': True, 'width': 1920, 'height': 1080}})
        manager.capture_method = ChildSessionCaptureMethod(client, ChildSessionWindow(client, Mock()), Mock())
        device = {'connected': False, 'width': 0, 'height': 0}
        manager._report_child_session_window(device)
        self.assertTrue(device['connected'])
        self.assertEqual('1920x1080', device['resolution'])

    def test_other_captures_keep_the_host_state(self):
        manager = TestDeviceManagerChildSession().make_manager()
        device = {'connected': False}
        manager._report_child_session_window(device)
        self.assertEqual({'connected': False}, device)


class TestSessionLifetime(unittest.TestCase):
    def test_close_signs_out_the_child_session_it_started(self):
        manager = TestDeviceManagerChildSession().make_manager()
        manager.hwnd_window = None
        manager.mark_child_session_started()
        with patch('ok.child_session.win_api.child_session_id', return_value=16), \
                patch('ok.child_session.win_api.logoff', return_value=True) as logoff:
            manager.close()
        logoff.assert_called_once_with(16, wait=False)

    def test_close_leaves_a_child_session_another_app_started(self):
        # Windows gives a user one child session; OK-Manager may be running its own in it.
        manager = TestDeviceManagerChildSession().make_manager()
        manager.hwnd_window = None
        client = manager._child_session_client = Mock()
        with patch('ok.child_session.win_api.child_session_id', return_value=16), \
                patch('ok.child_session.win_api.logoff') as logoff:
            manager.close()
        logoff.assert_not_called()
        client.invalidate_connection.assert_called_once_with()
        client.try_call.assert_not_called()

    def test_close_leaves_sessions_alone_without_config(self):
        manager = TestDeviceManagerChildSession().make_manager(child=False)
        manager.hwnd_window = None
        with patch('ok.child_session.win_api.child_session_id', return_value=16), \
                patch('ok.child_session.win_api.logoff') as logoff:
            manager.close()
        logoff.assert_not_called()


class TestOwnAudioMute(unittest.TestCase):
    def _session(self, pid, muted):
        volume = Mock()
        volume.GetMute.return_value = muted
        session = Mock()
        session.Process.pid = pid
        session._ctl.QueryInterface.return_value = volume
        return session, volume

    def test_corrects_only_this_process_and_only_when_different(self):
        import os
        from ok.ui.qt.child_session.child_session_tab import _ensure_own_audio_muted
        own_wrong, own_wrong_volume = self._session(os.getpid(), 1)
        own_right, own_right_volume = self._session(os.getpid(), 0)
        other, other_volume = self._session(os.getpid() + 1, 1)
        with patch('pycaw.utils.AudioUtilities.GetAllSessions', return_value=[own_wrong, own_right, other]):
            _ensure_own_audio_muted(False)
        own_wrong_volume.SetMute.assert_called_once_with(False, None)
        own_right_volume.SetMute.assert_not_called()
        other_volume.SetMute.assert_not_called()


class TestAspectView(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_view_keeps_ratio_and_is_centered(self):
        from PySide6.QtWidgets import QWidget
        from ok.ui.qt.child_session.child_session_tab import AspectView
        inner = QWidget()
        box = AspectView(inner, 1920, 1080)
        box.resize(1000, 1000)
        box.resizeEvent(None)
        self.assertEqual((1000, 562), (inner.width(), inner.height()))
        self.assertEqual(219, inner.y())
        box.resize(2000, 500)
        box.resizeEvent(None)
        self.assertEqual((889, 500), (inner.width(), inner.height()))
        self.assertEqual(555, inner.x())


class TestConnectionLabels(unittest.TestCase):
    def test_child_session_listed_for_pc_window(self):
        from ok.ui.qt.shell import connection
        manager = TestDeviceManagerChildSession().make_manager()
        manager.config['capture'] = 'ChildSession'
        manager.get_preferred_capture = lambda: 'ChildSession'
        device = {'device': 'windows'}
        options, index, names = connection.capture_options(manager, device)
        self.assertEqual(['WGC', 'BitBlt', 'ChildSession'], names)
        self.assertEqual(2, index)
        options, index, names = connection.interaction_options(manager, device)
        self.assertEqual(['ChildSession'], names)


class TestRdpViewOverlayClipping(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _make_host(self, top_margin=80):
        from contextlib import ExitStack
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
        from ok.ui.qt.child_session.rdp_view import RdpView

        stack = ExitStack()
        stack.enter_context(patch('ok.ui.qt.child_session.rdp_view.RdpView._win32_move'))
        stack.enter_context(patch('ok.ui.qt.child_session.rdp_view.RdpView._win32_show'))
        stack.enter_context(patch('ok.ui.qt.child_session.rdp_view.RdpView._win32_set_parent'))
        stack.enter_context(patch('ok.ui.qt.child_session.rdp_view.RdpView._win32_clear_region', return_value=True))
        stack.enter_context(patch('ok.ui.qt.child_session.rdp_view.RdpView._win32_set_region', return_value=True))

        window = QWidget()
        window.resize(900, 600)
        container = QWidget(window)
        outer = QVBoxLayout(window)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(container)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(100, top_margin, 40, 40)
        view = RdpView(container)
        layout.addWidget(view)
        window.show()
        QApplication.processEvents()

        def cleanup():
            view._hwnd = None
            view.dispose()
            window.close()
            window.deleteLater()
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            stack.close()

        self.addCleanup(cleanup)
        return window, container, view

    def _activate(self, window, view):
        view._hwnd = 1
        view._parent_hwnd = int(window.winId())
        view._session_active = True
        view._sync_native_window()

    def _stub_rdp_backend(self, hwnd=98765):
        import ctypes
        from contextlib import ExitStack
        from types import SimpleNamespace
        import comtypes.client

        user32 = Mock()
        user32.CreateWindowExW.return_value = hwnd
        user32.SetWindowRgn.return_value = 1
        atl = Mock()
        atl.AtlAxGetControl.return_value = 0

        rdp = SimpleNamespace(
            Version='10.0',
            AdvancedSettings9=SimpleNamespace(),
            SecuredSettings3=SimpleNamespace(),
            Connect=Mock(),
            Disconnect=Mock(),
        )
        extended = SimpleNamespace(Property={})
        rdp.QueryInterface = Mock(return_value=extended)
        mstsc = SimpleNamespace(IMsRdpClient9=object(), IMsTscAxEvents=object(), IMsRdpExtendedSettings=object())

        class FakeUnknown(ctypes.c_void_p):
            def QueryInterface(self, _iface):
                return rdp

        stack = ExitStack()
        stack.enter_context(patch('ok.ui.qt.child_session.rdp_view._user32', return_value=user32))
        # ctypes.WinDLL is patched below; keep _gdi32() from caching that mock.
        stack.enter_context(patch('ok.ui.qt.child_session.rdp_view._gdi32', return_value=Mock()))
        stack.enter_context(patch('ok.ui.qt.child_session.rdp_view._mstsc', return_value=mstsc))
        stack.enter_context(patch('ok.child_session.win_api.ensure_localhost_rdp_cert_trusted'))
        stack.enter_context(patch('ctypes.WinDLL', return_value=atl))
        stack.enter_context(patch('comtypes.client.GetEvents', return_value=Mock()))
        stack.enter_context(patch('ctypes.POINTER', return_value=FakeUnknown))
        return stack, user32, rdp

    def test_view_and_ancestors_stay_alien_and_native_hides_on_tab_switch_or_disconnect(self):
        from PySide6.QtCore import Qt
        window, container, view = self._make_host()
        self.assertFalse(view.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))
        self.assertFalse(container.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))
        self.assertFalse(view._native_visible)
        self.assertFalse(view._filter_installed)

        self._activate(window, view)
        self.assertTrue(view._native_visible)
        self.assertTrue(view._filter_installed)
        self.assertFalse(view.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))
        self.assertFalse(container.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))

        view.hide()
        self.assertFalse(view._native_visible)
        view.show()
        self.assertTrue(view._native_visible)

        view._on_disconnected(0)
        self.assertFalse(view._native_visible)
        self.assertFalse(view._filter_installed)
        self._activate(window, view)
        self.assertTrue(view._native_visible)
        self.assertTrue(view._filter_installed)
        view.disconnect_session()
        self.assertFalse(view._native_visible)
        self.assertFalse(view._filter_installed)

    def test_connect_session_creates_control_under_top_level_window_keeping_view_alien(self):
        from PySide6.QtCore import Qt

        window, container, view = self._make_host()
        stack, user32, rdp = self._stub_rdp_backend()
        with stack:
            view.connect_session(1920, 1080, 'user', 'pass')

        self.assertEqual(int(window.winId()), user32.CreateWindowExW.call_args.args[8])
        rdp.Connect.assert_called_once()
        self.assertTrue(view._native_visible)
        self.assertTrue(view._filter_installed)
        self.assertFalse(view.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))
        self.assertFalse(container.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))

    def test_disconnect_cancels_in_progress_sign_in(self):
        _window, _container, view = self._make_host()
        stack, _user32, rdp = self._stub_rdp_backend()
        with stack:
            view.connect_session(1920, 1080, None, None)
            self.assertFalse(view.is_connected)
            view.disconnect_session()
            rdp.Disconnect.assert_called_once()

    def test_hidden_connect_does_not_install_app_filter_until_shown(self):
        window, _container, view = self._make_host()
        view.hide()
        stack, _user32, rdp = self._stub_rdp_backend()
        with stack:
            view.connect_session(1920, 1080, 'user', 'pass')

        rdp.Connect.assert_called_once()
        self.assertFalse(view._native_visible)
        self.assertFalse(view._filter_installed)

        view.show()
        self.assertTrue(view._native_visible)
        self.assertTrue(view._filter_installed)

        view.hide()
        self.assertFalse(view._native_visible)
        self.assertFalse(view._filter_installed)

    def test_win32_set_region_rolls_back_on_partial_gdi_failure(self):
        from unittest.mock import call
        from PySide6.QtCore import QRect
        from PySide6.QtGui import QRegion
        from PySide6.QtWidgets import QApplication, QWidget
        from ok.ui.qt.child_session.rdp_view import RdpView
        from ok.ui.qt.kit.popover import Popover

        orig_set_region = RdpView._win32_set_region
        window, _container, view = self._make_host()
        anchor = QWidget(window)
        anchor.setGeometry(20, 20, 80, 30)
        anchor.show()
        popover = Popover(window)
        popover.setFixedSize(360, 400)
        self._activate(window, view)
        QApplication.processEvents()

        gdi32 = Mock()
        gdi32.CreateRectRgn.side_effect = [101, 201, 0]
        gdi32.CombineRgn.return_value = 2
        user32 = Mock()
        with patch.object(view, '_win32_set_region', lambda vis, ratio: orig_set_region(view, vis, ratio)), \
                patch('ok.ui.qt.child_session.rdp_view._gdi32', return_value=gdi32), \
                patch('ok.ui.qt.child_session.rdp_view._user32', return_value=user32):
            popover.popup(anchor, above=False)
            QApplication.processEvents()
            self.assertIsNone(view._applied_region)
            self.assertFalse(view._native_visible)
            user32.SetWindowRgn.assert_not_called()
            self.assertEqual([call(201), call(101)], gdi32.DeleteObject.call_args_list)

            gdi32.reset_mock()
            gdi32.CreateRectRgn.side_effect = [102, 202]
            gdi32.CombineRgn.return_value = 0
            two_rects = QRegion(QRect(0, 0, 100, 40)) + QRegion(QRect(0, 60, 100, 40))
            self.assertFalse(view._apply_native_region(two_rects))
            self.assertIsNone(view._applied_region)
            user32.SetWindowRgn.assert_not_called()
            self.assertEqual([call(202), call(102)], gdi32.DeleteObject.call_args_list)

    def test_region_apply_and_clear_failures_are_safe_and_retried(self):
        from PySide6.QtWidgets import QApplication, QWidget
        from ok.ui.qt.kit.popover import Popover

        window, _container, view = self._make_host()
        anchor = QWidget(window)
        anchor.setGeometry(20, 20, 80, 30)
        anchor.show()
        popover = Popover(window)
        popover.setFixedSize(360, 400)
        self._activate(window, view)
        QApplication.processEvents()

        with patch.object(view, '_win32_set_region', return_value=False):
            popover.popup(anchor, above=False)
            QApplication.processEvents()
            self.assertIsNone(view._applied_region)
            self.assertFalse(view._native_visible)

        view._sync_native_window()
        self.assertIsNotNone(view._applied_region)
        self.assertTrue(view._native_visible)

        with patch.object(view, '_win32_clear_region', return_value=False):
            popover.close_popover()
            QApplication.processEvents()
            self.assertIsNotNone(view._applied_region)

        view._sync_native_window()
        self.assertIsNone(view._applied_region)

    def test_popover_clips_overlapped_region_and_restores_on_close(self):
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QApplication, QWidget
        from ok.ui.qt.kit.popover import Popover
        window, _container, view = self._make_host()
        anchor = QWidget(window)
        anchor.setGeometry(20, 20, 80, 30)
        anchor.show()
        popover = Popover(window)
        popover.setFixedSize(360, 400)
        self._activate(window, view)
        QApplication.processEvents()

        popover.popup(anchor, above=False)
        QApplication.processEvents()
        self.assertTrue(view._native_visible)
        region = view._applied_region
        self.assertIsNotNone(region)
        self.assertFalse(region.isEmpty())
        self.assertFalse(region.contains(QPoint(10, 10)))
        self.assertTrue(region.contains(QPoint(view.width() - 10, view.height() - 10)))

        popover.close_popover()
        QApplication.processEvents()
        self.assertTrue(view._native_visible)
        self.assertIsNone(view._applied_region)

    def test_dialog_hides_native_completely_and_restores_on_reject(self):
        from PySide6.QtWidgets import QApplication
        from ok.ui.qt.kit.dialogs import Dialog
        window, _container, view = self._make_host(top_margin=20)
        self._activate(window, view)
        dialog = Dialog(window, 'Sign in', 'Enter password')
        QApplication.processEvents()
        self.assertTrue(view._native_visible)

        dialog.open()
        QApplication.processEvents()
        self.assertFalse(view._native_visible)
        self.assertIsNone(view._applied_region)

        dialog.reject()
        QApplication.processEvents()
        self.assertTrue(view._native_visible)
        self.assertIsNone(view._applied_region)
        dialog.deleteLater()

    def test_toast_masks_overlapped_region_and_restores_on_close(self):
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QApplication
        from ok.ui.qt.kit.feedback import show_toast
        window, _container, view = self._make_host(top_margin=20)
        self._activate(window, view)
        toast = show_toast(window, 'Child session warning message', duration=0)
        QApplication.processEvents()
        toast_in_view = view.mapFrom(window, toast.geometry().center())
        self.assertTrue(view.rect().contains(toast_in_view))
        self.assertTrue(view._native_visible)
        region = view._applied_region
        self.assertIsNotNone(region)
        self.assertFalse(region.isEmpty())
        self.assertFalse(region.contains(toast_in_view))
        self.assertTrue(region.contains(QPoint(view.width() - 10, view.height() - 10)))

        toast.close()
        QApplication.processEvents()
        self.assertTrue(view._native_visible)
        self.assertIsNone(view._applied_region)

    def test_native_region_is_clipped_to_ancestor_bounds(self):
        from PySide6.QtCore import QEvent, QRect
        from PySide6.QtGui import QRegion
        from PySide6.QtWidgets import QApplication, QWidget
        from ok.ui.qt.child_session.rdp_view import RdpView

        with patch('ok.ui.qt.child_session.rdp_view.RdpView._win32_move'), \
                patch('ok.ui.qt.child_session.rdp_view.RdpView._win32_show'), \
                patch('ok.ui.qt.child_session.rdp_view.RdpView._win32_set_parent'), \
                patch('ok.ui.qt.child_session.rdp_view.RdpView._win32_clear_region', return_value=True), \
                patch('ok.ui.qt.child_session.rdp_view.RdpView._win32_set_region', return_value=True):
            window = QWidget()
            window.resize(900, 600)
            container = QWidget(window)
            container.setGeometry(50, 50, 200, 100)
            view = RdpView(container)
            view.setGeometry(0, 0, 400, 300)  # overflows its container, as at minimum size
            window.show()
            QApplication.processEvents()
            try:
                self._activate(window, view)
                self.assertTrue(view._native_visible)
                self.assertEqual(QRegion(QRect(0, 0, 200, 100)), view._applied_region)

                container.setGeometry(50, 50, 500, 400)
                QApplication.processEvents()
                view._sync_native_window()
                self.assertIsNone(view._applied_region)
            finally:
                view._hwnd = None
                view.dispose()
                window.close()
                window.deleteLater()
                QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_reconnect_without_connect_call_shows_native_again(self):
        window, _container, view = self._make_host()
        self._activate(window, view)
        view._on_disconnected(3)
        self.assertFalse(view._native_visible)
        view.connected.emit()
        self.assertTrue(view.is_connected)
        self.assertTrue(view._native_visible)

    def test_failed_control_setup_destroys_window_and_allows_retry(self):
        window, _container, view = self._make_host()
        stack, user32, _rdp = self._stub_rdp_backend()
        with stack, patch('comtypes.client.GetEvents', side_effect=OSError('no events')):
            with self.assertRaises(OSError):
                view.connect_session(1920, 1080, 'user', 'pass')
            user32.DestroyWindow.assert_called_once()
            self.assertIsNone(view._hwnd)
            self.assertIsNone(view._rdp)

    def test_start_session_ignored_until_mounted(self):
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QApplication
        from ok.ui.qt.child_session.child_session_tab import ChildSessionTab

        dm = Mock()
        dm.get_preferred_device.return_value = None
        dm.child_session_client.return_value.try_call.return_value = None
        with patch('ok.child_session.host.settings', return_value={}), \
                patch('ok.child_session.host.sync_agent_config'), \
                patch('ok.child_session.host.install_autostart') as install, \
                patch('ok.child_session.win_api.is_enabled', return_value=True), \
                patch('ok.child_session.win_api.child_session_id', return_value=None), \
                patch('ok.child_session.credentials.load', return_value=('user', 'pass')), \
                patch('ok.ui.qt.child_session.child_session_tab._ensure_own_audio_muted'), \
                patch('ok.ui.qt.child_session.child_session_tab.ChildSessionTab.refresh'):
            tab = ChildSessionTab({'child_session': {'resolution': (1920, 1080)}, 'windows': {'exe': 'g.exe'}}, dm)
            try:
                tab.start_session()
                install.assert_not_called()
                self.assertFalse(tab._starting)
            finally:
                tab.dispose()
                tab.deleteLater()
                QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_audio_mutes_when_window_inactive_and_background_mute_on(self):
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
        from ok.ui.qt.child_session.child_session_tab import ChildSessionTab

        dm = Mock()
        dm.get_preferred_device.return_value = None
        dm.child_session_client.return_value.try_call.return_value = None
        with patch('ok.child_session.host.settings', return_value={}), \
                patch('ok.child_session.host.sync_agent_config'), \
                patch('ok.child_session.win_api.is_enabled', return_value=True), \
                patch('ok.ui.qt.child_session.child_session_tab._ensure_own_audio_muted'), \
                patch('ok.ui.qt.child_session.child_session_tab.ChildSessionTab.refresh'):
            window = QWidget()
            layout = QVBoxLayout(window)
            tab = ChildSessionTab({'child_session': {'resolution': (1920, 1080)}, 'windows': {'exe': 'g.exe'}}, dm)
            layout.addWidget(tab)
            try:
                window.show()
                QApplication.processEvents()
                tab.view.is_connected = True
                with patch.object(window, 'isActiveWindow', return_value=False):
                    with patch('ok.ui.qt.child_session.child_session_tab._mute_in_background', return_value=True):
                        self.assertFalse(tab._audible())
                    with patch('ok.ui.qt.child_session.child_session_tab._mute_in_background', return_value=False):
                        self.assertTrue(tab._audible())
                with patch.object(window, 'isActiveWindow', return_value=True), \
                        patch('ok.ui.qt.child_session.child_session_tab._mute_in_background', return_value=True):
                    self.assertTrue(tab._audible())
            finally:
                tab.view.is_connected = False
                tab.dispose()
                window.close()
                window.deleteLater()
                QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_animated_stacked_widget_skips_transition_for_opt_out_page(self):
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtWidgets import QApplication, QGraphicsOpacityEffect, QWidget
        from ok.ui.qt.kit.motion import AnimatedStackedWidget
        stack = AnimatedStackedWidget(Qt.Orientation.Vertical)
        stack.resize(400, 300)
        normal = QWidget()
        native_page = QWidget()
        native_page.setProperty('skip_transition', True)
        stack.addWidget(normal)
        stack.addWidget(native_page)
        stack.show()
        QApplication.processEvents()

        def cleanup():
            stack.close()
            stack.deleteLater()
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

        self.addCleanup(cleanup)

        stack.setCurrentWidget(native_page)
        self.assertIsNone(native_page.graphicsEffect())
        self.assertFalse(stack.is_animating())

        stack.setCurrentWidget(normal)
        self.assertIsInstance(normal.graphicsEffect(), QGraphicsOpacityEffect)
        self.assertTrue(stack.is_animating())

    def test_child_session_tab_settings_button_and_switch_stay_intact_and_clickable(self):
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
        from ok.ui.qt.child_session.child_session_tab import ChildSessionTab
        from ok.ui.qt.kit.buttons import Button
        from ok.ui.qt.kit.navigation import NavItem
        from ok.ui.qt.kit.switch import Switch

        dm = Mock()
        dm.get_preferred_device.return_value = None
        dm.child_session_client.return_value.try_call.return_value = None

        with patch('ok.child_session.host.settings', return_value={}), \
                patch('ok.child_session.host.sync_agent_config'), \
                patch('ok.child_session.host.install_autostart') as install, \
                patch('ok.child_session.host.remove_autostart') as remove, \
                patch('ok.child_session.host.StartupAppsLogonGuard'), \
                patch('ok.child_session.win_api.is_enabled', return_value=True), \
                patch('ok.child_session.win_api.child_session_id', return_value=None), \
                patch('ok.child_session.credentials.load', return_value=None), \
                patch('ok.child_session.credentials.load_for_connect', return_value=None), \
                patch('ok.child_session.credentials.forget'), \
                patch('ok.ui.qt.child_session.child_session_tab._ensure_own_audio_muted'), \
                patch('ok.ui.qt.child_session.child_session_tab.ChildSessionTab.refresh'):
            window = QWidget()
            window.resize(900, 700)
            layout = QVBoxLayout(window)
            tab = ChildSessionTab({'child_session': {'resolution': (1920, 1080)}, 'windows': {'exe': 'g.exe'}}, dm)
            nav_settings = NavItem('settings', 'Settings', 'gear', window)
            layout.addWidget(tab)
            layout.addWidget(nav_settings)
            try:
                window.show()
                QApplication.processEvents()

                self.assertIn(tab.settings_button, tab.children())
                self.assertIn(tab.view_only_switch, tab.children())
                self.assertIs(Button, type(tab.settings_button))
                self.assertIs(Switch, type(tab.view_only_switch))
                self.assertFalse(tab.settings_group.isVisible())

                tab.settings_button.click()
                QApplication.processEvents()
                self.assertTrue(tab.settings_group.isVisible())

                tab.settings_button.click()
                QApplication.processEvents()
                self.assertFalse(tab.settings_group.isVisible())

                late_button = Button('Late', 'gear', 'subtle', size='small', parent=window)
                late_nav = NavItem('late_nav', 'Late Nav', 'gear', window)
                QApplication.processEvents()
                self.assertIn(late_button, window.children())
                self.assertIn(late_nav, window.children())
                self.assertIs(Button, type(late_button))
                self.assertIs(NavItem, type(late_nav))

                clicks = []
                late_button.clicked.connect(lambda: clicks.append('button'))
                late_nav.clicked.connect(lambda: clicks.append('nav'))
                late_button.click()
                late_nav.click()
                self.assertEqual(['button', 'nav'], clicks)

                # Failed saved-password sign-ins replace the previous toast instead of stacking.
                tab._starting = True
                tab._used_saved_password = True
                tab._on_disconnected(1)
                first_toast = tab._error_toast
                self.assertIsNotNone(first_toast)
                self.assertTrue(first_toast.isVisible())

                tab._starting = True
                tab._used_saved_password = True
                tab._on_disconnected(1)
                second_toast = tab._error_toast
                self.assertIsNot(first_toast, second_toast)
                self.assertFalse(first_toast.isVisible())
                self.assertTrue(second_toast.isVisible())

                tab.forget_password()
                self.assertIsNone(tab._error_toast)
                self.assertFalse(second_toast.isVisible())

                # Re-entrant start_session calls while the password dialog is open are ignored.
                calls = []

                def fake_ask():
                    calls.append(True)
                    tab.start_session(ask_password=True)
                    return None

                with patch.object(tab, '_ask_password', side_effect=fake_ask):
                    tab.start_session(ask_password=True)
                self.assertEqual([True], calls)
                install.assert_not_called()
                remove.assert_not_called()
            finally:
                tab.dispose()
                window.close()
                window.deleteLater()
                QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_auto_start_waits_for_mount_and_keeps_tab_alien(self):
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtWidgets import QApplication, QStackedWidget, QVBoxLayout, QWidget
        from ok.ui.qt.child_session.child_session_tab import ChildSessionTab

        dm = Mock()
        dm.get_preferred_device.return_value = object()
        dm.uses_child_session.return_value = True
        dm.child_session_client.return_value.try_call.return_value = None

        rdp_stack, user32, rdp = self._stub_rdp_backend()
        with rdp_stack, \
                patch('ok.child_session.host.settings', return_value={'auto_connect': True}), \
                patch('ok.child_session.host.sync_agent_config'), \
                patch('ok.child_session.host.install_autostart') as install, \
                patch('ok.child_session.host.remove_autostart') as remove, \
                patch('ok.child_session.host.StartupAppsLogonGuard'), \
                patch('ok.child_session.win_api.is_enabled', return_value=True), \
                patch('ok.child_session.win_api.child_session_id', return_value=None), \
                patch('ok.child_session.win_api.ensure_localhost_rdp_cert_trusted', return_value=True), \
                patch('ok.child_session.credentials.load', return_value=('user', 'pass')), \
                patch('ok.child_session.credentials.load_for_connect', return_value=('user', 'pass')), \
                patch('ok.ui.qt.child_session.child_session_tab._ensure_own_audio_muted'), \
                patch('ok.ui.qt.child_session.child_session_tab.ChildSessionTab._collect_status'):
            tab = ChildSessionTab({'child_session': {'resolution': (1920, 1080)}, 'windows': {'exe': 'g.exe'}}, dm)
            window = QWidget()
            try:
                user32.CreateWindowExW.assert_not_called()
                self.assertFalse(tab._auto_start_checked)
                self.assertFalse(tab.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))
                self.assertFalse(tab.view.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))

                window.resize(900, 700)
                layout = QVBoxLayout(window)
                pages = QStackedWidget(window)
                pages.addWidget(QWidget())
                pages.addWidget(tab)
                layout.addWidget(pages)
                window.show()
                QApplication.processEvents()

                user32.CreateWindowExW.assert_called_once()
                self.assertEqual(int(window.winId()), user32.CreateWindowExW.call_args.args[8])
                rdp.Connect.assert_called_once()
                self.assertFalse(tab.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))
                self.assertFalse(tab.view.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))
                self.assertFalse(pages.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))
                self.assertFalse(tab.view._native_visible)
                self.assertFalse(tab.view._filter_installed)
                install.assert_called_once_with(tab.project)
                remove.assert_not_called()
            finally:
                tab.dispose()
                window.close()
                window.deleteLater()
                QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            remove.assert_called_once_with(tab.project)

    def test_passwordless_connect_skips_credentials_and_pretrusts_cert(self):
        window, _container, view = self._make_host()
        stack, _user32, rdp = self._stub_rdp_backend()
        with stack, patch('ok.child_session.win_api.ensure_localhost_rdp_cert_trusted', return_value=True) as trust:
            view.connect_session(1920, 1080)
        trust.assert_called_once()
        rdp.Connect.assert_called_once()
        self.assertEqual(0, rdp.AdvancedSettings9.AuthenticationLevel)
        self.assertFalse(hasattr(rdp, 'UserName'))
        self.assertFalse(hasattr(rdp.AdvancedSettings9, 'ClearTextPassword'))

    def test_connect_splits_domain_and_username(self):
        window, _container, view = self._make_host()
        stack, _user32, rdp = self._stub_rdp_backend()
        with stack, patch('ok.child_session.win_api.ensure_localhost_rdp_cert_trusted', return_value=True):
            view.connect_session(1920, 1080, r'MicrosoftAccount\user@example.com', 'secret')
        self.assertEqual('MicrosoftAccount', rdp.Domain)
        self.assertEqual('user@example.com', rdp.UserName)
        self.assertEqual('secret', rdp.AdvancedSettings9.ClearTextPassword)

    def test_start_session_tries_passwordless_first_and_offers_password_on_failure(self):
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
        from ok.ui.qt.child_session.child_session_tab import ChildSessionTab

        dm = Mock()
        dm.get_preferred_device.return_value = None
        dm.child_session_client.return_value.try_call.return_value = None
        rdp_stack, _user32, rdp = self._stub_rdp_backend()
        with rdp_stack, \
                patch('ok.child_session.host.settings', return_value={}), \
                patch('ok.child_session.host.sync_agent_config'), \
                patch('ok.child_session.host.install_autostart', side_effect=OSError('startup folder unavailable')) as install_auto, \
                patch('ok.child_session.host.StartupAppsLogonGuard') as guard_cls, \
                patch('ok.child_session.win_api.is_enabled', return_value=True), \
                patch('ok.child_session.win_api.ensure_localhost_rdp_cert_trusted', return_value=True), \
                patch('ok.child_session.credentials.load_for_connect', return_value=None), \
                patch('ok.ui.qt.child_session.child_session_tab._ensure_own_audio_muted'), \
                patch('ok.ui.qt.child_session.child_session_tab.ChildSessionTab.refresh'):
            window = QWidget()
            layout = QVBoxLayout(window)
            tab = ChildSessionTab({'child_session': {'resolution': (1920, 1080)}, 'windows': {'exe': 'g.exe'}}, dm)
            layout.addWidget(tab)
            try:
                window.show()
                QApplication.processEvents()
                with patch.object(tab, '_ask_password') as ask:
                    tab.start_session()
                ask.assert_not_called()
                install_auto.assert_called_once_with(tab.project)
                guard_cls.assert_called_once()
                rdp.Connect.assert_called_once()
                self.assertTrue(tab._tried_passwordless)
                self.assertFalse(tab._used_saved_password)

                tab._on_disconnected(2055)
                self.assertIsNotNone(tab._error_toast)
                self.assertTrue(tab._error_toast.isVisible())
                guard_cls.return_value.restore.assert_called_once()
            finally:
                tab.dispose()
                window.close()
                window.deleteLater()
                QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class TestAgentElevation(unittest.TestCase):
    def setUp(self):
        from ok.child_session import agent_server
        self.server = agent_server
        self.enterContext(patch.object(agent_server, 'AgentLog'))
        self.enterContext(patch.object(agent_server.win_api, 'in_child_session', return_value=(True, 'test')))
        self.enterContext(patch.object(agent_server.win_api, 'current_session_id', return_value=42))
        self.admin = self.enterContext(patch.object(agent_server.win_api, 'is_elevated', return_value=False))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(protocol, 'state_dir', return_value=folder))
        self.config = self.enterContext(patch.object(protocol, 'read_json', return_value={'elevate': True}))
        self.relaunch = self.enterContext(patch.object(agent_server, '_relaunch_elevated', return_value=False))
        self.mutex = self.enterContext(patch.object(agent_server, '_single_instance'))
        self.starting = self.enterContext(patch.object(agent_server, '_already_starting', return_value=False))
        self.publication = self.enterContext(patch.object(protocol, 'wait_for_publication'))
        self.thread = self.enterContext(patch.object(agent_server, 'threading')).Thread
        self.agent_class = agent_server.Agent
        self.agent = self.enterContext(patch.object(agent_server, 'Agent'))

    def assert_no_service(self):
        self.mutex.assert_not_called()
        self.agent.assert_not_called()
        self.thread.assert_not_called()

    def test_failed_startup_elevation_cannot_claim_service(self):
        self.assertEqual(1, self.server.run('project'))
        self.relaunch.assert_called_once()
        self.assert_no_service()

    def test_delayed_startup_does_not_prompt_when_service_has_started(self):
        self.starting.return_value = True
        self.assertEqual(0, self.server.run('project'))
        self.relaunch.assert_not_called()
        self.assert_no_service()

    def test_successful_relaunch_leaves_service_to_new_process(self):
        state = dict(session=42, elevated=True, instance='old')
        self.config.side_effect = lambda path: state if path.endswith('.agent.json') else {'elevate': True}

        def relaunch(*args):
            state['instance'] = 'new'
            return True

        self.relaunch.side_effect = relaunch
        self.assertEqual(0, self.server.run('project'))
        self.publication.assert_called_once_with('project', 42, previous_instance='old')
        self.relaunch.assert_called_once()
        self.assert_no_service()

    def test_relaunch_flag_is_not_proof_of_elevation(self):
        self.assertEqual(1, self.server.run('project', elevated_relaunch=True))
        self.relaunch.assert_not_called()
        self.assert_no_service()

    def test_host_flags_cannot_weaken_either_requirement(self):
        from ok.child_session import agent, launcher
        with patch.object(agent, '_bootstrap'), patch.object(agent, '_boot_log'), \
                patch.object(agent, '_use_physical_pixels'):
            for elevate, flag in ((True, '--elevated'), (False, '--no-elevate')):
                with self.subTest(elevate=elevate):
                    self.config.return_value = {'elevate': not elevate}
                    self.assertTrue(launcher._agent_launch_args('project', elevate).endswith(' ' + flag))
                    self.assertEqual(1, agent.main(['--project', 'project', flag]))
                    self.relaunch.assert_not_called()
                    self.assert_no_service()

    def test_unreadable_config_does_not_authorize_ordinary_agent(self):
        for config in (None, {}, [], {'elevate': None}, {'elevate': 0}, {'elevate': 'false'}):
            with self.subTest(config=config):
                self.config.return_value = config
                self.assertEqual(1, self.server.run('project'))
                self.relaunch.assert_not_called()
                self.assert_no_service()

    def test_policy_is_rechecked_before_retrying_busy_mutex(self):
        self.config.side_effect = [{'elevate': False}, {'elevate': True}]
        self.mutex.return_value = None
        with patch.object(self.server, 'time'):
            self.assertEqual(1, self.server.run('project', no_elevate=True))
        self.mutex.assert_called_once()
        self.relaunch.assert_not_called()
        self.agent.assert_not_called()

    def test_policy_change_during_initialization_prevents_listen_publish_and_cleanup(self):
        self.agent.side_effect = self.agent_class
        with patch('ok.child_session.agent_input.Input'), patch('socket.socket') as socket_factory, \
                patch.object(protocol, 'write_json') as publish:
            for latest in ({'elevate': True}, None):
                with self.subTest(latest=latest):
                    self.config.reset_mock()
                    self.config.side_effect = [{'elevate': False}, latest]
                    self.mutex.reset_mock()
                    self.assertEqual(1, self.server.run('project'))
                    self.assertEqual(2, self.config.call_count)
                    self.mutex.return_value.Close.assert_called_once()
                    socket_factory.assert_not_called()
                    publish.assert_not_called()
                    self.thread.assert_not_called()

    def test_ordinary_agent_can_serve_when_elevation_is_disabled(self):
        self.config.return_value = {'elevate': False}
        self.assertEqual(0, self.server.run('project'))
        self.relaunch.assert_not_called()
        self.agent.return_value.serve.assert_called_once()
        self.mutex.return_value.Close.assert_called_once()

    def test_only_admin_serves_in_either_start_order(self):
        for admin_first in (False, True):
            with self.subTest(admin_first=admin_first), patch.object(self.server, 'time'):
                served = []

                def start(admin):
                    self.admin.return_value = admin
                    self.server.run('project', elevated_relaunch=admin)

                def serve():
                    served.append(self.admin.return_value)
                    # Interleave the second launch while the first still holds the mutex.
                    if served == [admin_first]:
                        with patch.object(self.server, '_single_instance', return_value=None):
                            start(not admin_first)

                self.agent.return_value.serve.side_effect = serve
                start(admin_first)
                if not served:
                    start(not admin_first)
                self.assertEqual([True], served)


class TestAgentClientElevation(unittest.TestCase):
    def setUp(self):
        from ok.child_session.client import AgentClient
        self.settings = {'elevate': True}
        self.enterContext(patch.object(host, 'settings', return_value=self.settings))
        self.session = self.enterContext(patch('ok.child_session.win_api.child_session_id', return_value=42))
        self.connect = self.enterContext(patch('socket.create_connection'))
        self.send = self.connect.return_value.sendall
        self.read = self.enterContext(patch.object(protocol, 'read_message'))
        self.client = AgentClient('project')
        self.addCleanup(self.client.close)
        self.client.agent_info = Mock(return_value={
            'port': 12345, 'pid': 7, 'session': 42, 'elevated': True, 'token': 'test'})

    def sent_commands(self):
        return [protocol.parse_message_line(call.args[0])['cmd'] for call in self.send.call_args_list]

    def test_ordinary_handshake_overrides_admin_state_file_before_input(self):
        self.read.return_value = ({'ok': True, 'session': 42, 'elevated': False}, None)
        self.assertIsNone(self.client.try_call('click', x=1, y=2))
        self.assertIn('hello', self.sent_commands())
        self.assertNotIn('click', self.sent_commands())

    def test_admin_handshake_allows_input_once(self):
        self.read.side_effect = [({'ok': True, 'session': 42, 'elevated': True}, None), ({'ok': True}, None)]
        self.assertTrue(self.client.call('click', x=1, y=2)['ok'])
        self.assertEqual(['hello', 'click'], self.sent_commands())

    def test_sign_out_fallback_rechecks_session_after_serialization(self):
        self.read.return_value = (dict(ok=True, session=42, elevated=True), None)
        self.assertTrue(self.client.call('ping')['ok'])
        self.session.return_value = None
        encode = protocol._encode_message

        def switch_session(message):
            data = encode(message)
            self.session.return_value = 43
            return data

        with patch('ok.child_session.win_api.logoff') as logoff, \
                patch.object(protocol, '_encode_message', side_effect=switch_session) as prepare:
            self.assertFalse(host.sign_out_child_session(self.client))
        prepare.assert_called_once_with({'cmd': 'sign_out'})
        logoff.assert_not_called()
        self.assertEqual(['hello', 'ping'], self.sent_commands())
        self.assertIsNone(self.client.connection_id)

    def test_sign_out_fallback_checks_live_agent_when_logoff_fails_with_known_session(self):
        self.read.return_value = (dict(ok=True, session=42, elevated=True), None)
        with patch('ok.child_session.win_api.logoff', return_value=False) as logoff:
            self.assertTrue(host.sign_out_child_session(self.client))
        logoff.assert_called_once_with(42, wait=False)
        self.assertEqual(['hello', 'sign_out'], self.sent_commands())

    def test_invalidation_rejects_inflight_probe_and_requires_new_handshake(self):
        entered, resume = threading.Event(), threading.Event()
        reply = dict(ok=True, session=42, elevated=True)

        def read(*args, **kwargs):
            if self.sent_commands() == ['hello', 'ping']:
                entered.set()
                self.assertTrue(resume.wait(3))
            return reply, None

        self.read.side_effect = read
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.client.try_call, 'ping')
            try:
                self.assertTrue(entered.wait(2))
                self.client.invalidate_connection()
            finally:
                resume.set()
            self.assertIsNone(pending.result(2))
        self.assertTrue(self.client.call('ping')['ok'])
        self.assertEqual(['hello', 'ping', 'hello', 'ping'], self.sent_commands())

    def test_invalid_handshake_closes_connection_before_business_request(self):
        valid = {'ok': True, 'session': 42, 'elevated': True}
        for reply in (dict(valid, ok=False), dict(valid, session=41), dict(valid, elevated='true'),
                      dict(valid, elevated=1), {'ok': True, 'session': 42}, None):
            with self.subTest(reply=reply):
                self.connect.reset_mock()
                self.send.reset_mock()
                self.read.return_value = (reply, None)
                self.assertIsNone(self.client.try_call('launch', path='app.exe'))
                self.assertTrue(self.client.last_error)
                self.assertEqual(['hello'], self.sent_commands())
                self.connect.return_value.makefile.return_value.close.assert_called_once()
                self.connect.return_value.close.assert_called_once()

    def test_ordinary_connection_must_reauthenticate_when_elevation_is_required(self):
        self.settings['elevate'] = False
        self.client.agent_info.return_value['elevated'] = False
        self.read.return_value = ({'ok': True, 'session': 42, 'elevated': False}, None)
        self.assertTrue(self.client.call('ping')['ok'])
        self.settings['elevate'] = True
        self.assertIsNone(self.client.try_call('click', x=1, y=2))
        self.assertEqual(['hello', 'ping', 'hello'], self.sent_commands())

    def test_session_change_during_handshake_blocks_launch(self):
        self.session.return_value = 43
        self.read.return_value = ({'ok': True, 'session': 42, 'elevated': True}, None)
        self.assertIsNone(self.client.try_call('launch', path='app.exe'))
        self.assertEqual(['hello'], self.sent_commands())

    def test_elevation_enabled_during_handshake_blocks_ordinary_agent(self):
        def reply(reader, *, allow_payload):
            self.assertFalse(allow_payload)
            self.settings['elevate'] = True
            return {'ok': True, 'session': 42, 'elevated': False}, None

        self.settings['elevate'] = False
        self.read.side_effect = reply
        self.assertIsNone(self.client.try_call('launch', path='app.exe'))
        self.assertEqual(['hello'], self.sent_commands())

    def test_wait_stops_when_an_ordinary_agent_requires_manual_retry(self):
        ordinary = {'ok': True, 'session': 42, 'elevated': False}
        state = self.client.agent_info.return_value
        self.client.agent_info.side_effect = [None, state, state]
        self.read.return_value = (ordinary, None)
        with patch('ok.child_session.client.time') as clock:
            clock.monotonic.side_effect = [0, 0, 1, 301]
            self.assertFalse(self.client.wait_until_reachable(300))
        clock.sleep.assert_called_once_with(1)
        self.assertEqual(['hello'], self.sent_commands())

    def test_wait_keeps_polling_after_an_unrelated_ordinary_agent(self):
        other = {'ok': True, 'session': 41, 'elevated': False}
        ready = {'ok': True, 'session': 42, 'elevated': True}
        self.read.side_effect = [(other, None), (ready, None), (ready, None)]
        with patch('ok.child_session.client.time') as clock:
            clock.monotonic.side_effect = [0, 0, 1, 1]
            self.assertTrue(self.client.wait_until_reachable(300))
        clock.sleep.assert_called_once_with(1)

    def test_status_replies_match_the_agent_state_without_disclosing_the_token(self):
        from ok.child_session.agent_server import Agent
        agent = Agent.__new__(Agent)
        agent.project_dir = self.client.project_dir
        agent.session = 42
        agent.elevated = True
        agent.token = 'private'
        agent.instance = 'instance'
        agent.window = Mock(hwnd=0)
        for cmd in ('hello', 'ping', 'window_info'):
            with self.subTest(cmd=cmd):
                info, _ = agent.handle(cmd, {})
                self.assertEqual(protocol.project_key(agent.project_dir), info['project'])
                self.assertEqual(os.getpid(), info['agent_pid'])
                self.assertNotIn('pid', info)
                self.assertNotIn('token', info)
                self.assertIsNone(protocol.agent_issue(info, 42, agent.project_dir, True, agent_pid=os.getpid(),
                                                       window=cmd == 'window_info'))

    def test_probe_reports_insufficient_rights_without_sending_window_command(self):
        self.read.return_value = ({'ok': True, 'session': 42, 'elevated': False, 'token': 'private'}, None)
        info = self.client.probe(window=True)
        self.assertFalse(info['elevated'])
        self.assertIn('admin', info['error'])
        self.assertNotIn('token', info)
        self.assertEqual(['hello'], self.sent_commands())
        self.assertIsNone(self.client.connection_id)

    def test_status_checks_project_agent_pid_and_live_privilege(self):
        hello = {'ok': True, 'session': 42, 'elevated': True, 'agent_pid': 7,
                 'project': protocol.project_key('project')}
        for bad in (dict(hello, project=protocol.project_key('other')), dict(hello, agent_pid=8),
                    dict(hello, elevated=False), dict(hello, session=43), dict(hello, ok=False)):
            with self.subTest(bad=bad):
                self.read.side_effect = [(hello, None), (bad, None)]
                self.assertIsNone(self.client.try_call('ping'))
                self.assertIsNone(self.client.connection_id)

    def test_legacy_status_may_omit_identity_but_pid_alone_is_ambiguous(self):
        legacy = dict(ok=True, session=42, elevated=True)
        self.read.side_effect = [(legacy, None), (legacy, None), (dict(legacy, pid=7), None)]
        self.assertEqual(legacy, self.client.call('ping'))
        self.assertIsNone(self.client.try_call('ping'))
        self.assertIsNone(self.client.connection_id)

    def test_window_pid_is_independent_of_agent_identity(self):
        self.client.agent_info.return_value['instance'] = 'current'
        hello = dict(ok=True, session=42, elevated=True, project=protocol.project_key('project'),
                     instance='current', agent_pid=7)
        self.read.side_effect = [(hello, None), (dict(hello, pid=99), None)]
        self.assertEqual(99, self.client.call('window_info')['pid'])

    def test_pid_cannot_replace_missing_or_invalid_agent_pid(self):
        self.client.agent_info.return_value['instance'] = 'current'
        status = dict(ok=True, session=42, elevated=True, project=protocol.project_key('project'),
                      instance='current', pid=7)
        for fields in ({}, dict(agent_pid=True), dict(agent_pid=0), dict(agent_pid='7'), dict(agent_pid=8)):
            with self.subTest(fields=fields):
                self.read.return_value = (dict(status, **fields), None)
                self.send.reset_mock()
                self.assertIsNone(self.client.try_call('click', x=1, y=2))
                self.assertEqual(['hello'], self.sent_commands())
                self.assertIsNone(self.client.connection_id)

    def test_wait_validates_the_clients_own_project(self):
        hello = {'ok': True, 'session': 42, 'elevated': True, 'agent_pid': 7,
                 'project': protocol.project_key(self.client.project_dir)}
        self.read.return_value = (hello, None)
        self.assertTrue(self.client.wait_until_reachable(1))
        self.assertEqual(['hello', 'ping'], self.sent_commands())

    def test_replacement_during_status_read_invalidates_response(self):
        hello = {'ok': True, 'session': 42, 'elevated': True}

        def reply(reader, *, allow_payload):
            self.assertFalse(allow_payload)
            if self.sent_commands()[-1] == 'window_info':
                self.client.agent_info.return_value['token'] = 'replacement'
            return hello, None

        self.read.side_effect = reply
        self.assertIsNone(self.client.try_call('window_info'))
        self.assertIsNone(self.client.connection_id)

    def test_cached_connection_cannot_issue_commands_after_session_change(self):
        self.read.return_value = ({'ok': True, 'session': 42, 'elevated': True}, None)
        self.assertTrue(self.client.call('ping')['ok'])
        self.session.return_value = 43
        self.assertIsNone(self.client.try_call('click'))
        self.assertEqual(['hello', 'ping'], self.sent_commands())

    def test_sign_out_during_service_outage_uses_only_the_verified_agent(self):
        self.client.agent_info.return_value['instance'] = 'original'
        hello = dict(ok=True, session=42, elevated=True, project=protocol.project_key('project'),
                     agent_pid=7, instance='original')
        self.read.return_value = (hello, None)
        self.client.call('ping')
        self.session.return_value = None
        with patch('ok.child_session.win_api.logoff') as logoff:
            self.assertTrue(host.sign_out_child_session(self.client))
            self.assertEqual(['hello', 'ping', 'sign_out'], self.sent_commands())
            self.client.close()
            self.send.reset_mock()
            self.assertTrue(host.sign_out_child_session(self.client))
            self.assertEqual(['hello', 'sign_out'], self.sent_commands())
            logoff.assert_not_called()
        self.assertIsNone(self.client.try_call('click'))
        self.assertIsNone(self.client.try_call('launch', path='app.exe'))
        self.assertEqual(['hello', 'sign_out', 'hello'], self.sent_commands())

    def test_sign_out_does_not_trust_an_unverified_or_replaced_agent_during_outage(self):
        self.read.return_value = ({'ok': True, 'session': 42, 'elevated': True}, None)
        self.session.return_value = None
        self.assertFalse(host.sign_out_child_session(self.client))
        self.session.return_value = 42
        self.client.call('ping')
        self.session.return_value = None
        self.client.agent_info.return_value['token'] = 'replacement'
        self.assertFalse(host.sign_out_child_session(self.client))
        self.assertNotIn('sign_out', self.sent_commands())

    def test_sign_out_refuses_changed_session_even_if_service_then_becomes_unavailable(self):
        self.read.return_value = ({'ok': True, 'session': 42, 'elevated': True}, None)
        self.client.call('ping')
        self.session.return_value = 43
        self.assertIsNone(self.client.try_call('sign_out'))
        self.session.return_value = None
        self.assertFalse(host.sign_out_child_session(self.client))
        self.assertNotIn('sign_out', self.sent_commands())

    def test_sign_out_does_not_follow_a_replacement_after_system_logoff_fails(self):
        self.read.return_value = ({'ok': True, 'session': 42, 'elevated': True}, None)
        self.client.call('ping')

        def replace_session(session, wait):
            self.session.return_value = 43
            self.client.agent_info.return_value.update(session=43, pid=8, token='new')
            self.read.return_value = ({'ok': True, 'session': 43, 'elevated': True}, None)
            return False

        with patch('ok.child_session.win_api.logoff', side_effect=replace_session) as logoff:
            self.assertFalse(host.sign_out_child_session(self.client))
        logoff.assert_called_once_with(42, wait=False)
        self.assertNotIn('sign_out', self.sent_commands())

    def test_sign_out_does_not_fall_back_to_an_earlier_session_during_service_loss(self):
        self.read.return_value = ({'ok': True, 'session': 42, 'elevated': True}, None)
        self.client.call('ping')
        self.session.return_value = 43

        def service_stopped(session, wait):
            self.session.return_value = None
            return False

        with patch('ok.child_session.win_api.logoff', side_effect=service_stopped) as logoff:
            self.assertFalse(host.sign_out_child_session(self.client))
        logoff.assert_called_once_with(43, wait=False)
        self.assertFalse(host.sign_out_child_session(self.client))
        self.assertNotIn('sign_out', self.sent_commands())

    def test_sign_out_allows_same_session_after_system_logoff_fails(self):
        self.read.return_value = ({'ok': True, 'session': 42, 'elevated': True}, None)
        with patch('ok.child_session.win_api.logoff', return_value=False):
            self.assertTrue(host.sign_out_child_session(self.client))
        self.assertEqual(['hello', 'sign_out'], self.sent_commands())
        self.assertEqual({'cmd': 'sign_out'}, protocol.parse_message_line(self.send.call_args.args[0]))

    def test_sign_out_keeps_the_original_target_when_a_probe_finishes_during_wts_lookup(self):
        self.read.return_value = ({'ok': True, 'session': 42, 'elevated': True}, None)
        self.client.call('ping')

        def finish_probe():
            self.session.side_effect = None
            self.session.return_value = 43
            self.client.agent_info.return_value.update(session=43, pid=8, token='new')
            self.read.return_value = ({'ok': True, 'session': 43, 'elevated': True}, None)
            self.client.call('ping')
            return None

        self.session.side_effect = finish_probe
        with patch('ok.child_session.win_api.logoff') as logoff:
            self.assertFalse(host.sign_out_child_session(self.client))
        logoff.assert_not_called()
        self.assertNotIn('sign_out', self.sent_commands())

    def test_sign_out_cannot_reuse_a_contradicted_identity(self):
        valid = dict(ok=True, session=42, elevated=True)
        self.read.return_value = (valid, None)
        self.client.call('ping')
        self.read.return_value = (dict(valid, session=43), None)
        self.assertIsNone(self.client.try_call('ping'))
        self.session.return_value = None
        self.read.return_value = (valid, None)
        self.assertFalse(host.sign_out_child_session(self.client))
        self.assertNotIn('sign_out', self.sent_commands())

    def test_sign_out_checks_inflight_reports_even_when_the_service_goes_down(self):
        valid = dict(ok=True, session=42, elevated=True, agent_pid=7, project=protocol.project_key('project'))
        for cmd in ('hello', 'ping', 'window_info'):
            for change in ({'session': 43}, {'agent_pid': 8}, {'elevated': False},
                           {'project': 'other'}, {'instance': 'replacement'}, {}):
                with self.subTest(cmd=cmd, change=change):
                    self.session.return_value = 42
                    self.read.return_value = (valid, None)
                    self.client.call('ping')
                    self.send.reset_mock()

                    def receive(reader, *, allow_payload):
                        self.session.return_value = None
                        return dict(valid, **change), None

                    with patch.object(protocol, 'read_message', side_effect=receive):
                        self.assertIsNone(self.client.try_call(cmd))
                    self.assertEqual(not change, host.sign_out_child_session(self.client))
                    self.assertEqual(int(not change), self.sent_commands().count('sign_out'))
                    self.client.close()

    def test_sign_out_pins_actual_elevation_across_reconnect_when_admin_is_optional(self):
        self.settings['elevate'] = False
        self.client.agent_info.return_value['instance'] = 'current'
        for elevated in (True, False):
            with self.subTest(elevated=elevated):
                self.session.return_value = 42
                valid = dict(ok=True, session=42, elevated=elevated, instance='current',
                             agent_pid=7, project=protocol.project_key('project'))
                self.read.return_value = (valid, None)
                self.client.call('ping')
                self.client.close()
                self.session.return_value = None
                self.assertTrue(host.sign_out_child_session(self.client))
                self.client.close()
                self.send.reset_mock()
                self.read.return_value = (dict(valid, elevated=not elevated), None)
                self.assertFalse(host.sign_out_child_session(self.client))
                self.assertIsNone(self.client.verified_session)
                self.read.return_value = (valid, None)
                self.assertFalse(host.sign_out_child_session(self.client))
                self.assertEqual(['hello'], self.sent_commands())

    def test_sign_out_rechecks_the_handshake_and_does_not_replay_a_lost_reply(self):
        valid = dict(ok=True, session=42, elevated=True)
        self.read.return_value = (valid, None)
        self.client.call('ping')
        self.client.close()
        self.session.return_value = None
        self.read.side_effect = [(valid, None), ConnectionError('reply lost')]
        self.assertFalse(host.sign_out_child_session(self.client))
        self.assertEqual(['hello', 'ping', 'hello', 'sign_out'], self.sent_commands())
        self.read.side_effect = [(dict(valid, elevated=False), None)]
        self.assertFalse(host.sign_out_child_session(self.client))
        self.assertEqual(1, self.sent_commands().count('sign_out'))

    def test_wait_rechecks_cancellation_and_deadline_after_ping(self):
        self.read.return_value = ({'ok': True, 'session': 42, 'elevated': True}, None)
        with patch('ok.child_session.client.time') as clock:
            clock.monotonic.side_effect = [0, 0, 1]
            self.assertFalse(self.client.wait_until_reachable(1))
            clock.monotonic.return_value = 0
            clock.monotonic.side_effect = None
            self.assertFalse(self.client.wait_until_reachable(1, cancelled=Mock(side_effect=[False, True])))
            clock.sleep.assert_not_called()

    def test_lost_ping_reply_can_reconnect_and_validate_again(self):
        hello = ({'ok': True, 'session': 42, 'elevated': True}, None)
        self.read.side_effect = [hello, ConnectionError('reply lost'), hello, hello]
        self.assertTrue(self.client.call('ping')['ok'])
        self.assertEqual(['hello', 'ping', 'hello', 'ping'], self.sent_commands())

    def test_launch_cannot_cross_a_reconnect_after_the_last_ping(self):
        self.read.return_value = ({'ok': True, 'session': 42, 'elevated': True}, None)
        self.client.call('ping')
        connection = self.client.connection_id
        self.client.agent_info.return_value['token'] = 'replacement'
        self.assertIsNone(self.client.try_call('launch', path='app.exe', expected_connection=connection))
        self.assertEqual(['hello', 'ping', 'hello'], self.sent_commands())

    def test_lost_reply_must_not_replay_side_effects_on_replacement(self):
        hello = ({'ok': True, 'session': 42, 'elevated': True}, None)
        for cmd, args in (('click', {'x': 1, 'y': 2}), ('launch', {'path': 'app.exe'})):
            with self.subTest(cmd=cmd):
                self.client.close()
                self.send.reset_mock()
                state = self.client.agent_info.return_value
                replacement = dict(state, pid=state['pid'] + 1, port=state['port'] + 1)

                def reply(reader, *, allow_payload):
                    self.assertFalse(allow_payload)
                    if self.sent_commands() == ['hello', cmd]:
                        self.client.agent_info.return_value = replacement
                        raise ConnectionError('reply lost')
                    return hello

                self.read.side_effect = reply
                result = self.client.try_call(cmd, **args)
                self.assertEqual(1, self.sent_commands().count(cmd))
                self.assertIsNone(result)


class TestAgentLaunchTokens(unittest.TestCase):
    def setUp(self):
        from ok.child_session import launcher
        self.launcher = launcher
        self.enterContext(patch.object(launcher, '_token_user_sid', return_value='S-1-5-21-1-2-3-1001'))
        self.api = self.enterContext(patch.object(launcher, '_advapi32')).return_value
        self.kernel = self.enterContext(patch.object(launcher, '_kernel32')).return_value
        self.create = self.enterContext(patch.object(launcher, '_create_process_as_user',
                                                     return_value=(True, 7, 'created')))
        self.info = {launcher._TOKEN_ELEVATION_TYPE: 3, launcher._TOKEN_LINKED_TOKEN: 2,
                     launcher._TOKEN_ELEVATION: 1}

        def query(token, kind, output, size, length):
            if kind not in self.info:
                return False
            output._obj.value = self.info[kind]
            length._obj.value = size
            return True

        def duplicate(source, access, attributes, level, kind, output):
            output._obj.value = 3
            return True

        self.api.GetTokenInformation.side_effect = query
        self.api.DuplicateTokenEx.side_effect = duplicate

    def launch(self, elevate=True):
        return self.launcher._launch_from_token(self.launcher.wintypes.HANDLE(1), 42, 'agent', 'project', elevate)

    def test_full_and_unsplit_elevated_tokens_are_accepted(self):
        for kind in (1, 2):
            with self.subTest(kind=kind):
                self.info[self.launcher._TOKEN_ELEVATION_TYPE] = kind
                self.create.reset_mock()
                self.assertEqual((True, 7, 'created'), self.launch())
                self.create.assert_called_once()
                self.assertTrue(self.create.call_args.kwargs['elevated'])
                self.assertEqual(3, self.create.call_args.args[0].value)

    def test_verified_linked_primary_is_used_once(self):
        self.assertEqual((True, 7, 'created'), self.launch())
        self.create.assert_called_once()
        self.assertEqual(2, self.api.DuplicateTokenEx.call_args.args[0].value)
        verified = self.api.GetTokenInformation.call_args.args
        self.assertEqual(self.launcher._TOKEN_ELEVATION, verified[1])
        self.assertIs(verified[0], self.create.call_args.args[0])
        self.assertEqual([2, 3], [c.args[0].value for c in self.kernel.CloseHandle.call_args_list])

    def test_missing_link_or_failed_query_never_uses_the_limited_token(self):
        del self.info[self.launcher._TOKEN_LINKED_TOKEN]
        with patch('ctypes.get_last_error', return_value=5):
            ok, pid, msg = self.launch()
        self.assertEqual((False, 0), (ok, pid))
        self.assertIn('error 5', msg)
        self.api.DuplicateTokenEx.assert_not_called()
        self.create.assert_not_called()

    def test_admin_launch_requires_verified_elevation_on_the_primary_token(self):
        for kind in (1, 3):  # unsplit or linked
            for verified in (0, None):
                with self.subTest(kind=kind, verified=verified):
                    self.kernel.reset_mock()
                    self.info[self.launcher._TOKEN_ELEVATION_TYPE] = kind
                    if verified is None:
                        del self.info[self.launcher._TOKEN_ELEVATION]
                    else:
                        self.info[self.launcher._TOKEN_ELEVATION] = verified
                    ok, pid, msg = self.launch()
                    self.assertEqual((False, 0), (ok, pid))
                    self.assertIn('TokenElevation' if verified is None else 'not elevated', msg)
                    self.create.assert_not_called()
                    closed = [c.args[0].value for c in self.kernel.CloseHandle.call_args_list]
                    self.assertEqual([3] if kind == 1 else [2, 3], closed)

    def test_linked_duplication_failure_closes_handle_without_fallback(self):
        self.api.DuplicateTokenEx.side_effect = None
        self.api.DuplicateTokenEx.return_value = False
        ok, pid, msg = self.launch()
        self.assertEqual((False, 0), (ok, pid))
        self.assertIn('DuplicateTokenEx', msg)
        self.api.DuplicateTokenEx.assert_called_once()
        self.create.assert_not_called()
        self.kernel.CloseHandle.assert_called_once()
        self.assertEqual(2, self.kernel.CloseHandle.call_args.args[0].value)

    def test_linked_process_creation_failure_does_not_retry_as_ordinary_user(self):
        self.create.return_value = (False, 0, 'creation denied')
        self.assertEqual(self.create.return_value, self.launch())
        self.create.assert_called_once()
        self.assertTrue(self.create.call_args.kwargs['elevated'])
        self.api.DuplicateTokenEx.assert_called_once()
        self.assertEqual(2, self.api.DuplicateTokenEx.call_args.args[0].value)
        self.assertEqual([2, 3], [c.args[0].value for c in self.kernel.CloseHandle.call_args_list])

    def test_ordinary_request_does_not_ask_for_a_linked_token(self):
        self.assertEqual((True, 7, 'created'), self.launch(elevate=False))
        self.api.GetTokenInformation.assert_not_called()
        self.assertFalse(self.create.call_args.kwargs['elevated'])


class TestChildSessionLauncher(unittest.TestCase):
    def test_wts_launch_failure_is_preserved_without_desktop_processes(self):
        from ok.child_session import launcher

        def query(session, token):
            token._obj.value = 1
            return True

        with patch.object(launcher, '_try_enable_privilege'), patch.object(launcher, '_wtsapi32') as wts, \
                patch.object(launcher, '_kernel32') as kernel, patch.object(launcher, '_advapi32'), \
                patch.object(launcher, '_find_anchor_pids', return_value=[]), \
                patch.object(launcher, '_launch_from_token', return_value=(False, 0, 'admin rights required')):
            wts.return_value.WTSQueryUserToken.side_effect = query
            ok, pid, msg = launcher.launch_in_session(42, __file__, 'agent', elevate=True)
        self.assertEqual((False, 0), (ok, pid))
        self.assertIn('admin rights required', msg)
        kernel.return_value.CloseHandle.assert_called_once()

    def test_both_uac_paths_distinguish_cancellation_denial_and_unknown_errors(self):
        from ok.child_session import agent_server, launcher
        with patch('ctypes.WinDLL') as dll, patch('ctypes.get_last_error') as error:
            dll.return_value.ShellExecuteExW.return_value = False
            for code, expected in ((1223, 'cancelled'), (5, 'access denied'), (0, 'elevation failed')):
                with self.subTest(code=code):
                    error.return_value = code
                    log = Mock()
                    self.assertFalse(agent_server._relaunch_elevated('project', log))
                    ok, msg = launcher._launch_via_host_uac(42, 'project')
                    self.assertFalse(ok)
                    for detail in (msg, log.call_args.args[0]):
                        self.assertIn(expected, detail)
                        self.assertIn(f'error {code}', detail)
                        self.assertEqual(code == 1223, 'cancelled' in detail)

    def test_uac_helper_only_confirms_scheduling_after_a_successful_exit(self):
        from ok.child_session import launcher

        def execute(info):
            info._obj.hProcess = 10
            return True

        with patch.object(launcher, '_kernel32') as kernel, patch('ctypes.WinDLL') as shell:
            shell.return_value.ShellExecuteExW.side_effect = execute
            api = kernel.return_value
            for wait, readable, success, message in ((0x102, True, False, 'timed out'),
                                                      (0xFFFFFFFF, True, False, 'waiting'),
                                                      (0, False, False, 'GetExitCodeProcess'),
                                                      (0, True, True, 'scheduled')):
                with self.subTest(wait=wait, readable=readable):
                    api.reset_mock()
                    api.WaitForSingleObject.return_value = wait
                    api.GetExitCodeProcess.return_value = readable
                    ok, msg = launcher._launch_via_host_uac(42, 'project')
                    self.assertIs(success, ok)
                    self.assertIn(message, msg)
                    if wait:
                        api.GetExitCodeProcess.assert_not_called()
                    api.CloseHandle.assert_called_once_with(10)

    def test_system_helper_reports_failure_if_no_elevated_process_is_created(self):
        from ok.child_session import agent, launcher
        with patch.object(agent, '_bootstrap'), patch.object(agent, '_boot_log') as log, \
                patch.object(agent, '_use_physical_pixels'), patch.object(agent, 'time') as clock, \
                patch.object(launcher, 'launch_in_session', return_value=(False, 0, 'not elevated')) as launch:
            clock.monotonic.side_effect = [0, 0, 13]
            self.assertEqual(1, agent.main(['--project', 'project', '--launch-in-session', '42']))
        launch.assert_called_once()
        self.assertTrue(launch.call_args.kwargs['elevate'])
        self.assertIn('--elevated', launch.call_args.args[2])
        self.assertIn('not elevated', log.call_args.args[0])

    def test_build_system_task_xml_uses_system_principal_and_escapes(self):
        from ok.child_session import launcher
        xml = launcher._build_system_task_xml(
            r'C:\Python\pythonw.exe',
            r'"E:\proj\agent.py" --launch-in-session 5 --project "E:\a&b"',
            r'E:\a&b',
        )
        self.assertIn('<UserId>S-1-5-18</UserId>', xml)
        self.assertIn('<RunLevel>HighestAvailable</RunLevel>', xml)
        self.assertIn('E:\\a&amp;b', xml)

    def test_launch_agent_in_session_routes_by_elevation(self):
        from ok.child_session import launcher
        with patch.object(launcher, 'launch_in_session', return_value=(True, 123, 'direct ok')), \
                patch.object(launcher, 'launch_via_system_task') as sys_task, \
                patch.object(launcher, '_launch_via_host_uac') as host_uac:
            ok, msg = launcher.launch_agent_in_session(5, r'E:\proj', elevate=True)
        self.assertTrue(ok)
        self.assertEqual('direct ok', msg)
        sys_task.assert_not_called()
        host_uac.assert_not_called()

        with patch.object(launcher, 'launch_in_session', return_value=(False, 0, 'denied')), \
                patch('ok.child_session.win_api.is_elevated', return_value=True), \
                patch.object(launcher, 'launch_via_system_task', return_value=(True, 'sys ok')) as sys_task, \
                patch.object(launcher, '_launch_via_host_uac') as host_uac:
            ok, msg = launcher.launch_agent_in_session(5, r'E:\proj', elevate=True)
        self.assertTrue(ok)
        self.assertEqual('sys ok', msg)
        sys_task.assert_called_once_with(5, r'E:\proj', elevate=True)
        host_uac.assert_not_called()

        with patch.object(launcher, 'launch_in_session', return_value=(False, 0, 'denied')), \
                patch('ok.child_session.win_api.is_elevated', return_value=False), \
                patch.object(launcher, '_launch_via_host_uac', return_value=(True, 'uac ok')) as host_uac:
            ok, msg = launcher.launch_agent_in_session(5, r'E:\proj', elevate=False)
        self.assertTrue(ok)
        self.assertEqual('uac ok', msg)
        host_uac.assert_called_once_with(5, r'E:\proj', elevate=False)

    def test_launch_skips_service_account_tokens(self):
        import win32api
        import win32con
        import win32security
        from ok.child_session import launcher
        handle = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        self.addCleanup(handle.Close)
        token = launcher.wintypes.HANDLE(int(handle))
        self.assertRegex(launcher._token_user_sid(token), r'^S-1-')

        with patch.object(launcher, '_advapi32') as advapi, patch.object(launcher, '_kernel32'), \
                patch.object(launcher, '_create_process_as_user', return_value=(True, 7, 'started')) as create:
            advapi.return_value.DuplicateTokenEx.return_value = True
            for sid in ('S-1-5-18', 'S-1-5-19', 'S-1-5-20'):
                with self.subTest(sid=sid), patch.object(launcher, '_token_user_sid', return_value=sid):
                    ok, pid, msg = launcher._launch_from_token(token, 5, 'agent', 'C:\\', elevate=False)
                    self.assertEqual((False, 0), (ok, pid))
                    self.assertIn(sid, msg)
            with patch.object(launcher, '_token_user_sid', side_effect=OSError('denied')):
                self.assertFalse(launcher._launch_from_token(token, 5, 'agent', 'C:\\', elevate=False)[0])
            create.assert_not_called()
            with patch.object(launcher, '_token_user_sid', return_value='S-1-5-21-1-2-3-1001'):
                self.assertTrue(launcher._launch_from_token(token, 5, 'agent', 'C:\\', elevate=False)[0])
            create.assert_called_once()

    def test_credentials_load_for_connect_falls_back_to_termsrv(self):
        from ok.child_session import credentials

        def fake_read(target, allow_blank=False):
            return ('LOCAL\\alice', 'pw') if target == 'TERMSRV/localhost' else None

        with patch.object(credentials, '_read_target', side_effect=fake_read), \
                patch.object(credentials, '_read_fallback', return_value=None):
            self.assertEqual(('LOCAL\\alice', 'pw'), credentials.load_for_connect())

    def test_agent_measures_windows_in_physical_pixels(self):
        import subprocess
        import sys
        import tempfile
        script = (
            "import ctypes, sys\n"
            "from unittest.mock import patch\n"
            "from ok.child_session import agent\n"
            "def run(*args, **kwargs):\n"
            "    value = ctypes.c_int(-1)\n"
            "    ctypes.windll.shcore.GetProcessDpiAwareness(None, ctypes.byref(value))\n"
            "    return 40 + value.value\n"
            "with patch.object(agent, '_boot_log'), patch('ok.child_session.agent_server.run', run):\n"
            "    sys.exit(agent.main(['--project', sys.argv[1]]))\n")
        root = os.path.dirname(os.path.dirname(os.path.abspath(host.__file__)))
        env = {**os.environ, 'PYTHONPATH': os.path.dirname(root)}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            done = subprocess.run([sys.executable, '-c', script, folder], env=env, capture_output=True, timeout=60,
                                  creationflags=0x08000000)
        # 40 + PROCESS_PER_MONITOR_DPI_AWARE
        self.assertEqual(42, done.returncode, done.stderr.decode('utf-8', 'replace')[-1500:])

    def test_agent_cli_launch_helper_mode(self):
        from ok.child_session import agent
        with patch('ok.child_session.agent._boot_log'), \
                patch('ok.child_session.agent._bootstrap'), \
                patch('ok.child_session.launcher.launch_via_system_task', return_value=(True, 'ok')) as run_sys:
            rc = agent.main(['--project', r'E:\proj', '--launch-helper', '9', '--no-elevate'])
        self.assertEqual(0, rc)
        run_sys.assert_called_once_with(9, os.path.abspath(r'E:\proj'), elevate=False)


class TestSessionState(unittest.TestCase):
    def test_session_state_queries_wts_connect_state(self):
        import win32ts
        from ok.child_session import win_api

        state = win32ts.WTSDisconnected.to_bytes(4, 'little')
        with patch.object(win_api, '_session_info', return_value=state) as query:
            self.assertEqual('Disconnected', win_api.session_state(16))
        query.assert_called_once_with(16, win32ts.WTSConnectState)


class TestBlankPasswordPolicy(unittest.TestCase):
    def check(self, value=None, value_type=None, missing=False):
        import winreg
        from ok.child_session import win_api
        key = Mock()
        key.__enter__ = Mock(return_value=key)
        key.__exit__ = Mock(return_value=False)
        query = Mock(side_effect=FileNotFoundError) if missing else Mock(return_value=(value, value_type))
        with patch('winreg.OpenKey', return_value=key), patch('winreg.QueryValueEx', query):
            return win_api.blank_password_remote_logon_blocked()

    def test_missing_value_blocks_like_windows(self):
        self.assertTrue(self.check(missing=True))

    def test_policy_on_and_off(self):
        import winreg
        self.assertTrue(self.check(1, winreg.REG_DWORD))
        self.assertFalse(self.check(0, winreg.REG_DWORD))
        self.assertTrue(self.check('0', winreg.REG_SZ))


class TestTermServiceRestart(unittest.TestCase):
    def test_restart_means_a_new_or_stopped_service_process(self):
        from ok.child_session.win_api import is_termservice_restart
        self.assertTrue(is_termservice_restart(100, 200))
        self.assertTrue(is_termservice_restart(100, 0))
        self.assertFalse(is_termservice_restart(100, 100))
        self.assertFalse(is_termservice_restart(100, None))  # unreadable now: not a known restart
        self.assertFalse(is_termservice_restart(None, 200))  # never connected
        self.assertFalse(is_termservice_restart(0, 200))


class TestCredentialFallback(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.folder = tempfile.mkdtemp()
        self.store = {}
        patches = [
            patch('ok.child_session.protocol.state_dir', return_value=self.folder),
            patch('win32cred.CredRead', self.cred_read),
            patch('win32cred.CredDelete', self.cred_delete),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: __import__('shutil').rmtree(self.folder, ignore_errors=True))

    def cred_read(self, target, cred_type):
        import win32cred
        if cred_type != win32cred.CRED_TYPE_GENERIC or target not in self.store:
            raise Exception('not found')
        user, password = self.store[target]
        return {'UserName': user, 'CredentialBlob': password.encode('utf-16-le')}

    def cred_write(self, cred, flags):
        self.store[cred['TargetName']] = (cred['UserName'], cred['CredentialBlob'])

    def cred_delete(self, target, cred_type, flags):
        if self.store.pop(target, None) is None:
            raise Exception('not found')

    def test_saved_in_a_dpapi_file_when_credential_manager_refuses(self):
        from ok.child_session import credentials
        with patch('win32cred.CredWrite', side_effect=Exception(1312, 'CredWrite', 'no logon session')):
            credentials.save('PC\\user', 'secret')
        path = credentials.fallback_path()
        with open(path, 'rb') as f:
            self.assertNotIn(b'secret', f.read())
        self.assertEqual(('PC\\user', 'secret'), credentials.load())
        self.assertEqual(('PC\\user', 'secret'), credentials.load_for_connect())
        self.assertTrue(credentials.forget())
        self.assertIsNone(credentials.load())
        self.assertFalse(os.path.exists(path))

    def test_credential_manager_save_drops_an_old_fallback_file(self):
        from ok.child_session import credentials
        with patch('win32cred.CredWrite', side_effect=Exception('refused')):
            credentials.save('PC\\user', 'old')
        with patch('win32cred.CredWrite', self.cred_write):
            credentials.save('PC\\user', 'new')
        self.assertFalse(os.path.exists(credentials.fallback_path()))
        self.assertEqual(('PC\\user', 'new'), credentials.load())

    def test_only_our_own_entry_may_hold_a_blank_password(self):
        from ok.child_session import credentials
        self.store['TERMSRV/localhost'] = ('PC\\user', '')
        self.assertIsNone(credentials.load_for_connect())
        self.store[credentials.CRED_TARGET] = ('PC\\user', '')
        self.assertEqual(('PC\\user', ''), credentials.load_for_connect())


class TestSignOutChildSession(unittest.TestCase):
    def test_remote_desktop_service_signs_out_first(self):
        client = Mock()
        with patch('ok.child_session.win_api.child_session_id', return_value=16), \
                patch('ok.child_session.win_api.logoff', return_value=True) as logoff:
            self.assertTrue(host.sign_out_child_session(client))
        logoff.assert_called_once_with(16, wait=False)
        client.try_call.assert_not_called()

    def test_agent_signs_out_while_the_service_is_down(self):
        client = Mock(verified_session=16)
        client.try_call.return_value = {'ok': True}
        with patch('ok.child_session.win_api.child_session_id', return_value=None), \
                patch('ok.child_session.win_api.logoff') as logoff:
            self.assertTrue(host.sign_out_child_session(client))
        logoff.assert_not_called()
        client.try_call.assert_called_once_with('sign_out', expected_session=16)

    def test_reports_failure_when_neither_can_sign_out(self):
        client = Mock()
        client.try_call.return_value = None
        with patch('ok.child_session.win_api.child_session_id', return_value=16), \
                patch('ok.child_session.win_api.logoff', return_value=False):
            self.assertFalse(host.sign_out_child_session(client))

    def test_sign_out_requires_an_explicit_acknowledgement(self):
        client = Mock()
        with patch('ok.child_session.win_api.child_session_id', return_value=None):
            for reply in ({}, {'ok': False}, {'ok': 1}, {'ok': True, 'unknown': True}):
                with self.subTest(reply=reply):
                    client.try_call.return_value = reply
                    self.assertFalse(host.sign_out_child_session(client))


class TestChildSessionTabRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def make_tab(self):
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QApplication
        from ok.ui.qt.child_session.child_session_tab import ChildSessionTab
        dm = Mock()
        dm.get_preferred_device.return_value = None
        dm.child_session_client.return_value.probe.return_value = None
        dm.executor = None
        folder = self.enterContext(tempfile.TemporaryDirectory())
        patches = [patch.object(protocol, 'state_dir', return_value=folder),
                   patch.object(protocol, 'wait_for_publication'),
                   patch('ok.child_session.host.settings', return_value={}),
                   patch('ok.child_session.host.sync_agent_config'),
                   patch('ok.child_session.host.remove_autostart', return_value=True),
                   patch('ok.child_session.win_api.is_enabled', return_value=True),
                   patch('ok.ui.qt.child_session.child_session_tab._ensure_own_audio_muted'),
                   patch('ok.ui.qt.child_session.child_session_tab.ChildSessionTab.refresh'),
                   patch('ok.ui.qt.child_session.child_session_tab.show_toast')]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        tab = ChildSessionTab({'child_session': {'resolution': (1920, 1080)}, 'windows': {'exe': 'g.exe'}}, dm)

        def cleanup():
            tab.dispose()
            tab.deleteLater()
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.addCleanup(cleanup)
        return tab

    @patch('ok.ui.qt.child_session.child_session_tab.ChildSessionTab._start_agent_launcher', Mock())
    def test_service_crash_waits_for_the_service_and_reconnects(self):
        tab = self.make_tab()
        tab.view.is_connected = True
        with patch('ok.child_session.win_api.termservice_pid', return_value=100):
            tab._on_login_complete()
        with patch('ok.child_session.win_api.termservice_pid', return_value=0):
            tab._on_disconnected(2308)
        self.assertTrue(tab.reconnect_timer.isActive())
        with patch('ok.child_session.win_api.termservice_pid', return_value=0), \
                patch.object(tab, 'start_session') as start:
            tab._poll_reconnect()
            start.assert_not_called()
        self.assertTrue(tab.reconnect_timer.isActive())
        with patch('ok.child_session.win_api.termservice_pid', return_value=200), \
                patch.object(tab, 'start_session') as start:
            tab._poll_reconnect()
            start.assert_called_once_with()
        self.assertFalse(tab.reconnect_timer.isActive())

    def start_pending_session(self):
        from ok.child_session import host
        tab = self.make_tab()
        tab.window = lambda: object()
        with patch('ok.child_session.credentials.load_for_connect', return_value=None), \
                patch('ok.child_session.host.install_autostart') as install, \
                patch('ok.child_session.host.StartupAppsLogonGuard'), \
                patch.object(tab.view, 'connect_session') as connect:
            tab.start_session()
            install.assert_called_once_with(tab.project)
            connect.assert_called_once()
            host.remove_autostart.assert_not_called()
        return tab

    def test_host_snapshots_previous_instance_before_requesting_launch(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        path = protocol.agent_file(tab.project)
        state = dict(session=42, elevated=True, instance='old')
        protocol.write_json(path, state)

        def launch(*args, **kwargs):
            protocol.write_json(path, dict(state, instance='new'))
            return True, 'started'

        with patch('ok.child_session.win_api.child_session_id', return_value=42), \
                patch('ok.child_session.launcher.launch_agent_in_session', side_effect=launch):
            tab._launch_agent_worker(tab._launch_generation, True)
        protocol.wait_for_publication.assert_called_once()
        self.assertEqual('old', protocol.wait_for_publication.call_args.kwargs['previous_instance'])

    def test_agent_response_cleans_up_shortcut_after_direct_launch_or_fallback(self):
        from ok.ui.qt.child_session import child_session_tab
        for success in (True, False):
            with self.subTest(direct_launch=success):
                tab = self.start_pending_session()
                tab.view.is_connected = True
                result = (success, 'started' if success else 'launch denied')
                with patch('ok.child_session.win_api.child_session_id', return_value=42), \
                        patch('ok.child_session.launcher.launch_agent_in_session', return_value=result) as launch:
                    tab._launch_agent_worker(tab._launch_generation, True)
                launch.assert_called_once()
                tab._apply_status({'generation': tab._launch_generation - 1, 'session': 42,
                                   'agent': {'session': 42, 'elevated': True}})
                tab._apply_status({'enabled': True, 'session': 42, 'agent': None})
                if not success:
                    self.assertEqual('launch denied', tab._agent_launch_error)
                    self.assertEqual(child_session_tab._tr('Not started'), tab.state_pill.text())
                child_session_tab.host.remove_autostart.assert_not_called()
                tab._apply_status({'enabled': True, 'session': 42, 'agent': {'session': 42, 'elevated': True}})
                self.assertEqual(child_session_tab._tr('Running'), tab.state_pill.text())
                self.assertIsNone(tab._agent_launch_error)
                child_session_tab.host.remove_autostart.assert_called_once_with(tab.project)
                tab._on_disconnected(1)
                child_session_tab.host.remove_autostart.assert_called_once_with(tab.project)

    def test_interrupted_sign_in_expires_and_rejects_late_login(self):
        tab = self.start_pending_session()
        guard = tab._startup_guard
        with patch.object(tab.view, 'disconnect_session') as disconnect, \
                patch.object(tab, '_start_agent_launcher') as launch:
            tab.agent_timeout.timeout.emit()
            disconnect.assert_called_once()
            tab._on_login_complete()
            launch.assert_not_called()
        host.remove_autostart.assert_called_once_with(tab.project)
        guard.restore.assert_called_once()
        self.assertFalse(tab._starting)

    def test_task_retries_after_timeout_once_and_ignores_stale_status(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        previous = tab._launch_generation
        tab._launcher_generation = previous
        tab._on_agent_timeout()
        with patch('threading.Thread') as worker:
            tab._on_start_requested()
            tab._on_start_requested()
            worker.return_value.start.assert_called_once()
        tab._apply_status({'generation': previous, 'session': 42, 'agent': {'session': 42, 'elevated': True}})
        self.assertFalse(tab._agent_ready)
        self.assertTrue(tab.agent_timeout.isActive())
        self.assertIsNone(tab._agent_launch_error)

    def test_task_recovers_lost_agent_without_reconnecting_or_launching_while_stopping(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        tab._apply_status({'session': 42, 'agent': {'session': 42, 'elevated': True}})
        self.assertTrue(tab._agent_ready)
        with patch('threading.Thread') as worker, patch.object(tab, 'start_session') as reconnect:
            tab._stopping = True
            tab._on_start_requested()
            worker.assert_not_called()
            tab._stopping = False
            tab._on_start_requested()
            worker.return_value.start.assert_called_once()
            reconnect.assert_not_called()
        self.assertFalse(tab._agent_ready)

    def test_existing_admin_agent_skips_direct_launch(self):
        tab = self.start_pending_session()
        tab.device_manager.child_session_client().probe.return_value = {
            'ok': True, 'session': 42, 'elevated': True}
        with patch('ok.child_session.win_api.child_session_id', return_value=42), \
                patch('ok.child_session.launcher.launch_agent_in_session') as launch:
            tab._launch_agent_worker(tab._launch_generation, True)
            launch.assert_not_called()
        self.assertIsNone(tab._agent_launch_error)

    def test_only_verified_ordinary_agents_require_manual_retry(self):
        from ok.ui.qt.child_session.child_session_tab import _tr
        message = _tr('Administrator rights are required. Close the old agent when idle and retry.')
        for info, manual in ((dict(ok=True, version=1, session=42, elevated=False), True),
                             (dict(error=protocol.ADMIN_REQUIRED, session=42, elevated=False), True),
                             (dict(error='wrong session', session=41, elevated=False), False)):
            with self.subTest(info=info), patch('ok.child_session.win_api.child_session_id', return_value=42), \
                    patch('ok.child_session.launcher.launch_agent_in_session') as launch:
                tab = self.start_pending_session()
                tab.view.is_connected = True
                client = tab.device_manager.child_session_client()
                client.probe.return_value = info
                tab._launch_agent_worker(tab._launch_generation, True)
                self.assertEqual(message if manual else info['error'], tab._agent_launch_error)
                self.assertFalse(tab._agent_ready)
                launch.assert_not_called()
                client.call.assert_not_called()
                client.try_call.assert_not_called()

    def test_ordinary_response_keeps_waiting_for_delayed_admin(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        tab._apply_status({'session': 42, 'agent': {'session': 42, 'elevated': False}})
        self.assertFalse(tab._agent_ready)
        self.assertTrue(tab.agent_timeout.isActive())
        host.remove_autostart.assert_not_called()
        tab._apply_status({'session': 42, 'agent': {'session': 42, 'elevated': True}})
        self.assertTrue(tab._agent_ready)
        self.assertFalse(tab.agent_timeout.isActive())
        host.remove_autostart.assert_called_once_with(tab.project)

    def test_status_from_other_project_or_replaced_connection_cannot_finish_start(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        client = tab.device_manager.child_session_client()
        client.connection_id = object()
        current = {'session': 42, 'elevated': True, 'agent_pid': 7, 'project': protocol.project_key(tab.project),
                   '_connection': client.connection_id}
        for info in (dict(current, project=protocol.project_key('other')), dict(current, _connection=object()),
                     dict(current, agent_pid=False), dict(current, ok=False), dict(current, error='invalid')):
            with self.subTest(info=info):
                tab._apply_status({'session': 42, 'agent': info})
                self.assertFalse(tab._agent_ready)
                self.assertTrue(tab.agent_timeout.isActive())
                host.remove_autostart.assert_not_called()
        tab._apply_status({'session': 42, 'agent': current})
        self.assertTrue(tab._agent_ready)

    def test_queued_status_only_accepts_the_current_connection(self):
        import threading
        tab = self.start_pending_session()
        tab.view.is_connected = True
        client = tab.device_manager.child_session_client()
        with patch('ok.child_session.credentials.load', return_value=None), \
                patch('ok.child_session.win_api.child_session_id', return_value=42), \
                patch('ok.child_session.win_api.session_state', return_value='Active'):
            for replaced in (True, False):
                client.connection_id = object()
                client.probe.return_value = {'session': 42, 'elevated': True, '_connection': client.connection_id}
                worker = threading.Thread(target=tab._collect_status, args=(tab._launch_generation,))
                worker.start()
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive())
                self.assertFalse(tab._agent_ready)
                if replaced:
                    client.connection_id = object()
                self.app.processEvents()
                self.assertEqual(not replaced, tab._agent_ready)
                self.assertEqual(replaced, tab.agent_timeout.isActive())
        host.remove_autostart.assert_called_once_with(tab.project)

    def test_admin_setting_explains_possible_uac_prompts(self):
        from ok.ui.qt.child_session.child_session_tab import _tr
        from ok.ui.qt.kit.cards import SettingRow

        tab = self.make_tab()
        row = next(row for row in tab.findChildren(SettingRow) if row.control is tab.elevate_switch)
        self.assertEqual(row.description_label.text(), _tr(
            'Needed when the game runs as admin. Windows may show a UAC prompt on the host or in the child session.'))

    def test_permission_change_does_not_disconnect_a_running_task(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        tab.settings['elevate'] = False
        tab.device_manager.executor = Mock(current_task=object())
        generation = tab._launch_generation
        with patch('threading.Thread') as worker:
            tab._set_setting('elevate', True)
            worker.assert_not_called()
        self.assertFalse(tab.settings['elevate'])
        self.assertFalse(tab.elevate_switch.isChecked())
        self.assertEqual(generation, tab._launch_generation)

    def test_permission_change_invalidates_status_and_pending_worker(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        tab.settings['elevate'] = False
        previous = tab._launch_generation
        status = {'generation': previous, 'session': 42, 'agent': {'session': 42, 'elevated': False}}
        tab._apply_status(status)
        self.assertTrue(tab._agent_ready)
        with patch('threading.Thread') as worker:
            tab._set_setting('elevate', True)
            worker.return_value.start.assert_called_once()
        tab._apply_status(status)
        tab._on_agent_launch_failed(previous, 'stale failure')
        self.assertFalse(tab._agent_ready)
        self.assertTrue(tab.agent_timeout.isActive())
        self.assertIsNone(tab._agent_launch_error)

    def test_late_status_cannot_disconnect_the_new_agent(self):
        tab = self.make_tab()
        tab.view.is_connected = True
        client = tab.device_manager.child_session_client()
        client.connection_id = object()
        old = dict(session=42, agent=dict(session=42, elevated=True, _connection=client.connection_id))
        tab._apply_status(old)
        client.connection_id = object()
        current = dict(session=42, agent=dict(session=42, elevated=True, _connection=client.connection_id))
        tab._apply_status(current)
        tab._apply_status(old)
        self.assertTrue(tab._agent_ready)
        self.assertIs(tab._status['agent']['_connection'], client.connection_id)
        tab.device_manager.invalidate_child_session.assert_called_once_with(keep_connection=True)

    def test_connected_retry_rewrites_failed_config_before_launch(self):
        tab = self.make_tab()
        tab.view.is_connected = True
        with patch.object(host, 'sync_agent_config', side_effect=[OSError('write failed'), None]) as sync, \
                patch.object(tab, '_start_agent_launcher') as launch:
            tab._set_setting('elevate', True)
            generation = tab._launch_generation
            self.assertEqual('write failed', tab._agent_launch_error)
            launch.assert_not_called()
            tab._on_start_requested()
            self.assertEqual(2, sync.call_count)
            launch.assert_called_once_with()
            tab._on_agent_launch_failed(tab._launch_generation, 'new failure')
            tab._apply_status(dict(generation=generation, session=42, agent=dict(session=42, elevated=True)))
            self.assertEqual('new failure', tab._agent_launch_error)

    def test_disconnect_invalidates_client_and_window(self):
        from ok.device.capture_methods.child_session import ChildSessionCaptureMethod, ChildSessionWindow

        tab = self.make_tab()
        manager = DeviceManager.__new__(DeviceManager)
        manager.executor = None
        client = manager._child_session_client = Mock()
        event = ExitEvent()
        window = ChildSessionWindow(client, event)
        manager.capture_method = ChildSessionCaptureMethod(client, window, event)
        client.call.side_effect = [dict(width=100), dict(width=200)]
        client.window_info_with_connection.side_effect = lambda: FakeClient.window_info_with_connection(client)
        self.assertEqual(window.width, 100)
        tab.device_manager = manager
        tab.view.is_connected = False
        tab._on_disconnected(1)
        self.assertFalse(tab._agent_ready)
        client.invalidate_connection.assert_called_once_with()
        self.assertEqual(window.width, 200)

    def test_timeout_during_ping_prevents_dispatch_and_discards_stale_success(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        previous = tab._launch_generation
        tab.device_manager.child_session_client().probe.side_effect = tab._on_agent_timeout
        with patch('ok.child_session.win_api.child_session_id', return_value=42), \
                patch('ok.child_session.launcher.launch_agent_in_session') as launch:
            tab._launch_agent_worker(previous, True)
            launch.assert_not_called()
        tab._apply_status({'generation': previous, 'session': 42, 'agent': {'session': 42, 'elevated': True}})
        self.assertFalse(tab._agent_ready)
        self.assertIsNotNone(tab._agent_launch_error)
        host.remove_autostart.assert_called_once_with(tab.project)

    def test_worker_refuses_session_switch_during_probe(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        with patch('ok.child_session.win_api.child_session_id', side_effect=[42, 43]), \
                patch('ok.child_session.launcher.launch_agent_in_session') as launch:
            tab._launch_agent_worker(tab._launch_generation, True)
            launch.assert_not_called()
        self.assertIsNotNone(tab._agent_launch_error)
        self.assertFalse(tab._agent_ready)

    def test_dispose_cleans_up_pending_start_and_ignores_late_signals(self):
        tab = self.start_pending_session()
        generation = tab._launch_generation
        guard = tab._startup_guard
        tab.dispose()
        tab.device_manager.invalidate_child_session.reset_mock()
        tab._on_disconnected(1)
        tab.device_manager.invalidate_child_session.assert_not_called()
        tab._apply_status({'generation': generation, 'session': 42, 'agent': {'session': 42, 'elevated': True}})
        tab._on_agent_launch_failed(generation, 'late failure')
        tab._on_agent_timeout()
        guard.restore.assert_called_once()
        host.remove_autostart.assert_called_once_with(tab.project)
        self.assertFalse(tab.agent_timeout.isActive())
        self.assertFalse(tab._agent_ready)
        self.assertIsNone(tab._agent_launch_error)

    def test_lost_agent_and_disconnect_revoke_ready_state(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        status = {'session': 42, 'agent': {'session': 42, 'elevated': True}}
        tab._apply_status(status)
        previous = tab._launch_generation
        tab._apply_status({'session': 42, 'agent': None})
        tab._on_agent_launch_failed(previous, 'stale failure')
        self.assertFalse(tab._agent_ready)
        self.assertIsNone(tab._agent_launch_error)
        self.assertTrue(tab.agent_timeout.isActive())
        tab._apply_status(status)
        self.assertTrue(tab._agent_ready)
        self.assertFalse(tab.agent_timeout.isActive())
        tab._apply_status({'session': 42, 'agent': None})
        self.assertTrue(tab.agent_timeout.isActive())
        tab.view.is_connected = False
        tab._on_disconnected(1)
        self.assertFalse(tab.agent_timeout.isActive())
        tab._apply_status(status)
        self.assertFalse(tab._agent_ready)

    def test_agent_loss_times_out_once_without_restarting_on_each_poll(self):
        from ok.ui.qt.child_session.child_session_tab import STATE_NOT_STARTED, _tr

        tab = self.start_pending_session()
        tab.view.is_connected = True
        ready = dict(session=42, agent=dict(session=42, elevated=True))
        lost = dict(session=42, agent=None)
        tab._apply_status(ready)
        failed = Mock()
        tab.agent_launch_failed.connect(failed)
        with patch.object(tab, '_start_agent_launcher') as launch:
            tab._apply_status(lost)
            self.assertTrue(tab.agent_timeout.isActive())
            timer_id = tab.agent_timeout.timerId()
            tab._apply_status(lost)
            self.assertEqual(timer_id, tab.agent_timeout.timerId())
            tab.agent_timeout.timeout.emit()
            tab._apply_status(lost)
            launch.assert_not_called()
        failed.assert_called_once()
        self.assertTrue(tab._agent_launch_error)
        self.assertEqual(_tr(STATE_NOT_STARTED), tab.state_pill.text())
        self.assertFalse(tab.agent_timeout.isActive())
        self.assertTrue(tab.view.is_connected)
        tab._apply_status(ready)
        self.assertTrue(tab._agent_ready)
        self.assertIsNone(tab._agent_launch_error)

    def test_task_can_retry_immediately_during_agent_loss_timeout(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        tab._launcher_generation = tab._launch_generation
        tab._apply_status(dict(session=42, agent=dict(session=42, elevated=True)))
        tab._apply_status(dict(session=42, agent=None))
        self.assertTrue(tab.agent_timeout.isActive())
        with patch('threading.Thread') as worker:
            tab._on_start_requested()
            tab._on_start_requested()
            worker.return_value.start.assert_called_once()

    def test_invalid_agent_status_cannot_clear_launch_error(self):
        for info in ({'session': 41, 'elevated': True}, {'session': 42},
                     {'session': 42, 'elevated': 'false'}, {'session': 42, 'elevated': False}):
            with self.subTest(info=info):
                tab = self.start_pending_session()
                tab.view.is_connected = True
                tab._on_agent_launch_failed(tab._launch_generation, 'launch denied')
                tab._apply_status({'session': 42, 'agent': info})
                self.assertEqual('launch denied', tab._agent_launch_error)
                self.assertFalse(tab._agent_ready)

    def test_elevation_disabled_accepts_either_privilege(self):
        for elevated in (False, True):
            with self.subTest(elevated=elevated):
                tab = self.start_pending_session()
                tab.settings['elevate'] = False
                tab.view.is_connected = True
                tab._apply_status({'session': 42, 'agent': {'session': 42, 'elevated': elevated}})
                self.assertTrue(tab._agent_ready)
                host.remove_autostart.assert_called_once_with(tab.project)

    def test_unresponsive_agent_expires_shortcut_and_late_response_recovers(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        failed = Mock()
        tab.agent_launch_failed.connect(failed)
        with patch('ok.child_session.win_api.child_session_id', return_value=42), \
                patch('ok.child_session.launcher.launch_agent_in_session', return_value=(True, 'spawned')):
            tab._launch_agent_worker(tab._launch_generation, True)
        self.assertTrue(tab.agent_timeout.isActive())
        tab.agent_timeout.timeout.emit()
        failed.assert_called_once()
        host.remove_autostart.assert_called_once_with(tab.project)
        tab._apply_status({'session': 42, 'agent': {'session': 42, 'elevated': True}})
        tab._on_agent_launch_failed(tab._launch_generation, 'late error')
        self.assertIsNone(tab._agent_launch_error)
        self.assertFalse(tab.agent_timeout.isActive())
        failed.assert_called_once()

    def test_denial_and_missing_fallback_clean_up_once(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        failed = Mock()
        tab.agent_launch_failed.connect(failed)
        with patch('ok.child_session.win_api.child_session_id', return_value=42), \
                patch('ok.child_session.launcher.launch_agent_in_session', return_value=(False, 'denied')):
            tab._launch_agent_worker(tab._launch_generation, True)
        host.remove_autostart.assert_not_called()
        tab.agent_timeout.timeout.emit()
        failed.assert_called_once_with('denied')
        host.remove_autostart.assert_called_once_with(tab.project)

    def test_disconnect_during_startup_checks_prevents_launch(self):
        for step in ('probe', 'published_instance'):
            with self.subTest(step=step), patch('ok.child_session.win_api.child_session_id', return_value=42), \
                    patch('ok.child_session.launcher.launch_agent_in_session') as launch:
                tab = self.start_pending_session()
                target = protocol if step == 'published_instance' else tab.device_manager.child_session_client()
                with patch.object(target, step, side_effect=lambda *args: tab._on_disconnected(1)):
                    tab._launch_agent_worker(tab._launch_generation, True)
                launch.assert_not_called()

    def test_reconnect_can_launch_while_previous_worker_is_still_pending(self):
        tab = self.start_pending_session()
        with patch('ok.ui.qt.child_session.child_session_tab.threading.Thread') as worker:
            tab._on_connected()
            tab._on_disconnected(1)
            tab._on_connected()
            tab._start_agent_launcher()
        self.assertEqual(2, worker.call_count)

    def test_cleanup_retries_when_shortcut_was_locked(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        host.remove_autostart.side_effect = [False, True]
        for _ in range(3):
            tab._apply_status({'session': 42, 'agent': {'session': 42, 'elevated': True}})
        self.assertEqual(2, host.remove_autostart.call_count)

    def test_stop_requires_confirmation_when_connected_window_state_is_unknown(self):
        tab = self.start_pending_session()
        tab.view.is_connected = True
        tab.settings['elevate'] = False
        tab._apply_status(dict(session=42, agent=dict(session=42, elevated=False, exists=True)))
        with patch.object(tab, '_start_agent_launcher'):
            tab._set_setting('elevate', True)
        ordinary = dict(session=42, elevated=False, error='requires admin')
        with patch('ok.ui.qt.child_session.child_session_tab.confirm', return_value=False) as confirm, \
                patch.object(tab.view, 'disconnect_session') as disconnect, \
                patch.object(host, 'sign_out_child_session') as sign_out:
            for info in (ordinary, None, dict(session=42, elevated=True)):
                with self.subTest(info=info):
                    tab._apply_status(dict(session=42, agent=info))
                    tab.stop_session()
                    confirm.assert_called_once()
                    confirm.reset_mock()
                    disconnect.assert_not_called()
                    sign_out.assert_not_called()
                    self.assertFalse(tab._stopping)
            confirm.return_value = True
            tab.stop_session()
            disconnect.assert_called_once()
            sign_out.assert_called_once()

    def test_stop_skips_confirmation_only_for_current_no_window_report(self):
        for connection in ('current', 'replaced', 'missing'):
            with self.subTest(connection=connection):
                tab = self.start_pending_session()
                tab.view.is_connected = True
                client = tab.device_manager.child_session_client()
                info = dict(session=42, elevated=True, exists=False)
                if connection != 'missing':
                    info['_connection'] = client.connection_id
                tab._apply_status(dict(session=42, agent=info))
                if connection == 'replaced':
                    client.connection_id = object()
                with patch('ok.ui.qt.child_session.child_session_tab.confirm', return_value=False) as confirm, \
                        patch.object(tab.view, 'disconnect_session'), patch.object(host, 'sign_out_child_session') as sign_out:
                    tab.stop_session()
                    self.assertEqual(connection != 'current', confirm.called)
                    self.assertEqual(connection == 'current', sign_out.called)

    def test_stop_cleans_up_pending_shortcut_before_disconnect_callback(self):
        from ok.child_session import host
        tab = self.start_pending_session()
        with patch.object(tab.view, 'disconnect_session'), patch.object(host, 'sign_out_child_session'):
            tab.stop_session()
        host.remove_autostart.assert_called_once_with(tab.project)
        tab._on_disconnected(1)
        host.remove_autostart.assert_called_once_with(tab.project)
        with patch.object(tab, '_start_agent_launcher') as start:
            tab._on_connected()
            start.assert_not_called()

    def test_disconnect_during_sign_in_cleans_up_pending_shortcut(self):
        from ok.child_session import host
        tab = self.start_pending_session()
        generation = tab._launch_generation
        tab._on_disconnected(1)
        host.remove_autostart.assert_called_once_with(tab.project)
        tab._on_agent_launch_failed(generation, 'late failure')
        self.assertIsNone(tab._agent_launch_error)

    def test_stopped_service_is_started_after_a_while(self):
        tab = self.make_tab()
        tab._begin_reconnect()
        tab._reconnect_started -= 20
        with patch('ok.child_session.win_api.termservice_pid', return_value=0), \
                patch('ok.child_session.win_api.start_termservice', return_value=True) as start_service:
            tab._poll_reconnect()
            tab._poll_reconnect()
        start_service.assert_called_once_with()

    def test_gives_up_after_the_timeout(self):
        tab = self.make_tab()
        tab._begin_reconnect()
        tab._reconnect_deadline = 0
        with patch('ok.child_session.win_api.termservice_pid', return_value=0), \
                patch.object(tab, 'start_session') as start:
            tab._poll_reconnect()
        start.assert_not_called()
        self.assertFalse(tab.reconnect_timer.isActive())

    @patch('ok.ui.qt.child_session.child_session_tab.ChildSessionTab._start_agent_launcher', Mock())
    def test_other_disconnects_do_not_reconnect(self):
        tab = self.make_tab()
        tab.view.is_connected = True
        with patch('ok.child_session.win_api.termservice_pid', return_value=100):
            tab._on_login_complete()
            tab._on_disconnected(3)
        self.assertFalse(tab.reconnect_timer.isActive())

    @patch('ok.ui.qt.child_session.child_session_tab.ChildSessionTab._start_agent_launcher', Mock())
    def test_user_stop_does_not_reconnect(self):
        tab = self.make_tab()
        tab.view.is_connected = True
        with patch('ok.child_session.win_api.termservice_pid', return_value=100):
            tab._on_login_complete()
        tab._stopping = True
        with patch('ok.child_session.win_api.termservice_pid', return_value=0):
            tab._on_disconnected(1)
        self.assertFalse(tab.reconnect_timer.isActive())

    def test_saved_blank_password_is_dropped_while_windows_blocks_it(self):
        from ok.ui.qt.child_session import child_session_tab
        tab = self.make_tab()
        tab.window = lambda: object()
        with patch('ok.child_session.credentials.load_for_connect', return_value=('PC\\user', '')), \
                patch('ok.child_session.credentials.forget') as forget, \
                patch('ok.child_session.win_api.blank_password_remote_logon_blocked', return_value=True), \
                patch.object(tab.view, 'connect_session') as connect:
            tab.start_session()
        forget.assert_called_once_with()
        connect.assert_not_called()
        child_session_tab.show_toast.assert_called()

    def test_saved_blank_password_connects_when_windows_allows_it(self):
        tab = self.make_tab()
        tab.window = lambda: object()
        with patch('ok.child_session.credentials.load_for_connect', return_value=('PC\\user', '')), \
                patch('ok.child_session.win_api.blank_password_remote_logon_blocked', return_value=False), \
                patch('ok.child_session.host.install_autostart'), \
                patch('ok.child_session.host.StartupAppsLogonGuard'), \
                patch.object(tab.view, 'connect_session') as connect:
            tab.start_session()
        connect.assert_called_once_with(1920, 1080, 'PC\\user', '')


if __name__ == '__main__':
    unittest.main()
