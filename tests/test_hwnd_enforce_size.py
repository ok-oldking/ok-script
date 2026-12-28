import unittest

from ok.device.capture_methods.hwnd_window import (HwndWindow, ENFORCE_MAX_INTERVAL, ENFORCE_MIN_INTERVAL,
                                                   ENFORCE_STABLE_TIME)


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

    def start(self, window, t0=1000.0):
        window.enforce_size((1920, 1080))
        window._enforce_last_resize = t0

    def game_switches(self, w, now, size=(5120, 2160)):
        w.client_width, w.client_height = size
        w.report_frame_size(*size, now=now)

    def test_resizes_back_after_wrong_frame(self):
        w = make_window(1920, 1080)
        self.start(w)
        w.report_frame_size(1920, 1080, now=1001)
        self.assertFalse(w.check_enforced_size(now=1001))

        self.game_switches(w, 1007.0)
        self.assertFalse(w.check_enforced_size(now=1007.0))  # first seen: wait for the switch to settle
        w.report_frame_size(5120, 2160, now=1007.5)
        self.assertFalse(w.check_enforced_size(now=1007.5))
        w.report_frame_size(5120, 2160, now=1008.1)
        self.assertTrue(w.check_enforced_size(now=1008.1))
        self.assertEqual([((1920, 1080), True)], w.resize_calls)
        self.assertEqual((1920, 1080), (w.client_width, w.client_height))

    def test_no_resize_without_fresh_frame(self):
        w = make_window(1920, 1080)
        self.start(w)
        # The window changed but no frame was captured since: nothing to act on.
        w.client_width, w.client_height = 5120, 2160
        for i in range(20):
            self.assertFalse(w.check_enforced_size(now=1001 + i))
        # A frame from before the last resize is stale.
        w.report_frame_size(5120, 2160, now=999)
        for i in range(5):
            self.assertFalse(w.check_enforced_size(now=1030 + i))
        self.assertEqual([], w.resize_calls)

    def test_cropped_frame_with_right_client_size_is_left_alone(self):
        w = make_window(1920, 1080)
        self.start(w)
        for i in range(20):
            w.report_frame_size(1900, 1060, now=1001 + i)
            self.assertFalse(w.check_enforced_size(now=1001 + i))
        self.assertEqual([], w.resize_calls)

    def test_keeps_retrying_with_growing_interval(self):
        w = make_window(1920, 1080)
        self.start(w)
        now = 1000.0
        times = []
        while now < 1000 + 600:
            now += 0.2
            # The game always switches back right after a resize.
            self.game_switches(w, now)
            if w.check_enforced_size(now=now):
                times.append(now)
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertGreater(len(times), 5)  # never gives up
        self.assertTrue(all(b >= a - 0.01 for a, b in zip(gaps, gaps[1:])), gaps)  # never shrinks
        self.assertLessEqual(max(gaps), ENFORCE_MAX_INTERVAL + 0.5)
        self.assertGreaterEqual(gaps[-1], ENFORCE_MAX_INTERVAL)

    def test_interval_resets_after_size_held(self):
        w = make_window(1920, 1080)
        self.start(w)
        for t in (1002.0, 1002.6, 1003.2):
            self.game_switches(w, t)
            w.check_enforced_size(now=t)
        self.assertEqual(1, len(w.resize_calls))
        self.assertEqual(ENFORCE_MIN_INTERVAL * 2, w._enforce_interval)

        w.report_frame_size(1920, 1080, now=1003.2 + ENFORCE_STABLE_TIME)
        w.check_enforced_size(now=1003.2 + ENFORCE_STABLE_TIME)
        self.assertEqual(ENFORCE_MIN_INTERVAL, w._enforce_interval)

    def test_ignores_missing_window(self):
        w = make_window(5120, 2160)
        self.start(w)
        w.exists = False
        for i in range(20):
            w.report_frame_size(5120, 2160, now=1005 + i)
            self.assertFalse(w.check_enforced_size(now=1005 + i))
        self.assertEqual([], w.resize_calls)


if __name__ == '__main__':
    unittest.main()
