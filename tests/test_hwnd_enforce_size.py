import unittest

from ok.device.capture_methods.hwnd_window import HwndWindow


def make_window(width, height):
    """HwndWindow without __init__ (no window lookup thread); try_resize_to just sets the size."""
    window = HwndWindow.__new__(HwndWindow)
    window.hwnd = 1
    window.exists = True
    window.window_width = width + 22
    window.client_width, window.client_height = width, height
    window._enforced_size = None
    window.resize_calls = []

    def try_resize_to(sizes, force=False):
        window.resize_calls.append((tuple(sizes[0]), force))
        window.client_width, window.client_height = sizes[0]
        return True

    window.try_resize_to = try_resize_to
    return window


class TestEnforceSize(unittest.TestCase):

    def start(self, window, t0=1000.0, **kwargs):
        window.enforce_size((1920, 1080), **kwargs)
        window._enforce_until += t0 - window._enforce_last_resize
        window._enforce_last_resize = t0

    def test_resizes_back_after_game_reverts(self):
        w = make_window(1920, 1080)
        self.start(w)
        self.assertFalse(w.check_enforced_size(now=1001))

        # The game switches back to full screen.
        w.client_width, w.client_height = 5120, 2160
        self.assertFalse(w.check_enforced_size(now=1007.0))  # first seen: wait for the switch to settle
        self.assertFalse(w.check_enforced_size(now=1007.5))
        self.assertTrue(w.check_enforced_size(now=1008.1))
        self.assertEqual([((1920, 1080), True)], w.resize_calls)
        self.assertEqual((1920, 1080), (w.client_width, w.client_height))

    def test_rate_limited_and_retry_capped(self):
        w = make_window(1920, 1080)
        self.start(w, max_retries=2)
        now = 1010.0
        for _ in range(10):
            w.client_width, w.client_height = 5120, 2160
            for _ in range(20):
                now += 0.2
                w.check_enforced_size(now=now)
        self.assertEqual(2, len(w.resize_calls))
        self.assertIsNone(w._enforced_size)

    def test_stops_after_duration(self):
        w = make_window(1920, 1080)
        self.start(w, duration=60)
        w.client_width, w.client_height = 5120, 2160
        self.assertFalse(w.check_enforced_size(now=1061))
        self.assertFalse(w.check_enforced_size(now=1063))
        self.assertEqual([], w.resize_calls)
        self.assertIsNone(w._enforced_size)

    def test_ignores_missing_window(self):
        w = make_window(5120, 2160)
        self.start(w)
        w.exists = False
        for i in range(20):
            self.assertFalse(w.check_enforced_size(now=1005 + i))
        self.assertEqual([], w.resize_calls)


if __name__ == '__main__':
    unittest.main()
