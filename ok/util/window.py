"""Window helpers shared by every platform.

The pure helpers below work everywhere. Native window discovery and geometry
(``find_hwnd``, ``get_window_bounds``, ``resize_window`` ...) come from a
per-OS back end that is loaded on first use:

* Windows: :mod:`ok.util.win32_window`
* other systems: the fallbacks in this module, which report that no native
  window was found, so ADB, browser and image capture keep working.

To support another desktop OS, add a back end module with the names in
``NATIVE_WINDOW_API`` and select it in ``_native_backend``.
"""
import re

from ok.util.os_support import IS_WINDOWS

MDT_EFFECTIVE_DPI = 0
DWMWA_EXTENDED_FRAME_BOUNDS = 9
WGC_NO_BORDER_MIN_BUILD = 20348
WGC_MIN_BUILD = 19041


def is_blank(image):
    return not image.any()


def find_display(hmonitor, displays):
    for display in displays:
        if display.hmonitor == hmonitor:
            return display
    raise ValueError("Display not found")


def ratio_text_to_number(supported_ratio):
    supported_ratio_list = [int(i) for i in supported_ratio.split(':')]
    return supported_ratio_list[0] / supported_ratio_list[1]


def compare_path_safe(str1, str2):
    if str1 is None and str2 is None:
        return True
    if str1 is None or str2 is None:
        return False
    return str1.replace('\\', '/').lower() == str2.replace('\\', '/').lower()


def get_player_id_from_cmdline(cmdline):
    # MuMu can put --restart-last-pid before its instance index.
    for i, arg in enumerate(cmdline[:-1]):
        if arg == '-v' and cmdline[i + 1].isdigit():
            return int(cmdline[i + 1])
    for i in range(len(cmdline)):
        if i != 0:
            if cmdline[i].isdigit():
                return int(cmdline[i])
    for i in range(len(cmdline)):
        if i != 0:
            value = re.search(r'index=(\d+)', cmdline[i])
            if value is not None:
                return int(value.group(1))
    return 0


def _match_class_name(hwnd_class, patterns):
    if patterns is None:
        return -1
    if not isinstance(patterns, list):
        patterns = [patterns]
    for i, pattern in enumerate(patterns):
        if isinstance(pattern, str):
            if hwnd_class == pattern:
                return i
        elif re.search(pattern, hwnd_class):
            return i
    return -1


class _NoNativeWindows:
    """Fallback back end for systems without a native window implementation."""
    WINDOWS_BUILD_NUMBER = -1

    @staticmethod
    def windows_graphics_available():
        return False

    @staticmethod
    def is_window_minimized(hwnd):
        return False

    @staticmethod
    def get_exe_by_hwnd(hwnd):
        return "", "", ""

    @staticmethod
    def get_window_bounds(hwnd):
        return 0, 0, 0, 0, 0, 0, 1

    @staticmethod
    def is_foreground_window(hwnd):
        return False

    @staticmethod
    def sort_hwnds_top_to_bottom(hwnds):
        return hwnds

    @staticmethod
    def expand_clickable_hwnds(hwnds, main_hwnd=0, top_hwnd_class=None):
        return list(hwnds)

    @staticmethod
    def find_overlay_hwnds(main, top_hwnd_class):
        return [main]

    @staticmethod
    def show_title_bar(hwnd):
        return False

    @staticmethod
    def hide_title_bar(hwnd):
        return None

    @staticmethod
    def set_window_style(hwnd, style, ex_style):
        return False

    @staticmethod
    def resize_window(hwnd, width, height):
        return False

    @staticmethod
    def enum_child_windows(biggest, frame_aspect_ratio, frame_width, frame_height):
        return None

    @staticmethod
    def find_hwnd(title, exe_names, frame_width, frame_height, player_id=-1, class_name=None,
                  selected_hwnd=0, top_hwnd_class=None, last_hwnd=0):
        return None, 0, None, 0, 0, 0, 0, []

    @staticmethod
    def find_all_visible_windows():
        return []


NATIVE_WINDOW_API = frozenset(
    name for name in vars(_NoNativeWindows) if not name.startswith('_')
) | {'user32'}


def _native_backend():
    if IS_WINDOWS:
        from ok.util import win32_window
        return win32_window
    return _NoNativeWindows


def __getattr__(name):
    if name in NATIVE_WINDOW_API:
        backend = _native_backend()
        try:
            return getattr(backend, name)
        except AttributeError:
            pass
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
