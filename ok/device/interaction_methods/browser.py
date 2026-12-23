import asyncio
import math
import time

from ok.device.interaction_methods.base import BaseInteraction
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

class BrowserInteraction(BaseInteraction):
    # A locked page receives the movement as deltas, and the cloud game SDK clamps one
    # mousemove to ±127px: anything beyond that is dropped, so a long jump lands short.
    # Dispatching the move in steps of at most this many pixels keeps the total exact.
    LOCK_STEP_MAX = 100

    def __init__(self, capture):
        super().__init__(capture)
        # Playwright's virtual pointer starts at (0, 0); count the first move from there.
        self._last_point = (0, 0)
        # We don't access self.page directly for calls, we go through capture.run_in_loop
        self.key_map = {
            "esc": "Escape",
            "return": "Enter",
            "enter": "Enter",
            "space": "Space",
            "backspace": "Backspace",
            "tab": "Tab",
            "left": "ArrowLeft",
            "right": "ArrowRight",
            "up": "ArrowUp",
            "down": "ArrowDown",
            "win": "Meta",
            "windows": "Meta",
            "command": "Meta",
            "cmd": "Meta",
            "cmd_l": "MetaLeft",
            "cmd_r": "MetaRight",
            "meta": "Meta",
            "alt": "Alt",
            "lalt": "Alt",
            "ralt": "Alt",
            "alt_l": "AltLeft",
            "alt_r": "AltRight",
            "alt_gr": "AltRight",
            "ctrl": "Control",
            "control": "Control",
            "lctrl": "Control",
            "rctrl": "Control",
            "lcontrol": "Control",
            "rcontrol": "Control",
            "ctrl_l": "ControlLeft",
            "ctrl_r": "ControlRight",
            "shift": "Shift",
            "lshift": "ShiftLeft",
            "rshift": "Shift",
            "shift_l": "ShiftLeft",
            "shift_r": "ShiftRight",
            "pageup": "PageUp",
            "pagedown": "PageDown",
            "page_up": "PageUp",
            "page_down": "PageDown",
            "capslock": "CapsLock",
            "caps_lock": "CapsLock",
            "numlock": "NumLock",
            "num_lock": "NumLock",
            "scrolllock": "ScrollLock",
            "scroll_lock": "ScrollLock",
            "printscreen": "PrintScreen",
            "print_screen": "PrintScreen",
            "delete": "Delete",
            "insert": "Insert",
            "home": "Home",
            "end": "End",
        }

    def _map_key(self, key):
        key_str = str(key).lower()
        if len(key_str) == 1:
            return key_str
        return self.key_map.get(key_str, key_str.title())

    def _run_action(self, action_coro):
        """Helper to run action on the capture's loop."""
        if hasattr(self.capture, 'run_in_loop'):
            self.capture.run_in_loop(action_coro)

    def send_key(self, key, down_time=0.02):
        mapped_key = self._map_key(key)
        logger.debug(f'BrowserInteraction send_key {key}')

        async def _act():
            await self.capture.page.keyboard.press(mapped_key, delay=down_time * 1000)

        self._run_action(_act())

    def send_key_down(self, key):
        mapped_key = self._map_key(key)

        async def _act():
            await self.capture.page.keyboard.down(mapped_key)

        self._run_action(_act())

    def send_key_up(self, key):
        mapped_key = self._map_key(key)

        async def _act():
            await self.capture.page.keyboard.up(mapped_key)

        self._run_action(_act())

    def _pointer_lock_real(self) -> bool:
        """True when the page is left with its native pointer lock ('real' mode)."""
        try:
            resolver = getattr(self.capture, '_pointer_lock_mode', None)
            return bool(resolver and resolver() == 'real')
        except Exception as exc:
            logger.debug(f'pointer lock mode unavailable: {exc}')
            return False

    def _move_steps(self, x, y) -> int:
        """How many steps this move needs. Any other mode moves in one step, as before."""
        if not self._pointer_lock_real():
            self._last_point = (x, y)
            return 1
        last_x, last_y = self._last_point
        self._last_point = (x, y)
        return max(1, math.ceil(math.hypot(x - last_x, y - last_y) / self.LOCK_STEP_MAX))

    def mouse_down(self, x=-1, y=-1, name=None, key="left"):
        button = "left"
        if key == "right":
            button = "right"
        elif key == "middle":
            button = "middle"

        steps = self._move_steps(x, y) if (x != -1 and y != -1) else 1

        async def _act():
            if x != -1 and y != -1:
                await self.capture.page.mouse.move(x, y, steps=steps)
            await self.capture.page.mouse.down(button=button)

        self._run_action(_act())

    def mouse_up(self, key="left"):
        button = "left"
        if key == "right":
            button = "right"
        elif key == "middle":
            button = "middle"

        async def _act():
            await self.capture.page.mouse.up(button=button)

        self._run_action(_act())

    def move(self, x, y):
        steps = self._move_steps(x, y)

        async def _act():
            await self.capture.page.mouse.move(x, y, steps=steps)

        self._run_action(_act())

    def scroll(self, x, y, scroll_amount):
        pixel_amount = scroll_amount * 100 * -1
        steps = self._move_steps(x, y) if (x != -1 and y != -1) else 1

        async def _act():
            if x != -1 and y != -1:
                await self.capture.page.mouse.move(x, y, steps=steps)
            await self.capture.page.mouse.wheel(0, pixel_amount)

        self._run_action(_act())
        time.sleep(0.02)

    def click(self, x=-1, y=-1, move_back=False, name=None, down_time=0.01, move=True, key="left"):
        # BaseInteraction logic skipped as we need specific async handling
        button = "left"
        if key == "right":
            button = "right"
        elif key == "middle":
            button = "middle"

        steps = self._move_steps(x, y) if (x != -1 and y != -1) else 1

        async def _act():
            mouse = self.capture.page.mouse
            if x != -1 and y != -1:
                # Not mouse.click(delay=...): it takes no steps, so in 'real' mode the single
                # move is clamped by the SDK and the click lands short.
                await mouse.move(x, y, steps=steps)
                await mouse.down(button=button)
                await asyncio.sleep(down_time)
                await mouse.up(button=button)
            else:
                await mouse.down(button=button)
                await asyncio.sleep(down_time)
                await mouse.up(button=button)

        self._run_action(_act())

    def input_text(self, text):
        async def _act():
            await self.capture.page.keyboard.type(text)

        self._run_action(_act())

    def swipe(self, x1, y1, x2, y2, duration, settle_time=0):
        """Drag with the left button; duration in milliseconds. Same sequence as interaction_methods.drag."""
        from ok.device.interaction_methods import drag

        async def _act():
            mouse = self.capture.page.mouse
            await mouse.move(x1, y1)
            await asyncio.sleep(drag.HOVER)
            await mouse.down()
            try:
                await asyncio.sleep(drag.HOLD)
                for x, y in drag.drag_path(x1, y1, x2, y2, duration / 1000):
                    await mouse.move(x, y)
                    await asyncio.sleep(drag.STEP)
                for x, y in drag.end_hover(x2, y2):
                    await mouse.move(x, y)
                    await asyncio.sleep(0.03)
                if settle_time > 0:
                    await asyncio.sleep(settle_time)
            finally:
                await mouse.up()

        self._run_action(_act())
