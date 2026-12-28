import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import win32api
import win32con

from ok.device.interaction_methods.post_message import PostMessageInteraction


class TestPostMessageActivation(unittest.TestCase):

    def setUp(self):
        self.hwnd_window = Mock()
        self.hwnd_window.hwnd = 100
        self.hwnd_window.top_hwnd = 100
        self.hwnd_window.visible_monitors = []
        self.interaction = PostMessageInteraction(Mock(), self.hwnd_window)
        self.interaction.post = Mock()

    def activations(self):
        return [c for c in self.interaction.post.call_args_list if c.args[0] == win32con.WM_ACTIVATE]

    def test_registers_visibility_monitor(self):
        self.assertIn(self.interaction, self.hwnd_window.visible_monitors)

    def test_activates_once_until_visibility_changes(self):
        self.interaction.send_key('a')
        self.interaction.send_key('b')
        self.interaction.input_text('xy')
        self.assertEqual(len(self.activations()), 1)

        self.interaction.on_visible(False)
        self.interaction.send_key('a')
        self.assertEqual(len(self.activations()), 2)

    def test_reactivates_when_target_hwnd_changes(self):
        self.interaction.try_activate()
        with patch('ok.device.interaction_methods.post_message.win32gui.IsWindow', return_value=True):
            self.interaction._dynamic_target_hwnd = 200
            self.interaction.try_activate()
            self.interaction.try_activate()
        targets = [c.kwargs['hwnd'] for c in self.activations()]
        self.assertEqual(targets, [100, 100, 200])

    def test_force_activation(self):
        self.interaction.try_activate()
        self.interaction.try_activate(force=True)
        self.assertEqual(len(self.activations()), 2)

    def test_activate_false_skips_activation(self):
        self.interaction.send_key_down('a', activate=False)
        self.interaction.input_text('x', activate=False)
        self.assertEqual(self.activations(), [])


class TestPostMessageScroll(unittest.TestCase):
    WHEEL_DOWN = win32api.MAKELONG(0, -win32con.WHEEL_DELTA)

    def setUp(self):
        window = SimpleNamespace(
            hwnd=100,
            top_hwnd=100,
            hwnds=[(200, '', 100, 100, -500, -300)],
            visible_monitors=[],
            get_top_window_cords=lambda x, y: (x, y),
        )
        self.post_message = Mock()
        self.client_to_screen = Mock(side_effect=lambda hwnd, pos: (pos[0] - 500, pos[1] - 300))
        module = 'ok.device.interaction_methods.post_message.win32gui'
        for name, value in (('PostMessage', self.post_message),
                            ('IsWindow', lambda hwnd: hwnd in (100, 200)),
                            ('ClientToScreen', self.client_to_screen),
                            ('ScreenToClient', lambda hwnd, pos: (12, 15))):
            patcher = patch(f'{module}.{name}', value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.interaction = PostMessageInteraction(None, window)

    def wheel_calls(self):
        return [c for c in self.post_message.call_args_list if c.args[1] == win32con.WM_MOUSEWHEEL]

    def test_scroll_posts_screen_coordinates_to_child(self):
        self.interaction.scroll(20, 30, -1)

        self.post_message.assert_called_with(
            200, win32con.WM_MOUSEWHEEL, self.WHEEL_DOWN, win32api.MAKELONG(-480, -270))

        # Button messages keep using target-client coordinates.
        self.interaction.mouse_up()
        self.post_message.assert_called_with(200, win32con.WM_LBUTTONUP, 0, win32api.MAKELONG(12, 15))

    def test_scroll_without_position_reuses_last_mouse_position(self):
        self.interaction.move(20, 30)
        self.interaction.scroll(0, 0, -1)

        self.post_message.assert_called_with(
            200, win32con.WM_MOUSEWHEEL, self.WHEEL_DOWN, win32api.MAKELONG(-480, -270))

    def test_scroll_skipped_when_screen_position_unresolved(self):
        self.client_to_screen.side_effect = OSError('invalid window')

        self.interaction.scroll(20, 30, -1)

        self.assertEqual(self.wheel_calls(), [])


if __name__ == '__main__':
    unittest.main()
