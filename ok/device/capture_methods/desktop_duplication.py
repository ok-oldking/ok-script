import threading
import time

import cv2
import win32api
import win32con

from ok import _native
from ok.device.capture_methods.bitblt_utils import NATIVE_RETRY_DELAY
from ok.util.logger import Logger
from ok.util.window import find_display

from ok.device.capture_methods.base import BaseWindowsCaptureMethod

logger = Logger.get_logger(__name__)

class DesktopDuplicationCaptureMethod(BaseWindowsCaptureMethod):
    name = "Direct3D Desktop Duplication"
    foreground_only = True
    short_description = "foreground only, bound to display"
    description = (
            "\nDuplicates the desktop using Direct3D. "
            + "\nIt can record OpenGL and Hardware Accelerated windows. "
            + "\nOverlapping windows will show up and can't record across displays. "
            + "\nThis option may not be available for hybrid GPU laptops, "
            + "\nsee D3DDD-Note-Laptops.md for a solution. "
    )

    def __init__(self, hwnd_window: 'HwndWindow'):
        super().__init__(hwnd_window)
        self.lock = threading.Lock()
        self.native = _native.DesktopDuplication() if _native.DesktopDuplication else None
        self.desktop_duplication = None
        self.native_retry_at = 0.0

    def do_get_frame(self):
        with self.lock:
            return self._capture()

    def _capture(self):
        hwnd = self.hwnd_window.hwnd
        if hwnd == 0:
            return None

        hmonitor = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
        if not hmonitor:
            return None

        left = self.hwnd_window.x
        top = self.hwnd_window.y
        right = left + self.hwnd_window.width
        bottom = top + self.hwnd_window.height
        if self.native is not None and time.monotonic() >= self.native_retry_at:
            if self.desktop_duplication is not None:
                # Release the fallback duplication before the native one reopens the output.
                self.desktop_duplication.stop()
                self.desktop_duplication = None
            try:
                bgra = self.native.capture(int(hmonitor), left, top, right - left, bottom - top)
                return None if bgra is None else cv2.cvtColor(bgra, cv2.COLOR_BGRA2BGR)
            except ValueError:
                # A window can briefly straddle outputs while being moved.
                return None
            except (RuntimeError, OSError) as exc:
                # Errors such as a UAC secure desktop are often transient.
                logger.warning(f'Native desktop duplication failed, using d3dshot for '
                               f'{NATIVE_RETRY_DELAY:g}s: {exc}')
                self.native.close()
                self.native_retry_at = time.monotonic() + NATIVE_RETRY_DELAY
        if self.desktop_duplication is None:
            import d3dshot
            self.desktop_duplication = d3dshot.create(capture_output="numpy")
        self.desktop_duplication.display = find_display(hmonitor, self.desktop_duplication.displays)
        screenshot = self.desktop_duplication.screenshot((left, top, right, bottom))
        if screenshot is None:
            return None
        return cv2.cvtColor(screenshot, cv2.COLOR_RGB2BGR)

    def close(self):
        with self.lock:
            if self.native is not None:
                self.native.close()
            if self.desktop_duplication is not None:
                self.desktop_duplication.stop()
                self.desktop_duplication = None
