import unittest
from unittest.mock import AsyncMock, Mock, patch

from ok.device.capture_methods.browser import BrowserCaptureMethod
from ok.task.exceptions import CaptureException


class TestBrowserLaunchOptions(unittest.IsolatedAsyncioTestCase):
    async def launch(self, config, fail_first=False, goto_error=None, hwnd=123, delay=0,
                     geometry=True, viewport=None, window_size=(1920, 1080), wgc_available=True):
        # Run the coroutine scheduled by start_browser on the test loop.
        with patch('threading.Thread.start'):
            capture = BrowserCaptureMethod(config, exit_event=None)
        self.addCleanup(capture.loop.close)
        capture.run_in_loop = Mock()

        page = Mock()
        page.url = 'about:blank'
        page.goto = AsyncMock(side_effect=goto_error)
        page.close = AsyncMock()
        page.is_closed = Mock(return_value=False)
        page.bring_to_front = AsyncMock()
        page.set_viewport_size = AsyncMock()
        page.title = AsyncMock(return_value='Cloud Game')
        page.evaluate = AsyncMock(return_value=viewport or list(capture._size))
        context = Mock(pages=[page])
        context.add_init_script = AsyncMock()
        context.close = AsyncMock()
        self.launch_context = AsyncMock(return_value=context)
        if fail_first:
            self.launch_context.side_effect = [RuntimeError('Browser not installed'), context]

        capture.update_window_geometry = Mock(return_value=geometry)
        self.capture, self.context, self.page = capture, context, page
        missing = (None, 0, None, 0, 0, 0, 0)
        found = ('Cloud Game', hwnd, 'browser.exe', 0, 0, *window_size)
        with patch('ok.device.browser_cdp.launch_persistent_context', new=self.launch_context), \
                patch('ok.device.capture_methods.browser.asyncio.sleep', new=AsyncMock()), \
                patch('ok.device.capture_methods.browser.find_hwnd',
                      side_effect=[missing] * delay + [found] * 20), \
                patch('ok.device.capture_methods.browser.windows_graphics_available', return_value=wgc_available), \
                patch('ok.device.capture_methods.browser.BrowserWGC') as wgc:
            capture.start_browser()
            capture.run_in_loop.assert_called_once()
            await capture.run_in_loop.call_args.args[0]
        self.assertIs(capture.browser, context)
        self.assertIs(capture.page, page)
        self.wgc = wgc
        return self.launch_context

    def assert_failed_start_is_cleaned_up(self):
        self.context.close.assert_awaited_once()
        self.page.close.assert_awaited_once()
        self.assertEqual(0, self.capture.hwnd)
        self.assertIsNone(self.capture.page)
        self.assertIsNone(self.capture.browser)
        self.assertFalse(self.capture.connected())

    async def test_navigation_timeout_defaults_to_60_seconds(self):
        await self.launch({'url': 'https://game.example'})
        self.assertEqual(60000, self.page.goto.call_args.kwargs['timeout'])

    async def test_navigation_timeout_is_configurable(self):
        await self.launch({'url': 'https://game.example', 'navigation_timeout': 90})
        self.assertEqual(90000, self.page.goto.call_args.kwargs['timeout'])

    async def test_navigation_timeout_leaves_browser_disconnected(self):
        with self.assertRaises(TimeoutError):
            await self.launch({'url': 'https://game.example'}, goto_error=TimeoutError('Timeout 30000ms'))
        self.assert_failed_start_is_cleaned_up()

    async def test_missing_window_leaves_browser_disconnected(self):
        with self.assertRaisesRegex(CaptureException, 'window not found'):
            await self.launch({}, hwnd=0)
        self.assert_failed_start_is_cleaned_up()
        self.capture.update_window_geometry.assert_not_called()

    async def test_delayed_window_can_still_start(self):
        await self.launch({'capture': 'webrtc'}, delay=19)
        self.assertEqual(20, self.page.title.await_count)
        self.assertEqual(123, self.capture.hwnd)

    async def test_webrtc_uses_page_coordinates_on_smaller_native_window(self):
        # 1080p at 125% gives 1536x864 logical pixels before browser controls.
        for size in [(1920, 1080), (1280, 720)]:
            with self.subTest(size=size):
                await self.launch({'capture': 'webrtc', 'resolution': size},
                                  window_size=(1536, 864), geometry=False)
                self.capture.update_window_geometry.assert_not_called()
                self.page.set_viewport_size.assert_awaited_once_with({'width': size[0], 'height': size[1]})
                self.assertTrue(self.capture.connected())
                self.context.close.assert_not_awaited()

    async def test_wrong_page_size_does_not_start_webrtc(self):
        with self.assertRaisesRegex(CaptureException, 'viewport not ready for webrtc.*hwnd=123'):
            await self.launch({'capture': 'webrtc'}, viewport=[800, 600])
        self.assert_failed_start_is_cleaned_up()

    async def test_clipped_wgc_window_reports_geometry_failure(self):
        with self.assertRaisesRegex(CaptureException, 'viewport not ready for wgc.*hwnd=123'):
            await self.launch({}, geometry=False)
        self.assertEqual(20, self.capture.update_window_geometry.call_count)
        self.assert_failed_start_is_cleaned_up()

    async def test_default_channel_and_background_arguments_are_preserved(self):
        launch = await self.launch({})
        launch.assert_awaited_once()
        self.assertEqual('msedge', launch.call_args.kwargs['channel'])
        self.assertIn('--disable-background-timer-throttling', launch.call_args.kwargs['args'])

    async def test_configured_channel_and_arguments_reach_the_browser(self):
        args = ['--webrtc-ip-handling-policy=default']
        launch = await self.launch({'channels': ['chrome'], 'args': args})
        launch.assert_awaited_once()
        self.assertEqual('chrome', launch.call_args.kwargs['channel'])
        self.assertIn(args[0], launch.call_args.kwargs['args'])
        self.assertIn('--disable-background-timer-throttling', launch.call_args.kwargs['args'])
        self.assertEqual(['--webrtc-ip-handling-policy=default'], args)

    async def test_fallback_uses_configured_order_and_keeps_arguments(self):
        args = ['--webrtc-ip-handling-policy=default']
        launch = await self.launch({'channels': ['chrome', 'msedge'], 'args': args}, fail_first=True)
        self.assertEqual(['chrome', 'msedge'], [call.kwargs['channel'] for call in launch.await_args_list])
        for call in launch.await_args_list:
            self.assertIn(args[0], call.kwargs['args'])

    async def test_fake_pointer_lock_is_installed_by_default(self):
        await self.launch({})
        self.context.add_init_script.assert_awaited_once()
        self.assertIn('requestPointerLock', self.context.add_init_script.call_args.kwargs['script'])
        self.page.evaluate.assert_awaited_once()

    async def test_wgc_launch_requires_wgc_support(self):
        for config in ({'nick': 'Cloud'}, {'capture': 'wgc'}):
            with self.subTest(config=config):
                with self.assertRaisesRegex(CaptureException, 'Windows Graphics Capture'):
                    await self.launch(config, wgc_available=False)
                self.launch_context.assert_not_awaited()
                launch = await self.launch(config, wgc_available=True)
                launch.assert_awaited_once()
                self.wgc.assert_called_once()

    async def test_webrtc_launches_without_wgc(self):
        launch = await self.launch({'capture': 'webrtc'}, wgc_available=False)
        launch.assert_awaited_once()
        self.wgc.assert_not_called()

    async def test_fake_pointer_lock_can_be_disabled(self):
        await self.launch({'fake_pointer_lock': False})
        self.context.add_init_script.assert_not_awaited()
        self.page.evaluate.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
