import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

import ok.ui.qt.StartController as start_controller_module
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
        controller = StartController.__new__(StartController)
        controller.exit_event = threading.Event()
        controller.start_timeout = 20
        controller.config = {}
        controller.start_method = 'start'
        controller.window_stable_seconds = 2
        controller.STARTED_WINDOW_POLL_INTERVAL = 1
        controller.starting = False
        return controller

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
        device_manager.uses_child_session.return_value = False
        device_manager.get_preferred_device.return_value = {
            'connected': connected,
            'device': device_type,
        }
        device_manager.get_exe_path.return_value = r'C:\game.exe'
        fake_og = SimpleNamespace(device_manager=device_manager, global_config=Mock())
        fake_og.global_config.get_config.return_value = {'Launch with DX11': dx11}
        return controller, fake_og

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
