# Capture back ends. Methods that work on every OS are imported unconditionally;
# Win32 window capture (BitBlt, WGC, DXGI, HWND tracking, browser windows) is
# only imported on Windows. Add another OS's capture methods in its own block.
from ok.util.os_support import IS_WINDOWS, IS_MACOS

from ok.device.capture_methods.adb import ADBCaptureMethod
from ok.device.capture_methods.base import CAPTURE_BUSY_WAIT, BaseCaptureMethod, BaseWindowsCaptureMethod
from ok.device.capture_methods.image import ImageCaptureMethod
from ok.device.capture_methods.nemu_ipc import NemuIpcCaptureMethod
from ok.device.capture_methods.types import ColorChannel, ImageShape, decimal, is_digit, is_valid_hwnd

if IS_WINDOWS:
    from ok.device.capture_methods.bitblt import BitBltCaptureMethod, ForegroundBitBltCaptureMethod
    from ok.device.capture_methods.bitblt_utils import (
        BGRA_CHANNEL_COUNT,
        PBYTE,
        PW_CLIENT_ONLY,
        PW_RENDERFULLCONTENT,
        BitBltCtxDummy,
        capture_by_bitblt,
        capture_desktop_by_bitblt,
        clean_up_bitblt,
        clean_up_desktop_bitblt,
        composite_hwnds,
        get_crop_point,
        parse_reg_flag,
        try_delete_dc,
    )
    from ok.device.capture_methods.browser import BrowserCaptureMethod, BrowserWGC, BrowserWindowAdapter
    from ok.device.capture_methods.desktop_duplication import DesktopDuplicationCaptureMethod
    from ok.device.capture_methods.hwnd_window import HwndWindow, check_pos, get_monitors_bounds, get_mute_state, is_window_in_screen_bounds, set_mute_state
    from ok.device.capture_methods.update import get_capture, get_win_graphics_capture, update_capture_method
    from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
    from ok.device.capture_methods.windows_graphics_hdr import WindowsGraphicsCaptureHDRMethod
else:
    from ok.util.os_support import unsupported_class, unsupported_function

    # Stand-ins keep imports and isinstance checks working; using them raises
    # PlatformNotSupportedError.
    HwndWindow = unsupported_class('HwndWindow', 'Windows window capture')
    BrowserCaptureMethod = unsupported_class('BrowserCaptureMethod', 'Browser window capture')
    BitBltCaptureMethod = unsupported_class('BitBltCaptureMethod')
    ForegroundBitBltCaptureMethod = unsupported_class('ForegroundBitBltCaptureMethod')
    DesktopDuplicationCaptureMethod = unsupported_class('DesktopDuplicationCaptureMethod')
    WindowsGraphicsCaptureMethod = unsupported_class('WindowsGraphicsCaptureMethod')
    WindowsGraphicsCaptureHDRMethod = unsupported_class('WindowsGraphicsCaptureHDRMethod')
    update_capture_method = unsupported_function('update_capture_method', 'Windows window capture')
    get_capture = unsupported_function('get_capture', 'Windows window capture')
    get_win_graphics_capture = unsupported_function('get_win_graphics_capture', 'Windows Graphics Capture')

if IS_MACOS:
    from ok.device.capture_methods.screencapturekit import ScreenCaptureKitCaptureMethod
