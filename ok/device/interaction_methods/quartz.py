"""Public-API Quartz input restricted to one observed frontmost target."""

from __future__ import annotations

import math
import os
import threading
import time
from typing import Callable, Protocol

from ok.device.capabilities import DeviceCapabilities
from ok.device.interaction_methods.base import BaseInteraction
from ok.device.interaction_methods.foreground_safety import (
    ForegroundGuard,
    ForegroundInputError,
    HeldInputState,
)
from ok.device.interaction_methods.macos_keys import macos_key_code
from ok.platform import require_macos_foreground_host
from ok.util.logger import Logger


logger = Logger.get_logger(__name__)
_BUTTONS = frozenset({"left", "right", "middle"})


def _console_user_id():
    return os.stat('/dev/console').st_uid


def session_isolation_check(owner_uid, *, quartz=None, getuid=None, console_uid=None):
    """Return a live check for the paired off-console graphical session."""
    if type(owner_uid) is not int or owner_uid <= 0:
        raise ValueError("macos_session owner_uid must be a positive integer")
    def check():
        try:
            q = quartz
            if q is None:
                import Quartz as q
            current_uid = getuid() if getuid is not None else os.getuid()
            owner = console_uid() if console_uid is not None else _console_user_id()
            session = q.CGSessionCopyCurrentDictionary()
            isolated = (current_uid != owner_uid and owner == owner_uid and session is not None
                        and session.get(q.kCGSessionOnConsoleKey) in (False,))
        except Exception as error:
            raise ForegroundInputError(
                "MAC_SESSION_ISOLATION_LOST", "cannot verify paired graphical session") from error
        if not isolated:
            raise ForegroundInputError(
                "MAC_SESSION_ISOLATION_LOST", "paired owner or isolated session changed")
    return check


# Public HIToolbox kVK_* and IOKit/hidsystem/IOLLEvent.h NX_DEVICE* masks.
# Each entry is (aggregate mask, this side, the other side). Caps Lock is a
# toggle, not an owned momentary modifier; its flag is left untouched.
_MODIFIER_BITS = {
    0x38: (0x20000, 0x2, 0x4),  # left Shift
    0x3C: (0x20000, 0x4, 0x2),  # right Shift
    0x3B: (0x40000, 0x1, 0x2000),  # left Control
    0x3E: (0x40000, 0x2000, 0x1),  # right Control
    0x3A: (0x80000, 0x20, 0x40),  # left Option
    0x3D: (0x80000, 0x40, 0x20),  # right Option
    0x37: (0x100000, 0x8, 0x10),  # left Command
    0x36: (0x100000, 0x10, 0x8),  # right Command
}


_SECONDARY_FN_MASK = 0x800000
# Virtual key codes that legitimately carry kCGEventFlagMaskSecondaryFn on macOS
# (function keys F1-F20 and navigation/arrow keys). Ordinary letter/digit keys
# must never inherit a stale SecondaryFn bit, which otherwise triggers global
# Globe/Fn shortcuts such as Fn+Q (Quick Note).
_FN_KEY_CODES = frozenset({
    0x40, 0x4F, 0x50, 0x5A,
    0x60, 0x61, 0x62, 0x63, 0x64, 0x65, 0x67, 0x69, 0x6A, 0x6B, 0x6D, 0x6F, 0x71,
    0x72, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7A, 0x7B, 0x7C, 0x7D, 0x7E,
})


class QuartzEventSink(Protocol):
    def key_event(self, key_code: int, is_down: bool) -> None: ...
    def cursor_position(self) -> tuple[float, float]: ...
    def mouse_move(self, position: tuple[float, float], button: str | None = None) -> None: ...
    def mouse_button(self, button: str, is_down: bool, position: tuple[float, float]) -> None: ...
    def scroll(self, amount: int) -> None: ...


class PyObjCQuartzEventSink:
    """Small lazy PyObjC adapter; tests inject a deterministic fake sink."""

    def __init__(self, pre_post_check: Callable[[], None], *, quartz=None, session_check=None):
        self._pre_post_check = pre_post_check
        self._session_check = session_check
        if quartz is None:
            require_macos_foreground_host("Quartz foreground interaction")
            import Quartz  # type: ignore[import-untyped]
            quartz = Quartz
        self.quartz = quartz
        self._private_source = None
        # False means release was requested but may still be queued in Quartz.
        # Interaction serializes all sink calls with its existing input lock.
        self._modifier_state: dict[int, bool] = {}

    def _retire_released_modifiers(self) -> None:
        q = self.quartz
        for code, down in tuple(self._modifier_state.items()):
            if not down and not any(q.CGEventSourceKeyState(source, code) for source in (
                    q.kCGEventSourceStateHIDSystemState,
                    q.kCGEventSourceStateCombinedSessionState)):
                del self._modifier_state[code]

    def _post_with_modifiers(
            self, event, *, ordinary: bool, transition=None, strip_fn: bool = False) -> None:
        state = dict(self._modifier_state)
        if transition is not None:
            state[transition[0]] = transition[1]
        if event is not None and (state or (
                strip_fn
                and hasattr(self.quartz, "CGEventGetFlags")
                and hasattr(self.quartz, "CGEventSetFlags"))):
            original = int(self.quartz.CGEventGetFlags(event))
            flags = original & ~_SECONDARY_FN_MASK if strip_fn else original
            groups = set()
            for code, down in state.items():
                aggregate, side, other = _MODIFIER_BITS[code]
                flags = (flags | side) if down else (flags & ~side)
                groups.add((aggregate, side | other))
            for aggregate, sides in groups:
                flags = (flags | aggregate) if flags & sides else (flags & ~aggregate)
            # Preserve flags belonging to other physical modifiers and the
            # opposite side; only our owned/pending modifier sides (and stale
            # SecondaryFn on ordinary keys) are changed.
            if state or flags != original:
                self.quartz.CGEventSetFlags(event, flags)
        self._post(event, ordinary=ordinary)
        if transition is not None:
            # In particular, a rejected down must never become owned state.
            self._modifier_state[transition[0]] = transition[1]

    def _post(self, event, *, ordinary: bool) -> None:
        if event is None:
            raise RuntimeError("Quartz failed to create a CGEvent")
        if ordinary:
            # Keep the final production check adjacent to the global post.
            # Matching release events bypass it so fail-closed cleanup can
            # still clear synthetic held state after focus is lost.
            self._pre_post_check()
        tap = self._event_tap()
        if ordinary and self._session_check is not None:
            # Recheck after event/source creation and directly before posting.
            self._session_check()
        self.quartz.CGEventPost(tap, event)

    def _event_tap(self):
        # HID tap is retained for the physical console, while a separate
        # graphical session must not post into the physical HID event stream.
        # Query on each post so switching sessions cannot leave a stale route.
        q = self.quartz
        if self._session_check is not None:
            # Even cleanup after a session switch must never fall back to HID.
            return q.kCGSessionEventTap
        session = q.CGSessionCopyCurrentDictionary()
        if session is None or session.get(q.kCGSessionOnConsoleKey) not in (True, False):
            raise RuntimeError("Quartz cannot determine the current graphical session")
        if session[q.kCGSessionOnConsoleKey] and _console_user_id() == os.getuid():
            return q.kCGHIDEventTap
        return q.kCGSessionEventTap

    def _configure_private_source(self, source) -> None:
        q = self.quartz
        set_interval = getattr(q, "CGEventSourceSetLocalEventsSuppressionInterval", None)
        if callable(set_interval):
            set_interval(source, 0.0)
        set_filter = getattr(q, "CGEventSourceSetLocalEventsFilterDuringSuppressionState", None)
        if callable(set_filter):
            permit_all = getattr(q, "kCGEventFilterMaskPermitAllEvents", 7)
            for attr in (
                    "kCGEventSuppressionStateSuppressionInterval",
                    "kCGEventSuppressionStateRemoteMouseDrag"):
                state = getattr(q, attr, None)
                if state is not None:
                    set_filter(source, permit_all, state)

    def _event_source(self):
        q = self.quartz
        if self._event_tap() == q.kCGHIDEventTap:
            return None
        if self._private_source is None:
            self._private_source = q.CGEventSourceCreate(q.kCGEventSourceStatePrivate)
            if self._private_source is None:
                raise RuntimeError("Quartz failed to create the session event source")
            self._configure_private_source(self._private_source)
        return self._private_source

    def key_event(self, key_code: int, is_down: bool) -> None:
        if is_down:
            # Retire acknowledged releases before creating the next event;
            # its native flags can then reflect new physical modifier input.
            self._retire_released_modifiers()
        elif key_code in _MODIFIER_BITS:
            # Even a failed up must not be reasserted by later best-effort
            # releases. This is intended state, not proof that Quartz drained.
            self._modifier_state[key_code] = False
        self._post_with_modifiers(
            self.quartz.CGEventCreateKeyboardEvent(self._event_source(), key_code, is_down),
            ordinary=is_down,
            transition=(key_code, is_down) if key_code in _MODIFIER_BITS else None,
            strip_fn=(key_code not in _FN_KEY_CODES and key_code not in _MODIFIER_BITS),
        )

    def cursor_position(self) -> tuple[float, float]:
        event = self.quartz.CGEventCreate(None)
        if event is None:
            raise RuntimeError("Quartz failed to query the cursor")
        point = self.quartz.CGEventGetLocation(event)
        return float(point.x), float(point.y)

    def _mouse_event_type(self, button: str | None, is_down: bool | None = None):
        q = self.quartz
        if button is None:
            return q.kCGEventMouseMoved
        if is_down is None:
            return {
                "left": q.kCGEventLeftMouseDragged,
                "right": q.kCGEventRightMouseDragged,
                "middle": q.kCGEventOtherMouseDragged,
            }[button]
        return {
            ("left", True): q.kCGEventLeftMouseDown,
            ("left", False): q.kCGEventLeftMouseUp,
            ("right", True): q.kCGEventRightMouseDown,
            ("right", False): q.kCGEventRightMouseUp,
            ("middle", True): q.kCGEventOtherMouseDown,
            ("middle", False): q.kCGEventOtherMouseUp,
        }[(button, is_down)]

    def _mouse_button_code(self, button: str):
        return {
            "left": self.quartz.kCGMouseButtonLeft,
            "right": self.quartz.kCGMouseButtonRight,
            "middle": self.quartz.kCGMouseButtonCenter,
        }[button]

    def mouse_move(self, position: tuple[float, float], button: str | None = None) -> None:
        self._retire_released_modifiers()
        button_code = (
            self.quartz.kCGMouseButtonLeft
            if button is None else self._mouse_button_code(button))
        event = self.quartz.CGEventCreateMouseEvent(
            self._event_source(), self._mouse_event_type(button), position, button_code)
        self._post_with_modifiers(event, ordinary=True)

    def mouse_button(self, button: str, is_down: bool, position: tuple[float, float]) -> None:
        if is_down:
            self._retire_released_modifiers()
        event = self.quartz.CGEventCreateMouseEvent(
            self._event_source(),
            self._mouse_event_type(button, is_down),
            position,
            self._mouse_button_code(button),
        )
        self._post_with_modifiers(event, ordinary=is_down)

    def scroll(self, amount: int) -> None:
        self._retire_released_modifiers()
        event = self.quartz.CGEventCreateScrollWheelEvent(
            self._event_source(), self.quartz.kCGScrollEventUnitLine, 1, int(amount))
        self._post_with_modifiers(event, ordinary=True)


class QuartzForegroundCursorService:
    """Cursor seam routed through the same foreground gate as task input."""

    def __init__(self, interaction: "QuartzForegroundInteraction"):
        self.interaction = interaction

    @property
    def available(self) -> bool:
        return self.interaction.guard.is_open

    def get_position(self) -> tuple[int, int]:
        x, y = self.interaction.get_cursor_position()
        return round(x), round(y)

    def set_position(self, position: tuple[int, int]) -> None:
        self.interaction.set_cursor_position(position)


class QuartzForegroundInteraction(BaseInteraction):
    """Fail-closed Quartz backend with monitored focus and held-state release."""

    capabilities = DeviceCapabilities(
        keyboard_tap=True,
        keyboard_hold=True,
        absolute_mouse=True,
        mouse_left=True,
        mouse_right=True,
        mouse_middle=True,
        mouse_button_hold=True,
        scroll=True,
        relative_mouse=False,
        foreground_only=True,
    )

    def __init__(
            self,
            capture,
            target,
            permission_service,
            *,
            event_sink: QuartzEventSink | None = None,
            activation_timeout: float = 3.0,
            monitor_interval: float = 0.05,
            exit_event=None,
            on_invalidated: Callable[[str], None] | None = None,
            session_check: Callable[[], None] | None = None,
            sleep=time.sleep):
        super().__init__(capture)
        if activation_timeout <= 0 or monitor_interval <= 0:
            raise ValueError("activation timeout and monitor interval must be positive")
        self.target = target
        self.permission_service = permission_service
        self.activation_timeout = activation_timeout
        self.monitor_interval = monitor_interval
        self.exit_event = exit_event
        self._on_invalidated = on_invalidated
        self._sleep = sleep
        self._input_lock = threading.RLock()
        self._start_lock = threading.Lock()
        self.guard = ForegroundGuard(
            target,
            capture,
            permission_service,
            lock=self._input_lock,
            stop_requested=(exit_event.is_set if exit_event is not None else None),
            session_check=session_check,
        )
        self.event_sink = event_sink or PyObjCQuartzEventSink(
            self.guard.check, session_check=session_check)
        self.held_state = HeldInputState(self._input_lock)
        # If a native release fails we cannot prove input is clear. Do not
        # later report a clean state merely because bookkeeping was cleared.
        self.release_failed = False
        self.cursor_service = QuartzForegroundCursorService(self)
        self._monitor_stop = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        if exit_event is not None:
            binder = getattr(exit_event, "bind_stop", None)
            if callable(binder):
                binder(self)

    def _button(self, key: object) -> str:
        button = str(key).strip().lower()
        if button not in _BUTTONS:
            raise ValueError(f"unsupported macOS mouse button: {key!r}")
        return button

    def _invalidate_and_release(self, reason: str, *, shutdown: bool = False) -> None:
        was_open = self.guard.invalidate(reason, shutdown=shutdown)
        self.release_all()
        if was_open and self._on_invalidated is not None:
            try:
                self._on_invalidated(str(reason))
            except Exception as error:
                logger.error(f"macOS input invalidation callback failed: {error}")

    def invalidate(
            self, reason: str = "MAC_INPUT_GATE_CLOSED", *,
            shutdown: bool = False) -> None:
        self._invalidate_and_release(reason, shutdown=shutdown)

    def stop(self) -> None:
        """ExitEvent callback: synchronously close the gate and release input."""
        self._monitor_stop.set()
        self._invalidate_and_release("application or executor is stopping", shutdown=True)

    def _ordinary(self, callback):
        try:
            return self.guard.run_ordinary(callback)
        except ForegroundInputError as error:
            self._invalidate_and_release(str(error))
            raise
        except Exception as error:
            failure = ForegroundInputError("MAC_INPUT_POST_FAILED", str(error))
            self._invalidate_and_release(str(failure))
            raise failure from error

    def _global_point(self, geometry, x, y) -> tuple[float, float]:
        return geometry.frame_pixel_to_global_point(float(x), float(y))

    def send_key(self, key, down_time=0.02):
        super().send_key(key, down_time)
        pressed = self.send_key_down(key)
        if not pressed:
            return False
        try:
            self._sleep(max(0.0, float(down_time)))
        finally:
            released = self.send_key_up(key)
        if not released and not self.guard.is_open:
            raise ForegroundInputError("MAC_INPUT_GATE_CLOSED", self.guard.reason)
        return True

    def send_key_down(self, key):
        key_code = macos_key_code(key)

        def press(_geometry):
            if self.held_state.has_key(key_code):
                return False
            self.event_sink.key_event(key_code, True)
            self.held_state.hold_key(key_code)
            return True

        return self._ordinary(press)

    def send_key_up(self, key):
        key_code = macos_key_code(key)
        with self._input_lock:
            if not self.held_state.has_key(key_code):
                return False
            try:
                self.event_sink.key_event(key_code, False)
            except Exception as error:
                failure = ForegroundInputError("MAC_INPUT_POST_FAILED", str(error))
                self._invalidate_and_release(str(failure))
                raise failure from error
            else:
                self.held_state.release_key(key_code)
            return True

    def move(self, x, y):
        return self._ordinary(
            lambda geometry: self.event_sink.mouse_move(
                self._global_point(geometry, x, y)))

    def get_cursor_position(self) -> tuple[float, float]:
        return self._ordinary(lambda _geometry: self.event_sink.cursor_position())

    def set_cursor_position(self, position: tuple[int, int]) -> None:
        point = float(position[0]), float(position[1])
        if not all(math.isfinite(value) for value in point):
            raise ValueError("global cursor position must contain finite coordinates")
        self._ordinary(lambda _geometry: self.event_sink.mouse_move(point))

    def click(
            self, x=-1, y=-1, move_back=False, name=None, move=True,
            down_time=0.02, key="left"):
        del name
        button = self._button(key)
        previous = self.get_cursor_position() if move_back else None

        def press(geometry):
            if self.held_state.has_button(button):
                return None
            positioned = x != -1 and y != -1
            position = (self._global_point(geometry, x, y) if positioned
                        else self.event_sink.cursor_position())
            # move controls only the extra move event, not the button location.
            # Keep this click's point local: independent holds/swipes still use
            # their existing release-at-cursor semantics.
            if move and positioned:
                self.event_sink.mouse_move(position)
            self.event_sink.mouse_button(button, True, position)
            self.held_state.hold_button(button)
            return position

        position = self._ordinary(press)
        if position is None:
            return False
        try:
            self._sleep(max(0.0, float(down_time)))
        finally:
            released = self._mouse_up(button, position=position)
        if not released and not self.guard.is_open:
            raise ForegroundInputError("MAC_INPUT_GATE_CLOSED", self.guard.reason)
        if previous is not None:
            self.set_cursor_position((round(previous[0]), round(previous[1])))
        return True

    def mouse_down(self, x=-1, y=-1, name=None, key="left"):
        del name
        button = self._button(key)

        def press(geometry):
            if self.held_state.has_button(button):
                return False
            position = self.event_sink.cursor_position()
            if x != -1 and y != -1:
                position = self._global_point(geometry, x, y)
                self.event_sink.mouse_move(position)
            self.event_sink.mouse_button(button, True, position)
            self.held_state.hold_button(button)
            return True

        return self._ordinary(press)

    def mouse_up(self, key="left"):
        return self._mouse_up(self._button(key))

    def _mouse_up(self, button, *, position=None):
        with self._input_lock:
            if not self.held_state.has_button(button):
                return False
            try:
                if position is None:
                    position = self.event_sink.cursor_position()
                self.event_sink.mouse_button(button, False, position)
            except Exception as error:
                failure = ForegroundInputError("MAC_INPUT_POST_FAILED", str(error))
                self._invalidate_and_release(str(failure))
                raise failure from error
            else:
                self.held_state.release_button(button)
            return True

    def scroll(self, x, y, scroll_amount):
        amount = int(scroll_amount)

        def scroll_batch(geometry):
            if x != -1 and y != -1:
                self.event_sink.mouse_move(self._global_point(geometry, x, y))
            if amount:
                self.event_sink.scroll(amount)

        return self._ordinary(scroll_batch)

    def swipe(self, from_x, from_y, to_x, to_y, duration, settle_time=0):
        if not self.mouse_down(from_x, from_y, key="left"):
            return False
        try:
            duration_seconds = max(0.0, float(duration)) / 1000.0
            steps = max(1, round(duration_seconds / 0.01))
            for index in range(1, steps + 1):
                ratio = index / steps
                x = from_x + (to_x - from_x) * ratio
                y = from_y + (to_y - from_y) * ratio
                self._ordinary(
                    lambda geometry, x=x, y=y: self.event_sink.mouse_move(
                        self._global_point(geometry, x, y), "left"))
                self._sleep(duration_seconds / steps)
        finally:
            self.mouse_up(key="left")
        if settle_time:
            self._sleep(max(0.0, float(settle_time)))

    def release_all(self):
        errors: list[Exception] = []
        with self._input_lock:
            snapshot = self.held_state.snapshot()
            for key_code in snapshot.keys:
                try:
                    self.event_sink.key_event(key_code, False)
                except Exception as error:
                    errors.append(error)
            try:
                position = self.event_sink.cursor_position()
            except Exception as error:
                errors.append(error)
                position = (0.0, 0.0)
            for button in snapshot.buttons:
                try:
                    self.event_sink.mouse_button(button, False, position)
                except Exception as error:
                    errors.append(error)
            self.held_state.clear()
        for release_error in errors:
            logger.error(f"Quartz held-input release failed: {release_error}")
        if errors:
            self.release_failed = True
            reason = "MAC_INPUT_RELEASE_UNCONFIRMED"
            was_open = self.guard.invalidate(reason)
            if was_open and self._on_invalidated is not None:
                try:
                    self._on_invalidated(reason)
                except Exception as error:
                    logger.error(f"macOS input invalidation callback failed: {error}")
        return not self.release_failed

    def _monitor(self):
        while not self._monitor_stop.wait(self.monitor_interval):
            if not self.guard.is_open:
                continue
            try:
                self.guard.check()
            except ForegroundInputError as error:
                logger.error(f"macOS foreground input invalidated: {error}")
                self._invalidate_and_release(str(error))
            except Exception as error:
                failure = ForegroundInputError(
                    "MAC_INPUT_GATE_CLOSED",
                    f"foreground watchdog failed: {error}",
                )
                logger.error(f"macOS foreground input invalidated: {failure}")
                self._invalidate_and_release(str(failure))

    def _ensure_monitor(self):
        if self._monitor_thread is not None and self._monitor_thread.is_alive():
            return
        self._monitor_stop.clear()
        self._monitor_thread = threading.Thread(
            target=self._monitor,
            name="QuartzForegroundGuard",
            daemon=True,
        )
        self._monitor_thread.start()

    def on_run(self):
        # Awaiting a new frame must not hold the input lock: shutdown and
        # capture invalidation need it to release held state immediately.
        with self._start_lock:
            if self.release_failed:
                raise ForegroundInputError(
                    "MAC_INPUT_RELEASE_UNCONFIRMED",
                    "synthetic input release failed; restart the worker and verify input")
            if self.guard.is_open:
                return
            try:
                readiness = getattr(self.capture, "await_fresh_frame", None)
                if callable(readiness):
                    readiness()
                self._arm_ready_provider()
            except Exception as error:
                self._invalidate_and_release(str(error))
                raise

    def _arm_ready_provider(self):
        with self.guard.lock:
            if self.guard.is_open:
                # Additional enabled tasks must not reset an active input owner.
                return
            if not self.target.is_foreground():
                raise ForegroundInputError(
                    "MAC_GAME_NOT_FOREGROUND", "switch to the game before starting or resuming")
            target_generation, _capture_generation = self.guard.open()
            self.held_state.begin(threading.get_ident(), target_generation)
            self._ensure_monitor()

    def should_capture(self):
        return self.guard.is_open

    def on_destroy(self):
        self.stop()
        unbinder = getattr(self.exit_event, "unbind_stop", None)
        if callable(unbinder):
            unbinder(self)
        thread = self._monitor_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.2, self.monitor_interval * 4))


__all__ = [
    "PyObjCQuartzEventSink",
    "QuartzEventSink",
    "QuartzForegroundCursorService",
    "QuartzForegroundInteraction",
]
