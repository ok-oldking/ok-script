import re
import threading
import time
from typing import Any, List
import cv2
from numpy import ndarray

from ok.core.events import communicate
from ok.core.icons import Icon
from ok.core.notifications import alert_error
from ok.feature.Box import find_boxes_by_name, find_boxes_within_boundary, Box, find_box_by_name, relative_box, \
    sort_boxes, find_highest_confidence_box
from ok.feature.FeatureSet import adjust_coordinates, resize_image, scale_box, join_list_elements
from ok.task.exceptions import HotkeyConfigException
from ok.util.color import calculate_color_percentage
from ok.util.config import Config
from ok.util.explorer import reveal_in_explorer
from ok.util.handler import Handler
from ok.util.logger import Logger
from ok.util.process import create_shortcut

VALID_NAMED_KEYS = {
    'esc', 'tab', 'shift', 'lshift', 'rshift', 'shift_l', 'shift_r',
    'ctrl', 'control', 'lctrl', 'rctrl', 'lcontrol', 'rcontrol', 'ctrl_l', 'ctrl_r',
    'alt', 'lalt', 'ralt', 'alt_l', 'alt_r', 'alt_gr',
    'enter', 'return', 'space', 'backspace', 'up', 'down', 'left', 'right',
    'pageup', 'pagedown', 'page_up', 'page_down',
    'home', 'end', 'insert', 'delete', 'capslock', 'numlock', 'scrolllock', 'printscreen',
    'caps_lock', 'num_lock', 'scroll_lock', 'print_screen',
    'f1', 'f2', 'f3', 'f4', 'f5', 'f6', 'f7', 'f8', 'f9', 'f10', 'f11', 'f12',
    'num0', 'num1', 'num2', 'num3', 'num4', 'num5', 'num6', 'num7', 'num8', 'num9',
    'windows', 'win', 'command', 'cmd', 'cmd_l', 'cmd_r', 'meta',
    'mouse4', 'mouse5', 'xbutton1', 'xbutton2'
}

# Named boxes accepted by get_box_by_name: (x, y, to_x, to_y) relative to the screen.
SCREEN_REGIONS = {
    'full_screen': (0, 0, 1, 1),
    'right': (0.5, 0, 1, 1),
    'bottom_right': (0.5, 0.5, 1, 1),
    'top_right': (0.5, 0, 1, 0.5),
    'left': (0, 0, 0.5, 1),
    'bottom_left': (0, 0.5, 0.5, 1),
    'top_left': (0, 0, 0.5, 0.5),
    'bottom': (0, 0.5, 1, 1),
    'top': (0, 0, 1, 0.5),
}

logger = Logger.get_logger(__name__)


class ExecutorOperation:
    """
    Base class for operations in the task executor.

    任务执行器中操作的基类。
    """

    def __init__(self, executor, app):
        self._executor = executor
        self._app = app
        self.logger = Logger.get_logger(self.__class__.__name__)
        self.last_click_time = 0
        self.logger.debug(f'ExecutorOperation init {executor.scene}')
        self.scene = executor.scene

    def validate_key(self, key):
        if isinstance(key, int):
            key = str(key)
        if not isinstance(key, str):
            raise HotkeyConfigException(str(key))
        k = key.lower()
        if len(k) == 1:
            if not (k.isalnum() or k in ' `~!@#$%^&*()-_=+[{]}\\|;:\'",<.>/?'):
                raise HotkeyConfigException(key)
        elif k not in VALID_NAMED_KEYS:
            raise HotkeyConfigException(key)
        return key

    def exit_is_set(self):
        """
        Checks if the exit event is set.

        检查退出事件是否设置。

        :return: True if set, False otherwise. 如果设置返回 True，否则 False。
        """
        return self.executor.exit_event.is_set()

    def get_task_by_class(self, cls):
        """
        Gets a task by its class.

        通过类获取任务。

        :param cls: The task class. 任务类。
        :return: The task instance or None. 任务实例或 None。
        """
        return self.executor.get_task_by_class(cls)

    def get_tasks(self):
        """Return registered tasks without exposing the executor to extensions."""
        return list(self.executor.get_all_tasks())

    def box_in_horizontal_center(self, box, off_percent=0.02):
        """
        Checks if a box is in the horizontal center.

        检查框是否在水平中心。

        :param box: The box to check. 要检查的框。
        :param off_percent: Offset percentage tolerance. 偏移百分比容差。
        :return: True if centered, False otherwise. 如果居中返回 True，否则返回 False。
        """
        if box is None:
            return False

        width = self.executor.method.width
        return abs(box.x + box.width / 2 - width / 2) / width < off_percent

    @property
    def executor(self):
        return self._executor

    @property
    def debug(self):
        return self.executor.debug

    def start_device(self):
        self._app.start_controller.start_device()

    def get_overlay_view(self):
        """Return the raw shared overlay widget when running with the GUI."""
        if hasattr(self._app, 'get_overlay_view'):
            return self._app.get_overlay_view()
        return None

    def clipboard(self):
        from ok.third_party.paperclip import paste
        return paste()

    def is_scene(self, the_scene):
        return isinstance(self.executor.current_scene, the_scene)

    def reset_scene(self):
        self.executor.reset_scene()

    def click(self, x: int | Box | List[Box] = -1, y=-1, move_back=False, name=None, interval=-1, move=True,
              down_time=0.02, after_sleep=0, key='left', hcenter=False, vcenter=False):
        """
        Performs a click action. If x or y is between 0 and 1, it will be treated as relative coordinates and automatically proxy to `click_relative`.

        执行点击动作。如果 x 或 y 在 0 到 1 之间，将被视为相对坐标并自动代理到 `click_relative`。

        :param x: X coordinate, Box, List[Box], or relative coordinate (0-1). x 坐标、Box、Box列表或相对坐标 (0-1)。
        :param y: Y coordinate or relative coordinate (0-1). y 坐标或相对坐标 (0-1)。
        :param move_back: Move back after click. 点击后移回。
        :param name: Name for logging. 日志名称。
        :param interval: Click interval check. 点击间隔检查。
        :param move: Move mouse before click. 点击前移动鼠标。
        :param down_time: Mouse down time. 鼠标按下时间。
        :param after_sleep: Sleep after click. 点击后睡眠。
        :param key: Mouse button ('left', 'middle', 'right'). 鼠标按钮。
        :return: True if successful. 如果成功返回 True。
        """
        if isinstance(x, Box) or isinstance(x, list):
            return self.click_box(x, move_back=move_back, move=move, down_time=down_time, after_sleep=after_sleep)
        elif 0 < x < 1 or 0 < y < 1:
            return self.click_relative(x, y, move_back=move_back, move=move, interval=interval, after_sleep=after_sleep,
                                       name=name, down_time=down_time, key=key, hcenter=hcenter, vcenter=vcenter)
        if not self.check_interval(interval):
            self.executor.reset_scene()
            return False
        communicate.emit_draw_box(f"{key}_click",
                                  [Box(max(0, x - 10), max(0, y - 10), 20, 20, name="click", confidence=-1)],
                                  "green")
        self.executor.interaction.click(x, y, move_back=move_back, name=name, move=move, down_time=down_time, key=key)
        if name:
            self.logger.info(f'{key}_click {name} {x, y} after_sleep {after_sleep}')
        if after_sleep > 0:
            self.sleep(after_sleep)
        self.executor.reset_scene()
        return True

    def back(self, *args, after_sleep=0, **kwargs):
        self.executor.interaction.back(*args, **kwargs)
        if after_sleep > 0:
            self.sleep(after_sleep)

    def middle_click(self, *args, **kwargs):
        return self.click(*args, **kwargs, key="middle")

    def right_click(self, *args, **kwargs):
        return self.click(*args, **kwargs, key="right")

    def check_interval(self, interval):
        if interval <= 0:
            return True
        now = time.time()
        if now - self.last_click_time < interval:
            return False
        else:
            self.last_click_time = now
            return True

    def is_adb(self):
        if device := self._executor.device_manager.get_preferred_device():
            return device.get('device') == 'adb' or device.get('device') == 'emulator'

    def is_browser(self):
        if device := self._executor.device_manager.get_preferred_device():
            return device.get('device') == 'browser'

    def mouse_down(self, x=-1, y=-1, name=None, key="left"):
        frame = self.executor.nullable_frame()
        communicate.emit_draw_box("mouse_down",
                                  [Box(max(0, x - 10), max(0, y - 10), 20, 20, name="click", confidence=-1)], "green",
                                  frame)
        self.executor.reset_scene()
        self.executor.interaction.mouse_down(x, y, name=name, key=key)

    def mouse_up(self, name=None, key="left"):
        communicate.emit_draw_box("mouse_up",
                                  self.box_of_screen(0.5, 0.5, width=0.01, height=0.01, name="mouse_up", confidence=-1),
                                  "green")
        self.executor.interaction.mouse_up(key=key)
        self.executor.reset_scene()

    def swipe_relative(self, from_x, from_y, to_x, to_y, duration=0.5, settle_time=0):
        """
        Performs a relative swipe.

        执行相对滑动。

        :param from_x: Start relative X. 起始相对 X。
        :param from_y: Start relative Y. 起始相对 Y。
        :param to_x: End relative X. 结束相对 X。
        :param to_y: End relative Y. 结束相对 Y。
        :param duration: Duration in seconds. 持续时间（秒）。
        :param settle_time: Settle time after swipe. 滑动后稳定时间。
        """
        self.swipe(int(self.width * from_x), int(self.height * from_y), int(self.width * to_x),
                   int(self.height * to_y), duration, settle_time=settle_time)

    # ==================================================================
    # 手势：缩放 / Fling / 拖拽 / 长按 / 双击 / 多点滑动
    # 参考 click 的集成方式：坐标归一 + 调试框 + reset_scene + after_sleep
    # ==================================================================
    def _resolve_point(self, x, y=None):
        """
        归一手势坐标，对齐 click 的坐标语义：
        Box → 框内随机点；(x, y) 元素均在 0~1 → 相对屏幕；否则按像素。
        :return: (x, y) 像素点
        """
        if isinstance(x, Box):
            return x.relative_with_variance(0.5, 0.5)
        if isinstance(x, (tuple, list)) and len(x) == 2 and all(
                isinstance(v, (int, float)) and 0 < v < 1 for v in x):
            return int(self.width * x[0]), int(self.height * x[1])
        if isinstance(x, (tuple, list)) and len(x) == 2:
            return round(x[0]), round(x[1])
        if 0 < x < 1 or (y is not None and 0 < y < 1):
            return int(self.width * x), int(self.height * (y if y is not None else x))
        return round(x), round(y if y is not None else 0)

    def _emit_gesture_box(self, key, points):
        pts = [p for p in points if p is not None]
        if not pts:
            return
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        box = Box(min(xs), min(ys), max(max(xs) - min(xs), 10), max(max(ys) - min(ys), 10),
                  name=key, confidence=-1)
        communicate.emit_draw_box(key, [box], "green")

    def _gesture(self, method_name, args, key, after_sleep=0, **kwargs):
        """统一手势下发：调试框 + reset_scene + 交互层分发 + after_sleep。
        交互层不支持该手势时告警跳过，不抛异常（对齐 _require_u2 的降级策略）。"""
        points = [a for a in args if isinstance(a, (tuple, list)) and len(a) == 2
                  and all(isinstance(v, (int, float)) for v in a)]
        self._emit_gesture_box(key, points)
        self.executor.reset_scene()
        interaction = self.executor.interaction
        fn = getattr(interaction, method_name, None)
        if not callable(fn):
            self.logger.warning(
                f'{method_name} not supported by {type(interaction).__name__}, skipped')
            return False
        fn(*args, **kwargs)
        if after_sleep > 0:
            self.sleep(after_sleep)
        return True

    def scroll_page(self, direction='forward', percent=0.6, duration=0.3, after_sleep=0.1,
                    settle_time=0):
        """按页滚动屏幕内容（ADB 页面滚动语义，区别于滚轮 scroll）。"""
        return self._gesture('scroll_page', (), 'scroll_page', after_sleep=after_sleep,
                      direction=direction, percent=percent, duration=duration,
                      settle_time=settle_time)

    def scroll_horizontal(self, direction='right', percent=0.6, duration=0.3, after_sleep=0.1):
        """水平滚动屏幕内容。"""
        return self._gesture('scroll_horizontal', (), 'scroll_horizontal', after_sleep=after_sleep,
                      direction=direction, percent=percent, duration=duration)

    def fling(self, direction='forward', percent=0.8, duration=0.02, after_sleep=0.5):
        """快速滑动（带惯性）。"""
        return self._gesture('fling', (), 'fling', after_sleep=after_sleep,
                      direction=direction, percent=percent, duration=duration)

    def pinch_in(self, percent=50, steps=20, after_sleep=0.5):
        """双指捏合（缩小）。"""
        return self._gesture('pinch_in', (), 'pinch_in', after_sleep=after_sleep,
                      percent=percent, steps=steps)

    def pinch_out(self, percent=50, steps=20, after_sleep=0.5):
        """双指张开（放大）。"""
        return self._gesture('pinch_out', (), 'pinch_out', after_sleep=after_sleep,
                      percent=percent, steps=steps)

    def zoom(self, zoom_in=True, percent=50, steps=20, after_sleep=0.5):
        """统一缩放入口。"""
        return self._gesture('zoom', (), 'zoom', after_sleep=after_sleep,
                      zoom_in=zoom_in, percent=percent, steps=steps)

    def two_finger_gesture(self, start1, start2, end1, end2, duration=0.5, after_sleep=0.5):
        """通用双指手势。start1/start2/end1/end2: 像素、相对 0~1 或 Box。
        四个点打包为四个元组位置参数（ADB 端签名 (start1, start2, end1, end2)），不拍平。"""
        p1 = self._resolve_point(start1)
        p2 = self._resolve_point(start2)
        p3 = self._resolve_point(end1)
        p4 = self._resolve_point(end2)
        return self._gesture('two_finger_gesture', (p1, p2, p3, p4), 'two_finger_gesture',
                      after_sleep=after_sleep, duration=duration)

    def drag(self, from_x, from_y, to_x, to_y, duration=1.0, settle_time=0.15, after_sleep=0.5):
        """拖拽：支持像素、相对 0~1、Box。
        四个标量按 ADB 端签名 (from_x, from_y, to_x, to_y) 展开为位置参数。"""
        p1 = self._resolve_point(from_x, from_y)
        p2 = self._resolve_point(to_x, to_y)
        return self._gesture('drag', (*p1, *p2), 'drag',
                      after_sleep=after_sleep, duration=duration, settle_time=settle_time)

    def long_click(self, x, y=None, duration=1.0, after_sleep=0.5, name=None):
        """长按：支持像素、相对 0~1、Box。"""
        p = self._resolve_point(x, y)
        return self._gesture('long_click', p, name or 'long_click',
                      after_sleep=after_sleep, duration=duration)

    def double_click(self, x, y=None, interval=0.1, after_sleep=0.5, name=None):
        """双击：支持像素、相对 0~1、Box。"""
        p = self._resolve_point(x, y)
        return self._gesture('double_click', p, name or 'double_click',
                      after_sleep=after_sleep, interval=interval)

    def swipe_points(self, points, duration=0.2, after_sleep=0.5):
        """多点连续滑动：[(x, y), ...]，元素可为像素、相对 0~1、Box。
        points 作为单个列表参数下发（u2 swipe_points(points, duration)），不拍平。"""
        pts = []
        for p in points:
            if isinstance(p, Box):
                pts.append(p.relative_with_variance(0.5, 0.5))
            elif isinstance(p, (tuple, list)) and len(p) == 2 and all(
                    isinstance(v, (int, float)) and (0 < v < 1) for v in p):
                pts.append((int(self.width * p[0]), int(self.height * p[1])))
            else:
                pts.append(tuple(p))
        return self._gesture('swipe_points', (tuple(pts),), 'swipe_points',
                      after_sleep=after_sleep, duration=duration)

    def input_text(self, text):
        name = f"input_text_{text}"
        communicate.emit_draw_box(name, self.box_of_screen(0.5, 0.5, width=0.01, height=0.01, name=name, confidence=-1),
                                  "blue")
        self.executor.interaction.input_text(text)

    @property
    def hwnd(self):
        return self.executor.device_manager.hwnd_window

    def scroll_relative(self, x, y, count):
        self.scroll(int(self.width * x), int(self.height * y), count)

    def scroll(self, x, y, count):
        if 0 < x < 1 or 0 < y < 1:
            return self.scroll_relative(x=x, y=y, count=count)
        frame = self.executor.nullable_frame()
        communicate.emit_draw_box("scroll", [
            Box(x, y, 10, 10,
                name="scroll")], "green", frame)
        # ms = int(duration * 1000)
        self.executor.interaction.scroll(x, y, count)
        self.executor.reset_scene()
        # self.sleep(duration)

    def swipe(self, from_x, from_y, to_x, to_y, duration=0.5, after_sleep=0.1, settle_time=0):
        """
        Performs swipe gesture.

        执行滑动手势。

        :param from_x: Start X. 起始 X。
        :param from_y: Start Y. 起始 Y。
        :param to_x: End X. 结束 X。
        :param to_y: End Y. 结束 Y。
        :param duration: Duration. 持续时间。
        :param after_sleep: Sleep after. 后睡眠。
        :param settle_time: Settle time. 稳定时间。
        """
        frame = self.executor.nullable_frame()
        communicate.emit_draw_box("swipe", [
            Box(min(from_x, to_x), min(from_y, to_y), max(abs(from_x - to_x), 10), max(abs(from_y - to_y), 10),
                name="swipe")], "green", frame)
        ms = int(duration * 1000)
        self.executor.reset_scene()
        self.executor.interaction.swipe(from_x, from_y, to_x, to_y, ms, settle_time=settle_time)
        self.sleep(after_sleep)

    def screenshot(self, name=None, frame=None, show_box=False, frame_box=None):
        if name is None:
            raise ValueError('screenshot name cannot be None')
        communicate.screenshot.emit(self.frame if frame is None else frame, name, show_box, frame_box)

    def click_box_if_name_match(self, boxes, names, relative_x=0.5, relative_y=0.5):
        """
        Clicks on a box from a list of boxes if the box's name matches one of the specified names.
        The box to click is selected based on the order of names provided, with priority given
        to the earliest match in the names list.

        Parameters:
        - boxes (list): A list of box objects. Each box object must have a 'name' attribute.
        - names (str or list): A string or a list of strings representing the name(s) to match against the boxes' names.
        - relative_x (float, optional): The relative X coordinate within the box to click,
                                        as a fraction of the box's width. Defaults to 0.5 (center).
        - relative_y (float, optional): The relative Y coordinate within the box to click,
                                        as a fraction of the box's height. Defaults to 0.5 (center).

        Returns:
        - box: the matched box

        The method attempts to find and click on the highest-priority matching box. If no matches are found,
        or if there are no boxes, the method returns False. This operation is case-sensitive.
        """
        to_click = find_box_by_name(boxes, names)
        if to_click is not None:
            self.logger.info(f"click_box_if_name_match found {to_click}")
            self.click_box(to_click, relative_x, relative_y)
            return to_click

    def box_of_screen(self, x, y, to_x=1.0, to_y=1.0, width=0.0, height=0.0, name=None,
                      hcenter=False, vcenter=False, confidence=1.0):
        if name is None:
            name = f"{x} {y} {width} {height}"
        if self.out_of_ratio():
            should_width = self.executor.device_manager.supported_ratio * self.height
            return self.box_of_screen_scaled(should_width, self.height,
                                             x_original=x * should_width,
                                             y_original=self.height * y,
                                             to_x=to_x * should_width,
                                             to_y=to_y * self.height, width_original=width * should_width,
                                             height_original=self.height * height,
                                             name=name, hcenter=hcenter, vcenter=vcenter, confidence=confidence)
        else:
            return relative_box(self.executor.method.width, self.executor.method.height, x, y,
                                to_x=to_x, to_y=to_y, width=width, height=height, name=name, confidence=confidence)

    def out_of_ratio(self):
        if self.height == 0:
            return False
        return self.executor.device_manager.supported_ratio and abs(
            self.width / self.height - self.executor.device_manager.supported_ratio) > 0.01

    def ensure_in_front(self):
        if self.is_adb():
            self.executor.device_manager.adb_ensure_in_front()
        elif self.hwnd:
            if not self.hwnd.bring_to_front():
                self.logger.warning("ensure_in_front: bring_to_front failed, continuing")
        else:
            self.logger.warning("ensure_in_front: not adb and no hwnd found")

    def box_of_screen_scaled(self, original_screen_width, original_screen_height, x_original, y_original,
                             to_x=0, to_y=0, width_original=0, height_original=0,
                             name=None, hcenter=False, vcenter=False, confidence=1.0):
        if width_original == 0:
            width_original = to_x - x_original
        if height_original == 0:
            height_original = to_y - y_original
        x, y, w, h, scale = adjust_coordinates(x_original, y_original, width_original, height_original,
                                               self.screen_width, self.screen_height, original_screen_width,
                                               original_screen_height, hcenter=hcenter, vcenter=vcenter)
        return Box(x, y, w, h, name=name, confidence=confidence)

    def height_of_screen(self, percent):
        return int(percent * self.executor.method.height)

    @property
    def screen_width(self):
        return self.executor.method.width

    @property
    def screen_height(self):
        return self.executor.method.height

    def width_of_screen(self, percent):
        return int(percent * self.executor.method.width)

    def click_relative(self, x, y, move_back=False, hcenter=False, vcenter=False, move=True, after_sleep=0, name=None,
                       interval=-1,
                       down_time=0.02,
                       key="left"):
        if self.out_of_ratio():
            should_width = self.executor.device_manager.supported_ratio * self.height
            x, y, w, h, scale = adjust_coordinates(x * should_width, y * self.height, 0, 0,
                                                   self.screen_width, self.screen_height, should_width,
                                                   self.height, hcenter=hcenter, vcenter=vcenter)
        else:
            x, y = int(self.width * x), int(self.height * y)
        self.click(x, y, move_back, name=name, move=move, down_time=down_time, after_sleep=after_sleep,
                   interval=interval, key=key)

    def middle_click_relative(self, x, y, move_back=False, down_time=0.01):
        self.middle_click(int(self.width * x), int(self.height * y), move_back,
                          name=f'relative({x:.2f}, {y:.2f})', down_time=down_time)

    @property
    def height(self):
        return self.executor.method.height

    @property
    def width(self):
        return self.executor.method.width

    def move_relative(self, x, y):
        self.move(int(self.width * x), int(self.height * y))

    def move(self, x, y):
        self.executor.interaction.move(x, y)
        self.executor.reset_scene()

    def click_box(self, box: Box | List[Box] = None, relative_x=0.5, relative_y=0.5, raise_if_not_found=False,
                  move_back=False, move=True, down_time=0.01, after_sleep=1):
        """
        Clicks on a box.

        点击框。

        :param box: Box or name. 框或名称。
        :param relative_x: Relative X in box. 框内相对 X。
        :param relative_y: Relative Y in box. 框内相对 Y。
        :param raise_if_not_found: Raise if not found. 未找到时抛出异常。
        :param move_back: Move back after. 点击后移回。
        :param down_time: Down time. 按下时间。
        :param after_sleep: Sleep after. 后睡眠。
        :return: True if clicked. 如果点击返回 True。
        """
        if isinstance(box, list):
            if len(box) > 0:
                box = box[0]

        if isinstance(box, str):
            box = self.get_box_by_name(box)

        if not box:
            self.logger.error(f"click_box box is None")
            if raise_if_not_found:
                raise Exception(f"click_box box is None")
            return
        x, y = box.relative_with_variance(relative_x, relative_y)
        return self.click(x, y, name=box.name, move_back=move_back, move=move, down_time=down_time,
                          after_sleep=after_sleep)

    def wait_scene(self, scene_type=None, time_out=0, pre_action=None, post_action=None):
        """
        Waits for a scene.

        等待场景。

        :param scene_type: Scene type. 场景类型。
        :param time_out: Timeout. 超时。
        :param pre_action: Pre action. 前动作。
        :param post_action: Post action. 后动作。
        :return: Result. 结果。
        """
        return self.executor.wait_scene(scene_type, time_out, pre_action, post_action)

    def sleep(self, timeout):
        """
        Sleeps for a duration.

        睡眠一段时间。

        :param timeout: Sleep time. 睡眠时间。
        :return: Always True. 总是 True。
        """
        self.executor.sleep(timeout)
        return True

    def send_key(self, key, down_time=0.02, interval=-1, after_sleep=0):
        """
        Sends a key event.

        发送键事件。

        :param key: Key to send. 要发送的键。
        :param down_time: Down time. 按下时间。
        :param interval: Interval check. 间隔检查。
        :param after_sleep: Sleep after. 后睡眠。
        :return: True if sent. 如果发送返回 True。
        """
        key = self.validate_key(key)
        if not self.check_interval(interval):
            self.executor.reset_scene()
            return False
        communicate.emit_draw_box("send_key",
                                  [Box(max(0, 0), max(0, 0), 20, 20, name="send_key_" + str(key), confidence=-1)],
                                  "green")
        self.executor.reset_scene()
        self.executor.interaction.send_key(key, down_time)
        if after_sleep > 0:
            self.sleep(after_sleep)
        return True

    def get_global_config(self, option):
        return self.executor.global_config.get_config(option)

    def get_global_config_desc(self, option):
        return self.executor.global_config.get_config_desc(option)

    def send_key_down(self, key, after_sleep=0):
        key = self.validate_key(key)
        self.executor.reset_scene()
        self.executor.interaction.send_key_down(key)
        if after_sleep > 0:
            self.sleep(after_sleep)

    def send_key_up(self, key, after_sleep=0):
        key = self.validate_key(key)
        self.executor.reset_scene()
        self.executor.interaction.send_key_up(key)
        if after_sleep > 0:
            self.sleep(after_sleep)

    def wait_until(self, condition, time_out=0, pre_action=None, post_action=None, settle_time=-1,
                   raise_if_not_found=False, *, refresh_frame=True):
        """
        Waits until condition is true.

        等待直到条件为真。

        :param condition: Condition function. 条件函数。
        :param time_out: Timeout. 超时。
        :param pre_action: Pre action. 前动作。
        :param post_action: Post action. 后动作。
        :param settle_time: Settle time. 稳定时间。
        :param raise_if_not_found: Raise if not found. 未找到抛出异常。
        :param refresh_frame: Set to False when the condition captures its own input.
        :return: Result. 结果。
        """
        return self.executor.wait_condition(condition, time_out, pre_action, post_action, settle_time=settle_time,
                                            raise_if_not_found=raise_if_not_found, refresh_frame=refresh_frame)

    def wait_click_box(self, condition, time_out=0, pre_action=None, post_action=None, raise_if_not_found=False):
        target = self.wait_until(condition, time_out, pre_action, post_action)
        self.click_box(box=target, raise_if_not_found=raise_if_not_found)
        return target

    def next_frame(self):
        """
        Gets next frame.

        获取下一帧。

        :return: Frame. 帧。
        """
        return self.executor.next_frame()

    def adb_ui_dump(self):
        return self.executor.device_manager.adb_ui_dump()

    @property
    def frame(self):
        return self.executor.frame

    @staticmethod
    def draw_boxes(feature_name=None, boxes=None, color="red", debug=True):
        communicate.emit_draw_box(feature_name, boxes, color, debug=debug)

    def clear_box(self):
        communicate.clear_box.emit()

    def calculate_color_percentage(self, color, box: Box | str):
        # Copy: named boxes are shared FeatureSet entries.
        box = self.get_box_by_name(box).copy()
        percentage = calculate_color_percentage(self.frame, color, box)
        box.confidence = percentage
        self.draw_boxes(box.name, box)
        return percentage

    def recognize_gpu(self, *, colors=(), templates=(), timeout=4.0):
        """Analyze one fresh native WGC frame. Pass (Box, color) and (Box, BGR image) pairs.

        Returns (color fractions, best-match boxes) or None. Confidence uses
        normalized root mean square error. The cached task frame is unchanged.
        """
        recognize = getattr(self.executor.method, 'recognize_gpu', None)
        if recognize is None:
            raise NotImplementedError('GPU recognition requires native Windows Graphics Capture')
        self.executor.check_enabled()
        return recognize(colors=colors, templates=templates, timeout=timeout)

    def adb_shell(self, *args, **kwargs):
        """
        Executes ADB shell command.

        执行 ADB shell 命令。

        :param args: Arguments. 参数。
        :param kwargs: Keyword arguments. 关键字参数。
        :return: Output or None. 输出或 None。
        """
        return self.executor.device_manager.shell(*args, **kwargs)


class FindFeature(ExecutorOperation):
    """
    Class for finding features in images.

    在图像中查找特征的类。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    def find_feature(self, feature_name=None, horizontal_variance=0, vertical_variance=0, threshold=0,
                     use_gray_scale=False, x=-1, y=-1, to_x=-1, to_y=-1, width=-1, height=-1, box=None, canny_lower=0,
                     canny_higher=0, frame_processor=None, template=None, match_method=cv2.TM_CCOEFF_NORMED,
                     screenshot=False,
                     mask_function=None, frame=None, limit=0, target_height=0) -> List[Box]:
        image = frame if frame is not None else self.executor.frame
        if image is None:
            return []
        if box and isinstance(box, str):
            box = self.get_box_by_name(box)
        return self.executor.feature_set.find_feature(image, feature_name,
                                                      horizontal_variance,
                                                      vertical_variance,
                                                      threshold, use_gray_scale, x, y, to_x, to_y, width, height,
                                                      box=box, match_method=match_method, screenshot=screenshot,
                                                      canny_lower=canny_lower, canny_higher=canny_higher,
                                                      frame_processor=frame_processor,
                                                      template=template, mask_function=mask_function, limit=limit,
                                                      target_height=target_height)

    def get_feature_by_name(self, name):
        if self.executor.feature_set:
            return self.executor.feature_set.get_feature_by_name(self.frame, name)
        raise ValueError(f"No feature found for name {name}")

    def get_box_by_name(self, name):
        if isinstance(name, Box):
            return name
        if region := SCREEN_REGIONS.get(name):
            return self.box_of_screen(*region, name=name)
        if self.executor.feature_set:
            box = self.executor.feature_set.get_box_by_name(self.frame, name)
            if box:
                return box
        raise ValueError(f"No box found for category {name}")

    def find_feature_and_set(self, features, horizontal_variance=0, vertical_variance=0, threshold=0):
        ret = True
        if features is None:
            raise Exception("features cannot be None")
        if isinstance(features, str):
            features = [features]
        for feature in features:
            result = self.find_one(feature, horizontal_variance, vertical_variance, threshold)
            if result is None:
                ret = False
            setattr(self, feature, result)
        return ret

    def wait_feature(self, feature, horizontal_variance=0, vertical_variance=0, threshold=0,
                     time_out=0, pre_action=None, post_action=None, use_gray_scale=False, box=None,
                     raise_if_not_found=False, canny_lower=0, canny_higher=0, settle_time=-1,
                     frame_processor=None, target_height=0):
        return self.wait_until(
            lambda: self.find_one(feature, horizontal_variance, vertical_variance, threshold,
                                  use_gray_scale=use_gray_scale, box=box,
                                  canny_lower=canny_lower, canny_higher=canny_higher,
                                  frame_processor=frame_processor, target_height=target_height),
            time_out=time_out,
            pre_action=pre_action,
            post_action=post_action,
            raise_if_not_found=raise_if_not_found, settle_time=settle_time)

    def wait_click_feature(self, feature, horizontal_variance=0, vertical_variance=0, threshold=0, relative_x=0.5,
                           relative_y=0.5,
                           time_out=0, pre_action=None, post_action=None, box=None, raise_if_not_found=True,
                           use_gray_scale=False, canny_lower=0, canny_higher=0, click_after_delay=0, settle_time=-1,
                           after_sleep=0, target_height=0):
        box = self.wait_until(
            lambda: self.find_one(feature, horizontal_variance, vertical_variance, threshold, box=box,
                                  use_gray_scale=use_gray_scale, canny_lower=canny_lower, canny_higher=canny_higher,
                                  target_height=target_height),
            time_out=time_out,
            pre_action=pre_action,
            post_action=post_action, raise_if_not_found=raise_if_not_found,
            settle_time=settle_time)
        if box is not None:
            if click_after_delay > 0:
                self.sleep(click_after_delay)
            self.click_box(box, relative_x, relative_y, after_sleep=after_sleep)
            return True
        return False

    def find_one(self, feature_name=None, horizontal_variance=0, vertical_variance=0, threshold=0,
                 use_gray_scale=False, box=None, canny_lower=0, canny_higher=0,
                 frame_processor=None, template=None, mask_function=None, frame=None, match_method=cv2.TM_CCOEFF_NORMED,
                 screenshot=False, limit=1, target_height=0, x=-1, y=-1, to_x=-1, to_y=-1, width=-1,
                 height=-1) -> Box:
        boxes = self.find_feature(feature_name=feature_name, horizontal_variance=horizontal_variance,
                                  vertical_variance=vertical_variance, threshold=threshold,
                                  use_gray_scale=use_gray_scale, box=box, canny_lower=canny_lower,
                                  canny_higher=canny_higher, match_method=match_method, screenshot=screenshot,
                                  frame_processor=frame_processor, template=template, mask_function=mask_function,
                                  frame=frame, limit=limit, target_height=target_height,
                                  x=x, y=y, to_x=to_x, to_y=to_y, width=width, height=height)
        if len(boxes) > 0:
            if len(boxes) > 1:
                logger.warning(f"find_one:found {feature_name} too many {len(boxes)}")
            highest_box = find_highest_confidence_box(boxes)
            return highest_box

    def on_feature(self, boxes):
        pass

    def feature_exists(self, feature_name: str) -> bool:
        return self.executor.feature_set.feature_exists(feature_name)

    def find_best_match_in_box(self, box, to_find, threshold, use_gray_scale=False,
                               canny_lower=0, canny_higher=0,
                               frame_processor=None, mask_function=None):
        max_conf = 0
        max_box = None
        for feature_name in to_find:
            feature = self.find_one(feature_name, box=box,
                                    threshold=threshold, use_gray_scale=use_gray_scale,
                                    canny_lower=canny_lower, canny_higher=canny_higher,
                                    frame_processor=frame_processor, mask_function=mask_function)
            if feature and feature.confidence > max_conf:
                max_conf = feature.confidence
                max_box = feature
        # logger.debug(f'find_best_match_in_box: {max_box} {max_conf}')
        return max_box

    def find_first_match_in_box(self, box, to_find, threshold, use_gray_scale=False,
                                canny_lower=0, canny_higher=0,
                                frame_processor=None, mask_function=None):
        for feature_name in to_find:
            feature = self.find_one(feature_name, box=box,
                                    threshold=threshold, use_gray_scale=use_gray_scale,
                                    canny_lower=canny_lower, canny_higher=canny_higher,
                                    frame_processor=frame_processor, mask_function=mask_function)
            if feature:
                logger.debug(f'find_first_match_in_box: {feature}')
                return feature


class OCR(FindFeature):
    """
    Optical Character Recognition (OCR) class for detecting and recognizing text within images.

    Attributes:
        ocr_default_threshold (float): The default confidence threshold for OCR results.
        ocr_target_height (int): The target height for resizing images before OCR.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ocr_default_threshold = 0.2
        self.ocr_target_height = 0

    def _ocr_named_box(self, box, w, h):
        if box in SCREEN_REGIONS:
            ratio = self.executor.device_manager.supported_ratio
            if ratio and abs(w / h - ratio) > 0.01:
                return self.box_of_screen(*SCREEN_REGIONS[box], name=box)
            return relative_box(w, h, *SCREEN_REGIONS[box], name=box)
        features = self.executor.feature_set
        named = features.get_box_for_size(w, h, box) if features else None
        if named is None:
            raise ValueError(f"No box found for category {box}")
        return named.copy()

    def _ocr_input(self, frame, fresh_region, box, x, y, to_x, to_y, width, height, name):
        """Return pixels, client-relative box and full height for the same capture."""
        fresh = fresh_region and frame is None

        def resolve(w, h):
            if box is None:
                return relative_box(w, h, x, y, to_x, to_y, width, height, name)
            if not isinstance(box, str):
                return box
            if not fresh:
                return self.get_box_by_name(box)
            return self._ocr_named_box(box, w, h)

        if fresh:
            self.executor.check_enabled()
            method = self.executor.method
            if method is None or not self.executor.can_capture():
                return None
            size = getattr(method, 'region_size', None)
            if size and min(size) > 0:
                region = resolve(*size)
                if (region.width, region.height) != size:
                    pixels = method.get_region(region, size)
                    if pixels is None:
                        return None
                    if pixels is not NotImplemented:
                        return pixels, region, size[1]
            # Like next_frame(), wait briefly for a one-off capture on another
            # thread instead of reporting no text while the request is busy.
            from ok.task.TaskExecutor import NEXT_FRAME_BUSY_WAIT
            frame = method.get_frame(busy_wait=NEXT_FRAME_BUSY_WAIT)
        elif frame is None:
            frame = self.executor.frame
        if frame is None:
            return None
        h, w = frame.shape[:2]
        region = resolve(w, h)
        pixels = frame[region.y:region.y + region.height, region.x:region.x + region.width]
        return pixels, region, h

    def ocr(self, x=0, y=0, to_x=1, to_y=1, match=None, width=0, height=0, box=None, name=None,
            threshold=0, frame=None, target_height=0, use_grayscale=False, log=False,
            screenshot=False, frame_processor=None, lib='default', fresh_region=False, det=True):
        """
        Performs OCR on a region of an image.

        Args:
            x (double): Relative x-coordinate of the top-left corner of the region.
            y (double): Relative y-coordinate of the top-left corner of the region.
            to_x (double): Relative x-coordinate of the bottom-right corner of the region.
            to_y (double): Relative y-coordinate of the bottom-right corner of the region.
            match (str | List[str] | Pattern[str] | List[Pattern[str]] | None): A string, list of strings, regex pattern, or list of regex patterns to match against the recognized text.
            width (int): Width of the region in pixels.
            height (int): Height of the region in pixels.
            box (Box): A Box object defining the region.
            name (str): A name for the region.
            threshold (double): The confidence threshold for OCR results.
            frame (np.ndarray): The image frame to perform OCR on.
            det (bool): With OnnxOCR, set False for one tightly cropped horizontal text line.
                The result uses the supplied region as its bounds.
            fresh_region (bool): Capture a fresh region without replacing the cached task frame.
                Native WGC 0.3+ reads only the region. Other backends capture a full frame.
                An explicit frame always takes precedence.
            target_height (int): The target height for resizing the image before OCR.
            use_grayscale (bool): Whether to convert the image to grayscale before OCR.
            log (bool): Whether to log the OCR results.

        Returns:
            list: A list of Box objects representing the detected text regions, sorted by y-coordinate.
                 Returns an empty list if no frame is available, no text is detected, or no matches are found.
        """
        source = self._ocr_input(frame, fresh_region, box, x, y, to_x, to_y, width, height, name)
        if source is None:
            return []
        image, box, frame_height = source
        if not det and (min(box.x, box.y) < 0 or image.shape[:2] != (box.height, box.width)):
            raise ValueError(f'OCR region outside the frame: {box}')
        if self.executor.blocked_by_pause():
            self.executor.sleep(1)
        if threshold == 0:
            threshold = self.ocr_default_threshold
        start = time.time()
        match = self.fix_match_regex(match)
        if not box.name and match:
            box.name = str(match)
        if use_grayscale:
            image = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)

        image, scale_factor = resize_image(image, frame_height, target_height)
        if frame_processor is not None:
            image = frame_processor(image)
        if det:
            detected_boxes, ocr_boxes = self.ocr_fun(lib)(box, image, match, scale_factor, threshold, lib)
        else:
            detected_boxes, ocr_boxes = self._recognize_lines([image], [box], match, threshold, lib)[0]

        communicate.emit_draw_box("ocr" + join_list_elements(name), detected_boxes, "red")
        communicate.emit_draw_box("ocr_zone" + join_list_elements(name), [box] if box else [],
                                  "blue")  # ensure list for drawing

        if screenshot:
            self.screenshot('ocr', frame=image, show_box=True, frame_box=box)
        if log:
            level = logger.info
        elif self.log_debug and self.debug:
            level = logger.debug
        else:
            level = None
        if level:
            level(
                f"ocr_zone {box} found result: {detected_boxes}) time: {(time.time() - start):.2f} scale_factor: {scale_factor:.2f} target_height:{target_height} resized_shape:{image.shape} all_boxes: {ocr_boxes}")
        if level and not detected_boxes and ocr_boxes:
            level(f'ocr detected but no match: {match} {ocr_boxes}')
        return sort_boxes(detected_boxes)

    def ocr_fun(self, lib):
        lib_name = self.executor.config.get('ocr').get(lib).get('lib')
        if lib_name == 'paddleocr':
            return self.paddle_ocr
        elif lib_name == 'dgocr':
            return self.duguang_ocr
        elif lib_name == 'onnxocr':
            return self.onnx_ocr
        else:
            return self.rapid_ocr

    def fix_match_regex(self, match):
        if match and self.executor.ocr_po_translation:
            if not isinstance(match, list):
                match = [match]
            for i in range(len(match)):
                if isinstance(match[i], re.Pattern):
                    original_pattern_object = match[i]
                    original_pattern_string = original_pattern_object.pattern
                    original_flags = original_pattern_object.flags

                    # 2. Translate the ORIGINAL PATTERN STRING
                    translated_pattern_string = self.executor.ocr_po_translation.gettext(original_pattern_string)
                    # logger.debug(f'translate regex {original_pattern_string} {translated_pattern_string}')
                    if isinstance(translated_pattern_string, str):
                        match[i] = re.compile(translated_pattern_string, original_flags)
                    else:
                        logger.warning(
                            f"Warning: Translation failed for pattern: {original_pattern_string} {translated_pattern_string}. Keeping original.")
        return match

    def fix_texts(self, detected_boxes):
        ocr_config = self.executor.config.get('ocr', {})

        auto_simplify = False
        if isinstance(ocr_config, dict):
            auto_simplify = ocr_config.get('auto_simplify', False)

        if auto_simplify:
            locale = self.executor.locale
            locale_name = locale.name() if hasattr(locale, "name") else str(locale)
            if locale_name.startswith('zh_TW') or locale_name.startswith('zh_HK') or locale_name.startswith('zh_MO'):
                try:
                    from opencc import OpenCC
                    if not hasattr(self, '_cc_jp2t'):
                        self._cc_jp2t = OpenCC('jp2t')
                        self._cc_t2s = OpenCC('t2s')

                    for detected_box in detected_boxes:
                        t_name = self._cc_jp2t.convert(detected_box.name)
                        detected_box.name = self._cc_t2s.convert(t_name)
                except ImportError:
                    logger.error("opencc is not installed, but auto_simplify is enabled.")

        for detected_box in detected_boxes:
            detected_box.name = detected_box.name.strip()
            if self.executor.ocr_po_translation is not None:
                fix = self.executor.ocr_po_translation.gettext(detected_box.name)
                if fix != detected_box.name:
                    detected_box.name = fix
                else:
                    no_space = detected_box.name.replace(" ", "")
                    fix = self.executor.ocr_po_translation.gettext(no_space)
                    if fix != no_space:
                        detected_box.name = fix
            if fix := self.executor.text_fix.get(detected_box.name):
                logger.debug(f'text_fixed {detected_box.name} -> {fix}')
                detected_box.name = fix

    def add_text_fix(self, fix):
        """
        Adds text fixes to the text_fix dictionary for OCR result correction.

        添加文本修正字典，用于纠正 OCR 识别结果。

        :param fix: A dictionary mapping incorrect OCR text to correct text. 映射错误 OCR 文本到正确文本的字典。
        """
        self.executor.text_fix.update(fix)

    def _recognize_lines(self, images, boxes, match, threshold, lib):
        if self.executor.config['ocr'][lib]['lib'] != 'onnxocr':
            raise ValueError('Recognition-only OCR requires OnnxOCR')
        inputs = [cv2.cvtColor(img, cv2.COLOR_GRAY2BGR) if img.ndim == 2 else img[:, :, :3] for img in images]
        results = self.executor.ocr_lib(lib).ocr(inputs, det=False, cls=False)[0]
        if len(results) != len(boxes):
            raise RuntimeError('OnnxOCR returned an unexpected number of text lines')
        lines = []
        for box, (text, confidence) in zip(boxes, results):
            bounds = ((0, 0), None, (box.width, box.height))
            rows = [(bounds, text, confidence)] if text.strip() else []
            lines.append(self._ocr_boxes(rows, box, match, 1.0, threshold))
        return lines

    def ocr_batch(self, boxes, *, frame=None, match=None, threshold=0, lib='default'):
        """Read known single-line regions from one frame using OnnxOCR.

        Supply client-coordinate Boxes or feature names. Results follow input
        order, with None for each empty, low-confidence or unmatched line.
        """
        boxes = list(boxes)
        if not boxes:
            return []
        self.executor.check_enabled()
        image = frame if frame is not None else self.executor.frame
        if image is None:
            return [None] * len(boxes)
        regions, crops = [], []
        h, w = image.shape[:2]
        for box in boxes:
            region = self._ocr_named_box(box, w, h) if isinstance(box, str) else box
            if not (0 <= region.x < region.x + region.width <= w
                    and 0 <= region.y < region.y + region.height <= h):
                raise ValueError(f'OCR region outside the frame: {region}')
            regions.append(region)
            crops.append(image[region.y:region.y + region.height, region.x:region.x + region.width])
        lines = self._recognize_lines(crops, regions, self.fix_match_regex(match),
                                      threshold or self.ocr_default_threshold, lib)
        return [matched[0] if matched else None for matched, _ in lines]

    def onnx_ocr(self, box, image, match, scale_factor, threshold, lib):
        try:
            result = self.executor.ocr_lib(lib).ocr(image)
        except Exception as e:
            logger.error('onnx_ocr', e)
            self.screenshot('onnx_ocr_exception', frame=image)
            if 'ZE_RESULT_ERROR_DEVICE_LOST' in str(e):
                raise Exception(self._app.tr(
                    'NPU inferring Error, you might need to update the Intel NPU driver!'))
            raise e
        rows = [(pos, text, confidence) for pos, (text, confidence) in result[0] or []]
        return self._ocr_boxes(rows, box, match, scale_factor, threshold)

    def rapid_ocr(self, box, image, match, scale_factor, threshold, lib):
        try:
            result = self.executor.ocr_lib(lib)(image, use_det=True, use_cls=False, use_rec=True)
        except Exception as e:
            logger.error('rapid_ocr_exception', e)
            self.screenshot('rapid_ocr_exception', frame=image)
            raise e
        rows = zip(result.boxes, result.txts, result.scores) if result.boxes is not None else []
        return self._ocr_boxes(rows, box, match, scale_factor, threshold)

    def duguang_ocr(self, box, image, match, scale_factor, threshold, lib):
        try:
            results = self.executor.ocr_lib(lib).run(image)
        except Exception as e:
            logger.error('duguang_ocr_exception', e)
            self.screenshot('duguang_ocr_exception', frame=image)
            raise e
        # A list of per-image results, each a list of [pos, (text, confidence)] detections.
        rows = [(pos, text, confidence) for image_results in results if image_results
                for pos, (text, confidence) in image_results]
        return self._ocr_boxes(rows, box, match, scale_factor, threshold)

    def paddle_ocr(self, box, image, match, scale_factor, threshold, lib):
        results = self.executor.ocr_lib(lib).predict(image)
        rows = []
        if results:
            result = results[0]
            # rec_boxes are [x1, y1, x2, y2]; convert to the corner points other libraries return.
            rows = [(((pos[0], pos[1]), None, (pos[2], pos[3])), text, confidence)
                    for pos, text, confidence in zip(result['rec_boxes'], result['rec_texts'], result['rec_scores'])]
        return self._ocr_boxes(rows, box, match, scale_factor, threshold)

    def _ocr_boxes(self, rows, box, match, scale_factor, threshold):
        """Build boxes from (corner points, text, confidence) rows, then fix texts and apply match.

        Returns (matched boxes, all boxes above threshold).
        """
        detected_boxes = []
        for pos, text, confidence in rows:
            width, height = round(pos[2][0] - pos[0][0]), round(pos[2][1] - pos[0][1])
            if width <= 0 or height <= 0:
                logger.debug(f'ocr result negative box {text} {confidence} {width}x{height} pos:{pos}')
                continue
            detected_box = self.get_box(box, confidence, height, pos, scale_factor, text, threshold, width)
            if detected_box:
                detected_boxes.append(detected_box)
        ocr_boxes = detected_boxes
        self.fix_texts(detected_boxes)
        if match is not None:
            detected_boxes = find_boxes_by_name(detected_boxes, match)
        return detected_boxes, ocr_boxes

    def get_box(self, box, confidence, height, pos, scale_factor, text, threshold, width):
        detected_box = None
        if confidence >= threshold:
            detected_box = Box(pos[0][0], pos[0][1], width, height, confidence, text)
            scale_box(detected_box, scale_factor)
            if box is not None:
                detected_box.x += box.x
                detected_box.y += box.y
        return detected_box

    def wait_click_ocr(self, x=0, y=0, to_x=1, to_y=1, width=0, height=0, box=None, name=None, match=None, threshold=0,
                       frame=None, target_height=0, time_out=0, raise_if_not_found=False, recheck_time=0, after_sleep=0,
                       post_action=None, log=False, screenshot=False, settle_time=-1, lib="default", fresh_region=False,
                       det=True):

        result = self.wait_ocr(x, y, width=width, height=height, to_x=to_x, to_y=to_y, box=box, name=name, match=match,
                               threshold=threshold, frame=frame, target_height=target_height, time_out=time_out,
                               raise_if_not_found=raise_if_not_found, post_action=post_action, log=log,
                               screenshot=screenshot,
                               settle_time=settle_time, lib=lib, fresh_region=fresh_region, det=det)
        if recheck_time > 0:
            self.sleep(1)
            result = self.ocr(x, y, width=width, height=height, to_x=to_x, to_y=to_y, box=box, name=name, match=match,
                              threshold=threshold, frame=frame, target_height=target_height, log=log,
                              screenshot=screenshot, lib=lib, fresh_region=fresh_region, det=det)
        if result is not None:
            self.click_box(result, after_sleep=after_sleep)
            return result
        else:
            logger.warning(f'wait ocr no box {x} {y} {width} {height} {to_x} {to_y} {match}')

    def wait_ocr(self, x=0, y=0, to_x=1, to_y=1, width=0, height=0, name=None, box=None, match=None, threshold=0,
                 frame=None, target_height=0, time_out=0, post_action=None, raise_if_not_found=False, log=False,
                 screenshot=False, settle_time=-1, lib="default", fresh_region=False, det=True):
        boxes = self.wait_until(
            lambda: self.ocr(x, y, to_x=to_x, to_y=to_y, width=width, height=height, box=box, name=name,
                             match=match, threshold=threshold, frame=frame, target_height=target_height, log=log,
                             screenshot=screenshot, fresh_region=fresh_region, det=det,
                             lib=lib),
            time_out=time_out, post_action=post_action, refresh_frame=not fresh_region,
            raise_if_not_found=raise_if_not_found, settle_time=settle_time)
        if not boxes and raise_if_not_found:
            logger.error(f'wait_ocr failed, ocr again and log')
            boxes = self.ocr(x, y, to_x=to_x, to_y=to_y, width=width, height=height, box=box, name=name,
                             threshold=threshold, frame=frame, target_height=target_height, log=True, screenshot=True,
                             lib=lib, fresh_region=fresh_region, det=det)
        return boxes


class BaseTask(OCR):
    """
    Base class for tasks.

    任务的基类。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.__class__.__name__
        self.instructions = None
        self.description = ""
        self._enabled = False
        self.capture_config = None
        self.config = None
        self.exit_after_task = False
        self.info = {}
        self.default_config = {}
        self.global_config_names = []
        self.config_description = {}
        self.config_type = {}
        self.supported_languages = []
        self._paused = False
        self.lock = threading.Lock()
        self._handler = None
        self.running = False
        self.trigger_interval = 0
        self.last_trigger_time = 0
        self.start_time = 0
        self.icon = None
        self.group_name = None
        self.group_icon = Icon.SYNC
        self.first_run_alert = None
        self.show_create_shortcut = False
        self.sleep_check_interval = -1
        self.last_sleep_check_time = 0
        self.in_sleep_check = False
        self.enable_after_start = False
        self.visible = True
        self.support_schedule_task = False

    def run_task_by_class(self, cls):
        task = self.get_task_by_class(cls)
        old_info = task.info
        task.info = self.info
        try:
            task.run()
        except Exception as e:
            self.log_error(f'run_task_by_class {cls}', e)
            raise
        finally:
            task.info = old_info

    def post_init(self):
        pass

    def reload_tasks(self, tasks=None):
        """Reload registered task instances/classes, or all tasks when omitted.

        Example: self.reload_tasks([SomeTask, another_task]). The returned
        ExecutorJob runs after the current task finishes; never wait for its
        future from task code. Tasks sharing a module/plugin reload together.
        """
        from ok import og
        return og.task_manager.reload_tasks(tasks)

    def create_shortcut(self):
        index = self.executor.onetime_tasks.index(self) + 1
        path = create_shortcut(None, f' {self.name}', arguments=f"-t {index}")
        if path:
            path2 = create_shortcut(None, f' {self.name} exit_after', arguments=f"-t {index} -e")
            reveal_in_explorer(path)

    def sleep_check(self):
        pass

    def tr(self, message):
        return self._app.tr(message)

    def should_trigger(self):
        if self.trigger_interval == 0:
            return True
        now = time.time()
        time_diff = now - self.last_trigger_time
        if time_diff > self.trigger_interval:
            self.last_trigger_time = now
            return True
        return False

    def add_first_run_alert(self, first_run_alert):
        self.default_config.update({'_first_run_alert': ""})
        self.first_run_alert = first_run_alert

    def add_exit_after_config(self):
        self.default_config.update({'Exit After Task': False})
        self.config_description.update(
            {'Exit After Task': 'Exit the Game and the App after Successfully Executing the Task'})

    def get_status(self):
        if self.running:
            return "Running"
        elif self.enabled:
            if self.paused:
                return "Paused"
            else:
                return "In Queue"
        else:
            return "Not Started"

    def ensure_capture(self, config=None):
        if config is None:
            config = self.capture_config
        if config:
            return self.executor.device_manager.ensure_capture(config)

    def update_capture(self, config):
        return self.executor.device_manager.update_capture(config)

    def enable(self):
        if not self._enabled:
            owner = getattr(self.executor, 'exclusive_owner', None)
            if owner is not None and not isinstance(self, TriggerTask):
                logger.info(f'not enabling {self}, executor held by {owner}')
                alert_error(self.tr('Cannot start {name}: the app is controlled by {owner}').format(
                    name=self.tr(self.name), owner=owner))
                communicate.task.emit(self)
                return
            self._enabled = True
            self.info_clear()
            self.ensure_capture()
            self.executor.interaction.on_run()
            self.executor.enqueue_onetime_task(self)
            logger.info(f'enabled task {self}')
        communicate.task.emit(self)

    @property
    def handler(self) -> Handler:
        with self.lock:
            if self._handler is None:
                self._handler = Handler(self.executor.exit_event, __name__)
            return self._handler

    def pause(self):
        if isinstance(self, TriggerTask):
            self.executor.pause()
        else:
            self.executor.pause(self)
            self._paused = True
            communicate.task.emit(self)
        if self.executor.is_executor_thread():
            self.sleep(1)

    def unpause(self):
        self._paused = False
        self.executor.start()
        communicate.task.emit(self)

    @property
    def paused(self):
        return self._paused

    def _notification_images(self, images: ndarray | list[ndarray] | None = None, screenshot: bool = False):
        if images is None:
            result = []
        elif isinstance(images, (list, tuple)):
            result = [image for image in images if image is not None]
        else:
            result = [images]
        if screenshot:
            frame = self.executor.nullable_frame()
            if frame is not None:
                result.append(frame)
        return [image.copy() if hasattr(image, 'copy') else image for image in result]

    def _write_log_images(self, message, images: ndarray | list[ndarray] | None = None,
                          screenshot: bool = False):
        frames = self._notification_images(images, screenshot)
        for index, frame in enumerate(frames):
            communicate.screenshot.emit(frame, f'log/log_{index + 1}', False, None)
        return frames

    def log_info(self, message, notify=False, images: ndarray | list[ndarray] | None = None,
                 screenshot: bool = False):
        self.logger.info(message)
        self.info_set("Log", message)
        if notify:
            self.notification(message, tray=True, images=images, screenshot=screenshot)
        else:
            self._write_log_images(message, images, screenshot)

    def log_debug(self, message, notify=False, images: ndarray | list[ndarray] | None = None,
                  screenshot: bool = False):
        self.logger.debug(message)
        if notify:
            self.notification(message, tray=True, images=images, screenshot=screenshot)
        else:
            self._write_log_images(message, images, screenshot)

    def log_warning(self, message, notify=False, images: ndarray | list[ndarray] | None = None,
                    screenshot: bool = False):
        self.logger.warning(message)
        self.info_set("Warning", message)
        if notify:
            self.notification(message, tray=True, images=images, screenshot=screenshot)
        else:
            self._write_log_images(message, images, screenshot)

    def log_error(self, message, exception=None, notify=False, images: ndarray | list[ndarray] | None = None,
                  screenshot: bool = False):
        self.logger.error(message, exception)
        if exception is not None:
            if len(exception.args) > 0:
                message += str(exception.args[0])
            else:
                message += str(exception)
        self.info_set("Error", message)
        if notify:
            self.notification(message, error=True, tray=True, images=images, screenshot=True)
        else:
            self._write_log_images(message, images, True)

    def go_to_tab(self, tab):
        self.log_info(f"go to tab {tab}")
        communicate.tab.emit(tab)

    def start(self):
        self.executor.start()
        self.enable()

    def notification(self, message, title=None, error=False, tray=False, show_tab=None, params=None,
                     images: ndarray | list[ndarray] | None = None, screenshot: bool = False):
        frames = self._notification_images(images, screenshot)
        for index, frame in enumerate(frames):
            communicate.screenshot.emit(frame, f'notification/notification_{index + 1}', False, None)
        communicate.notification.emit(message, title, error, tray, show_tab, params, frames)

    @property
    def enabled(self):
        return self._enabled

    def info_clear(self):
        self.info.clear()

    def info_incr(self, key, inc=1):
        self.info_add(key, inc)

    def info_add_to_list(self, key, item):
        value = self.info.get(key, [])
        if isinstance(item, list):
            value += item
        else:
            value.append(item)
        self.info[key] = value

    def info_set(self, key, value):
        if key != 'Log' and key != 'Error':
            self.logger.info(f'info_set {key} {value}')
        self.info[key] = value

    def info_get(self, *args, **kwargs):
        return self.info.get(*args, **kwargs)

    def info_add(self, key, count=1):
        self.info[key] = self.info.get(key, 0) + count

    def load_config(self):
        self.config = Config(self.__class__.__name__, self.default_config, validator=self.validate)

    def validate(self, key, value):
        message = self.validate_config(key, value)
        if message:
            return False, message
        else:
            return True, None

    def validate_config(self, key, value):
        pass

    def disable(self):
        self._enabled = False
        self.executor.remove_onetime_task(self)
        self.executor._wake_executor()
        communicate.task.emit(self)

    @property
    def hwnd_title(self):
        if self.executor.device_manager.hwnd_window:
            return self.executor.device_manager.hwnd_window.hwnd_title
        else:
            return ""

    def run(self) -> Any:
        pass

    def trigger(self):
        return True

    def on_destroy(self):
        pass

    def on_create(self):
        pass

    def after_init(self, executor=None, scene=None):
        if executor:
            self._executor = executor
        if scene:
            self.scene = scene
        elif self._executor and hasattr(self._executor, 'scene'):
            self.scene = self._executor.scene
        self.load_config()
        self.on_create()

    def find_boxes(self, boxes, match=None, boundary=None):
        if match:
            boxes = find_boxes_by_name(boxes, match)
        if boundary:
            box = self.get_box_by_name(boundary) if isinstance(boundary, str) else boundary
            boxes = find_boxes_within_boundary(boxes, box)
        return boxes


class TriggerTask(BaseTask):
    """
    Trigger task class that can be enabled/disabled and triggered periodically.

    可以启用/禁用并定期触发的触发任务类。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.default_config['_enabled'] = False
        self.trigger_interval = 0

    def on_create(self):
        self._enabled = self.config.get('_enabled', False)

    def get_status(self):
        if self.enabled:
            return "Enabled"
        else:
            return "Disabled"

    def enable(self):
        super().enable()
        self.config['_enabled'] = True

    def disable(self):
        super().disable()
        self.config['_enabled'] = False
