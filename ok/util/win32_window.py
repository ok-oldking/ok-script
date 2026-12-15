"""Win32 window discovery and geometry. Import these names through ok.util.window."""
import ctypes
import ctypes.wintypes
import os
import platform
import re
import sys
import time
from typing import NamedTuple

import psutil
import win32api
import win32con
import win32gui
import win32process

from ok.util.logger import Logger
from ok.util.window import (DWMWA_EXTENDED_FRAME_BOUNDS, MDT_EFFECTIVE_DPI, WGC_NO_BORDER_MIN_BUILD,
                            _match_class_name, compare_path_safe, get_player_id_from_cmdline)

user32 = ctypes.WinDLL('user32', use_last_error=True)

logger = Logger.get_logger("capture")

WINDOWS_BUILD_NUMBER = int(platform.version().split(".")[-1])


def windows_graphics_available():
    logger.info(
        f"check available WINDOWS_BUILD_NUMBER:{WINDOWS_BUILD_NUMBER} >= {WGC_NO_BORDER_MIN_BUILD} {WINDOWS_BUILD_NUMBER >= WGC_NO_BORDER_MIN_BUILD}")
    if WINDOWS_BUILD_NUMBER >= WGC_NO_BORDER_MIN_BUILD:
        try:
            from ok.rotypes import idldsl
            from ok.rotypes.roapi import GetActivationFactory
            from ok.rotypes.Windows.Graphics.Capture import IGraphicsCaptureItemInterop
            GetActivationFactory('Windows.Graphics.Capture.GraphicsCaptureItem').astype(
                IGraphicsCaptureItemInterop)
            return True
        except Exception as e:
            logger.error(f'check available failed: {e}', exception=e)
            return False


def is_window_minimized(hWnd):
    return user32.IsIconic(hWnd) != 0


def get_exe_by_hwnd(hwnd):
    try:
        if not win32gui.IsWindow(hwnd):
            return "", "", ""
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid <= 0:
            return "", "", ""

        try:
            process = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return "", "", ""

        try:
            name = process.name()
        except (psutil.AccessDenied, psutil.NoSuchProcess) as e:
            name = ""
            logger.error("get_exe_by_hwnd process.name() error", e)

        try:
            exe = process.exe()
        except (psutil.AccessDenied, psutil.NoSuchProcess) as e:
            exe = ""
            logger.error("get_exe_by_hwnd process.exe() error", e)

        try:
            cmdline = process.cmdline()
        except (psutil.AccessDenied, psutil.NoSuchProcess) as e:
            cmdline = ""
            logger.error("get_exe_by_hwnd process.cmdline() error", e)

        return name, exe, cmdline
    except Exception as e:
        logger.error('get_exe_by_hwnd error', e)
        return "", "", ""


def get_window_bounds(hwnd):
    try:
        extended_frame_bounds = ctypes.wintypes.RECT()
        ctypes.windll.dwmapi.DwmGetWindowAttribute(
            hwnd,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(extended_frame_bounds),
            ctypes.sizeof(extended_frame_bounds),
        )
        client_x, client_y, client_width, client_height = win32gui.GetClientRect(hwnd)
        window_left, window_top, window_right, window_bottom = win32gui.GetWindowRect(hwnd)
        window_width = window_right - window_left
        window_height = window_bottom - window_top
        client_x, client_y = win32gui.ClientToScreen(hwnd, (client_x, client_y))
        monitor = user32.MonitorFromWindow(hwnd, 2)

        dpiX = ctypes.c_uint()
        dpiY = ctypes.c_uint()
        ctypes.windll.shcore.GetDpiForMonitor(monitor, MDT_EFFECTIVE_DPI, ctypes.byref(dpiX), ctypes.byref(dpiY))
        return client_x, client_y, window_width, window_height, client_width, client_height, dpiX.value / 96
    except Exception as e:
        logger.error(f'get_window_bounds exception', e)
        return 0, 0, 0, 0, 0, 0, 1


def is_foreground_window(hwnd):
    return win32gui.IsWindowVisible(hwnd) and win32gui.GetForegroundWindow() == hwnd


def sort_hwnds_top_to_bottom(hwnds):
    if not hwnds:
        return hwnds

    hwnd_map = {info[0]: info for info in hwnds}
    ordered = []
    seen = set()

    try:
        hwnd = win32gui.GetTopWindow(0)
        while hwnd:
            if hwnd in hwnd_map and hwnd not in seen:
                ordered.append(hwnd_map[hwnd])
                seen.add(hwnd)
                if len(seen) == len(hwnd_map):
                    break
            hwnd = win32gui.GetWindow(hwnd, win32con.GW_HWNDNEXT)
    except Exception as e:
        logger.debug(f'sort_hwnds_top_to_bottom failed: {e}')

    ordered.extend(info for info in hwnds if info[0] not in seen)
    return ordered


class HwndInfo(NamedTuple):
    """A window as ``find_hwnd`` reports it. A tuple, so code that indexes it keeps working."""
    hwnd: int
    full_path: str
    width: int  # client size and position, in screen pixels
    height: int
    x: int
    y: int
    title: str
    class_name: str
    scaling: float


def hwnd_info(hwnd, full_path=None):
    x, y, _, _, width, height, m_scaling = get_window_bounds(hwnd)
    return HwndInfo(hwnd, full_path, width, height, x, y, win32gui.GetWindowText(hwnd),
                    win32gui.GetClassName(hwnd), m_scaling)


def _is_usable(hwnd):
    return win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd) and win32gui.IsWindowEnabled(hwnd)


def _clickable_child_hwnds(parent_info, known_hwnds, top_hwnd_class=None):
    """The parent's visible child controls (of ``top_hwnd_class`` when given), deepest first."""
    clickable = []

    def append_children(parent):
        child = win32gui.GetTopWindow(parent)
        while child:
            if child not in known_hwnds and _is_usable(child):
                try:
                    child_info = hwnd_info(child, parent_info.full_path)
                    if child_info.width > 0 and child_info.height > 0:
                        append_children(child)
                        if top_hwnd_class is None or _match_class_name(child_info.class_name, top_hwnd_class) >= 0:
                            clickable.append(child_info)
                            known_hwnds.add(child)
                except Exception:
                    pass
            child = win32gui.GetWindow(child, win32con.GW_HWNDNEXT)

    try:
        append_children(parent_info.hwnd)
    except Exception as e:
        logger.debug(f'_clickable_child_hwnds failed for {parent_info.hwnd}: {e}')
    return clickable


def expand_clickable_hwnds(hwnds, main_hwnd=0, top_hwnd_class=None):
    """Put each window's child controls just ahead of it. The main window's own children
    are left out, unless it is the only window."""
    expanded = []
    known_hwnds = {info[0] for info in hwnds}

    for info in hwnds:
        if len(hwnds) == 1 or info[0] != main_hwnd:
            expanded.extend(_clickable_child_hwnds(HwndInfo(*info), known_hwnds, top_hwnd_class))
        expanded.append(info)
    return expanded


def _same_install(path, main_path):
    """True when ``path`` is the main window's exe, or another exe in its folder or below
    (a game's login dialog can run in a helper process next to the game)."""
    if not path or not main_path:
        return False
    path = os.path.normcase(os.path.normpath(path))
    main_path = os.path.normcase(os.path.normpath(main_path))
    return path == main_path or path.startswith(os.path.dirname(main_path) + os.sep)


def find_overlay_hwnds(main, top_hwnd_class):
    """The main window and the overlays that belong to it, top to bottom.

    An overlay is a visible top-level window of a ``top_hwnd_class`` class whose exe is
    the main window's or installed beside it, such as a game's login or agreement
    dialog. Each overlay's child controls of those classes come just ahead of it, so
    capture can paste them over the game and input can tell them from other apps.
    Returns ``[main]`` when there is no overlay.
    """
    main = HwndInfo(*main)
    if not top_hwnd_class:
        return [main]
    overlays = []

    def collect(hwnd, _):
        try:
            if (hwnd != main.hwnd and _is_usable(hwnd)
                    and _match_class_name(win32gui.GetClassName(hwnd), top_hwnd_class) >= 0):
                full_path = get_exe_by_hwnd(hwnd)[1]
                if _same_install(full_path, main.full_path):
                    overlays.append(hwnd_info(hwnd, full_path))
        except Exception as e:
            logger.debug(f'find_overlay_hwnds skipped {hwnd}: {e}')
        return True

    win32gui.EnumWindows(collect, None)
    if not overlays:
        return [main]
    return expand_clickable_hwnds(sort_hwnds_top_to_bottom(overlays + [main]), main.hwnd, top_hwnd_class)


def show_title_bar(hwnd):
    try:
        current_style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
        if current_style & win32con.WS_CAPTION:
            logger.info(f"Window '{hwnd}' already has a title bar.")
            return True
        new_style = current_style | win32con.WS_CAPTION
        new_style &= ~win32con.WS_POPUP
        win32gui.SetWindowLong(hwnd, win32con.GWL_STYLE, new_style)
        win32gui.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                              win32con.SWP_FRAMECHANGED | win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW)
        updated_style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
        time.sleep(0.01)
        if updated_style & win32con.WS_CAPTION:
            logger.info(f"Title bar shown for window '{hwnd}'.")
            return True
        else:
            logger.info(f"Failed to show title bar for window '{hwnd}'.")
            return False
    except Exception as e:
        print(f"Error showing title bar for window '{hwnd}': {e}")
        return False


# Frame styles hide_title_bar removes to make the client area the whole window.
_FRAME_STYLE = (win32con.WS_CAPTION | win32con.WS_THICKFRAME | win32con.WS_SYSMENU
                | win32con.WS_MINIMIZEBOX | win32con.WS_MAXIMIZEBOX)
_FRAME_EX_STYLE = (win32con.WS_EX_DLGMODALFRAME | win32con.WS_EX_CLIENTEDGE | win32con.WS_EX_STATICEDGE
                   | win32con.WS_EX_WINDOWEDGE)


def set_window_style(hwnd, style, ex_style):
    """Set the window's style and extended style and redraw its frame."""
    try:
        win32gui.SetWindowLong(hwnd, win32con.GWL_STYLE, style)
        win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, ex_style)
        win32gui.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                              win32con.SWP_FRAMECHANGED | win32con.SWP_NOMOVE | win32con.SWP_NOSIZE
                              | win32con.SWP_NOZORDER | win32con.SWP_SHOWWINDOW)
        time.sleep(0.01)
        return True
    except Exception as e:
        logger.error(f"set_window_style failed for window '{hwnd}'", e)
        return False


def hide_title_bar(hwnd):
    """Make the window borderless: no title bar and no resize frame.

    Returns the ``(style, ex_style)`` it had before, for :func:`set_window_style`, or None on failure.
    """
    try:
        style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if not set_window_style(hwnd, style & ~_FRAME_STYLE, ex_style & ~_FRAME_EX_STYLE):
            return None
        if win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE) & win32con.WS_CAPTION:
            logger.warning(f"Failed to hide the title bar of window '{hwnd}'.")
            return None
        logger.info(f"Title bar hidden for window '{hwnd}'.")
        return style, ex_style
    except Exception as e:
        logger.error(f"hide_title_bar failed for window '{hwnd}'", e)
        return None


def resize_window(hwnd, width, height):
    if not hwnd:
        logger.info("Invalid window handle provided.")
        return False
    try:
        SWP_SHOWWINDOW = 0x0040
        SWP_NOZORDER = 0x0004
        SWP_NOREPOSITION = 0x0002
        user32.SetWindowPos(hwnd, None, 0, 0, width, height, SWP_SHOWWINDOW | SWP_NOZORDER | SWP_NOREPOSITION)
        time.sleep(0.01)

        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        window_width = right - left
        window_height = bottom - top
        screen_width = win32api.GetSystemMetrics(win32con.SM_CXSCREEN)
        screen_height = win32api.GetSystemMetrics(win32con.SM_CYSCREEN)

        center_x = (screen_width - window_width) // 2
        center_y = (screen_height - window_height) // 2
        SWP_NOSIZE = 0x0001

        user32.SetWindowPos(hwnd, None, center_x, center_y, 0, 0,
                            SWP_NOSIZE | SWP_NOZORDER | SWP_SHOWWINDOW)
        
        start_time = time.time()
        while time.time() - start_time < 5:
            n_left, n_top, n_right, n_bottom = win32gui.GetWindowRect(hwnd)
            n_width = n_right - n_left
            n_height = n_bottom - n_top
            if n_width == width and n_height == height and n_left == center_x and n_top == center_y:
                break
            time.sleep(0.1)
        
        time.sleep(0.5)
        
        logger.info(f"Window with handle {hwnd} resized to {width}x{height} and centered at ({center_x}, {center_y}).")
        return True
    except Exception as e:
        logger.error(f"Error resizing and centering window with handle {hwnd}: {e}")
        return False


def enum_child_windows(biggest, frame_aspect_ratio, frame_width, frame_height):
    ratio_match = []

    def child_callback(hwnd, _):
        visible = win32gui.IsWindowVisible(hwnd)
        parent = win32gui.GetParent(hwnd)
        rect = win32gui.GetWindowRect(hwnd)
        real_width = rect[2] - rect[0]
        real_height = rect[3] - rect[1]
        if visible and real_height > 0:
            ratio = real_width / real_height
            difference = abs(ratio - frame_aspect_ratio)
            support = difference <= 0.01 * frame_aspect_ratio
            percent = (real_width * real_height) / (biggest[2] * biggest[3]) if biggest[2] * biggest[3] > 0 else 0
            x_offset = rect[0] - biggest[4]
            y_offset = rect[1] - biggest[5]
            if support and percent >= 0.7 or (frame_width == real_width and real_width >= frame_width) or (
                    frame_height == real_height and real_height >= frame_height):
                ratio_match.append((difference, (x_offset, y_offset, real_width, real_height)))
        return True

    win32gui.EnumChildWindows(biggest[0], child_callback, None)

    if ratio_match:
        ratio_match.sort(key=lambda x: x[0])
        return ratio_match[0][1]
    return None


def find_hwnd(title, exe_names, frame_width, frame_height, player_id=-1, class_name=None,
              selected_hwnd=0, top_hwnd_class=None, last_hwnd=0):
    if exe_names is None and title is None:
        return None, 0, None, 0, 0, 0, 0, []
    if isinstance(exe_names, str):
        exe_names = [exe_names]
    frame_aspect_ratio = frame_width / frame_height if frame_height != 0 else 0

    def is_match(hwnd, results):
        if not win32gui.IsWindow(hwnd) or not win32gui.IsWindowEnabled(hwnd):
            return True

        cname = win32gui.GetClassName(hwnd)
        if class_name is None:
            if not win32gui.IsWindowVisible(hwnd):
                return True
        elif _match_class_name(cname, class_name) < 0:
            return True

        text = win32gui.GetWindowText(hwnd)
        if title:
            if isinstance(title, str):
                if title != text:
                    return True
            elif not re.search(title, text):
                return True

        name, full_path, cmdline = get_exe_by_hwnd(hwnd)

        if exe_names:
            if not name or not any((compare_path_safe(name, exe_name) or compare_path_safe(exe_name, full_path)) for exe_name in exe_names):
                return True

        if player_id != -1 and player_id != get_player_id_from_cmdline(cmdline):
            logger.warning(f'player id check failed,cmdline {cmdline} {get_player_id_from_cmdline(cmdline)} != {player_id}')
            return True

        x, y, _, _, width, height, m_scaling = get_window_bounds(hwnd)
        if width <= 10 or height <= 10:
            return True
        # logger.debug(f'find_hwnd EnumWindows selected_hwnd {selected_hwnd} {results}')
        results.append(HwndInfo(hwnd, full_path, width, height, x, y, text, cname, m_scaling))
        return True

    results = []
    win32gui.EnumWindows(is_match, results)
    # logger.debug(f'find_hwnd EnumWindows selected_hwnd {selected_hwnd} {results}')
    if not results:
        return None, 0, None, 0, 0, 0, 0, []

    def area(info):
        return info.width * info.height

    w_biggest = max(results, key=area)
    w_selected = next((r for r in results if 0 < selected_hwnd == r.hwnd), None)
    w_last = next((r for r in results if 0 < last_hwnd == r.hwnd), None)

    biggest = w_biggest
    if w_selected:
        biggest = w_selected
    elif w_last and area(w_biggest) <= area(w_last) * 1.1:
        biggest = w_last

    results = find_overlay_hwnds(biggest, top_hwnd_class)

    x_offset, y_offset, real_width, real_height = 0, 0, biggest.width, biggest.height
    if class_name is None and frame_aspect_ratio != 0:
        matching_child = enum_child_windows(biggest, frame_aspect_ratio, frame_width, frame_height)
        if matching_child is not None:
            x_offset, y_offset, real_width, real_height = matching_child
        if real_width < 10 or real_height < 10:
            logger.error(f'find_hwnd real_width, real_height too small return None {frame_width, frame_height} {biggest} {x_offset, y_offset, real_width, real_height}')
            return None, 0, None, 0, 0, 0, 0, []

    # logger.debug(f'find_hwnd {results}')

    return biggest.title, biggest.hwnd, biggest.full_path, x_offset, y_offset, real_width, real_height, results

def find_all_visible_windows():
    windows = []
    
    def callback(hwnd, extra):
        if not win32gui.IsWindowVisible(hwnd):
            return True
            
        exStyle = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        WS_EX_TOOLWINDOW = 0x00000080
        if exStyle & WS_EX_TOOLWINDOW:
            return True
            
        title = win32gui.GetWindowText(hwnd)
        if not title or not str(title).strip():
            return True
            
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid <= 0:
                return True
            process = psutil.Process(pid)
            exe_name = process.name()
            exe_full_path = process.exe()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return True
        except Exception:
            exe_name = ""
            exe_full_path = ""
            
        windows.append((hwnd, title, exe_name, exe_full_path))
        return True
        
    win32gui.EnumWindows(callback, None)
    return windows
