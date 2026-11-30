import unittest

from ok.device.interaction_methods import drag


class DragPathTest(unittest.TestCase):
    def test_ends_exactly_at_the_end_point(self):
        for end in [(300, 100), (-250, 40), (13, -7), (1000, 1000)]:
            points = drag.drag_path(0, 0, *end, 0.5)
            self.assertEqual(end, points[-1])

    def test_crosses_the_drag_threshold_in_small_steps(self):
        points = drag.drag_path(0, 0, 400, 0, 0.5)
        threshold = drag.drag_threshold()
        self.assertLessEqual(points[0][0], threshold)  # the first move stays under the threshold
        self.assertGreater(points[2][0], threshold)  # and the third crosses it

    def test_eased_moves_are_slow_at_both_ends(self):
        points = drag.drag_path(0, 0, 1000, 0, 0.5)[3:]
        gaps = [b[0] - a[0] for a, b in zip(points, points[1:])]
        mid = gaps[len(gaps) // 2]
        self.assertLess(gaps[0], mid)
        self.assertLess(gaps[-1], mid)

    def test_duration_sets_the_number_of_moves(self):
        short = drag.drag_path(0, 0, 2000, 0, 0.1)
        long = drag.drag_path(0, 0, 2000, 0, 1.0)
        self.assertGreater(len(long), len(short) * 5)

    def test_no_repeated_points(self):
        points = drag.drag_path(0, 0, 3, 3, 1.0)
        self.assertEqual(len(points), len(set(points)))
        self.assertEqual((3, 3), points[-1])

    def test_zero_length_drag(self):
        self.assertEqual([(5, 5)], drag.drag_path(5, 5, 5, 5, 0.5))


class PerformDragTest(unittest.TestCase):
    def run_drag(self, **kwargs):
        events, sleeps = [], []
        drag.perform_drag(10, 20, 200, 80, kwargs.pop('duration', 0.3),
                          move=lambda x, y: events.append(('hover', x, y)),
                          move_held=lambda x, y: events.append(('move', x, y)),
                          down=lambda x, y: events.append(('down', x, y)),
                          up=lambda x, y: events.append(('up', x, y)),
                          sleep=sleeps.append, **kwargs)
        return events, sleeps

    def test_sequence(self):
        events, sleeps = self.run_drag()
        self.assertEqual(('hover', 10, 20), events[0])
        self.assertEqual(('down', 10, 20), events[1])
        self.assertEqual(('up', 200, 80), events[-1])
        moves = [e for e in events if e[0] == 'move']
        self.assertEqual(('move', 200, 80), moves[-1])  # released after hovering on the end point
        self.assertEqual(drag.HOVER, sleeps[0])
        self.assertEqual(drag.HOLD, sleeps[1])

    def test_settle_keeps_the_button_down_on_the_end_point(self):
        events, sleeps = self.run_drag(settle_time=0.35)
        tail = events[-5:-1]
        self.assertEqual([('move', 200, 80)] * 4, tail)
        self.assertAlmostEqual(0.35, sum(sleeps[-4:]))

    def test_releases_when_a_move_raises(self):
        events = []

        def move_held(x, y):
            raise RuntimeError('window closed')

        with self.assertRaises(RuntimeError):
            drag.perform_drag(0, 0, 100, 0, 0.2, move=lambda x, y: None, move_held=move_held,
                              down=lambda x, y: events.append('down'), up=lambda x, y: events.append('up'),
                              sleep=lambda s: None)
        self.assertEqual(['down', 'up'], events)


if __name__ == '__main__':
    unittest.main()
