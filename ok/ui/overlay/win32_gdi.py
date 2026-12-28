"""A click-through Windows overlay rendered with ctypes and Win32 GDI.

Unlike the legacy QWidget overlay, this window owns a small Win32 message loop
and has no Qt dependency.  It can therefore be created by both the Qt app and
the headless runtime.
"""

from __future__ import annotations

import ctypes
import os
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass

from ok import Logger, og
from ok.core.events import communicate
from ok.util.handler import ExitEvent, Handler

logger = Logger.get_logger(__name__)

_UNSET = object()
_POST_MESSAGE_MAX_RETRIES = 3
_POST_MESSAGE_RETRY_DELAY = 0.05
_POST_WARN_INTERVAL = 1.0


@dataclass(frozen=True)
class _RenderSnapshot:
    source_key: object
    source_visible: bool
    x: int
    y: int
    width: int
    height: int
    boxes_enabled: bool
    boxes_active: bool
    blur_images: tuple
    is_alt_down: bool
    pointer_inside: bool
    mouse_position: tuple[int, int]
    click_points: tuple[tuple[int, int], ...]
    custom_painters: tuple[tuple[str, object], ...]


@dataclass
class _DibSurface:
    width: int
    height: int
    screen_dc: object
    memory_dc: object
    bitmap: object
    bits_addr: int
    byte_size: int
    pixels: object
    pixels_u32: object


if os.name == "nt":
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    WS_POPUP = 0x80000000
    WS_EX_TOPMOST = 0x00000008
    WS_EX_LAYERED = 0x00080000
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_NOACTIVATE = 0x08000000
    HWND_TOPMOST = -1
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    SWP_SHOWWINDOW = 0x0040
    SWP_HIDEWINDOW = 0x0080
    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_QUIT = 0x0012
    WM_NCCREATE = 0x0081
    WM_APP = 0x8000
    WM_RENDER = WM_APP + 17
    INPUT_POLL_INTERVAL = 0.02
    AC_SRC_OVER = 0
    AC_SRC_ALPHA = 1
    BI_RGB = 0
    DIB_RGB_COLORS = 0
    TRANSPARENT = 1
    PS_SOLID = 0
    DCB_RESET = 0x0001
    DCB_SET = 0x0003
    DCB_ENABLE = 0x0004
    DCB_DISABLE = 0x0008
    PS_DASH = 1
    VK_RBUTTON = 0x02
    VK_MENU = 0x12


    class POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


    class SIZE(ctypes.Structure):
        _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]


    class BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_byte),
            ("BlendFlags", ctypes.c_byte),
            ("SourceConstantAlpha", ctypes.c_byte),
            ("AlphaFormat", ctypes.c_byte),
        ]


    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
        ]


    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


    class CREATESTRUCTW(ctypes.Structure):
        _fields_ = [
            ("lpCreateParams", ctypes.c_void_p), ("hInstance", ctypes.c_void_p), ("hMenu", ctypes.c_void_p),
            ("hwndParent", ctypes.c_void_p), ("cy", ctypes.c_int), ("cx", ctypes.c_int), ("y", ctypes.c_int),
            ("x", ctypes.c_int), ("style", ctypes.c_long), ("lpszName", wintypes.LPCWSTR),
            ("lpszClass", wintypes.LPCWSTR), ("dwExStyle", wintypes.DWORD),
        ]


    # ``ctypes.wintypes`` does not expose LRESULT on every Python build.
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int), ("hInstance", ctypes.c_void_p), ("hIcon", ctypes.c_void_p),
            ("hCursor", ctypes.c_void_p), ("hbrBackground", ctypes.c_void_p),
            ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
        ]


    # Explicit signatures are essential on 64-bit Python: ctypes otherwise
    # assumes an ``int`` result and silently truncates HWND/HDC/HBITMAP values.
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                                       ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    user32.CreateWindowExW.restype = ctypes.c_void_p
    user32.DestroyWindow.argtypes = [ctypes.c_void_p]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.IsWindow.argtypes = [ctypes.c_void_p]
    user32.IsWindow.restype = wintypes.BOOL
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.WORD
    user32.DefWindowProcW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.PostMessageW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostThreadMessageW.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), ctypes.c_void_p, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    user32.GetDC.argtypes = [ctypes.c_void_p]
    user32.GetDC.restype = ctypes.c_void_p
    user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.UpdateLayeredWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(POINT),
                                           ctypes.POINTER(SIZE), ctypes.c_void_p, ctypes.POINTER(POINT),
                                           wintypes.DWORD, ctypes.POINTER(BLENDFUNCTION), wintypes.DWORD]
    user32.UpdateLayeredWindow.restype = wintypes.BOOL
    gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    gdi32.CreateDIBSection.argtypes = [ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), wintypes.UINT,
                                       ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, wintypes.DWORD]
    gdi32.CreateDIBSection.restype = ctypes.c_void_p
    gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.SelectObject.restype = ctypes.c_void_p
    gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.DWORD]
    gdi32.CreatePen.restype = ctypes.c_void_p
    gdi32.GetStockObject.argtypes = [ctypes.c_int]
    gdi32.GetStockObject.restype = ctypes.c_void_p
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.SetBkMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdi32.SetBkMode.restype = ctypes.c_int
    gdi32.SetTextColor.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    gdi32.SetTextColor.restype = wintypes.DWORD
    gdi32.Rectangle.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    gdi32.Rectangle.restype = wintypes.BOOL
    gdi32.MoveToEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(POINT)]
    gdi32.MoveToEx.restype = wintypes.BOOL
    gdi32.LineTo.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    gdi32.LineTo.restype = wintypes.BOOL
    gdi32.CreateFontW.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPCWSTR]
    gdi32.CreateFontW.restype = ctypes.c_void_p
    gdi32.TextOutW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, wintypes.LPCWSTR, ctypes.c_int]
    gdi32.TextOutW.restype = wintypes.BOOL
    gdi32.GetTextExtentPoint32W.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_int,
                                            ctypes.POINTER(SIZE)]
    gdi32.GetTextExtentPoint32W.restype = wintypes.BOOL
    gdi32.SetBoundsRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
    gdi32.SetBoundsRect.restype = wintypes.UINT
    gdi32.GetBoundsRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
    gdi32.GetBoundsRect.restype = wintypes.UINT
    gdi32.GdiFlush.argtypes = []
    gdi32.GdiFlush.restype = wintypes.BOOL
    gdi32.SaveDC.argtypes = [ctypes.c_void_p]
    gdi32.SaveDC.restype = ctypes.c_int
    gdi32.RestoreDC.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdi32.RestoreDC.restype = wintypes.BOOL
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = ctypes.c_void_p
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    _instances: dict[int, "Win32GdiOverlay"] = {}
    _class_lock = threading.Lock()
    _class_registered = False
    _window_class_name = "ok-script.Win32GdiOverlay"


def _rgb(red, green, blue):
    return red | (green << 8) | (blue << 16)


def _append_rect_outline(dirty_rects, left, top, right, bottom, pad):
    if (right - left) <= pad * 4 or (bottom - top) <= pad * 4:
        dirty_rects.append((left - pad, top - pad, right + pad, bottom + pad))
        return
    dirty_rects.extend((
        (left - pad, top - pad, right + pad, top + pad),
        (left - pad, bottom - pad, right + pad, bottom + pad),
        (left - pad, top - pad, left + pad, bottom + pad),
        (right - pad, top - pad, right + pad, bottom + pad),
    ))


class GdiCanvas:
    """Draw overlay primitives and track the areas that need alpha."""

    def __init__(self, hdc, ratio):
        self._hdc = hdc
        self.ratio = ratio
        self._dirty_rects = []
        self._requires_full_alpha = False

    @property
    def hdc(self):
        """Expose the raw DC and fall back to a full alpha scan."""
        self._requires_full_alpha = True
        return self._hdc

    @contextmanager
    def _stroke(self, color, pen_width, style):
        pen = gdi32.CreatePen(style, pen_width, _rgb(*color))
        old_pen = gdi32.SelectObject(self._hdc, pen)
        old_brush = gdi32.SelectObject(self._hdc, gdi32.GetStockObject(5))  # NULL_BRUSH
        try:
            yield
        finally:
            gdi32.SelectObject(self._hdc, old_pen)
            gdi32.SelectObject(self._hdc, old_brush)
            gdi32.DeleteObject(pen)

    def rectangle(self, x, y, width, height, color=(255, 0, 0), line_width=2):
        if os.name != "nt":
            return
        left, top = int(x * self.ratio), int(y * self.ratio)
        right, bottom = int((x + width) * self.ratio), int((y + height) * self.ratio)
        pen_width = max(1, int(line_width * self.ratio))
        with self._stroke(color, pen_width, PS_SOLID):
            self._draw_rectangle(left, top, right, bottom, pen_width)

    def _draw_rectangle(self, left, top, right, bottom, pen_width):
        if gdi32.Rectangle(self._hdc, left, top, right, bottom) and not self._requires_full_alpha:
            left, right = sorted((left, right))
            top, bottom = sorted((top, bottom))
            _append_rect_outline(self._dirty_rects, left, top, right, bottom, pad=pen_width + 2)

    def line(self, x1, y1, x2, y2, color=(255, 0, 0), line_width=1, *, dashed=False):
        """Draw a line. Dashed strokes use a one-pixel GDI pen."""
        if os.name != "nt":
            return
        segment = tuple(int(coord * self.ratio) for coord in (x1, y1, x2, y2))
        pen_width = 1 if dashed else max(1, int(line_width * self.ratio))
        self._draw_lines((segment,), color, pen_width, PS_DASH if dashed else PS_SOLID)

    def _draw_lines(self, segments, color, pen_width, style):
        with self._stroke(color, pen_width, style):
            pad = pen_width + 1
            for x1, y1, x2, y2 in segments:
                gdi32.MoveToEx(self._hdc, x1, y1, None)
                if gdi32.LineTo(self._hdc, x2, y2) and not self._requires_full_alpha:
                    self._dirty_rects.append((
                        min(x1, x2) - pad, min(y1, y2) - pad,
                        max(x1, x2) + pad + 1, max(y1, y2) + pad + 1,
                    ))

    def text(self, x, y, value, color=(255, 255, 255)):
        if os.name != "nt":
            return
        value = str(value)
        gdi32.SetTextColor(self._hdc, _rgb(*color))
        tracking = not self._requires_full_alpha and gdi32.SetBoundsRect(self._hdc, None, DCB_ENABLE | DCB_RESET)
        try:
            gdi32.TextOutW(self._hdc, int(x * self.ratio), int(y * self.ratio), value, len(value))
            if not tracking:
                self._requires_full_alpha = True
                return
            bounds = wintypes.RECT()
            result = gdi32.GetBoundsRect(self._hdc, ctypes.byref(bounds), DCB_RESET)
            if result == DCB_SET:
                self._dirty_rects.append((bounds.left, bounds.top, bounds.right, bounds.bottom))
            elif result != DCB_RESET:
                self._requires_full_alpha = True
        finally:
            if tracking:
                gdi32.SetBoundsRect(self._hdc, None, DCB_DISABLE)


class Win32GdiOverlay:
    """Native overlay with the API previously exposed by ``OverlayWindow``."""

    def __init__(self, hwnd_window=None, *, native=True, exit_event=None, on_closed=None,
                 boxes_enabled=None, subscribe_blur=True):
        self._lock = threading.RLock()
        self._closed = False
        self._on_closed = on_closed
        self.exit_event = exit_event or ExitEvent()
        self._hwnd = 0
        self._window_thread_id = 0
        self._surface = None
        self._source_key = None
        self._render_posted = False
        self._post_retry_count = 0
        self._render_retry_count = 0
        self._render_retry_needed = False
        self._last_post_warn_at = 0.0
        self._last_painted_state = None
        self._coordinate_panel_on_right = False
        # ``native=False`` is useful for unit tests and non-desktop hosts.
        self._native_available = os.name == "nt" and native
        self._source_visible = False
        self._visible = False
        self._x = self._y = self._width = self._height = 0
        if boxes_enabled is None:
            boxes_enabled = self._config_value("use_overlay", False)
        self._boxes_enabled = bool(boxes_enabled)
        self._boxes_active = False
        self._boxes_until = 0.0
        self._custom_active_until = 0.0
        self._mouse_position = (0, 0)
        self._pointer_inside = False
        self._is_alt_down = False
        self._right_down = False
        self._accumulated_coords = []
        self._click_points = []
        self._input_changed = threading.Condition(self._lock)
        self._input_thread = None
        self._expiry_lock = threading.RLock()
        self._expiry_jobs = {}
        self._expiry_wakeup_at = None
        self._expiry_handler = Handler(
            self.exit_event, "Win32GdiOverlayExpiry", daemon=True)
        self._qt_clipboard_writer = self._create_qt_clipboard_writer()
        self.custom_painters = {}
        self._custom_painter_until = {}
        self.blur_images = []
        self._py_object = ctypes.py_object(self) if self._native_available else None
        self._thread = (
            threading.Thread(target=self._window_thread, name="Win32GdiOverlay", daemon=True)
            if self._native_available else None
        )

        self._subscriptions = (
            (communicate.draw_box, self.on_draw_box),
            (communicate.clear_box, self.clear_drawing),
        )
        # The runtime controller forwards blur for overlays it creates.
        if subscribe_blur:
            self._subscriptions += (
                (communicate.blur_overlay, self.update_blur_patches),
                (communicate.clear_blur_overlay, self.clear_blur_overlay),
            )
        for signal, callback in self._subscriptions:
            signal.connect(callback)

        # Bind exit stop only after all cleanup state and subscriptions exist,
        # and before starting native threads so an already-set ExitEvent never
        # races with a newly launched window thread.
        self.exit_event.bind_stop(self)

        if not self._closed:
            if hwnd_window is not None:
                self.sync_source_window(hwnd_window)
            if self._thread is not None:
                self._thread.start()

        logger.info(
            f"Win32 overlay initialized: native={self._native_available}, "
            f"closed={self._closed}")

    @property
    def closed(self) -> bool:
        return self._closed

    @staticmethod
    def _config_value(name, default):
        app = getattr(og, "app", None)
        config = getattr(app, "ok_config", None)
        return config.get(name, default) if config is not None else default

    def sync_source_window(self, hwnd_window):
        """Refresh geometry and visibility from the capture window, or detach if absent."""
        hwnd = hwnd_window.hwnd if hwnd_window is not None else 0
        if not hwnd:
            self._set_overlay_geometry(False, 0, 0, 0, 0, source_key=None)
            return
        x, y = hwnd_window.get_capture_origin()
        self._set_overlay_geometry(
            hwnd_window.visible,
            x,
            y,
            hwnd_window.width,
            hwnd_window.height,
            source_key=(id(hwnd_window), int(hwnd)),
        )

    def _set_overlay_geometry(self, visible, x, y, width, height, *, source_key=_UNSET):
        # Use physical pixels for the native overlay.
        state = (bool(visible), int(x), int(y), max(0, int(width)), max(0, int(height)))
        with self._lock:
            source_switched = source_key is not _UNSET and source_key != self._source_key
            geometry_changed = state != (self._source_visible, self._x, self._y, self._width, self._height)
            if (
                source_key is not _UNSET and self._visible and not source_switched
                and not geometry_changed and self._last_painted_state is not None
                and not (self._post_retry_count or self._render_retry_count)
                and (source_key, *state) == self._last_painted_state[0]
            ):
                return
            if source_switched:
                self._source_key = source_key
            self._source_visible, self._x, self._y, self._width, self._height = state
            if source_switched or not self._source_visible:
                self.blur_images = []
                self._reset_coordinate_capture()
            if geometry_changed or source_switched:
                logger.info(
                    f"Win32 overlay source: visible={self._source_visible}, "
                    f"rect=({self._x},{self._y},{self._width}x{self._height}), "
                    f"boxes_enabled={self._boxes_enabled}")
        self._schedule_render()

    def update_overlay(self, visible, x, y, _window_width, _window_height, width, height, _scaling):
        self._set_overlay_geometry(visible, x, y, width, height)

    def set_boxes_enabled(self, enabled):
        with self._lock:
            self._boxes_enabled = bool(enabled)
            if self._boxes_enabled:
                self._input_changed.notify()
            else:
                self._boxes_active = False
                self._boxes_until = 0
                self._reset_coordinate_capture()
            logger.info(
                f"Win32 overlay boxes enabled={self._boxes_enabled}, "
                f"source_visible={self._source_visible}, hwnd={self._hwnd}")
        if not enabled:
            self._cancel_expiry("boxes")
        self._schedule_render()

    def request_show(self, duration=4.0):
        with self._lock:
            self._custom_active_until = time.monotonic() + max(0, float(duration))
        self._schedule_expiry("custom-active", duration, self.expire_custom_drawing)
        self._schedule_render()

    def draw(self, key, callback, duration=None):
        """Register a painter called with ``(canvas, overlay)``.

        Canvas methods track their drawing bounds automatically. Using the
        raw ``canvas.hdc`` selects a full alpha scan for the frame.
        """
        if not callable(callback):
            raise TypeError("callback must be callable")
        expires_at = None
        with self._lock:
            self.custom_painters[str(key)] = callback
            if duration is None:
                self._custom_painter_until.pop(str(key), None)
            else:
                expires_at = time.monotonic() + max(0, float(duration))
                self._custom_painter_until[str(key)] = expires_at
        if duration is not None:
            self._schedule_expiry(
                f"custom:{key}", duration,
                lambda: self._expire_custom_draw(str(key), expires_at))
        else:
            self._cancel_expiry(f"custom:{key}")
        self._schedule_render()

    def clear_draw(self, key=None):
        with self._lock:
            if key is None:
                self.custom_painters.clear()
                self._custom_painter_until.clear()
            else:
                self.custom_painters.pop(str(key), None)
                self._custom_painter_until.pop(str(key), None)
        if key is None:
            self._cancel_expiry(prefix="custom:")
        else:
            self._cancel_expiry(f"custom:{key}")
        self._schedule_render()

    def on_draw_box(self, _key, boxes, _color, _frame, _debug):
        if not boxes:
            return
        with self._lock:
            if not self._boxes_enabled:
                return
            self._boxes_active = True
            self._boxes_until = time.monotonic() + 4.0
        self._schedule_expiry("boxes", 4.01, self.expire_boxes)
        self._schedule_render()

    def clear_drawing(self):
        with self._lock:
            self._boxes_active = False
            self._boxes_until = 0
        self._cancel_expiry("boxes")
        self._schedule_render()

    def expire_boxes(self):
        with self._lock:
            if time.monotonic() < self._boxes_until:
                return
            self._boxes_active = False
        self._schedule_render()

    def expire_custom_drawing(self):
        with self._lock:
            if time.monotonic() < self._custom_active_until:
                return
            self._custom_active_until = 0
        self._schedule_render()

    def _expire_custom_draw(self, key, expected_until=None):
        with self._lock:
            until = self._custom_painter_until.get(key)
            if until is None or (expected_until is not None and until != expected_until):
                return
            if time.monotonic() < until:
                return
            self.custom_painters.pop(key, None)
            self._custom_painter_until.pop(key, None)
        self._schedule_render()

    def update_blur_patches(self, patches):
        with self._lock:
            self.blur_images = list(patches or [])
        self._schedule_render()

    def clear_blur_overlay(self):
        self.clear_blur_patches()

    def clear_blur_patches(self):
        with self._lock:
            self.blur_images = []
        self._schedule_render()

    def isVisible(self):
        return self._visible

    def show(self):
        with self._lock:
            self._source_visible = True
            self._boxes_enabled = True
            self._input_changed.notify()
        self._schedule_render()

    def hide(self):
        with self._lock:
            self._source_visible = False
        self._schedule_render()

    def close(self, wait=True):
        """Signal shutdown, optionally waiting outside ExitEvent callbacks."""
        with self._lock:
            first_close = not self._closed
            self._closed = True
            on_closed = self._on_closed if first_close else None
            if first_close:
                self._input_changed.notify()
        if first_close:
            for signal, callback in self._subscriptions:
                signal.disconnect(callback)
            with self._expiry_lock:
                self._expiry_jobs.clear()
                self._expiry_wakeup_at = None
            self._expiry_handler.stop()
            self.exit_event.unbind_stop(self)
            with self._lock:
                hwnd = self._hwnd
                thread_id = self._window_thread_id
                self._visible = False
                self._render_posted = False
                self._render_retry_needed = False
            if self._native_available:
                if hwnd and not user32.PostMessageW(hwnd, WM_CLOSE, 0, 0):
                    logger.warning(f"overlay WM_CLOSE PostMessageW failed: hwnd={hwnd}, error={ctypes.get_last_error()}")
                if thread_id and not user32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0):
                    # WM_QUIT guarantees GetMessageW returns even if window
                    # destruction races with an in-progress layered render.
                    logger.warning(
                        f"overlay WM_QUIT PostThreadMessageW failed: thread_id={thread_id}, error={ctypes.get_last_error()}")
        if on_closed is not None:
            try:
                on_closed(self)
            except Exception as error:
                logger.warning(f"overlay on_closed callback failed: {error}")
        if wait:
            self._join_workers(timeout=.5)

    def _join_workers(self, timeout):
        deadline = time.monotonic() + max(0, timeout)
        for thread in (self._input_thread, self._expiry_handler.thread, self._thread):
            if thread is None or thread is threading.current_thread() or not thread.is_alive():
                continue
            thread.join(max(0, deadline - time.monotonic()))

    def stop(self):
        """Non-blocking ExitEvent callback; never stall the GUI close event."""
        self.close(wait=False)

    @staticmethod
    def _create_qt_clipboard_writer():
        """Create the legacy Qt clipboard bridge when a Qt app is active."""
        try:
            from PySide6.QtCore import QObject, Qt, Signal
            from PySide6.QtGui import QGuiApplication

            app = QGuiApplication.instance()
            if app is None:
                return None

            class ClipboardWriter(QObject):
                requested = Signal(str)

                def __init__(self):
                    super().__init__()
                    self.requested.connect(
                        lambda value: QGuiApplication.clipboard().setText(value),
                        Qt.QueuedConnection,
                    )

            writer = ClipboardWriter()
            writer.moveToThread(app.thread())
            return writer
        except (ImportError, RuntimeError):
            return None

    def _reset_coordinate_capture(self):
        self._is_alt_down = False
        self._right_down = False
        self._pointer_inside = False
        self._accumulated_coords = []
        self._click_points = []

    def _poll_input(self):
        """Poll global input because the overlay remains click-through."""
        point = POINT()
        if not user32.GetCursorPos(ctypes.byref(point)):
            return
        right_state = user32.GetAsyncKeyState(VK_RBUTTON)
        self._update_input_state(
            bool(user32.GetAsyncKeyState(VK_MENU) & 0x8000),
            bool(right_state & 0x8000 or right_state & 0x0001),
            point.x,
            point.y,
        )

    def _input_loop(self):
        """Poll independently so layered-window painting cannot miss clicks."""
        while True:
            with self._input_changed:
                self._input_changed.wait_for(lambda: self._closed or self._boxes_enabled)
                if self._closed:
                    return
            try:
                self._poll_input()
            except Exception as error:
                logger.warning(f"overlay input polling failed: {error}")
            with self._input_changed:
                if not self._closed:
                    self._input_changed.wait(INPUT_POLL_INTERVAL)

    def _update_input_state(self, alt_down, right_down, cursor_x, cursor_y):
        """Update crosshair/copy state from one input sample.

        Kept separate from the Win32 polling call so the interaction can be
        verified without creating a native desktop window.
        """
        clipboard_text = None
        with self._lock:
            if not self._boxes_enabled:
                alt_down = False
                right_down = False
            previous_visual = (
                self._is_alt_down and self._pointer_inside,
                self._mouse_position if (self._is_alt_down and self._pointer_inside) else None,
                tuple(self._click_points),
            )
            relative = (int(cursor_x) - self._x, int(cursor_y) - self._y)
            inside = (self._source_visible and 0 <= relative[0] < self._width
                      and 0 <= relative[1] < self._height)

            if not alt_down:
                self._accumulated_coords = []
                self._click_points = []
            if inside:
                self._mouse_position = relative

            # Capture only the up-to-down edge. The click still passes through
            # to the game because the native window has WS_EX_TRANSPARENT.
            if alt_down and right_down and not self._right_down and inside and self._width and self._height:
                x_percent = relative[0] / self._width
                y_percent = relative[1] / self._height
                coordinate = f"{x_percent:.3f}, {y_percent:.3f}"
                if len(self._accumulated_coords) >= 2:
                    self._accumulated_coords[1] = coordinate
                    self._click_points[1] = relative
                else:
                    self._accumulated_coords.append(coordinate)
                    self._click_points.append(relative)
                clipboard_text = ", ".join(self._accumulated_coords)

            self._is_alt_down = bool(alt_down)
            self._right_down = bool(right_down)
            self._pointer_inside = inside
            current_visual = (
                self._is_alt_down and self._pointer_inside,
                self._mouse_position if (self._is_alt_down and self._pointer_inside) else None,
                tuple(self._click_points),
            )

        if clipboard_text is not None:
            self._copy_to_clipboard(clipboard_text)
        if current_visual != previous_visual:
            self._schedule_render()

    def _copy_to_clipboard(self, text):
        try:
            if self._qt_clipboard_writer is not None:
                # This reproduces the pre-refactor QGuiApplication clipboard
                # path without touching Qt from the native polling thread.
                self._qt_clipboard_writer.requested.emit(text)
                return
            from ok.third_party.paperclip import copy
            copy(text)
        except Exception as error:
            logger.warning(f"coordinate clipboard copy failed: {error}")

    def _schedule_expiry(self, key, duration, callback):
        """Replace one keyed deadline without creating a thread per event.

        The boxes job is updated hundreds of times per second during busy
        scenes, but this mapping remains bounded to one entry for that job.
        """
        deadline = time.monotonic() + max(0, float(duration)) + .01
        with self._expiry_lock:
            if self._closed or self.exit_event.is_set():
                return
            self._expiry_jobs[str(key)] = (deadline, callback)
            self._queue_next_expiry_locked()

    def _cancel_expiry(self, key=None, prefix=None):
        with self._expiry_lock:
            if key is not None:
                self._expiry_jobs.pop(str(key), None)
            elif prefix is not None:
                matches = [job_key for job_key in self._expiry_jobs if job_key.startswith(prefix)]
                for job_key in matches:
                    self._expiry_jobs.pop(job_key, None)
            else:
                self._expiry_jobs.clear()

    def _queue_next_expiry_locked(self):
        if not self._expiry_jobs:
            return
        deadline = min(job[0] for job in self._expiry_jobs.values())
        # An already queued earlier wake-up is harmless and avoids touching
        # Handler's queue for every boxes event that merely extends a deadline.
        if self._expiry_wakeup_at is not None and self._expiry_wakeup_at <= deadline:
            return
        self._expiry_wakeup_at = deadline
        self._expiry_handler.post(
            self._process_expiries, delay=max(0, deadline - time.monotonic()),
            remove_existing=True)

    def _process_expiries(self):
        callbacks = []
        with self._expiry_lock:
            self._expiry_wakeup_at = None
            now = time.monotonic()
            for key, (deadline, callback) in tuple(self._expiry_jobs.items()):
                if deadline <= now:
                    self._expiry_jobs.pop(key, None)
                    callbacks.append((key, callback))
            self._queue_next_expiry_locked()
        for key, callback in callbacks:
            try:
                callback()
            except Exception as error:
                logger.warning(f"overlay expiry callback failed for {key}: {error}")

    def _schedule_render(self, *, retry=False):
        with self._lock:
            if retry and not self._render_retry_needed:
                return
            if not self._native_available or self._closed:
                self._visible = self._required_visible_locked()
                return
            hwnd = self._hwnd
            if not hwnd:
                self._visible = False
                return
            if self._render_posted:
                return
            # PostMessageW returns without waiting for the window thread. Record
            # the result before that thread can consume the queued request.
            if user32.PostMessageW(hwnd, WM_RENDER, 0, 0):
                self._render_posted = True
                self._post_retry_count = 0
                self._render_retry_needed = False
                return
            last_error = ctypes.get_last_error()
            alive = bool(user32.IsWindow(hwnd))
            now = time.monotonic()
            should_warn = now - self._last_post_warn_at >= _POST_WARN_INTERVAL
            if should_warn:
                self._last_post_warn_at = now
            if alive and self._post_retry_count < _POST_MESSAGE_MAX_RETRIES:
                self._post_retry_count += 1
                self._queue_render_retry_locked()
            else:
                self._render_retry_needed = False
        if should_warn:
            logger.warning(
                f"Win32 overlay PostMessageW failed: hwnd={hwnd}, alive={alive}, error={last_error}")
        if not alive:
            self.close(wait=False)

    def _queue_render_retry_locked(self):
        self._render_retry_needed = True
        self._schedule_expiry("render-retry", _POST_MESSAGE_RETRY_DELAY, self._on_render_retry)

    def _on_render_retry(self):
        self._schedule_render(retry=True)

    def _required_visible_locked(self):
        # Match the Qt overlay's foreground contract: never leave any
        # overlay content over another application when the game loses
        # focus, including freshly received background draw events.
        return not self._closed and self._source_visible and self._has_content_locked()

    def _has_content_locked(self):
        return bool(
            self._boxes_enabled or self.blur_images or self.custom_painters
            or self._custom_active_until > time.monotonic()
        )

    def _snapshot_state_locked(self):
        return _RenderSnapshot(
            source_key=self._source_key,
            source_visible=self._source_visible,
            x=self._x,
            y=self._y,
            width=self._width,
            height=self._height,
            boxes_enabled=self._boxes_enabled,
            boxes_active=self._boxes_active,
            blur_images=tuple(self.blur_images),
            is_alt_down=self._is_alt_down,
            pointer_inside=self._pointer_inside,
            mouse_position=self._mouse_position,
            click_points=tuple(self._click_points),
            custom_painters=tuple(self.custom_painters.items()),
        )

    def _hide_native_window(self, hwnd):
        if not (self._native_available and hwnd):
            return
        hidden = user32.SetWindowPos(
            hwnd, None, 0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_HIDEWINDOW,
        )
        if not hidden:
            logger.warning(
                f"Win32 overlay SetWindowPos(SWP_HIDEWINDOW) failed: hwnd={hwnd}, error={ctypes.get_last_error()}")
        with self._lock:
            if self._hwnd == hwnd and (hidden or self._closed):
                self._visible = False
                self._last_painted_state = None

    def _window_thread(self):
        created_hwnd = 0
        started_at = time.monotonic()
        try:
            if self._closed:
                return
            self._register_class()
            instance = kernel32.GetModuleHandleW(None)
            param = ctypes.cast(ctypes.pointer(self._py_object), ctypes.c_void_p)
            hwnd = user32.CreateWindowExW(
                WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST,
                _window_class_name, None, WS_POPUP, 0, 0, 0, 0, None, None, instance, param,
            )
            elapsed_ms = (time.monotonic() - started_at) * 1000.0
            if not hwnd:
                last_error = ctypes.get_last_error()
                logger.error(
                    f"CreateWindowExW failed for overlay after {elapsed_ms:.1f}ms: error={last_error}")
                return
            created_hwnd = int(hwnd)
            thread_id = kernel32.GetCurrentThreadId()
            with self._lock:
                if self._closed:
                    return
                self._hwnd = created_hwnd
                self._window_thread_id = thread_id
            logger.info(
                f"Win32 overlay native window created: hwnd={created_hwnd}, "
                f"elapsed={elapsed_ms:.1f}ms")
            input_thread = threading.Thread(
                target=self._input_loop, name="Win32GdiOverlayInput", daemon=True)
            with self._lock:
                start_input = not self._closed
                if start_input:
                    self._input_thread = input_thread
            if start_input:
                input_thread.start()
            self._render(from_message=False)
            message = wintypes.MSG()
            while not self._closed:
                result = user32.GetMessageW(ctypes.byref(message), None, 0, 0)
                if result == -1:
                    logger.error(f"Win32 overlay GetMessageW failed: error={ctypes.get_last_error()}")
                    break
                if result == 0:
                    break
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
        except Exception as error:
            logger.error(f"Win32 overlay startup failed: {error}")
        finally:
            self._release_surface()
            if created_hwnd and user32.IsWindow(created_hwnd):
                user32.DestroyWindow(created_hwnd)
            if created_hwnd:
                _instances.pop(created_hwnd, None)
            with self._lock:
                if self._hwnd == created_hwnd:
                    self._hwnd = 0
                self._window_thread_id = 0
                self._visible = False
                self._render_posted = False
            self.close(wait=False)

    @staticmethod
    def _register_class():
        global _class_registered
        with _class_lock:
            if _class_registered:
                return
            instance = kernel32.GetModuleHandleW(None)
            window_class = WNDCLASSW()
            window_class.lpfnWndProc = _wnd_proc
            window_class.hInstance = instance
            window_class.lpszClassName = _window_class_name
            result = user32.RegisterClassW(ctypes.byref(window_class))
            if not result and ctypes.get_last_error() != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise ctypes.WinError(ctypes.get_last_error())
            _class_registered = True

    def _render(self, from_message=False):
        with self._lock:
            if from_message:
                self._render_posted = False
            hwnd = self._hwnd
            if not hwnd:
                return
            should_show = self._required_visible_locked() and self._width > 0 and self._height > 0
            was_visible = self._visible
            if should_show:
                snapshot = self._snapshot_state_locked()
                source_changed = (
                    was_visible and self._last_painted_state is not None
                    and self._last_painted_state[0][0] != snapshot.source_key
                )
            else:
                self._render_retry_count = 0
                idle = not self._has_content_locked()
        if not should_show:
            if idle:
                self._release_surface()
            if was_visible:
                self._hide_native_window(hwnd)
            return
        if source_changed:
            self._hide_native_window(hwnd)
        try:
            if self._paint_layered_window(hwnd, snapshot):
                painted_state = (
                    (snapshot.source_key, snapshot.source_visible, snapshot.x, snapshot.y, snapshot.width, snapshot.height),
                    snapshot.boxes_enabled,
                    snapshot.boxes_active,
                )
                with self._lock:
                    if self._closed or self._hwnd != hwnd:
                        return
                    self._render_retry_count = 0
                    changed = painted_state != self._last_painted_state
                    self._last_painted_state = painted_state
                if changed:
                    logger.info(
                        f"Win32 overlay presented: rect=({snapshot.x},{snapshot.y},{snapshot.width}x{snapshot.height}), "
                        f"boxes_enabled={snapshot.boxes_enabled}, boxes_active={snapshot.boxes_active}")
        except Exception as error:
            logger.error(f"Win32 overlay render failed: {error}")
            aborted, _ = self._abort_if_stale_or_hidden(hwnd, snapshot)
            if aborted:
                return
            with self._lock:
                if (
                    not self._closed
                    and self._hwnd == hwnd
                    and self._required_visible_locked()
                    and not self._render_posted
                    and self._render_retry_count < _POST_MESSAGE_MAX_RETRIES
                ):
                    self._render_retry_count += 1
                    self._queue_render_retry_locked()

    def _release_surface(self):
        surface = self._surface
        if surface is None:
            return
        self._surface = None
        # Deleting the DC also drops references from any unrestored SaveDC state.
        gdi32.DeleteDC(surface.memory_dc)
        gdi32.DeleteObject(surface.bitmap)
        user32.ReleaseDC(None, surface.screen_dc)

    def _ensure_surface(self, width, height):
        surface = self._surface
        if surface is not None and surface.width == width and surface.height == height:
            return surface
        self._release_surface()
        import numpy as np

        screen_dc = memory_dc = bitmap = None
        try:
            screen_dc = user32.GetDC(None)
            if not screen_dc:
                raise ctypes.WinError(ctypes.get_last_error())
            memory_dc = gdi32.CreateCompatibleDC(screen_dc)
            if not memory_dc:
                raise ctypes.WinError(ctypes.get_last_error())
            bits = ctypes.c_void_p()
            info = BITMAPINFO()
            info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            info.bmiHeader.biWidth = width
            info.bmiHeader.biHeight = -height  # top-down BGRA
            info.bmiHeader.biPlanes = 1
            info.bmiHeader.biBitCount = 32
            info.bmiHeader.biCompression = BI_RGB
            bitmap = gdi32.CreateDIBSection(
                memory_dc, ctypes.byref(info), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
            if not bitmap or not bits.value:
                raise ctypes.WinError(ctypes.get_last_error())
            if not gdi32.SelectObject(memory_dc, bitmap):
                raise ctypes.WinError(ctypes.get_last_error())
            byte_size = height * width * 4
            buffer = np.ctypeslib.as_array(
                ctypes.cast(bits, ctypes.POINTER(ctypes.c_ubyte)), shape=(byte_size,))
            pixels = buffer.reshape((height, width, 4))
            pixels_u32 = buffer.view(np.uint32).reshape((height, width))
        except Exception:
            if memory_dc:
                gdi32.DeleteDC(memory_dc)
            if bitmap:
                gdi32.DeleteObject(bitmap)
            if screen_dc:
                user32.ReleaseDC(None, screen_dc)
            raise
        surface = _DibSurface(
            width=width,
            height=height,
            screen_dc=screen_dc,
            memory_dc=memory_dc,
            bitmap=bitmap,
            bits_addr=int(bits.value),
            byte_size=byte_size,
            pixels=pixels,
            pixels_u32=pixels_u32,
        )
        self._surface = surface
        return surface

    @staticmethod
    def _promote_alpha_rect(pixels_u32, left, top, right, bottom):
        height, width = pixels_u32.shape
        left = max(0, int(left))
        top = max(0, int(top))
        right = min(width, int(right))
        bottom = min(height, int(bottom))
        if right <= left or bottom <= top:
            return
        sub = pixels_u32[top:bottom, left:right]
        sub[(sub & 0x00FFFFFF) != 0] |= 0xFF000000

    @staticmethod
    def _promote_alpha_full(pixels_u32):
        flat = pixels_u32.ravel()
        flat[(flat & 0x00FFFFFF) != 0] |= 0xFF000000

    def _abort_if_stale_or_hidden(self, hwnd, snapshot, *, presented=False, mark_visible=False):
        with self._lock:
            was_visible = self._visible
            should_hide = self._closed or self._hwnd != hwnd or not self._required_visible_locked()
            source_changed = self._source_key != snapshot.source_key
            should_reschedule = source_changed and not should_hide
            if mark_visible and not should_hide and not source_changed and self._hwnd == hwnd:
                self._visible = True
        if should_hide or source_changed:
            if should_hide or was_visible or presented:
                self._hide_native_window(hwnd)
            if should_reschedule:
                self._schedule_render()
            return True, was_visible
        return False, was_visible

    def _paint_layered_window(self, hwnd, snapshot):
        width, height = snapshot.width, snapshot.height
        surface = self._ensure_surface(width, height)
        ctypes.memset(surface.bits_addr, 0, surface.byte_size)
        painted_blur = self._paint_blur_pixels(surface.pixels, snapshot)
        gdi32.SetBkMode(surface.memory_dc, TRANSPARENT)
        canvas = GdiCanvas(surface.memory_dc, 1.0)
        self._paint_border(canvas, snapshot)
        self._paint_boxes(canvas, snapshot)
        self._paint_coordinate_overlay(canvas, surface.pixels, snapshot)
        self._paint_custom(canvas, snapshot, required=not (painted_blur or canvas._dirty_rects))
        gdi32.GdiFlush()
        # GDI leaves alpha untouched. Every coloured pixel becomes opaque;
        # untouched pixels stay transparent in the layered window.
        if canvas._requires_full_alpha:
            self._promote_alpha_full(surface.pixels_u32)
        else:
            for rect in canvas._dirty_rects:
                self._promote_alpha_rect(surface.pixels_u32, *rect)
        aborted, _ = self._abort_if_stale_or_hidden(hwnd, snapshot)
        if aborted:
            return False

        destination = POINT(snapshot.x, snapshot.y)
        source = POINT(0, 0)
        size = SIZE(width, height)
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
        presented = user32.UpdateLayeredWindow(
            hwnd, surface.screen_dc, ctypes.byref(destination), ctypes.byref(size),
            surface.memory_dc, ctypes.byref(source), 0, ctypes.byref(blend), 2,
        )
        last_error = None if presented else ctypes.get_last_error()
        # A source-window update can arrive while presenting or revealing the DIB.
        # Hide any stale native frame and schedule the new source immediately.
        aborted, was_visible = self._abort_if_stale_or_hidden(hwnd, snapshot, presented=presented)
        if aborted:
            return False
        if last_error is not None:
            raise ctypes.WinError(last_error)
        if not was_visible:
            shown = user32.SetWindowPos(
                hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
            last_error = None if shown else ctypes.get_last_error()
            aborted, _ = self._abort_if_stale_or_hidden(hwnd, snapshot, presented=True, mark_visible=shown)
            if aborted:
                return False
            if last_error is not None:
                raise ctypes.WinError(last_error)
        return True

    def _paint_blur_pixels(self, pixels, snapshot):
        if not snapshot.blur_images:
            return False
        try:
            import cv2
        except ImportError:
            return False
        painted = False
        for x, y, width, height, patch in snapshot.blur_images:
            if patch is None or getattr(patch, "size", 0) == 0:
                continue
            target_width, target_height = max(1, round(width)), max(1, round(height))
            image = patch
            if image.shape[1] != target_width or image.shape[0] != target_height:
                image = cv2.resize(image, (target_width, target_height))
            left, top = max(0, round(x)), max(0, round(y))
            right, bottom = min(snapshot.width, left + target_width), min(snapshot.height, top + target_height)
            if right <= left or bottom <= top:
                continue
            pixels[top:bottom, left:right, :3] = image[:bottom - top, :right - left, :3]
            pixels[top:bottom, left:right, 3] = 255
            painted = True
        return painted

    def _paint_boxes(self, canvas, snapshot):
        if not (snapshot.boxes_enabled and snapshot.boxes_active):
            return
        screenshot = getattr(og.ok, "screenshot", None)
        if screenshot is None:
            return
        # Task events can update the live dictionary while GDI is drawing.
        ui_dict = screenshot.ui_dict.copy()
        pen_width = 2
        for key, (boxes, _timestamp, color) in ui_dict.items():
            rgb = tuple(color)[:3]
            with canvas._stroke(rgb, pen_width, PS_SOLID):
                for box in boxes:
                    left, top = round(box.x), round(box.y)
                    right, bottom = round(box.x + box.width), round(box.y + box.height)
                    canvas._draw_rectangle(left, top, right, bottom, pen_width)
                    label = f"{box.name or key}_{round(box.confidence * 100)}"
                    canvas.text(left, bottom + 3, label, color=rgb)

    def _paint_border(self, canvas, snapshot):
        """Match the Qt overlay's visible enabled-state frame.

        A layered window with only transparent pixels is technically shown but
        cannot be seen.  The legacy QWidget drew its border whenever overlay
        boxes were enabled, even before the first feature was detected.
        """
        if not snapshot.boxes_enabled:
            return
        canvas.rectangle(0, 0, max(1, snapshot.width - 1), max(1, snapshot.height - 1), color=(239, 160, 239))

    @staticmethod
    def _paint_dark_panel(pixels, left, top, right, bottom, alpha=180):
        """Paint clipped translucent black without becoming opaque later.

        The compositor promotes non-black GDI pixels to full alpha. Keeping
        the panel RGB at zero preserves the requested alpha while subsequent
        text drawing remains crisp and opaque.
        """
        height, width = pixels.shape[:2]
        left, top = max(0, int(left)), max(0, int(top))
        right, bottom = min(width, int(right)), min(height, int(bottom))
        if right <= left or bottom <= top:
            return
        panel = pixels[top:bottom, left:right]
        panel[:, :, :3] = 0
        panel[:, :, 3] = max(0, min(255, int(alpha)))

    @staticmethod
    def _text_extent(hdc, text, fallback_width=8, fallback_height=16):
        size = SIZE()
        if gdi32.GetTextExtentPoint32W(hdc, text, len(text), ctypes.byref(size)):
            return max(1, size.cx), max(1, size.cy)
        return max(1, len(text) * fallback_width), fallback_height

    def _paint_coordinate_overlay(self, canvas, pixels, snapshot):
        if not (snapshot.is_alt_down and snapshot.pointer_inside):
            return
        mouse_x, mouse_y = snapshot.mouse_position
        canvas._draw_lines((
            (0, mouse_y, snapshot.width, mouse_y),
            (mouse_x, 0, mouse_x, snapshot.height),
        ), (0, 255, 0), 1, PS_DASH)

        if len(snapshot.click_points) == 1:
            x, y = snapshot.click_points[0]
            # Two one-pixel strokes per bar give the marker square, symmetric ends.
            canvas._draw_lines((
                (x - 5, y, x + 7, y),
                (x - 5, y + 1, x + 7, y + 1),
                (x, y - 5, x, y + 7),
                (x + 1, y - 5, x + 1, y + 7),
            ), (255, 0, 0), 1, PS_SOLID)
        elif len(snapshot.click_points) >= 2:
            (x1, y1), (x2, y2) = snapshot.click_points[:2]
            left, top = min(x1, x2), min(y1, y2)
            right, bottom = max(x1, x2) + 1, max(y1, y2) + 1
            canvas.rectangle(left, top, right - left, bottom - top)

        x_percent = mouse_x / snapshot.width if snapshot.width else 0
        y_percent = mouse_y / snapshot.height if snapshot.height else 0
        device_manager = getattr(og, "device_manager", None)
        device_width = getattr(device_manager, "width", 0) or snapshot.width
        device_height = getattr(device_manager, "height", 0) or snapshot.height
        device_x = int(x_percent * device_width)
        device_y = int(y_percent * device_height)
        text = (f"{device_x}, {device_y}, {x_percent:.3f}, {y_percent:.3f} "
                f"(Alt+right click to copy)")
        hdc = canvas._hdc
        font = gdi32.CreateFontW(-24, 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")
        old_font = gdi32.SelectObject(hdc, font)
        try:
            text_width, text_height = self._text_extent(hdc, text, fallback_width=13, fallback_height=28)
            panel_top = 10
            panel_bottom = min(snapshot.height, 16 + text_height + 6)
            panel_width = text_width + 16
            left_corner = 8
            right_corner = max(left_corner, snapshot.width - left_corner - panel_width)
            panel_left = right_corner if self._coordinate_panel_on_right else left_corner
            alternate_left = left_corner if self._coordinate_panel_on_right else right_corner
            if (
                panel_top <= mouse_y < panel_bottom
                and panel_left <= mouse_x < panel_left + panel_width
                and not alternate_left <= mouse_x < alternate_left + panel_width
            ):
                self._coordinate_panel_on_right = not self._coordinate_panel_on_right
                panel_left = alternate_left

            self._paint_dark_panel(pixels, panel_left, panel_top, panel_left + panel_width, panel_bottom)
            canvas.text(panel_left + 8, 16, text, color=(255, 85, 85))
        finally:
            gdi32.SelectObject(hdc, old_font)
            gdi32.DeleteObject(font)

    def _paint_custom(self, canvas, snapshot, *, required):
        if not snapshot.custom_painters:
            return
        hdc = canvas._hdc
        saved_dc = gdi32.SaveDC(hdc)
        if not saved_dc:
            error = ctypes.get_last_error()
            if required:
                raise RuntimeError(f"SaveDC failed: {ctypes.WinError(error)}")
            logger.warning(f"Win32 overlay SaveDC failed: error={error}")
            return
        try:
            for key, callback in snapshot.custom_painters:
                try:
                    callback(canvas, self)
                except Exception as error:
                    # The painter may already have drawn part of the frame.
                    canvas._requires_full_alpha = True
                    logger.warning(f"custom overlay painter {key} failed: {error}")
        finally:
            if not gdi32.RestoreDC(hdc, saved_dc):
                error = ctypes.get_last_error()
                self._release_surface()
                raise RuntimeError(f"RestoreDC failed: {ctypes.WinError(error)}")


if os.name == "nt":
    @WNDPROC
    def _wnd_proc(hwnd, message, wparam, lparam):
        if message == WM_NCCREATE:
            create = ctypes.cast(lparam, ctypes.POINTER(CREATESTRUCTW)).contents
            instance = ctypes.cast(create.lpCreateParams, ctypes.POINTER(ctypes.py_object)).contents.value
            _instances[hwnd] = instance
        instance = _instances.get(hwnd)
        if instance is not None and message == WM_RENDER:
            instance._render(from_message=True)
            return 0
        if message == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if message == WM_DESTROY:
            _instances.pop(hwnd, None)
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, message, wparam, lparam)
else:
    _wnd_proc = None
