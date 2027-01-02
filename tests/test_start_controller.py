import threading
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

import ok.ui.qt.StartController as start_controller_module
from ok.child_session import protocol
from ok.ui.qt.StartController import StartController
from ok.util.gpu_driver_settings import GpuDriverPostProcessing


class FakeClock:
    def __init__(self):
        self.value = 0

    def monotonic(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class FakeWindow:
    def __init__(self, sizes):
        self.sizes = iter(sizes)
        self.hwnd = 0
        self.width = 0
        self.height = 0
        self.updates = 0

    def do_update_window_size(self):
        self.width, self.height = next(self.sizes)
        self.hwnd = 1
        self.updates += 1


class TestStartController(unittest.TestCase):
    def make_controller(self):
        with patch.object(start_controller_module, 'Handler'):
            controller = StartController({}, threading.Event())
        controller.start_timeout = 20
        controller.config = {}
        controller.start_method = 'start'
        controller.window_stable_seconds = 2
        controller.STARTED_WINDOW_POLL_INTERVAL = 1
        controller.starting = False
        return controller

    def mock_windows_session(self, elevate=True):
        import ok.child_session as package
        self.enterContext(patch.object(start_controller_module, 'IS_WINDOWS', True))
        host = SimpleNamespace(settings=lambda: {'elevate': elevate}, project_dir=lambda: 'project')
        api = SimpleNamespace(child_session_id=lambda: 42)
        self.enterContext(patch.object(package, 'host', host, create=True))
        self.enterContext(patch.object(package, 'win_api', api, create=True))

    def test_child_agent_wait_covers_shortcut_fallback_and_preserves_longer_timeouts(self):
        self.mock_windows_session()
        controller = self.make_controller()
        with patch.object(start_controller_module, 'og') as og, patch.object(start_controller_module, 'communicate'):
            client = og.device_manager.child_session_client.return_value
            client.probe.return_value = None
            client.wait_until_reachable.return_value = False
            for configured, expected in ((120, 300), (400, 400)):
                controller.start_timeout = configured
                self.assertFalse(controller._start_child_session({}))
                client.wait_until_reachable.assert_called_with(expected, controller.exit_event, controller._cancelled)
            client.call.assert_not_called()

    def test_child_task_cannot_launch_through_ordinary_agent_when_admin_required(self):
        from ok.child_session.client import AgentClient
        self.mock_windows_session()
        controller = self.make_controller()
        controller._wait_until_started_window_stable = Mock(return_value=True)
        controller._wait_until_device_ready = Mock(return_value=True)
        client = AgentClient('project')
        self.addCleanup(client.close)
        info = {'session': 42, 'elevated': False}
        client.agent_info = Mock(return_value=dict(info, pid=7, port=12345, token='test'))
        client.wait_until_reachable = Mock(return_value=False)
        with patch.object(start_controller_module, 'og') as og, \
                patch.object(start_controller_module, 'communicate') as signals, \
                patch('socket.create_connection') as connect, \
                patch('ok.child_session.protocol.read_message', return_value=(dict(info, ok=True), None)):
            og.device_manager.child_session_client.return_value = client
            og.device_manager.hwnd_window = None
            og.device_manager.get_exe_path.return_value = r'C:\app.exe'
            started = controller._start_child_session({'device': 'windows'})
        writes = connect.return_value.sendall.call_args_list
        commands = [protocol.parse_message_line(call.args[0])['cmd'] for call in writes]
        self.assertNotIn('launch', commands)
        self.assertFalse(started)
        signals.child_session_connect.emit.assert_called_once()
        client.wait_until_reachable.assert_not_called()
        og.device_manager.do_refresh.assert_not_called()

    def test_child_agent_is_required_even_when_executable_launch_is_disabled(self):
        from ok.child_session import protocol
        self.mock_windows_session()
        controller = self.make_controller()
        controller.start_exe = False
        with patch.object(start_controller_module, 'og') as og, patch.object(start_controller_module, 'communicate'):
            og.executor.exclusive_owner = None
            og.device_manager.child_session_config = {'enabled': True}
            og.device_manager.uses_child_session.return_value = True
            client = og.device_manager.child_session_client.return_value
            client.probe.return_value = dict(error=protocol.ADMIN_REQUIRED, session=42, elevated=False)
            self.assertFalse(controller._do_start())
            client.wait_until_reachable.assert_not_called()
            og.executor.start.assert_not_called()

    def test_paused_and_queued_child_tasks_require_ready_agent(self):
        self.mock_windows_session()
        controller = self.make_controller()
        with patch.object(start_controller_module, 'og') as og, patch.object(start_controller_module, 'communicate'):
            og.executor.exclusive_owner = None
            og.executor.current_task = Mock()
            og.device_manager.child_session_config = {'enabled': True}
            og.device_manager.uses_child_session.return_value = True
            client = og.device_manager.child_session_client.return_value
            client.probe.return_value = dict(ok=True, session=42, elevated=False, _connection=client.connection_id)
            for paused in (True, False):
                task = Mock(enabled=paused, paused=paused)
                self.assertFalse(controller._do_start(task))
                task.unpause.assert_not_called()
                task.info_clear.assert_not_called()
            self.assertEqual(2, client.probe.call_count)
            client.wait_until_reachable.assert_not_called()
            og.executor.start.assert_not_called()

    def test_child_task_rechecks_agent_and_connection_after_wait(self):
        self.mock_windows_session()
        controller = self.make_controller()
        with patch.object(start_controller_module, 'og') as og, patch.object(start_controller_module, 'communicate'):
            client = og.device_manager.child_session_client.return_value
            client.wait_until_reachable.return_value = True
            for reply in (dict(ok=True, session=42, elevated=False, _connection=client.connection_id),
                          dict(ok=True, session=42, elevated=True), None):
                with self.subTest(reply=reply):
                    client.probe.side_effect = [None, reply]
                    self.assertFalse(controller._start_child_session({}))
                    client.wait_until_reachable.assert_called_once()
                    client.wait_until_reachable.reset_mock()
                    og.device_manager.do_refresh.assert_not_called()
                    client.call.assert_not_called()

    def test_tasks_page_blocks_resume_through_ordinary_agent(self):
        self.check_page_resume(child=True, elevated=False)

    def test_tasks_page_resumes_with_admin_agent(self):
        self.check_page_resume(child=True, elevated=True)

    def test_tasks_page_resumes_local_task_without_agent(self):
        self.check_page_resume(child=False, elevated=False)

    def check_page_resume(self, *, child, elevated):
        from ok.ui.qt.tasks import tasks_page

        self.mock_windows_session()
        controller = self.make_controller()
        controller.handler.post.side_effect = lambda callback: callback()
        with patch.object(start_controller_module, 'og') as og, patch.object(tasks_page, 'og', og), \
                patch.object(start_controller_module, 'communicate'):
            og.app.start_controller = controller
            og.executor.exclusive_owner = None
            manager = og.device_manager
            manager.child_session_config = {'enabled': True}
            client = manager.child_session_client.return_value
            manager.uses_child_session.return_value = child
            client.probe.return_value = dict(ok=True, session=42, elevated=elevated, _connection=client.connection_id)
            task = Mock(enabled=True, paused=True, first_run_alert=None)
            tasks_page.start_task(task, None)
            if child and not elevated:
                task.unpause.assert_not_called()
                tasks_page.stop_task(task)
                task.disable.assert_called_once_with()
            task.unpause.assert_called_once_with()
            if not child:
                client.probe.assert_not_called()

    def test_child_launch_rejects_disconnect_immediately_after_first_ping(self):
        from ok.child_session.client import AgentClient

        self.mock_windows_session()
        controller = self.make_controller()
        controller._wait_until_started_window_stable = Mock(return_value=True)
        controller._wait_until_device_ready = Mock(return_value=True)
        client = AgentClient('project')
        self.addCleanup(client.close)
        state = dict(session=42, pid=7, port=12345, token='test')
        client.agent_info = lambda: state.copy()

        def after_probe():
            # The UI can close the shared socket after the ping releases its lock.
            if state['pid'] == 7 and client.connection_id is not None:
                client.close()
                state.update(pid=8, port=12346)
            return False

        def reply(reader, **kwargs):
            return dict(ok=True, session=42, elevated=True, agent_pid=state['pid']), None

        controller._cancelled = after_probe
        with patch.object(start_controller_module, 'og') as og, patch.object(start_controller_module, 'communicate'), \
                patch('socket.create_connection') as connect, \
                patch('ok.child_session.protocol.read_message', side_effect=reply):
            manager = og.device_manager
            manager.child_session_client.return_value = client
            manager.hwnd_window = None
            manager.get_exe_path.return_value = 'game.exe'
            started = controller._start_child_session({'device': 'windows'})
        self.assertEqual(8, state['pid'])
        writes = connect.return_value.sendall.call_args_list
        self.assertNotIn('launch', [protocol.parse_message_line(call.args[0])['cmd'] for call in writes])
        self.assertFalse(started)

    def test_child_task_rejects_agent_replaced_during_refresh(self):
        self.mock_windows_session()
        controller = self.make_controller()
        with patch.object(start_controller_module, 'og') as og, patch.object(start_controller_module, 'communicate'):
            manager = og.device_manager
            manager.hwnd_window = None
            manager.get_exe_path.return_value = r'C:\app.exe'
            client = manager.child_session_client.return_value
            client.probe.side_effect = lambda window=False: dict(
                ok=True, session=42, elevated=True, exists=False, _connection=client.connection_id)
            manager.do_refresh.side_effect = lambda current: setattr(client, 'connection_id', object())
            self.assertFalse(controller._start_child_session({'device': 'windows'}))
            manager.do_refresh.assert_called_once()
            client.call.assert_not_called()

    def test_launch_ignores_cached_absence_after_agent_recovery(self):
        from ok.child_session.protocol import AgentError
        from ok.device.capture_methods.child_session import ChildSessionWindow

        self.mock_windows_session()
        controller = self.make_controller()
        controller._wait_until_device_ready = Mock(return_value=True)
        controller._wait_until_started_window_stable = Mock(return_value=True)
        with patch.object(start_controller_module, 'og') as og, patch.object(start_controller_module, 'communicate'):
            manager = og.device_manager
            client = manager.child_session_client.return_value
            window = manager.hwnd_window = ChildSessionWindow(client, controller.exit_event)
            client.window_info_with_connection.side_effect = AgentError('requires admin')
            client.call.return_value = {'ok': True}
            self.assertFalse(window.exists)
            manager.get_exe_path.return_value = 'game.exe'
            client.connection_id = object()
            ready = dict(ok=True, session=42, elevated=True, _connection=client.connection_id)
            client.probe.side_effect = lambda window=False: dict(ready, exists=True) if window else ready
            self.assertTrue(controller._start_child_session({'device': 'windows'}))
            client.probe.assert_any_call(window=True)
            self.assertNotIn('launch', [call.args[0] for call in client.call.call_args_list])
            manager.get_exe_path.assert_not_called()

    def test_launch_requires_explicit_window_absence_on_verified_connection(self):
        self.mock_windows_session()
        controller = self.make_controller()
        controller._wait_until_device_ready = Mock(return_value=True)
        controller._wait_until_started_window_stable = Mock(return_value=True)
        with patch.object(start_controller_module, 'og') as og, patch.object(start_controller_module, 'communicate'):
            manager = og.device_manager
            manager.hwnd_window = None
            manager.get_exe_path.return_value = 'game.exe'
            client = manager.child_session_client.return_value
            ready = dict(ok=True, session=42, elevated=True, _connection=client.connection_id)
            for report in (None, ready, dict(ready, exists=0), dict(ready, exists=False, error='unavailable'),
                           dict(ready, exists=False, _connection=object())):
                with self.subTest(report=report):
                    client.probe.side_effect = lambda window=False: report if window else ready
                    self.assertFalse(controller._start_child_session({'device': 'windows'}))
                    client.call.assert_not_called()
                    manager.get_exe_path.assert_not_called()

    def test_child_launch_uses_the_connection_verified_after_wait(self):
        self.mock_windows_session()
        controller = self.make_controller()
        controller._wait_until_started_window_stable = Mock(return_value=True)
        controller._wait_until_device_ready = Mock(return_value=True)
        with patch.object(start_controller_module, 'og') as og, patch.object(start_controller_module, 'communicate'):
            manager = og.device_manager
            manager.hwnd_window = None
            manager.get_exe_path.return_value = 'game.exe'
            client = manager.child_session_client.return_value
            client.connection_id = object()
            ready = dict(ok=True, session=42, elevated=True, _connection=client.connection_id)
            client.probe.side_effect = [None, ready, dict(ready, exists=False), ready]
            client.wait_until_reachable.return_value = True
            self.assertTrue(controller._start_child_session({'device': 'windows'}))
            client.call.assert_called_once()
            self.assertEqual(('launch',), client.call.call_args.args)
            self.assertIs(client.connection_id, client.call.call_args.kwargs['expected_connection'])

    def test_front_only_reaches_the_agent_that_reported_the_window(self):
        from ok.child_session.client import AgentClient
        from ok.device.capture_methods.child_session import ChildSessionWindow

        self.mock_windows_session()
        for replace in (False, True):
            with self.subTest(replace=replace), patch.object(start_controller_module, 'og') as og, \
                    patch.object(start_controller_module, 'communicate'), patch('socket.create_connection') as connect, \
                    patch('ok.child_session.protocol.read_message') as read:
                controller = self.make_controller()
                client = AgentClient('project')
                self.addCleanup(client.close)
                state = dict(session=42, pid=7, port=12345, token='test')
                client.agent_info = lambda: state.copy()
                read.side_effect = lambda reader, **kwargs: (dict(ok=True, session=42, elevated=True,
                                                       agent_pid=state['pid'], exists=True), None)
                manager = og.device_manager
                manager.child_session_client.return_value = client
                window = manager.hwnd_window = ChildSessionWindow(client, controller.exit_event)
                controller._wait_until_device_ready = Mock(return_value=True)
                bring_to_front = window.bring_to_front

                def dispatch(**kwargs):
                    # Replace the published agent after controller checks, before the socket write.
                    if replace:
                        state.update(pid=8, port=12346)
                    return bring_to_front(**kwargs)

                window.bring_to_front = dispatch
                started = controller._start_child_session({'device': 'windows'})
                writes = connect.return_value.sendall.call_args_list
                commands = [protocol.parse_message_line(call.args[0])['cmd'] for call in writes]
                self.assertIn('window_info', commands)
                self.assertEqual(0 if replace else 1, commands.count('front'))
                self.assertEqual(not replace, started)

    def test_cancel_while_waiting_for_device_prevents_front(self):
        self.mock_windows_session()
        controller = self.make_controller()
        with patch.object(start_controller_module, 'og') as og, patch.object(start_controller_module, 'communicate'):
            manager = og.device_manager
            manager.hwnd_window.is_child_session = True
            client = manager.child_session_client.return_value
            client.probe.return_value = dict(ok=True, session=42, elevated=True, exists=True,
                                             _connection=client.connection_id)

            def cancel(**kwargs):
                controller.cancel_start()
                return True

            controller._wait_until_device_ready = cancel
            self.assertFalse(controller._start_child_session({'device': 'windows'}))
            manager.hwnd_window.bring_to_front.assert_not_called()

    def test_child_task_accepts_ordinary_agent_only_when_allowed(self):
        self.mock_windows_session(elevate=False)
        controller = self.make_controller()
        controller._wait_until_device_ready = Mock(return_value=True)
        with patch.object(start_controller_module, 'og') as og, patch.object(start_controller_module, 'communicate'):
            client = og.device_manager.child_session_client.return_value
            client.probe.return_value = dict(ok=True, session=42, elevated=False, exists=True,
                                             _connection=client.connection_id)
            self.assertTrue(controller._start_child_session({'device': 'windows'}))
            client.wait_until_reachable.assert_not_called()
            client.call.assert_not_called()

    def test_start_marks_starting_before_background_handler_runs(self):
        controller = self.make_controller()
        controller.handler = Mock()

        controller.start()

        self.assertTrue(controller.starting)
        controller.handler.post.assert_called_once()

    def test_do_start_clears_starting_after_completion(self):
        controller = self.make_controller()
        controller._do_start = Mock(return_value=True)

        self.assertTrue(controller.do_start())

        self.assertFalse(controller.starting)

    def test_capture_refresh_timeout_closes_loading_and_reports_error(self):
        controller = self.make_controller()
        controller.start_exe = True
        controller.tr = lambda message: message
        message = 'Windows Graphics Capture is busy, please retry starting the game'
        device_manager = SimpleNamespace(do_refresh=Mock(side_effect=TimeoutError(message)))
        emit = Mock()
        fake_communicate = SimpleNamespace(starting_emulator=SimpleNamespace(emit=emit))

        with patch.object(start_controller_module, 'og', SimpleNamespace(device_manager=device_manager)), \
                patch.object(start_controller_module, 'communicate', fake_communicate):
            self.assertFalse(controller.do_start())

        self.assertFalse(controller.starting)
        self.assertEqual((False, None, controller.start_timeout), emit.call_args_list[0].args)
        self.assertEqual((True, message, 0), emit.call_args_list[-1].args)

    def test_started_window_must_be_usable_and_stable_before_continuing(self):
        controller = self.make_controller()
        window = FakeWindow([(80, 80), (120, 120), (140, 120), (140, 120), (140, 120)])
        clock = FakeClock()
        fake_og = SimpleNamespace(device_manager=SimpleNamespace(hwnd_window=window))

        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module.time, 'monotonic', clock.monotonic), \
                patch.object(start_controller_module.time, 'sleep', clock.sleep):
            self.assertTrue(controller._wait_until_started_window_stable())

        self.assertEqual(5, window.updates)

    def test_started_window_wait_does_not_restart_countdown(self):
        controller = self.make_controller()
        controller.window_stable_seconds = 1
        controller.STARTED_WINDOW_POLL_INTERVAL = 0.2
        window = FakeWindow([(120, 120)] * 6)
        clock = FakeClock()
        fake_og = SimpleNamespace(device_manager=SimpleNamespace(hwnd_window=window))
        emit = Mock()
        fake_communicate = SimpleNamespace(starting_emulator=SimpleNamespace(emit=emit))

        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module, 'communicate', fake_communicate), \
                patch.object(start_controller_module.time, 'monotonic', clock.monotonic), \
                patch.object(start_controller_module.time, 'sleep', clock.sleep):
            self.assertTrue(controller._wait_until_started_window_stable())

        emit.assert_not_called()

    def test_started_windows_wait_for_stability_before_capture_readiness(self):
        controller = self.make_controller()
        device_manager = Mock()
        device_manager.hwnd_window = None
        device_manager.uses_child_session.return_value = False
        device_manager.get_preferred_device.return_value = {
            'connected': False,
            'device': 'windows',
        }
        device_manager.get_exe_path.return_value = r'C:\game.exe'
        fake_og = SimpleNamespace(
            device_manager=device_manager,
            global_config=Mock(),
        )
        fake_og.global_config.get_config.return_value = None

        call_order = []
        controller._wait_until_started_window_stable = Mock(
            side_effect=lambda: call_order.append('stable') or True)
        controller._wait_until_device_ready = Mock(
            side_effect=lambda: call_order.append('ready') or True)
        controller.start_method = 'os.startfile'
        execute = Mock(side_effect=lambda *args, **kwargs: call_order.append('execute') or True)

        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module, 'is_admin', return_value=True), \
                patch.object(start_controller_module, 'execute', execute):
            self.assertTrue(controller.start_device())

        self.assertEqual(['execute', 'stable', 'ready'], call_order)
        execute.assert_called_once_with(r'C:\game.exe', arguments=None, start_method='os.startfile')

    def make_launch_context(self, device_type='windows', connected=False, dx11=False):
        controller = self.make_controller()
        controller._wait_until_started_window_stable = Mock(return_value=True)
        controller._wait_until_device_ready = Mock(return_value=True)
        device_manager = Mock()
        device_manager.hwnd_window = None
        device_manager.uses_child_session.return_value = False
        device_manager.get_preferred_device.return_value = {
            'connected': connected,
            'device': device_type,
        }
        device_manager.get_exe_path.return_value = r'C:\game.exe'
        fake_og = SimpleNamespace(device_manager=device_manager, global_config=Mock())
        fake_og.global_config.get_config.return_value = {'Launch with DX11': dx11}
        return controller, fake_og

    def test_concurrent_start_waits_for_slow_launch(self):
        controller, fake_og = self.make_launch_context()
        launched, joined = threading.Event(), threading.Event()
        launch = Future()
        original_result = launch.result
        launch.result = lambda timeout: joined.set() or original_result(timeout=min(timeout, 5))

        def wait_for_second_start():
            launched.set()
            return joined.wait(5)

        controller._wait_until_started_window_stable.side_effect = wait_for_second_start
        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module, 'is_admin', return_value=True), \
                patch.object(start_controller_module, 'Future', return_value=launch), \
                patch.object(start_controller_module, 'execute', return_value=True) as execute, \
                ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(controller.start_device)
            self.assertTrue(launched.wait(5))
            second = workers.submit(controller.start_device)
            self.assertTrue(first.result(timeout=6))
            self.assertTrue(second.result(timeout=6))
        execute.assert_called_once()

    def test_waiting_caller_times_out_without_replacing_the_active_launch(self):
        controller, fake_og = self.make_launch_context()
        controller.start_timeout = 0
        pending = Future()
        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module, 'is_admin', return_value=True), \
                patch.object(start_controller_module, 'execute') as execute:
            fake_og.device_manager.get_exe_path.return_value = 'game.exe'
            controller._windows_launches['game.exe'] = pending
            self.assertFalse(controller.start_device())
            self.assertIs(pending, controller._windows_launches['game.exe'])
            self.assertFalse(pending.done())
        execute.assert_not_called()

    def test_update_replaces_window_after_disconnect_then_real_exit_allows_relaunch(self):
        controller, fake_og = self.make_launch_context()
        controller.start_timeout = 120
        clock = FakeClock()
        window = Mock(hwnd=0)
        fake_og.device_manager.hwnd_window = window
        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module.time, 'monotonic', clock.monotonic), \
                patch.object(start_controller_module.time, 'sleep', clock.sleep), \
                patch.object(start_controller_module, 'is_admin', return_value=True), \
                patch.object(start_controller_module, 'execute', return_value=True) as execute:
            self.assertTrue(controller.start_device())
            clock.sleep(72)
            window.do_update_window_size.side_effect = lambda: setattr(window, 'hwnd', int(clock.value >= 78))
            self.assertTrue(controller.start_device())
            execute.assert_called_once()
            window.do_update_window_size.side_effect = None
            window.hwnd = 0
            self.assertTrue(controller.start_device())
            self.assertEqual(2, execute.call_count)

    def test_disconnected_capture_waits_for_existing_window(self):
        controller, fake_og = self.make_launch_context()
        fake_og.device_manager.hwnd_window = Mock(hwnd=123)
        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module, 'is_admin', return_value=True), \
                patch.object(start_controller_module, 'execute') as execute:
            self.assertTrue(controller.start_device())
        execute.assert_not_called()
        controller._wait_until_device_ready.assert_called_once()

    def test_disconnected_client_without_window_times_out_then_can_restart_after_exit(self):
        controller, fake_og = self.make_launch_context()
        del controller._wait_until_started_window_stable
        device = fake_og.device_manager.get_preferred_device.return_value
        device.update(real_hwnd=123, full_path=r'C:\client.exe')
        clock = FakeClock()
        window = Mock(hwnd=0, width=1920, height=1080, is_child_session=False)
        fake_og.device_manager.hwnd_window = window
        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module.time, 'monotonic', clock.monotonic), \
                patch.object(start_controller_module.time, 'sleep', clock.sleep), \
                patch.object(start_controller_module, 'is_admin', return_value=True), \
                patch.object(controller, '_game_running', return_value=True) as running, \
                patch.object(start_controller_module, 'execute', return_value=True) as execute:
            self.assertFalse(controller.start_device())
            self.assertEqual(controller.start_timeout, clock.value)
            execute.assert_not_called()
            running.return_value = False
            execute.side_effect = lambda *args, **kwargs: setattr(window, 'hwnd', 456) or True
            self.assertTrue(controller.start_device())
            self.assertEqual(controller.start_timeout + controller.RESTART_GRACE_SECONDS
                             + controller.window_stable_seconds, clock.value)
            execute.assert_called_once()

    def test_cancel_during_restart_gap_prevents_dispatch(self):
        controller, fake_og = self.make_launch_context()
        fake_og.device_manager.get_preferred_device.return_value['real_hwnd'] = 123
        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module.time, 'sleep',
                             side_effect=lambda seconds: controller._cancel_requested.set()), \
                patch.object(start_controller_module, 'is_admin', return_value=True), \
                patch.object(start_controller_module, 'execute') as execute:
            self.assertFalse(controller.start_device())
        execute.assert_not_called()
        self.assertFalse(controller._windows_launches)

    @unittest.skipUnless(start_controller_module.IS_WINDOWS, 'Windows sessions')
    def test_window_loss_checks_game_path_and_session_independently_of_launcher(self):
        controller, fake_og = self.make_launch_context()
        device = fake_og.device_manager.get_preferred_device.return_value
        device['full_path'] = r'C:\client.exe'
        processes = [SimpleNamespace(pid=1, info={'exe': r'C:\game.exe'}),
                     SimpleNamespace(pid=2, info={'exe': r'C:\CLIENT.exe'})]
        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module, 'is_admin', return_value=True), \
                patch.object(start_controller_module.psutil, 'process_iter', return_value=processes), \
                patch('ok.child_session.win_api.current_session_id', return_value=3), \
                patch('ok.child_session.win_api.process_session_id', return_value=4) as session, \
                patch.object(start_controller_module, 'execute') as execute:
            self.assertFalse(controller._game_running(device['full_path']))
            session.return_value = 3
            self.assertTrue(controller.start_device())
        execute.assert_not_called()
        session.assert_called_with(2)

    def test_failed_dispatch_and_window_timeout_can_retry(self):
        controller, fake_og = self.make_launch_context()
        controller._wait_until_started_window_stable.side_effect = [False, True]
        clock = FakeClock()
        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module.time, 'monotonic', clock.monotonic), \
                patch.object(start_controller_module.time, 'sleep', clock.sleep), \
                patch.object(start_controller_module, 'is_admin', return_value=True), \
                patch.object(start_controller_module, 'execute', side_effect=[False, True, True]) as execute:
            self.assertFalse(controller.start_device())
            self.assertFalse(controller.start_device())
            self.assertTrue(controller.start_device())
        self.assertEqual(3, execute.call_count)

    def test_launch_arguments_preserve_dx11_and_launch_method(self):
        for start_method in ('start', 'os.startfile'):
            for dx11 in (False, True):
                for extra_args in ('-custom="value with spaces"', None, '', lambda: '-custom', lambda: None):
                    with self.subTest(start_method=start_method, dx11=dx11, extra_args=extra_args):
                        controller, fake_og = self.make_launch_context(dx11=dx11)
                        controller.start_method = start_method
                        controller.config = {'windows': {'launch_arguments': extra_args}}
                        expected_args = '-dx11 -d3d11 -force-d3d11' if dx11 else None
                        extra = extra_args() if callable(extra_args) else extra_args
                        if extra:
                            expected_args = f'{expected_args or ""} {extra}'.strip()

                        with patch.object(start_controller_module, 'og', fake_og), \
                                patch.object(start_controller_module, 'is_admin', return_value=True), \
                                patch.object(start_controller_module, 'execute', return_value=True) as execute:
                            self.assertTrue(controller.start_device())

                        execute.assert_called_once_with(
                            r'C:\game.exe', arguments=expected_args, start_method=start_method)

    def test_launch_arguments_callback_reads_current_settings_on_each_launch(self):
        controller, fake_og = self.make_launch_context()
        controller.RESTART_GRACE_SECONDS = 0
        settings = {'package': 'hd'}
        callback = Mock(side_effect=lambda: f'-krqlv={settings["package"]}')
        controller.config = {'windows': {'launch_arguments': callback}}

        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module, 'is_admin', return_value=True), \
                patch.object(start_controller_module, 'execute', return_value=True) as execute:
            self.assertTrue(controller.start_device())
            self.assertEqual('-krqlv=hd', execute.call_args.kwargs['arguments'])
            settings['package'] = 'uhd'
            self.assertTrue(controller.start_device())
            self.assertEqual('-krqlv=uhd', execute.call_args.kwargs['arguments'])

        self.assertEqual([unittest.mock.call(), unittest.mock.call()], callback.call_args_list)

    def test_launch_arguments_callback_is_skipped_for_connected_games_and_adb(self):
        for device_type, connected in (('windows', True), ('adb', False)):
            with self.subTest(device_type=device_type, connected=connected):
                controller, fake_og = self.make_launch_context(device_type, connected)
                callback = Mock(return_value='-windows-only')
                controller.config = {'windows': {'launch_arguments': callback}}

                with patch.object(start_controller_module, 'og', fake_og), \
                        patch.object(start_controller_module, 'execute', return_value=True) as execute:
                    self.assertTrue(controller.start_device())

                callback.assert_not_called()
                if connected:
                    execute.assert_not_called()
                else:
                    execute.assert_called_once_with(r'C:\game.exe', arguments=None, start_method='start')

    def test_gpu_driver_warning_identifies_each_enabled_vendor_feature(self):
        controller = self.make_controller()
        emit = Mock()
        fake_communicate = SimpleNamespace(notification=SimpleNamespace(emit=emit))
        fake_og = SimpleNamespace(device_manager=SimpleNamespace(
            hwnd_window=SimpleNamespace(exe_full_path=r'C:\game.exe', hwnd=123),
        ))
        enabled_features = [
            GpuDriverPostProcessing("NVIDIA", "RTX HDR", True),
            GpuDriverPostProcessing("AMD", "Radeon Image Sharpening", True),
        ]

        with patch.object(start_controller_module, 'communicate', fake_communicate), \
                patch.object(start_controller_module, 'og', fake_og), \
                patch('ok.util.gpu_driver_settings.get_enabled_gpu_driver_post_processing',
                      return_value=enabled_features) as get_enabled:
            controller.check_gpu_driver_post_processing()

        get_enabled.assert_called_once_with(r'C:\game.exe', 123)
        warning, title, *args = emit.call_args.args
        self.assertEqual(
            'NVIDIA RTX HDR is enabled and may cause malfunctions!\n'
            'AMD Radeon Image Sharpening is enabled and may cause malfunctions!\n'
            'Try using Alt+F3 to turn it off.',
            warning,
        )
        self.assertEqual('GPU Driver Warning', title)

    def test_do_start_does_not_block_on_gpu_driver_check(self):
        controller = self.make_controller()
        controller.start_exe = True
        controller.start_device = Mock(return_value=True)
        started = threading.Event()
        release = threading.Event()

        def slow_gpu_check():
            started.set()
            release.wait(timeout=5)

        controller.check_gpu_driver_post_processing = slow_gpu_check
        executor = SimpleNamespace(get_all_tasks=Mock(return_value=[]), start=Mock())
        device_manager = SimpleNamespace(do_refresh=Mock())
        try:
            with patch.object(start_controller_module, 'IS_WINDOWS', True), \
                    patch.object(start_controller_module, 'og',
                                 SimpleNamespace(device_manager=device_manager, executor=executor)):
                self.assertTrue(controller.do_start())
            executor.start.assert_called_once()
            self.assertTrue(started.wait(timeout=2))
            thread = controller.__dict__.get('_gpu_driver_check_thread')
            self.assertIsNotNone(thread)
            self.assertTrue(thread.daemon)
        finally:
            release.set()
            thread = controller.__dict__.get('_gpu_driver_check_thread')
            if thread is not None:
                thread.join(timeout=2)

    def test_auto_hdr_error_is_translated_and_does_not_block_startup(self):
        controller = self.make_controller()
        controller.config = {'windows': {'check_auto_hdr': True}}
        controller.start_exe = True
        controller.start_device = Mock(return_value=True)
        controller.check_gpu_driver_post_processing = Mock()
        controller.tr = Mock(return_value='Translated Auto HDR error')
        executor = SimpleNamespace(get_all_tasks=Mock(return_value=[]), start=Mock())
        device_manager = SimpleNamespace(
            do_refresh=Mock(),
            get_preferred_device=Mock(return_value={'device': 'windows', 'full_path': r'C:\launcher.exe'}),
            hwnd_window=SimpleNamespace(exe_full_path=r'C:\Game\game.exe'),
        )
        with patch.object(start_controller_module, 'og',
                          SimpleNamespace(device_manager=device_manager, executor=executor)), \
                patch('ok.util.gpu_driver_settings.is_auto_hdr_enabled', return_value=True) as detector, \
                patch.object(start_controller_module, 'alert_error') as alert:
            self.assertTrue(controller.do_start())

        detector.assert_called_once_with(r'C:\Game\game.exe')
        controller.tr.assert_called_once_with('Auto HDR is enabled, tasks might not work correctly!')
        alert.assert_called_once_with('Translated Auto HDR error', tray=True)
        executor.start.assert_called_once()
        controller.start_device.assert_called_once_with(initial_refresh_done=True)

    def test_auto_hdr_alert_depends_on_active_capture_even_after_fallback(self):
        from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
        from ok.device.capture_methods.windows_graphics_hdr import WindowsGraphicsCaptureHDRMethod

        for capture_type in (WindowsGraphicsCaptureHDRMethod, WindowsGraphicsCaptureMethod):
            with self.subTest(capture_type=capture_type.__name__):
                controller = self.make_controller()
                controller.config = {'windows': {'check_auto_hdr': True, 'capture_method': ['WGC_HDR', 'WGC']}}
                device_manager = SimpleNamespace(
                    get_preferred_device=Mock(return_value={'device': 'windows', 'full_path': r'C:\Game\game.exe'}),
                    capture_method=object.__new__(capture_type),
                )
                with patch.object(start_controller_module, 'og', SimpleNamespace(device_manager=device_manager)), \
                        patch('ok.util.gpu_driver_settings.is_auto_hdr_enabled', return_value=True) as detector, \
                        patch.object(start_controller_module, 'alert_error') as alert:
                    controller.check_auto_hdr()
                if capture_type is WindowsGraphicsCaptureHDRMethod:
                    detector.assert_not_called()
                    alert.assert_not_called()
                else:
                    detector.assert_called_once_with(r'C:\Game\game.exe')
                    alert.assert_called_once()

    def test_auto_hdr_check_is_opt_in_and_windows_only(self):
        for windows_config, device in (({}, {'device': 'windows'}),
                                       ({'check_auto_hdr': False}, {'device': 'windows'}),
                                       ({'check_auto_hdr': True}, {'device': 'adb'})):
            with self.subTest(windows_config=windows_config, device=device):
                controller = self.make_controller()
                controller.config = {'windows': windows_config}
                device_manager = SimpleNamespace(get_preferred_device=Mock(return_value=device))
                with patch.object(start_controller_module, 'og', SimpleNamespace(device_manager=device_manager)), \
                        patch('ok.util.gpu_driver_settings.is_auto_hdr_enabled') as detector, \
                        patch.object(start_controller_module, 'alert_error') as alert:
                    controller.check_auto_hdr()
                detector.assert_not_called()
                alert.assert_not_called()

    def test_auto_hdr_disabled_unknown_and_failed_checks_do_not_alert(self):
        for state in (False, None, OSError('Registry unavailable')):
            with self.subTest(state=state):
                controller = self.make_controller()
                controller.config = {'windows': {'check_auto_hdr': True}}
                device_manager = SimpleNamespace(get_preferred_device=Mock(return_value={
                    'device': 'windows', 'full_path': r'C:\Game\game.exe',
                }))
                detector = Mock(side_effect=state) if isinstance(state, Exception) else Mock(return_value=state)
                with patch.object(start_controller_module, 'og', SimpleNamespace(device_manager=device_manager)), \
                        patch('ok.util.gpu_driver_settings.is_auto_hdr_enabled', detector), \
                        patch.object(start_controller_module, 'alert_error') as alert:
                    controller.check_auto_hdr()
                detector.assert_called_once_with(r'C:\Game\game.exe')
                alert.assert_not_called()

    def test_resolution_mismatch_is_info_only_when_auto_resize_is_disabled(self):
        controller = self.make_controller()
        controller.config = {
            'supported_resolution': {
                'ratio': '16:9',
                'min_size': (1280, 720),
                'resize_to': [(1280, 720)],
                'force_ratio': True,
            },
        }
        controller.tr = lambda text: text
        capture_method = object()
        fake_og = SimpleNamespace(
            executor=SimpleNamespace(
                check_frame_and_resolution=Mock(return_value=(False, '1024x768')),
            ),
            device_manager=SimpleNamespace(capture_method=capture_method),
            global_config=SimpleNamespace(
                get_config=Mock(return_value={'Auto Resize Game Window': False}),
            ),
        )

        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module, 'BaseWindowsCaptureMethod', object), \
                patch.object(start_controller_module, 'alert_info') as alert_info, \
                patch.object(start_controller_module, 'alert_error') as alert_error:
            self.assertIsNone(controller.check_resolution())

        alert_info.assert_called_once()
        self.assertFalse(alert_info.call_args.kwargs.get('tray', False))
        alert_error.assert_not_called()

    def resize_requested(self, args, setting, auto_resize=True, resize_to=((1920, 1080), (1600, 900))):
        controller = self.make_controller()
        controller.config = {'supported_resolution': {'resize_to': list(resize_to)}}
        options = {'Auto Resize Game Window': auto_resize, 'Resize Game Window To': setting}
        fake_og = SimpleNamespace(
            ok=SimpleNamespace(args=args),
            global_config=SimpleNamespace(get_config=Mock(return_value=options)),
        )
        with patch.object(start_controller_module, 'og', fake_og):
            return controller.requested_resize_size()

    def test_resize_setting_is_used_without_command_line_argument(self):
        self.assertEqual((1600, 900), self.resize_requested({}, '1600x900'))

    def test_resize_command_line_argument_overrides_setting(self):
        self.assertEqual((1280, 720), self.resize_requested({'resize': (1280, 720)}, '1600x900'))

    def test_resize_setting_needs_auto_resize_and_an_offered_size(self):
        self.assertIsNone(self.resize_requested({}, 'Only When Unsupported'))
        self.assertIsNone(self.resize_requested({}, '1600x900', auto_resize=False))
        self.assertIsNone(self.resize_requested({}, '1280x720'))
        self.assertIsNone(self.resize_requested({}, '1600x900', resize_to=()))

    def test_resize_setting_is_enforced_with_force(self):
        controller = self.make_controller()
        controller.tr = str
        controller.config = {'supported_resolution': {'resize_to': [(1920, 1080), (1600, 900)]}}
        window = SimpleNamespace(width=1280, height=720, enforce_size=Mock(), try_resize_to=Mock(return_value=True))
        capture = SimpleNamespace(hwnd_window=window)
        fake_og = SimpleNamespace(
            ok=SimpleNamespace(args={}),
            device_manager=SimpleNamespace(capture_method=capture),
            global_config=SimpleNamespace(get_config=Mock(return_value={
                'Auto Resize Game Window': True, 'Resize Game Window To': '1600x900'})),
        )
        with patch.object(start_controller_module, 'og', fake_og), \
                patch.object(start_controller_module, 'BaseWindowsCaptureMethod', SimpleNamespace):
            self.assertTrue(controller.resize_to_requested_size())
        window.enforce_size.assert_called_once_with((1600, 900))
        window.try_resize_to.assert_called_once_with([(1600, 900)], force=True)

    def test_device_readiness_reuses_successful_capture_for_resolution(self):
        controller = self.make_controller()
        controller.tr = str
        controller.check_resolution = Mock(return_value=None)
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        controller.try_capture_a_frame = Mock(return_value=frame)
        capture = SimpleNamespace(connected=lambda: True)
        manager = SimpleNamespace(get_preferred_device=lambda: {'device': 'browser', 'nick': 'Cloud'},
                                  device_connected=lambda: True, capture_method=capture)
        fake_og = SimpleNamespace(device_manager=manager, executor=SimpleNamespace(feature_set=None))

        with patch.object(start_controller_module, 'og', fake_og):
            self.assertIsNone(controller.check_device_error())

        controller.check_resolution.assert_called_once_with(frame=frame)

    def test_check_device_error_returns_no_game_selected_when_device_is_none(self):
        controller = self.make_controller()
        controller.tr = str
        manager = SimpleNamespace(get_preferred_device=lambda: None)
        fake_og = SimpleNamespace(device_manager=manager)

        with patch.object(start_controller_module, 'og', fake_og):
            self.assertEqual('No game selected!', controller.check_device_error())


if __name__ == '__main__':
    unittest.main()
