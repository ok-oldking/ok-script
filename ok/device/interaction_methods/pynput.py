import time

from ok.device.capture_methods.base import BaseCaptureMethod
from ok.device.interaction_methods.base import BaseInteraction
from ok.device.interaction_methods.drag import perform_drag
from ok.device.interaction_methods.keys import is_mouse_button, get_mouse_button, XBUTTON1
from ok.util.logger import Logger
from ok.util.process import is_admin

logger = Logger.get_logger(__name__)

class PynputInteraction(BaseInteraction):
    KEY_MAP = {
        'lshift': 'shift_l',
        'rshift': 'shift_r',
        'lctrl': 'ctrl_l',
        'rctrl': 'ctrl_r',
        'lalt': 'alt_l',
        'ralt': 'alt_r',
        'lcontrol': 'ctrl_l',
        'rcontrol': 'ctrl_r',
        'return': 'enter',
        'pageup': 'page_up',
        'pagedown': 'page_down',
        'capslock': 'caps_lock',
        'numlock': 'num_lock',
        'scrolllock': 'scroll_lock',
        'printscreen': 'print_screen',
        'windows': 'cmd',
        'win': 'cmd',
        'command': 'cmd',
        'meta': 'cmd'
    }
    BRING_TO_FRONT_COOLDOWN = 0.5
    keep_on_top = False
    _last_bring_to_front = -BRING_TO_FRONT_COOLDOWN

    def __init__(self, capture: BaseCaptureMethod, hwnd_window, keep_on_top=None):
        super().__init__(capture)
        self.hwnd_window = hwnd_window
        self.check_clickable = True
        if keep_on_top is None:
            device_manager = getattr(hwnd_window, 'device_manager', None)
            keep_on_top = bool(getattr(device_manager, 'in_child_session', False))
        self.keep_on_top = bool(keep_on_top)
        self._last_bring_to_front = -self.BRING_TO_FRONT_COOLDOWN
        if not is_admin():
            logger.error(f"You must be an admin to use PynputInteraction")

    def _ensure_on_top(self):
        if self.hwnd_window is None:
            return False
        if self.hwnd_window.is_foreground():
            return True
        if not getattr(self.hwnd_window, 'exists', True):
            return False
        now = time.monotonic()
        if now - self._last_bring_to_front < self.BRING_TO_FRONT_COOLDOWN:
            return self.hwnd_window.is_foreground()
        self._last_bring_to_front = now
        self.hwnd_window.bring_to_front()
        return self.hwnd_window.is_foreground()

    def clickable(self):
        if self.check_clickable:
            if self.hwnd_window.is_foreground():
                return True
            if self.keep_on_top:
                return self._ensure_on_top()
            return False
        else:
            return True

    def _parse_key(self, key):
        from pynput import keyboard
        if not isinstance(key, str):
            return key
        key_lower = key.lower()
        target_name = self.KEY_MAP.get(key_lower, key_lower)
        try:
            return keyboard.Key[target_name]
        except KeyError:
            return key

    def _key_controller(self, key):
        if is_mouse_button(key):
            from pynput import mouse
            return mouse.Controller(), self.get_mouse_button(key)
        from pynput import keyboard
        return keyboard.Controller(), self._parse_key(str(key))

    def send_key(self, key, down_time=0.01):
        if not self.clickable():
            logger.error(f"can't click on {key}, because capture is not clickable")
            return

        controller, parsed_key = self._key_controller(key)
        controller.press(parsed_key)
        time.sleep(down_time)
        controller.release(parsed_key)

    def send_key_down(self, key):
        if not self.clickable():
            logger.error(f"can't click on {key}, because capture is not clickable")
            return

        controller, parsed_key = self._key_controller(key)
        controller.press(parsed_key)

    def send_key_up(self, key):
        if not self.clickable():
            logger.error(f"can't click on {key}, because capture is not clickable")
            return

        controller, parsed_key = self._key_controller(key)
        controller.release(parsed_key)

    def scroll(self, x, y, scroll_amount):
        from pynput import mouse
        if scroll_amount < 0:
            sign = -1
        elif scroll_amount > 0:
            sign = 1
        else:
            sign = 0
        logger.debug(f'pynput do_scroll {x}, {y}, {scroll_amount}')
        self.move(x, y)
        time.sleep(0.001)

        controller = mouse.Controller()
        for i in range(abs(scroll_amount)):
            controller.scroll(0, sign)
            time.sleep(0.001)
        time.sleep(0.02)

    def move(self, x, y):
        from pynput import mouse
        if not self.clickable():
            return

        abs_x, abs_y = self.capture.get_abs_cords(x, y)
        controller = mouse.Controller()
        controller.position = (abs_x, abs_y)

    def swipe(self, x1, y1, x2, y2, duration, settle_time=0):
        """Drag with the left button; duration in milliseconds. See interaction_methods.drag."""
        from pynput import mouse
        if not self.clickable():
            logger.info(f"window in background, not swipeable")
            return
        controller = mouse.Controller()

        def move(x, y):
            controller.position = self.capture.get_abs_cords(x, y)

        perform_drag(x1, y1, x2, y2, duration / 1000, settle_time=settle_time, move_held=move,
                     down=lambda x, y: controller.press(mouse.Button.left),
                     up=lambda x, y: controller.release(mouse.Button.left))

    def click(self, x=-1, y=-1, move_back=False, name=None, down_time=0.01, move=False, key="left"):
        from pynput import mouse
        super().click(x, y, name=name)
        if not self.clickable():
            logger.info(f"window in background, not clickable")
            return

        controller = mouse.Controller()
        current_pos = None
        if move_back:
            current_pos = controller.position

        if x != -1 and y != -1:
            abs_x, abs_y = self.capture.get_abs_cords(x, y)
            logger.info(f"left_click {abs_x, abs_y}")
            controller.position = (abs_x, abs_y)
            time.sleep(0.02)

        button = self.get_mouse_button(key)
        controller.press(button)
        time.sleep(down_time)
        controller.release(button)

        if current_pos:
            controller.position = current_pos

    def mouse_down(self, x=-1, y=-1, name=None, key="left"):
        from pynput import mouse
        if not self.clickable():
            logger.info(f"window in background, not clickable")
            return

        controller = mouse.Controller()
        if x != -1 and y != -1:
            abs_x, abs_y = self.capture.get_abs_cords(x, y)
            logger.info(f"mouse_down {abs_x, abs_y}")
            controller.position = (abs_x, abs_y)
            time.sleep(0.02)

        button = self.get_mouse_button(key)
        controller.press(button)

    def get_mouse_button(self, key):
        from pynput import mouse
        if is_mouse_button(key):
            return mouse.Button.x1 if get_mouse_button(key) == XBUTTON1 else mouse.Button.x2
        if key == "right":
            return mouse.Button.right
        if key == "middle":
            return mouse.Button.middle
        return mouse.Button.left

    def mouse_up(self, key="left"):
        from pynput import mouse
        if not self.clickable():
            logger.info(f"window in background, not clickable")
            return

        controller = mouse.Controller()
        button = self.get_mouse_button(key)
        controller.release(button)

    def should_capture(self):
        # In a child session the game is raised right before input (clickable), not to take a
        # frame: WGC and BitBlt_RenderFull capture it while another window covers it, so the user
        # can work in the app's own window while tasks only watch the screen.
        if self.keep_on_top and not getattr(self.capture, 'foreground_only', False):
            return True
        return self.clickable()

    def on_run(self):
        self.hwnd_window.bring_to_front()
