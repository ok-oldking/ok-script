import unittest

from ok.device.capture_methods.browser import (
    BrowserCaptureMethod,
    POINTER_LOCK_OFF_JS,
    _POINTER_LOCK_DEFAULT,
)
from ok.device.interaction_methods.browser import BrowserInteraction


class FakeGlobalConfig:
    """Only the option lookup BrowserCaptureMethod uses."""

    def __init__(self, sections=None):
        self.sections = sections or {}

    def get_config(self, name):
        return self.sections.get(name)


def capture_with(config=None, sections=None):
    # __init__ starts the browser loop thread; the mode is decided before any of that.
    capture = BrowserCaptureMethod.__new__(BrowserCaptureMethod)
    capture.config = dict(config or {})
    capture.global_config = FakeGlobalConfig(sections)
    return capture


class PointerLockModeTest(unittest.TestCase):
    def test_default_keeps_the_previous_behaviour(self):
        # Without the option an app must behave exactly like 'fake_pointer_lock': True.
        self.assertEqual('fake', _POINTER_LOCK_DEFAULT)
        self.assertEqual('fake', capture_with()._pointer_lock_mode())

    def test_cloud_game_option_is_read(self):
        sections = {'Cloud Game': {'Mouse Lock Mode': 'Real Pointer Lock'}}
        self.assertEqual('real', capture_with(sections=sections)._pointer_lock_mode())

    def test_localised_option_is_read(self):
        sections = {'云游戏': {'锁定鼠标模式': '真实锁定'}}
        self.assertEqual('real', capture_with(sections=sections)._pointer_lock_mode())

    def test_absolute_coordinates_denies_the_request(self):
        for value in ('Absolute Coordinates', '绝对坐标', 'off'):
            sections = {'Cloud Game': {'Mouse Lock Mode': value}}
            self.assertEqual('off', capture_with(sections=sections)._pointer_lock_mode(), value)

    def test_legacy_option_names(self):
        for value in ('Fake Lock (legacy)', '伪锁定(旧)', '真实锁定(实验)'):
            sections = {'Cloud Game': {'Mouse Lock Mode': value}}
            expected = 'fake' if 'Fake' in value or '伪' in value else 'real'
            self.assertEqual(expected, capture_with(sections=sections)._pointer_lock_mode(), value)

    def test_unknown_value_falls_back_to_the_default(self):
        sections = {'Cloud Game': {'Mouse Lock Mode': 'something else'}}
        self.assertEqual('fake', capture_with(sections=sections)._pointer_lock_mode())

    def test_missing_key_falls_back_to_the_default(self):
        sections = {'Cloud Game': {'Hide System Cursor': True}}
        self.assertEqual('fake', capture_with(sections=sections)._pointer_lock_mode())

    def test_browser_config_wins(self):
        sections = {'Cloud Game': {'Mouse Lock Mode': 'Absolute Coordinates'}}
        capture = capture_with(config={'pointer_lock_mode': 'real'}, sections=sections)
        self.assertEqual('real', capture._pointer_lock_mode())

    def test_fake_pointer_lock_false_keeps_injecting_nothing(self):
        # The old switch still means "leave the page alone", i.e. the native request applies.
        capture = capture_with(config={'fake_pointer_lock': False})
        self.assertEqual('real', capture._pointer_lock_mode())

    def test_fake_pointer_lock_false_leaves_real_alone(self):
        sections = {'Cloud Game': {'Mouse Lock Mode': 'Real Pointer Lock'}}
        capture = capture_with(config={'fake_pointer_lock': False}, sections=sections)
        self.assertEqual('real', capture._pointer_lock_mode())

    def test_broken_global_config_falls_back_to_the_default(self):
        class Broken:
            def get_config(self, name):
                raise RuntimeError('no config yet')

        capture = capture_with()
        capture.global_config = Broken()
        self.assertEqual('fake', capture._pointer_lock_mode())

    def test_real_lock_is_refused_when_hide_cursor_is_off(self):
        # The browser hides the system cursor for the whole real lock, so honouring it while the
        # app says "do not hide the cursor" makes that switch look broken.
        english = {'Cloud Game': {'Mouse Lock Mode': 'Real Pointer Lock',
                                 'Hide System Cursor': False}}
        self.assertEqual('off', capture_with(sections=english)._pointer_lock_mode())
        chinese = {'云游戏': {'锁定鼠标模式': '真实锁定', '隐藏系统鼠标光标': False}}
        self.assertEqual('off', capture_with(sections=chinese)._pointer_lock_mode())

    def test_real_lock_survives_when_hide_cursor_is_on(self):
        english = {'Cloud Game': {'Mouse Lock Mode': 'Real Pointer Lock',
                                 'Hide System Cursor': True}}
        self.assertEqual('real', capture_with(sections=english)._pointer_lock_mode())
        chinese = {'云游戏': {'锁定鼠标模式': '真实锁定', '隐藏系统鼠标光标': True}}
        self.assertEqual('real', capture_with(sections=chinese)._pointer_lock_mode())

    def test_real_lock_survives_when_the_app_has_no_hide_cursor_option(self):
        # Missing option means the app is silent about the cursor, not that it asked to keep it.
        sections = {'Cloud Game': {'Mouse Lock Mode': 'Real Pointer Lock'}}
        self.assertEqual('real', capture_with(sections=sections)._pointer_lock_mode())

    def test_hide_cursor_off_does_not_touch_other_modes(self):
        for value, expected in (('Absolute Coordinates', 'off'), ('Fake Lock (legacy)', 'fake')):
            sections = {'Cloud Game': {'Mouse Lock Mode': value, 'Hide System Cursor': False}}
            self.assertEqual(expected, capture_with(sections=sections)._pointer_lock_mode(), value)

    def test_browser_config_real_still_respects_the_hide_cursor_switch(self):
        sections = {'Cloud Game': {'Hide System Cursor': False}}
        capture = capture_with(config={'pointer_lock_mode': 'real'}, sections=sections)
        self.assertEqual('off', capture._pointer_lock_mode())

    def test_off_script_replaces_the_native_request(self):
        self.assertIn('requestPointerLock', POINTER_LOCK_OFF_JS)
        self.assertIn('pointerLockElement', POINTER_LOCK_OFF_JS)
        # Idempotent: a second injection has to be harmless on a reused page.
        self.assertIn('__okPointerLockOff', POINTER_LOCK_OFF_JS)


class MoveStepsTest(unittest.TestCase):
    def interaction_with(self, mode):
        interaction = BrowserInteraction.__new__(BrowserInteraction)
        interaction.capture = type('Capture', (), {'_pointer_lock_mode': lambda self: mode})()
        interaction._last_point = (0, 0)
        return interaction

    def test_other_modes_keep_one_step(self):
        for mode in ('off', 'fake'):
            interaction = self.interaction_with(mode)
            self.assertEqual(1, interaction._move_steps(1000, 800), mode)
            # The last point still follows the pointer for a later mode switch.
            self.assertEqual((1000, 800), interaction._last_point)

    def test_real_mode_splits_a_long_jump(self):
        interaction = self.interaction_with('real')
        self.assertEqual(1, interaction._move_steps(50, 30))
        # 1000px is ten steps of at most LOCK_STEP_MAX, so no delta exceeds the SDK clamp.
        self.assertEqual(10, interaction._move_steps(1000, 0))
        self.assertEqual(1, interaction._move_steps(1000, 0))

    def test_real_mode_steps_follow_the_previous_point(self):
        interaction = self.interaction_with('real')
        interaction._move_steps(300, 400)
        self.assertEqual((300, 400), interaction._last_point)
        self.assertEqual(4, interaction._move_steps(300, 800))

    def test_missing_capture_mode_keeps_one_step(self):
        interaction = BrowserInteraction.__new__(BrowserInteraction)
        interaction.capture = object()
        interaction._last_point = (0, 0)
        self.assertEqual(1, interaction._move_steps(900, 900))


if __name__ == '__main__':
    unittest.main()
