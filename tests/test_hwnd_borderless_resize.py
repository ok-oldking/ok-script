import unittest
from unittest.mock import patch

import ok.device.capture_methods.hwnd_window as hwnd_module
from ok.device.capture_methods.hwnd_window import HwndWindow

SCREEN = (5120, 2160)
FRAME = (22, 56)  # border width, title bar + border height


class FakeDesktop:
    """One window on a 5120x2160 screen, with a frame unless made borderless."""

    def __init__(self, client=(2560, 1440)):
        self.client = client
        self.framed = True
        self.calls = []

    def frame(self):
        return FRAME if self.framed else (0, 0)

    def bounds(self, hwnd):
        border, title = self.frame()
        return 0, 0, self.client[0] + border, self.client[1] + title, self.client[0], self.client[1], 1.5

    def resize(self, hwnd, width, height):
        border, title = self.frame()
        self.client = (width - border, height - title)
        self.calls.append(('resize', width, height))

    def hide(self, hwnd):
        self.framed = False
        self.calls.append(('hide',))
        return 1, 2

    def show(self, hwnd):
        self.calls.append(('show',))
        return True

    def restore(self, hwnd, style, ex_style):
        self.framed = True
        self.calls.append(('restore', style, ex_style))
        return True


def make_window(desktop):
    window = HwndWindow.__new__(HwndWindow)
    window.hwnd = 7
    window._style_before_borderless = None

    def update():
        _, _, window.window_width, window.window_height, window.width, window.height, _ = desktop.bounds(7)

    window.do_update_window_size = update
    update()
    return window


class TestBorderlessResize(unittest.TestCase):
    def run_resize(self, desktop, window, sizes):
        with patch.object(hwnd_module, 'get_window_bounds', desktop.bounds), \
                patch.object(hwnd_module, 'resize_window', desktop.resize), \
                patch.object(hwnd_module, 'hide_title_bar', desktop.hide), \
                patch.object(hwnd_module, 'show_title_bar', desktop.show), \
                patch.object(hwnd_module, 'set_window_style', desktop.restore), \
                patch.object(hwnd_module.win32api, 'GetSystemMetrics', lambda i: SCREEN[i]):
            return window.try_resize_to(sizes, force=True)

    def test_size_that_fits_with_frame_keeps_the_title_bar(self):
        desktop = FakeDesktop()
        self.assertTrue(self.run_resize(desktop, make_window(desktop), [(1920, 1080)]))
        self.assertTrue(desktop.framed)
        self.assertEqual((1920, 1080), desktop.client)

    def test_full_height_size_hides_the_title_bar(self):
        desktop = FakeDesktop()
        self.assertTrue(self.run_resize(desktop, make_window(desktop), [(3840, 2160)]))
        self.assertFalse(desktop.framed)
        self.assertEqual((3840, 2160), desktop.client)
        self.assertEqual(('resize', 3840, 2160), desktop.calls[-1])

    def test_a_framed_size_later_in_the_list_wins_over_borderless(self):
        desktop = FakeDesktop(client=(1280, 720))
        self.assertTrue(self.run_resize(desktop, make_window(desktop), [(3840, 2160), (2560, 1440)]))
        self.assertTrue(desktop.framed)
        self.assertEqual((2560, 1440), desktop.client)

    def test_framed_size_after_borderless_restores_the_old_style(self):
        desktop = FakeDesktop()
        window = make_window(desktop)
        self.run_resize(desktop, window, [(3840, 2160)])
        self.assertTrue(self.run_resize(desktop, window, [(1920, 1080)]))
        self.assertIn(('restore', 1, 2), desktop.calls)
        self.assertTrue(desktop.framed)
        self.assertEqual((1920, 1080), desktop.client)

    def test_size_larger_than_the_screen_fails(self):
        desktop = FakeDesktop()
        self.assertFalse(self.run_resize(desktop, make_window(desktop), [(5760, 3240)]))
        self.assertNotIn(('hide',), desktop.calls)
        self.assertEqual((2560, 1440), desktop.client)


if __name__ == '__main__':
    unittest.main()
