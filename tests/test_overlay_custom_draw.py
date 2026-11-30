import ctypes
import queue
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest

from ok import og
from ok.core.events import communicate
from ok.ui.overlay import Win32GdiOverlay
from ok.ui.overlay import win32_gdi


class TestWin32GdiOverlay(unittest.TestCase):
    def setUp(self):
        self.original_app = getattr(og, 'app', None)
        self.original_ok = getattr(og, 'ok', None)
        og.app = SimpleNamespace(ok_config={'use_overlay': False})
        og.ok = SimpleNamespace(screenshot=SimpleNamespace(ui_dict={}))
        self.source_window = _source(x=12, y=24)
        # State tests must not create a real click-through desktop window.
        self.view = Win32GdiOverlay(self.source_window, native=False)

    def tearDown(self):
        self.view.close()
        og.app = self.original_app
        og.ok = self.original_ok

    def test_initializes_from_current_source_window_state(self):
        self.assertTrue(self.view._source_visible)
        self.assertEqual((12, 24, 100, 80),
                         (self.view._x, self.view._y, self.view._width, self.view._height))

    def test_custom_painter_controls_visibility_without_boxes_enabled(self):
        self.assertFalse(self.view.isVisible())
        self.view.draw('status', lambda canvas, view: canvas.rectangle(2, 2, 20, 20))
        self.assertTrue(self.view.isVisible())
        self.view.clear_draw('status')
        self.assertFalse(self.view.isVisible())

    def test_enabled_overlay_stays_visible_without_active_content(self):
        self.view.set_boxes_enabled(True)
        self.assertTrue(self.view.isVisible())
        self.view.clear_drawing()
        self.assertTrue(self.view.isVisible())
        self.view.set_boxes_enabled(False)
        self.assertFalse(self.view.isVisible())

    def test_background_detection_is_hidden_when_source_window_is_not_foreground(self):
        self.view.set_boxes_enabled(True)
        self.view.update_overlay(False, 0, 0, 100, 100, 100, 100, 1)
        self.assertFalse(self.view.isVisible())
        self.view.on_draw_box("feature", [object()], "red", None, True)
        self.assertFalse(self.view.isVisible())

    def test_blur_patches_are_cleared_when_game_leaves_foreground(self):
        patch = np.zeros((10, 20, 3), dtype=np.uint8)
        communicate.blur_overlay.emit([(0, 0, 20, 10, patch)])
        self.assertTrue(self.view.isVisible())
        self.view.update_overlay(False, 0, 0, 100, 100, 100, 100, 1)
        self.assertFalse(self.view.blur_images)
        self.assertFalse(self.view.isVisible())

    def test_alt_right_click_copies_one_point_then_a_rectangle(self):
        copied = []
        self.view._copy_to_clipboard = copied.append
        self.view.set_boxes_enabled(True)

        self.view._update_input_state(True, True, 22, 44)
        self.view._update_input_state(True, True, 52, 64)
        self.assertEqual(['0.100, 0.250'], copied)

        self.view._update_input_state(True, False, 52, 64)
        self.view._update_input_state(True, True, 52, 64)
        self.assertEqual(['0.100, 0.250', '0.100, 0.250, 0.400, 0.500'], copied)
        self.assertEqual([(10, 20), (40, 40)], self.view._click_points)

    def test_disabled_overlay_ignores_alt_and_right_click(self):
        copied = []
        self.view._copy_to_clipboard = copied.append

        self.view._update_input_state(True, True, 22, 44)

        self.assertFalse(self.view.isVisible())
        self.assertFalse(self.view._is_alt_down)
        self.assertEqual([], copied)

    def test_right_click_without_alt_does_not_copy(self):
        copied = []
        self.view._copy_to_clipboard = copied.append
        self.view._update_input_state(False, True, 22, 44)
        self.assertEqual([], copied)

    def test_hidden_source_does_not_capture_coordinates(self):
        copied = []
        self.view._copy_to_clipboard = copied.append
        self.view.update_overlay(False, 12, 24, 100, 80, 100, 80, 1)
        self.view._update_input_state(True, True, 22, 44)
        self.assertEqual([], copied)
        self.assertFalse(self.view.isVisible())

    def test_frequent_box_events_keep_one_bounded_expiry_job(self):
        self.view.set_boxes_enabled(True)
        for _ in range(2000):
            self.view.on_draw_box("feature", [object()], "red", None, True)

        with self.view._expiry_lock:
            self.assertEqual({"boxes"}, set(self.view._expiry_jobs))
        self.assertTrue(self.view._expiry_handler.thread.is_alive())

    def test_old_expiry_cannot_remove_a_permanent_replacement(self):
        self.view.draw("status", lambda *_: None, duration=30)
        with self.view._expiry_lock:
            _, expire_old_draw = self.view._expiry_jobs["custom:status"]

        self.view.draw("status", lambda *_: None)

        with self.view._expiry_lock:
            self.assertNotIn("custom:status", self.view._expiry_jobs)
        expire_old_draw()
        self.assertTrue(self.view.isVisible())

    def test_exit_event_stops_all_overlay_workers(self):
        from ok.util.handler import ExitEvent

        self.view.close()
        event = ExitEvent()
        self.view = Win32GdiOverlay(self.source_window, native=False, exit_event=event)
        event.set()
        self.view._expiry_handler.join(timeout=1)

        self.assertTrue(self.view._closed)
        self.assertFalse(self.view._expiry_handler.thread.is_alive())

    def test_exit_event_overlay_stop_does_not_join_workers(self):
        self.view._join_workers = Mock()

        self.view.stop()

        self.view._join_workers.assert_not_called()

    def test_dark_text_panel_is_translucent_and_clipped(self):
        pixels = np.full((8, 10, 4), 255, dtype=np.uint8)

        self.view._paint_dark_panel(pixels, -5, 2, 20, 7, alpha=180)

        np.testing.assert_array_equal(pixels[2:7, :, :3], 0)
        np.testing.assert_array_equal(pixels[2:7, :, 3], 180)
        np.testing.assert_array_equal(pixels[:2], 255)
        np.testing.assert_array_equal(pixels[7:], 255)

    def test_promote_alpha_rect_promotes_colored_pixels_and_preserves_dark_panel_alpha(self):
        pixels = np.zeros((10, 12, 4), dtype=np.uint8)
        self.view._paint_dark_panel(pixels, 1, 1, 6, 5, alpha=180)
        pixels[2, 3, :3] = (10, 20, 30)  # colored GDI pixel over dark panel
        pixels[7, 9, :3] = (40, 50, 60)  # outside dirty rect

        u32 = pixels.view(np.uint32).reshape((10, 12))
        self.view._promote_alpha_rect(u32, 0, 0, 8, 6)

        self.assertEqual(tuple(pixels[2, 3]), (10, 20, 30, 255))
        self.assertEqual(tuple(pixels[1, 1]), (0, 0, 0, 180))
        self.assertEqual(tuple(pixels[0, 0]), (0, 0, 0, 0))
        self.assertEqual(tuple(pixels[7, 9]), (40, 50, 60, 0))

    def test_mouse_move_without_alt_does_not_schedule_render(self):
        self.view.set_boxes_enabled(True)
        self.view._schedule_render = Mock()

        self.view._update_input_state(False, False, 30, 40)
        self.view._update_input_state(False, False, 50, 60)
        self.view._schedule_render.assert_not_called()

        self.view._update_input_state(True, False, 50, 60)
        self.view._schedule_render.assert_called_once_with()


class _Window:
    """Drive the overlay thread without creating a desktop window."""

    def __init__(self, user32):
        self.GetDC = user32.GetDC
        self.ReleaseDC = user32.ReleaseDC
        self.messages = queue.Queue()
        self.changed = threading.Condition()
        self.creating = threading.Event()
        self.create_gate = threading.Event()
        self.create_gate.set()
        self.ready = threading.Event()
        self.hwnd = 0
        self.visible = False
        self.shows = self.hides = self.posts = 0
        self.frames = []
        self.create_error = self.fail_posts = 0
        self.on_submit = self.on_show = None

    RegisterClassW = staticmethod(lambda *_: 1)
    GetCursorPos = TranslateMessage = staticmethod(lambda *_: 0)

    def CreateWindowExW(self, ex_style, _class, _title, _flags, _x, _y, _w, _h, owner, _menu, _instance, param):
        self.ex_style, self.owner = ex_style, owner
        self.creating.set()
        self.create_gate.wait(2)
        if self.create_error:
            ctypes.set_last_error(self.create_error)
            return None
        self.hwnd = 1234
        win32_gdi._instances[self.hwnd] = ctypes.cast(param, ctypes.POINTER(ctypes.py_object)).contents.value
        return self.hwnd

    def IsWindow(self, hwnd):
        return bool(hwnd) and hwnd == self.hwnd

    def DestroyWindow(self, hwnd):
        self.hwnd = 0
        self.visible = False
        win32_gdi._wnd_proc(hwnd, win32_gdi.WM_DESTROY, 0, 0)
        return True

    def PostMessageW(self, hwnd, message, wparam, lparam):
        if message == win32_gdi.WM_RENDER:
            with self.changed:
                self.posts += 1
                if self.fail_posts:
                    self.fail_posts -= 1
                    ctypes.set_last_error(1816)
                    self.changed.notify_all()
                    return False
        self.messages.put((hwnd, message, wparam, lparam))
        return True

    def PostThreadMessageW(self, _thread, message, wparam, lparam):
        self.messages.put((0, message, wparam, lparam))
        return True

    def PostQuitMessage(self, code):
        self.PostThreadMessageW(0, win32_gdi.WM_QUIT, code, 0)

    def GetMessageW(self, message, *_):
        self.ready.set()
        msg = message._obj
        msg.hwnd, msg.message, msg.wParam, msg.lParam = self.messages.get()
        return msg.message != win32_gdi.WM_QUIT

    def DispatchMessageW(self, message):
        msg = message._obj
        win32_gdi._wnd_proc(msg.hwnd, msg.message, msg.wParam, msg.lParam)
        with self.changed:
            self.changed.notify_all()

    def UpdateLayeredWindow(self, _hwnd, _screen, destination, size, *_):
        if self.on_submit is not None and self.on_submit() is False:
            ctypes.set_last_error(6)
            return False
        point, dimensions = destination._obj, size._obj
        self.frames.append((point.x, point.y, dimensions.cx, dimensions.cy))
        return True

    def SetWindowPos(self, _hwnd, _after, _x, _y, _w, _h, flags):
        if flags & win32_gdi.SWP_SHOWWINDOW:
            if self.on_show is not None and self.on_show() is False:
                ctypes.set_last_error(6)
                return False
            self.visible = True
            self.shows += 1
        if flags & win32_gdi.SWP_HIDEWINDOW:
            self.visible = False
            self.hides += 1
        return True

    def wait_for(self, predicate):
        with self.changed:
            assert self.changed.wait_for(predicate, timeout=2)


def _source(hwnd=111, x=10, width=100, *, y=20):
    source = SimpleNamespace(hwnd=hwnd, visible=True, x=x, y=y, width=width, height=80)
    source.get_capture_origin = lambda: (source.x, source.y)
    return source


@pytest.fixture
def native_overlay(monkeypatch):
    if win32_gdi.os.name != "nt":
        pytest.skip("requires Windows GDI")
    windows = _Window(win32_gdi.user32)
    monkeypatch.setattr(win32_gdi, "user32", windows)
    monkeypatch.setattr(win32_gdi, "_class_registered", False)
    monkeypatch.setattr(og, "ok", SimpleNamespace(screenshot=SimpleNamespace(ui_dict={})))
    overlays = []

    def create(source=None, **kwargs):
        view = Win32GdiOverlay(source, **kwargs)
        overlays.append(view)
        return view

    yield windows, create
    windows.create_gate.set()
    for view in overlays:
        view.close()


def test_delayed_native_creation_presents_current_state(native_overlay):
    windows, create = native_overlay
    windows.create_gate.clear()
    view = create(boxes_enabled=True)
    assert windows.creating.wait(2)
    view.sync_source_window(_source())
    windows.create_gate.set()
    assert windows.ready.wait(2)
    assert windows.owner is None and windows.ex_style & win32_gdi.WS_EX_TOPMOST
    assert view.isVisible() and windows.frames == [(10, 20, 100, 80)]


@pytest.mark.parametrize("create_fails", [False, True])
def test_interrupted_creation_closes_once(native_overlay, create_fails):
    windows, create = native_overlay
    windows.create_gate.clear()
    done = threading.Event()
    closed = []

    def on_closed(view):
        closed.append(view)
        done.set()

    view = create(on_closed=on_closed)
    assert windows.creating.wait(2)
    with patch.object(win32_gdi.logger, "error") as error:
        if create_fails:
            windows.create_error = 1400
        else:
            view.close(wait=False)
        windows.create_gate.set()
        assert done.wait(2)
        view.close()
    assert closed == [view]
    assert not windows.hwnd and view._input_thread is None
    if create_fails:
        assert "error=1400" in error.call_args.args[0]


def test_render_recovers_from_failed_post(native_overlay):
    windows, create = native_overlay
    view = create(boxes_enabled=True)
    assert windows.ready.wait(2)

    windows.fail_posts = 1
    source = _source()
    view.sync_source_window(source)
    windows.wait_for(view.isVisible)
    assert windows.posts == 2 and len(windows.frames) == 1

    source.x = 40
    windows.fail_posts = 1 + win32_gdi._POST_MESSAGE_MAX_RETRIES
    view.sync_source_window(source)
    windows.wait_for(lambda: windows.fail_posts == 0)
    view.sync_source_window(source)
    windows.wait_for(lambda: len(windows.frames) == 2)
    assert windows.frames[-1][0] == 40


def test_reuses_surface_and_skips_duplicate_geometry(native_overlay):
    windows, create = native_overlay
    source = _source()
    view = create(source, boxes_enabled=True)
    assert windows.ready.wait(2)
    surface = view._surface

    view.sync_source_window(source)
    assert windows.posts == 0
    source.x = 40
    view.sync_source_window(source)
    windows.wait_for(lambda: len(windows.frames) == 2)
    assert view._surface is surface

    source.width = 120
    view.sync_source_window(source)
    windows.wait_for(lambda: len(windows.frames) == 3)
    assert view._surface is not surface and windows.shows == 1


def test_releases_surface_when_last_overlay_content_is_disabled(native_overlay):
    windows, create = native_overlay
    view = create(_source(), boxes_enabled=True)
    assert windows.ready.wait(2) and view.isVisible()
    surface = view._surface

    view.draw("marker", lambda canvas, _: canvas.rectangle(5, 5, 10, 10))
    view.set_boxes_enabled(False)
    windows.wait_for(lambda: len(windows.frames) >= 2)
    assert view.isVisible() and view._surface is surface

    view.clear_draw("marker")
    windows.wait_for(lambda: not view.isVisible())
    assert view._surface is None

    view.set_boxes_enabled(True)
    windows.wait_for(view.isVisible)
    assert view._surface is not None and view._surface is not surface


def test_pauses_native_input_polling_until_boxes_are_enabled(native_overlay):
    windows, create = native_overlay
    polled = threading.Event()

    def get_cursor_pos(_point):
        polled.set()
        return False

    windows.GetCursorPos = get_cursor_pos
    view = create(_source(), boxes_enabled=True)
    assert windows.ready.wait(2) and polled.wait(1)

    view.set_boxes_enabled(False)
    windows.wait_for(lambda: not view.isVisible())
    polled.clear()
    if polled.wait(0.1):  # An input sample may already be in progress when boxes are disabled.
        polled.clear()
        assert not polled.wait(0.1)

    view.set_boxes_enabled(True)
    assert polled.wait(1)


def test_static_source_recovers_from_first_frame_dc_failure(native_overlay):
    windows, create = native_overlay
    create_dc = win32_gdi.gdi32.CreateCompatibleDC
    with patch.object(win32_gdi.gdi32, "CreateCompatibleDC", side_effect=_fail_once(create_dc)) as create_once:
        view = create(_source(), boxes_enabled=True)
        windows.wait_for(view.isVisible)
    assert create_once.call_count == 2 and len(windows.frames) == 1


def _fail_once(call):
    failed = False

    def invoke(*args):
        nonlocal failed
        if not failed:
            failed = True
            ctypes.set_last_error(8)
            return 0
        return call(*args)

    return invoke


@pytest.mark.parametrize("api, boxes, paints", [
    ("SaveDC", False, 1),
    ("SaveDC", True, 0),
    ("RestoreDC", False, 2),
])
def test_custom_dc_failure_presents_only_a_valid_frame(native_overlay, api, boxes, paints):
    windows, create = native_overlay
    view = create(boxes_enabled=boxes)
    assert windows.ready.wait(2)
    surfaces = []

    def paint(canvas, _view):
        surfaces.append(view._surface)
        canvas.rectangle(10, 10, 20, 20)

    view.draw("custom", paint)
    api_call = getattr(win32_gdi.gdi32, api)
    delete_object = win32_gdi.gdi32.DeleteObject
    with (
        patch.object(win32_gdi.gdi32, api, side_effect=_fail_once(api_call)),
        patch.object(win32_gdi.gdi32, "DeleteObject", wraps=delete_object) as delete,
    ):
        view.sync_source_window(_source())
        windows.wait_for(view.isVisible)
        assert len(windows.frames) == 1 and len(surfaces) == paints
        if api == "RestoreDC":
            assert surfaces[0] is not surfaces[1]
            delete.assert_any_call(surfaces[0].bitmap)


@pytest.mark.parametrize("raw_hdc", [False, True], ids=["canvas", "raw-hdc"])
def test_custom_painter_tracks_alpha_regions_automatically(native_overlay, raw_hdc):
    windows, create = native_overlay
    view = create(boxes_enabled=True)
    assert windows.ready.wait(2)

    def paint(canvas, _overlay):
        canvas.line(8, 30, 78, 30, dashed=True)
        canvas.line(40, 10, 40, 60)
        canvas.rectangle(10, 45, 12, 10, line_width=1)
        canvas.text(60, 8, "目标")
        if raw_hdc:
            win32_gdi.gdi32.TextOutW(canvas.hdc, 70, 60, "raw", 3)

    view.draw("custom", paint)
    with (
        patch.object(view, "_promote_alpha_full", wraps=view._promote_alpha_full) as full_alpha,
        patch.object(view, "_promote_alpha_rect", wraps=view._promote_alpha_rect) as rect_alpha,
    ):
        view.sync_source_window(_source())
        windows.wait_for(view.isVisible)

    pixels = view._surface.pixels
    assert pixels[0, 10, 3] == pixels[12, 40, 3] == pixels[45, 10, 3] == 255
    dash_alpha = pixels[30, 8:38, 3]
    assert (dash_alpha == 255).any() and (dash_alpha == 0).any()
    assert pixels[12, 10, 3] == 0
    assert pixels[8:25, 60:95, 3].any()
    np.testing.assert_array_equal(pixels[:, :, 3] != 0, pixels[:, :, :3].any(axis=2))
    if raw_hdc:
        assert pixels[60:78, 70:95, 3].any()
        full_alpha.assert_called_once()
        rect_alpha.assert_not_called()
    else:
        full_alpha.assert_not_called()
        rects = [call.args[1:] for call in rect_alpha.call_args_list]
        assert any(left <= 8 and right >= 78 and top <= 30 < bottom and bottom - top <= 10
                   for left, top, right, bottom in rects)
        assert any(top <= 10 and bottom >= 60 and left <= 40 < right and right - left <= 10
                   for left, top, right, bottom in rects)
        assert not any(right - left >= 70 and bottom - top >= 50
                       for left, top, right, bottom in rects)


def test_builtin_crosshair_and_symmetric_click_marker(native_overlay):
    windows, create = native_overlay
    source = _source(width=240)
    source.height = 160
    view = create(source, boxes_enabled=True)
    assert windows.ready.wait(2) and view.isVisible()
    view._copy_to_clipboard = lambda _: None

    x, y = 120, 80
    left, top = source.get_capture_origin()
    view._update_input_state(True, True, left + x, top + y)
    windows.wait_for(lambda: len(windows.frames) == 2)

    pixels = view._surface.pixels
    assert (pixels[y, 8:x - 8] == (0, 255, 0, 255)).all(axis=1).any()
    assert (pixels[y + 9:-8, x] == (0, 255, 0, 255)).all(axis=1).any()
    marker = pixels[y - 7:y + 9, x - 7:x + 9]
    red = (marker == (0, 0, 255, 255)).all(axis=2)
    expected = np.zeros((16, 16), dtype=bool)
    expected[7:9, 2:14] = True
    expected[2:14, 7:9] = True
    np.testing.assert_array_equal(red, expected)


def test_coordinate_panel_switches_corners_when_hovered(native_overlay):
    windows, create = native_overlay
    source = _source(width=1200)
    view = create(source, boxes_enabled=True)
    assert windows.ready.wait(2) and view.isVisible()
    left, top = source.get_capture_origin()

    for x, y, expected_alpha in (
        (600, 60, (180, 0)),
        (20, 22, (0, 180)),
        (600, 60, (0, 180)),
        (1180, 22, (180, 0)),
    ):
        frame_count = len(windows.frames)
        view._update_input_state(True, False, left + x, top + y)
        windows.wait_for(lambda: len(windows.frames) > frame_count)
        assert tuple(view._surface.pixels[11, [9, source.width - 9], 3]) == expected_alpha


@pytest.mark.parametrize("boundary", ["on_submit", "on_show"])
@pytest.mark.parametrize("succeeds", [False, True])
def test_source_switch_during_native_call_hides_stale_frame(native_overlay, boundary, succeeds):
    windows, create = native_overlay
    view = create(boxes_enabled=True)
    assert windows.ready.wait(2)
    if boundary == "on_submit":
        view.sync_source_window(_source())
        windows.wait_for(view.isVisible)
    hides = windows.hides

    def switch():
        setattr(windows, boundary, None)
        windows.fail_posts = 10
        view.sync_source_window(_source(hwnd=222, x=40))
        return succeeds

    setattr(windows, boundary, switch)
    if boundary == "on_submit":
        view.on_draw_box("box", [object()], None, None, True)
    else:
        view.sync_source_window(_source())
    windows.wait_for(lambda: windows.hides > hides and not view.isVisible())
    assert not windows.visible


def test_new_source_paint_failure_hides_previous_frame_before_retry(native_overlay):
    windows, create = native_overlay
    view = create(_source(), boxes_enabled=True)
    assert windows.ready.wait(2) and view.isVisible()
    allocate = win32_gdi.gdi32.CreateCompatibleDC
    windows.fail_posts = 1
    visible_at_allocation = []

    def allocate_on_retry(*args):
        visible_at_allocation.append(windows.visible)
        if len(visible_at_allocation) == 1:
            ctypes.set_last_error(8)
            return None
        return allocate(*args)

    with patch.object(win32_gdi.gdi32, "CreateCompatibleDC", side_effect=allocate_on_retry):
        view.sync_source_window(_source(hwnd=222, x=40, width=120))
        windows.wait_for(lambda: len(windows.frames) == 2 and view.isVisible())

    assert visible_at_allocation[-1] is False
    assert windows.frames == [(10, 20, 100, 80), (40, 20, 120, 80)]


def test_frequent_updates_do_not_starve_presentation(native_overlay):
    windows, create = native_overlay
    view = create(boxes_enabled=True)
    assert windows.ready.wait(2)
    updates = []

    def draw(_canvas, overlay):
        if len(updates) < 5:
            updates.append(len(windows.frames))
            overlay.on_draw_box("box", [object()], None, None, True)

    view.draw("updates", draw)
    view.sync_source_window(_source())
    windows.wait_for(lambda: len(updates) == 5)
    assert updates[1] > 0


def test_switching_source_clears_old_content_and_missing_window_detaches():
    source = _source()
    view = Win32GdiOverlay(source, native=False, boxes_enabled=True)
    try:
        view._copy_to_clipboard = lambda _: None
        view.update_blur_patches([(0, 0, 1, 1, np.zeros((1, 1, 3), dtype=np.uint8))])
        view._update_input_state(True, True, 20, 30)
        assert view.blur_images and view._click_points

        source.hwnd = 222
        view.sync_source_window(source)
        assert not view.blur_images and not view._click_points and view.isVisible()

        source.hwnd = 0
        view.sync_source_window(source)
        assert not view.isVisible()

        source.hwnd = 333
        view.sync_source_window(source)
        assert view.isVisible()
        view.sync_source_window(None)
        assert not view.isVisible()
    finally:
        view.close()
