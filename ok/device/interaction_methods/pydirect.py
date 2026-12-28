import ctypes
import time

import pydirectinput

from ok.device.capture_methods.base import BaseCaptureMethod
from ok.device.interaction_methods.base import BaseInteraction
from ok.device.interaction_methods.drag import perform_drag
from ok.device.interaction_methods.keys import (
    normalize_pydirect_key, is_mouse_button, get_mouse_button,
    MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP
)
from ok.util.logger import Logger
from ok.util.process import is_admin

logger = Logger.get_logger(__name__)
user32 = ctypes.windll.user32

class PyDirectInteraction(BaseInteraction):

    def __init__(self, capture: BaseCaptureMethod, hwnd_window):
        super().__init__(capture)
        pydirectinput.FAILSAFE = False

        import ctypes
        if hasattr(pydirectinput, 'SendInput'):
            pydirectinput.SendInput.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_int]

        self.hwnd_window = hwnd_window
        self.check_clickable = True
        if not is_admin():
            logger.error(f"You must be an admin to use Win32Interaction")

    def clickable(self):
        if self.check_clickable:
            return self.hwnd_window.is_foreground()
        else:
            return True

    def send_key(self, key, down_time=0.01):
        if not self.clickable():
            logger.error(f"can't click on {key}, because capture is not clickable")
            return
        if is_mouse_button(key):
            btn = get_mouse_button(key)
            user32.mouse_event(MOUSEEVENTF_XDOWN, 0, 0, btn, 0)
            time.sleep(down_time)
            user32.mouse_event(MOUSEEVENTF_XUP, 0, 0, btn, 0)
            return
        key = normalize_pydirect_key(key)
        pydirectinput.keyDown(key)
        time.sleep(down_time)
        pydirectinput.keyUp(key)

    def send_key_down(self, key):
        if not self.clickable():
            logger.error(f"can't click on {key}, because capture is not clickable")
            return
        if is_mouse_button(key):
            btn = get_mouse_button(key)
            user32.mouse_event(MOUSEEVENTF_XDOWN, 0, 0, btn, 0)
            return
        pydirectinput.keyDown(normalize_pydirect_key(key))

    def send_key_up(self, key):
        if not self.clickable():
            logger.error(f"can't click on {key}, because capture is not clickable")
            return
        if is_mouse_button(key):
            btn = get_mouse_button(key)
            user32.mouse_event(MOUSEEVENTF_XUP, 0, 0, btn, 0)
            return
        pydirectinput.keyUp(normalize_pydirect_key(key))

    def scroll(self, x, y, scroll_amount):
        import mouse
        if scroll_amount < 0:
            sign = -1
        elif scroll_amount > 0:
            sign = 1
        else:
            sign = 0
        logger.debug(f'pydirect do_scroll {x}, {y}, {scroll_amount}')
        self.move(x, y)
        time.sleep(0.001)
        for i in range(abs(scroll_amount)):
            mouse.wheel(sign)
            time.sleep(0.001)
        time.sleep(0.02)

    def move(self, x, y):
        import mouse
        if not self.clickable():
            return
        x, y = self.capture.get_abs_cords(x, y)
        mouse.move(x, y)

    def swipe(self, x1, y1, x2, y2, duration, settle_time=0):
        """Drag with the left button; duration in milliseconds. See interaction_methods.drag."""
        if not self.clickable():
            logger.info(f"window in background, not swipeable")
            return

        def move(x, y):  # _pause=False: pydirectinput.PAUSE would add 0.1 s per move
            pydirectinput.moveTo(*self.capture.get_abs_cords(x, y), _pause=False)

        perform_drag(x1, y1, x2, y2, duration / 1000, settle_time=settle_time, move_held=move,
                     down=lambda x, y: pydirectinput.mouseDown(_pause=False),
                     up=lambda x, y: pydirectinput.mouseUp(_pause=False))

    def click(self, x=-1, y=-1, move_back=False, name=None, down_time=0.01, move=False, key="left"):
        super().click(x, y, name=name)
        if not self.clickable():
            logger.info(f"window in background, not clickable")
            return
        current_x, current_y = -1, -1
        if move_back:
            current_x, current_y = pydirectinput.position()
        import mouse
        if x != -1 and y != -1:
            x, y = self.capture.get_abs_cords(x, y)
            logger.info(f"left_click {x, y}")
            mouse.move(x, y)
        mouse.click(key)
        if current_x != -1 and current_y != -1:
            mouse.move(current_x, current_y)

    def mouse_down(self, x=-1, y=-1, name=None, key="left"):
        if not self.clickable():
            logger.info(f"window in background, not clickable")
            return
        if x != -1 and y != -1:
            x, y = self.capture.get_abs_cords(x, y)
            logger.info(f"left_click {x, y}")
            pydirectinput.moveTo(x, y)
        button = self.get_mouse_button(key)
        pydirectinput.mouseDown(button=button)

    def get_mouse_button(self, key):
        button = pydirectinput.LEFT if key == "left" else pydirectinput.RIGHT
        return button

    def mouse_up(self, key="left"):
        if not self.clickable():
            logger.info(f"window in background, not clickable")
            return
        button = self.get_mouse_button(key)
        pydirectinput.mouseUp(button=button)

    def should_capture(self):
        return self.clickable()

    def on_run(self):
        self.hwnd_window.bring_to_front()
