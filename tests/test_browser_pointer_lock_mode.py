import asyncio
import unittest
from unittest import mock

from ok.device.capture_methods import browser as browser_capture
from ok.device.capture_methods.browser import (
    BrowserCaptureMethod,
    POINTER_LOCK_OFF_JS,
    POINTER_LOCK_STEP_MAX,
    _POINTER_LOCK_DEFAULT,
)
from ok.device.interaction_methods.browser import BrowserInteraction


def capture_with(config=None, mode=None):
    """A capture that never starts a browser: only the resolver and the step bookkeeping."""
    capture = BrowserCaptureMethod.__new__(BrowserCaptureMethod)
    capture.config = dict(config or {})
    capture.pointer_lock_mode = mode
    capture.pointer_lock_epoch = 0
    capture._last_point = (0.0, 0.0)
    return capture


class BrowserLoadTest(unittest.IsolatedAsyncioTestCase):
    async def test_launch_resets_pointer_only_on_main_frame_load(self):
        capture = capture_with(config={'pointer_lock_mode': 'none'})
        capture._size = (800, 600)
        capture.capture_mode = 'webrtc'
        capture._wait_for_browser_window = mock.AsyncMock()
        browser = mock.AsyncMock()
        page = browser_capture.browser_cdp.Page(browser, mock.AsyncMock(id='session'), {})
        page._main_frame = mock.AsyncMock(id='main')
        browser.pages = [page]
        with mock.patch.object(browser_capture.browser_cdp, 'launch_persistent_context', return_value=browser):
            await capture._launch_browser_async()

        self.assertIs(capture.page, page)
        capture._last_point = (100, 50)
        epoch = capture.pointer_lock_epoch
        page._on_lifecycle({'name': 'load', 'frameId': 'child', 'loaderId': 'child-loader'})
        page._on_lifecycle({'name': 'DOMContentLoaded', 'frameId': 'main', 'loaderId': 'loader'})
        self.assertEqual(epoch, capture.pointer_lock_epoch)
        page._on_lifecycle({'name': 'load', 'frameId': 'main', 'loaderId': 'loader'})
        self.assertEqual(epoch + 1, capture.pointer_lock_epoch)
        self.assertEqual((0.0, 0.0), capture._last_point)


class PointerLockModeTest(unittest.TestCase):
    def test_default_keeps_the_previous_behaviour(self):
        # Without the option an app must behave exactly like 'fake_pointer_lock': True.
        self.assertEqual('fake', _POINTER_LOCK_DEFAULT)
        self.assertEqual('fake', capture_with()._pointer_lock_mode())

    def test_explicit_mode_is_read(self):
        for value, expected in (('real', 'real'), ('Real Pointer Lock', 'real'),
                                ('off', 'off'), ('Absolute Coordinates', 'off'),
                                ('fake', 'fake'), ('Fake Lock', 'fake'),
                                ('none', 'none'), ('No Lock', 'none')):
            capture = capture_with(config={'pointer_lock_mode': value})
            self.assertEqual(expected, capture._pointer_lock_mode(), value)

    def test_unknown_value_falls_back_to_the_default(self):
        capture = capture_with(config={'pointer_lock_mode': 'something else'})
        self.assertEqual('fake', capture._pointer_lock_mode())

    def test_legacy_switch_still_injects_nothing(self):
        # 'fake_pointer_lock: False' must not turn into 'real': that would split every move into
        # short steps although the page holds no lock and clicks keep using absolute coordinates.
        capture = capture_with(config={'fake_pointer_lock': False})
        self.assertEqual('none', capture._pointer_lock_mode())

    def test_explicit_mode_wins_over_the_legacy_switch(self):
        capture = capture_with(config={'pointer_lock_mode': 'real', 'fake_pointer_lock': False})
        self.assertEqual('real', capture._pointer_lock_mode())

    def test_app_option_names_are_not_read(self):
        # Apps map their own option onto pointer_lock_mode; the framework must stay free of
        # app-specific sections and labels.
        self.assertFalse([name for name in dir(browser_capture) if name.startswith('_CLOUD')])

        class Exploding:
            def get_config(self, name):
                raise AssertionError(f'framework read app config {name!r}')

        capture = capture_with()
        capture.global_config = Exploding()
        self.assertEqual('fake', capture._pointer_lock_mode())

    def test_off_script_replaces_the_native_request(self):
        self.assertIn('requestPointerLock', POINTER_LOCK_OFF_JS)
        self.assertIn('pointerLockElement', POINTER_LOCK_OFF_JS)
        # Idempotent: a second injection has to be harmless on a reused page.
        self.assertIn('__okPointerLockOff', POINTER_LOCK_OFF_JS)

    def test_mode_is_not_resolved_before_the_browser_starts(self):
        # The mode is stored at start; until then the input path must keep absolute coordinates.
        capture = capture_with()
        self.assertIsNone(capture.pointer_lock_mode)
        self.assertEqual(1, capture.pointer_lock_steps(1000, 800))


class PointerLockStepsTest(unittest.TestCase):
    def test_real_mode_splits_a_long_jump(self):
        capture = capture_with(mode='real')
        self.assertEqual(1, capture.pointer_lock_steps(50, 30))
        # 1000px is ten steps of at most POINTER_LOCK_STEP_MAX, so no delta exceeds the clamp.
        self.assertEqual(10, capture.pointer_lock_steps(1000, 0))
        self.assertEqual(1, capture.pointer_lock_steps(1000, 0))

    def test_real_mode_steps_follow_the_previous_point(self):
        capture = capture_with(mode='real')
        capture.pointer_lock_steps(300, 400)
        self.assertEqual(4, capture.pointer_lock_steps(300, 800))

    def test_other_modes_keep_one_step(self):
        for mode in ('off', 'fake', 'none'):
            capture = capture_with(mode=mode)
            self.assertEqual(1, capture.pointer_lock_steps(1000, 800), mode)
            # The last point still follows the pointer, so a later switch starts from a real place.
            self.assertEqual((1000, 800), capture._last_point, mode)

    def test_reload_restarts_the_count_from_the_page_origin(self):
        capture = capture_with(mode='real')
        self.assertEqual(10, capture.pointer_lock_steps(1000, 0))
        capture._on_page_load()
        self.assertEqual((0.0, 0.0), capture._last_point)
        # After a reload the pointer is at the origin again: the same jump still needs ten steps
        # instead of one, which is what a stale last point would have produced.
        self.assertEqual(10, capture.pointer_lock_steps(1000, 0))

    def test_epoch_moves_on_reload_and_on_reset(self):
        capture = capture_with(mode='real')
        epoch = capture.pointer_lock_epoch
        capture._on_page_load()
        self.assertGreater(capture.pointer_lock_epoch, epoch)
        epoch = capture.pointer_lock_epoch
        capture._reset_pointer()
        self.assertGreater(capture.pointer_lock_epoch, epoch)


class StepDelegationTest(unittest.TestCase):
    def interaction_with(self, capture):
        interaction = BrowserInteraction.__new__(BrowserInteraction)
        interaction.capture = capture
        return interaction

    def test_interaction_uses_the_capture_step_count(self):
        capture = capture_with(mode='real')
        self.assertEqual(10, self.interaction_with(capture)._move_steps(1000, 0))

    def test_mode_change_mid_run_waits_for_the_restart(self):
        # The page keeps the script injected at start, so the input path must keep the mode that
        # was resolved then instead of following the config on every move.
        capture = capture_with(mode='fake')
        interaction = self.interaction_with(capture)
        self.assertEqual(1, interaction._move_steps(1000, 0))
        capture.config['pointer_lock_mode'] = 'real'
        self.assertEqual(1, interaction._move_steps(1000, 0))

    def test_capture_without_the_helper_keeps_one_step(self):
        self.assertEqual(1, self.interaction_with(object())._move_steps(900, 900))


class FakeMouse:
    def __init__(self):
        self.calls = []

    async def move(self, x, y, steps=1):
        self.calls.append(('move', x, y, steps))

    async def down(self, button='left'):
        self.calls.append(('down', button))

    async def up(self, button='left'):
        self.calls.append(('up', button))


class ClickReleaseTest(unittest.TestCase):
    def interaction_with(self, mouse, run_in_loop):
        capture = capture_with(mode='fake')
        capture.page = type('Page', (), {'mouse': mouse})()
        capture.run_in_loop = run_in_loop
        interaction = BrowserInteraction.__new__(BrowserInteraction)
        interaction.capture = capture
        return interaction

    def test_click_releases_the_button_when_the_sleep_is_cancelled(self):
        mouse = FakeMouse()

        def run_coro(coro):
            try:
                asyncio.run(coro)
            except asyncio.CancelledError:
                pass

        async def cancelled(_delay):
            raise asyncio.CancelledError()

        interaction = self.interaction_with(mouse, run_coro)
        with mock.patch('ok.device.interaction_methods.browser.asyncio.sleep', cancelled):
            interaction.click(100, 100)
        # A cancelled sleep must not leave the button pressed for every later click.
        self.assertEqual([('move', 100, 100, 1), ('down', 'left'), ('up', 'left')], mouse.calls)

    def test_click_without_a_point_still_presses_and_releases(self):
        mouse = FakeMouse()

        def run_coro(coro):
            asyncio.run(coro)

        interaction = self.interaction_with(mouse, run_coro)
        interaction.click()
        self.assertEqual([('down', 'left'), ('up', 'left')], mouse.calls)


if __name__ == '__main__':
    unittest.main()
