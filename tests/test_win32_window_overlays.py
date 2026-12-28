import re
import unittest
from unittest.mock import patch

import win32con

from ok.util import win32_window
from ok.util.win32_window import HwndInfo, find_hwnd, find_overlay_hwnds

GAME = r'C:\Games\Game\Game.exe'


class FakeDesktop:
    """Top-level windows in z-order (topmost first), each with optional child controls."""

    def __init__(self):
        self.windows = {}
        self.z_order = []
        self.children = {}

    def add(self, hwnd, class_name, path=GAME, visible=True, enabled=True, parent=0, title=''):
        self.windows[hwnd] = dict(class_name=class_name, path=path, visible=visible, enabled=enabled,
                                  title=title)
        if parent:
            self.children.setdefault(parent, []).append(hwnd)
        else:
            self.z_order.append(hwnd)
        return self

    def _siblings(self, hwnd):
        for siblings in [self.z_order, *self.children.values()]:
            if hwnd in siblings:
                return siblings
        return []

    def get_window(self, hwnd, cmd):
        assert cmd == win32con.GW_HWNDNEXT
        siblings = self._siblings(hwnd)
        index = siblings.index(hwnd) + 1
        return siblings[index] if index < len(siblings) else 0

    def get_top_window(self, parent):
        siblings = self.children.get(parent, []) if parent else self.z_order
        return siblings[0] if siblings else 0

    def enum_windows(self, callback, extra):
        for hwnd in list(self.z_order):
            callback(hwnd, extra)

    def patches(self):
        w = self.windows
        return [
            patch('win32gui.IsWindow', lambda h: h in w),
            patch('win32gui.IsWindowVisible', lambda h: w[h]['visible']),
            patch('win32gui.IsWindowEnabled', lambda h: w[h]['enabled']),
            patch('win32gui.GetClassName', lambda h: w[h]['class_name']),
            patch('win32gui.GetWindowText', lambda h: w[h]['title']),
            patch('win32gui.EnumWindows', self.enum_windows),
            patch('win32gui.GetTopWindow', self.get_top_window),
            patch('win32gui.GetWindow', self.get_window),
            patch.object(win32_window, 'get_exe_by_hwnd',
                         lambda h: (w[h]['path'].rsplit('\\', 1)[-1], w[h]['path'], [])),
            patch.object(win32_window, 'get_window_bounds', lambda h: (0, 0, 0, 0, 800, 600, 1.0)),
        ]

    def __enter__(self):
        self._patches = self.patches()
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()


def main_info(hwnd=1, path=GAME):
    return HwndInfo(hwnd, path, 1920, 1080, 0, 0, 'Game', 'UnrealWindow', 1.0)


class TestFindOverlayHwnds(unittest.TestCase):
    def test_no_top_hwnd_class_means_only_the_main_window(self):
        with FakeDesktop().add(1, 'UnrealWindow'):
            self.assertEqual([main_info()], find_overlay_hwnds(main_info(), None))
            self.assertEqual([main_info()], find_overlay_hwnds(main_info(), []))

    def test_overlays_of_the_game_install_are_listed_top_to_bottom(self):
        desktop = (FakeDesktop()
                   .add(30, '#32770', path=r'C:\Games\Game\sdk\login.exe')  # helper beside the game
                   .add(20, '#32770', path=r'C:\Other\app.exe')  # another app's dialog
                   .add(1, 'UnrealWindow')
                   .add(10, 'CLoginDlg_P_7'))  # under the game, still listed
        with desktop:
            hwnds = find_overlay_hwnds(main_info(), [re.compile('CLoginDlg_P_'), '#32770'])
        self.assertEqual([30, 1, 10], [w.hwnd for w in hwnds])
        self.assertEqual(r'C:\Games\Game\sdk\login.exe', hwnds[0].full_path)

    def test_hidden_disabled_and_unmatched_windows_are_skipped(self):
        desktop = (FakeDesktop()
                   .add(30, '#32770', visible=False)
                   .add(31, '#32770', enabled=False)
                   .add(32, 'Chrome_WidgetWin_1')
                   .add(1, 'UnrealWindow'))
        with desktop:
            self.assertEqual([1], [w.hwnd for w in find_overlay_hwnds(main_info(), ['#32770'])])

    def test_overlay_child_controls_come_before_their_dialog(self):
        desktop = (FakeDesktop()
                   .add(30, '#32770')
                   .add(1, 'UnrealWindow')
                   .add(31, 'Button', parent=30)
                   .add(32, 'Static', parent=30)
                   .add(33, 'Edit', parent=30)  # not a configured class
                   .add(40, 'Button', parent=1))  # the game's own children stay out
        with desktop:
            hwnds = find_overlay_hwnds(main_info(), ['#32770', 'Button', 'Static'])
        self.assertEqual([31, 32, 30, 1], [w.hwnd for w in hwnds])
        self.assertTrue(all(isinstance(w, HwndInfo) for w in hwnds))

    def test_main_window_without_exe_path_has_no_overlays(self):
        with FakeDesktop().add(30, '#32770').add(1, 'UnrealWindow'):
            self.assertEqual([1], [w.hwnd for w in find_overlay_hwnds(main_info(path=None), ['#32770'])])


class TestFindHwndOverlays(unittest.TestCase):
    def test_find_hwnd_returns_the_game_and_its_overlays(self):
        desktop = (FakeDesktop()
                   .add(30, '#32770')
                   .add(1, 'UnrealWindow', title='Game'))
        with desktop:
            title, hwnd, path, _, _, _, _, hwnds = find_hwnd(None, ['Game.exe'], 0, 0, class_name='UnrealWindow',
                                                             top_hwnd_class=['#32770'])
        self.assertEqual(('Game', 1, GAME), (title, hwnd, path))
        self.assertEqual([30, 1], [w.hwnd for w in hwnds])

    def test_an_overlay_class_is_never_taken_as_the_game_window(self):
        desktop = (FakeDesktop()
                   .add(30, '#32770')
                   .add(1, 'UnrealWindow'))
        with desktop:
            _, hwnd, *_ = find_hwnd(None, ['Game.exe'], 0, 0, class_name='UnrealWindow', top_hwnd_class=['#32770'])
        self.assertEqual(1, hwnd)


if __name__ == '__main__':
    unittest.main()
