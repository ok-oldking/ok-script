"""Adaptive host-side mouse unfreeze guard for macOS dual-user child sessions.

When a 3D game running in an off-console macOS Aqua session (e.g. ``wwbot``)
calls ``CGAssociateMouseAndMouseCursorPosition(false)`` or hides the cursor,
WindowServer can freeze the physical console owner's pointer.

This guard runs inside the host (console owner) process without synthesizing
any input events or requiring TCC Input Monitoring permission:
- Enables ``SetsCursorInBackground`` on the host CoreGraphics connection.
- Monitors HID pointer movement counters vs cursor position at an adaptive
  cadence: 20 Hz (idle), 50 Hz (active task), 200 Hz (1s burst on stall).
- On stall (or immediately after leaving Screen Sharing), performs a
  ``CGSAssociateMouseAndMouseCursorPosition(0 -> 1)`` transition +
  ``CGSForceShowCursor`` + clears global local-event suppression.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time

from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

SCREEN_SHARING_BUNDLE = "com.apple.ScreenSharing"

# Quartz / CoreGraphics constants
_KCG_EVENT_SOURCE_HID = 1
_KCG_EVENT_MOUSE_MOVED = 5
_KCG_EVENT_LEFT_DRAGGED = 6
_KCG_EVENT_RIGHT_DRAGGED = 7
_KCG_MOUSE_BUTTON_LEFT = 0
_KCG_MOUSE_BUTTON_RIGHT = 1
_KCG_SUPPRESSION_INTERVAL = 0
_KCG_SUPPRESSION_REMOTE_DRAG = 1
_KCG_FILTER_PERMIT_ALL = 7


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CoreGraphicsBridge:
    """Thin ctypes wrapper for CoreGraphics + soft-loaded CGS cursor symbols."""

    def __init__(self) -> None:
        self.available = False
        self._bg_configured = False
        if sys.platform != "darwin":
            return
        try:
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        except OSError as exc:
            logger.warning(f"MacOSHostMouseGuard: failed to load CoreGraphics/CoreFoundation: {exc}")
            return

        self._cg = cg
        self._cf = cf

        # CoreFoundation helpers for SetsCursorInBackground
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None
        self._kCFBooleanTrue = ctypes.c_void_p.in_dll(cf, "kCFBooleanTrue")

        # Public CoreGraphics symbols
        cg.CGEventCreate.argtypes = [ctypes.c_void_p]
        cg.CGEventCreate.restype = ctypes.c_void_p
        cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
        cg.CGEventGetLocation.restype = _CGPoint
        cg.CGEventSourceCounterForEventType.argtypes = [ctypes.c_int32, ctypes.c_uint32]
        cg.CGEventSourceCounterForEventType.restype = ctypes.c_uint32
        cg.CGEventSourceButtonState.argtypes = [ctypes.c_int32, ctypes.c_uint32]
        cg.CGEventSourceButtonState.restype = ctypes.c_bool
        cg.CGAssociateMouseAndMouseCursorPosition.argtypes = [ctypes.c_int32]
        cg.CGAssociateMouseAndMouseCursorPosition.restype = ctypes.c_int32
        cg.CGEventSourceCreate.argtypes = [ctypes.c_int32]
        cg.CGEventSourceCreate.restype = ctypes.c_void_p
        cg.CGEventSourceSetLocalEventsSuppressionInterval.argtypes = [ctypes.c_void_p, ctypes.c_double]
        cg.CGEventSourceSetLocalEventsSuppressionInterval.restype = None
        cg.CGEventSourceSetLocalEventsFilterDuringSuppressionState.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
        ]
        cg.CGEventSourceSetLocalEventsFilterDuringSuppressionState.restype = None

        # Soft-loaded private CGS symbols with public fallback
        self._main_cid = getattr(cg, "CGSMainConnectionID", None)
        if self._main_cid is not None:
            self._main_cid.argtypes = []
            self._main_cid.restype = ctypes.c_uint32

        self._set_prop = getattr(cg, "CGSSetConnectionProperty", None)
        if self._set_prop is not None:
            self._set_prop.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p]
            self._set_prop.restype = ctypes.c_int32

        self._cgs_assoc = getattr(cg, "CGSAssociateMouseAndMouseCursorPosition", None)
        if self._cgs_assoc is not None:
            self._cgs_assoc.argtypes = [ctypes.c_uint32, ctypes.c_int32]
            self._cgs_assoc.restype = ctypes.c_int32

        self._force_show = getattr(cg, "CGSForceShowCursor", None)
        if self._force_show is not None:
            self._force_show.argtypes = [ctypes.c_uint32]
            self._force_show.restype = ctypes.c_int32

        self._prop_key = cf.CFStringCreateWithCString(None, b"SetsCursorInBackground", 0x08000100)
        self.available = True

    def enable_background_cursor_control(self) -> int:
        if not self.available or self._main_cid is None or self._set_prop is None or not self._prop_key:
            return -1
        cid = self._main_cid()
        err = int(self._set_prop(cid, cid, self._prop_key, self._kCFBooleanTrue))
        if err == 0:
            self._bg_configured = True
        return err

    def cursor_location(self) -> tuple[float, float] | None:
        if not self.available:
            return None
        ev = self._cg.CGEventCreate(None)
        if not ev:
            return None
        try:
            pt = self._cg.CGEventGetLocation(ev)
            return (pt.x, pt.y)
        finally:
            self._cf.CFRelease(ev)

    def pointer_hid_counter(self) -> tuple[int, bool]:
        if not self.available:
            return (0, False)
        total = int(self._cg.CGEventSourceCounterForEventType(_KCG_EVENT_SOURCE_HID, _KCG_EVENT_MOUSE_MOVED))
        left = bool(self._cg.CGEventSourceButtonState(_KCG_EVENT_SOURCE_HID, _KCG_MOUSE_BUTTON_LEFT))
        right = bool(self._cg.CGEventSourceButtonState(_KCG_EVENT_SOURCE_HID, _KCG_MOUSE_BUTTON_RIGHT))
        if left:
            total = (total + int(self._cg.CGEventSourceCounterForEventType(_KCG_EVENT_SOURCE_HID, _KCG_EVENT_LEFT_DRAGGED))) & 0xFFFFFFFF
        if right:
            total = (total + int(self._cg.CGEventSourceCounterForEventType(_KCG_EVENT_SOURCE_HID, _KCG_EVENT_RIGHT_DRAGGED))) & 0xFFFFFFFF
        return (total, left or right)

    def clear_suppression(self) -> None:
        if not self.available:
            return
        src = self._cg.CGEventSourceCreate(_KCG_EVENT_SOURCE_HID)
        if not src:
            return
        try:
            self._cg.CGEventSourceSetLocalEventsSuppressionInterval(src, 0.0)
            self._cg.CGEventSourceSetLocalEventsFilterDuringSuppressionState(
                src, _KCG_FILTER_PERMIT_ALL, _KCG_SUPPRESSION_INTERVAL
            )
            self._cg.CGEventSourceSetLocalEventsFilterDuringSuppressionState(
                src, _KCG_FILTER_PERMIT_ALL, _KCG_SUPPRESSION_REMOTE_DRAG
            )
        finally:
            self._cf.CFRelease(src)

    def force_reassociate_and_show(self, force_toggle: bool = True) -> tuple[int, int]:
        if not self.available:
            return (-1, -1)
        if force_toggle and not self._bg_configured:
            self.enable_background_cursor_control()
        assoc_err = 0
        show_err = 0
        if force_toggle and self._main_cid is not None:
            cid = self._main_cid()
            if self._cgs_assoc is not None:
                self._cgs_assoc(cid, 0)
                assoc_err = int(self._cgs_assoc(cid, 1))
            else:
                self._cg.CGAssociateMouseAndMouseCursorPosition(0)
                assoc_err = int(self._cg.CGAssociateMouseAndMouseCursorPosition(1))
            if self._force_show is not None:
                show_err = int(self._force_show(cid))
        else:
            assoc_err = int(self._cg.CGAssociateMouseAndMouseCursorPosition(1))
        self.clear_suppression()
        return (assoc_err, show_err)


def _frontmost_bundle_id() -> str:
    try:
        from AppKit import NSWorkspace
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is not None:
            return str(app.bundleIdentifier() or "")
    except Exception:
        pass
    return ""


def _is_console_owner() -> bool:
    try:
        return os.stat("/dev/console").st_uid == os.getuid()
    except OSError:
        return False


def _escalate_cursor_environment(pulse_cb=None) -> str:
    """Force WindowServer to take a fresh cursor environment without switching Spaces.

    Mirrors ``HostMouseGuard.swift:escalateCursorEnvironment`` on the main queue:
    - If another app (not Screen Sharing) is frontmost and our own app has no
      visible windows on another Space, do a 30 ms bounce via our own app.
    - Otherwise bounce via ``com.apple.dock`` so macOS never switches Spaces.
    """
    def _run_on_main():
        try:
            from AppKit import NSApp, NSRunningApplication, NSWorkspace

            ws = NSWorkspace.sharedWorkspace()
            prev = ws.frontmostApplication()
            if prev is not None and str(prev.bundleIdentifier() or "") == SCREEN_SHARING_BUNDLE:
                return

            own_pid = os.getpid()
            prev_bundle = str(prev.bundleIdentifier() or "unknown") if prev is not None else "none"
            activate_opts = 2  # NSApplicationActivateIgnoringOtherApps

            def _restore_prev():
                try:
                    if prev is not None:
                        prev.activateWithOptions_(activate_opts)
                except Exception:
                    pass
                if callable(pulse_cb):
                    try:
                        pulse_cb()
                    except Exception:
                        pass

            if prev is not None and int(prev.processIdentifier()) != own_pid:
                has_other_space = False
                try:
                    if NSApp is not None:
                        for win in NSApp.windows() or ():
                            if win.isVisible() and not win.isOnActiveSpace():
                                has_other_space = True
                                break
                except Exception:
                    has_other_space = True
                if not has_other_space:
                    NSRunningApplication.currentApplication().activateWithOptions_(activate_opts)
                    threading.Timer(0.030, _restore_prev).start()
                    logger.info(f"MacOSHostMouseGuard level2 bounce via=self prev={prev_bundle}")
                    return

            docks = NSRunningApplication.runningApplicationsWithBundleIdentifier_("com.apple.dock")
            dock = docks[0] if docks else None
            if dock is not None and (prev is None or int(prev.processIdentifier()) != int(dock.processIdentifier())):
                dock.activateWithOptions_(activate_opts)
                threading.Timer(0.030, _restore_prev).start()
                logger.info(f"MacOSHostMouseGuard level2 bounce via=dock prev={prev_bundle}")
        except Exception as exc:
            logger.warning(f"MacOSHostMouseGuard level2 escalate failed: {exc}")

    try:
        import dispatch

        dispatch.dispatch_async(dispatch.dispatch_get_main_queue(), _run_on_main)
        return "main_queue"
    except Exception:
        _run_on_main()
        return "direct"


class MacOSHostMouseGuard:
    """Adaptive background mouse unfreeze guard for macOS host sessions."""

    def __init__(self, frontmost_provider=None, console_check=None, escalate_handler=None) -> None:
        self._bridge = _CoreGraphicsBridge()
        self._frontmost_provider = frontmost_provider or _frontmost_bundle_id
        self._console_check = console_check or _is_console_owner
        self._escalate_handler = escalate_handler
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_task = False
        self._game_active = True
        self._unlock_count = 0
        self._level2_count = 0
        self._cadence = "stopped"
        self._bg_prop_err: int | None = None

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def unlock_count(self) -> int:
        with self._lock:
            return self._unlock_count

    @property
    def level2_count(self) -> int:
        with self._lock:
            return self._level2_count

    @property
    def cadence(self) -> str:
        with self._lock:
            return self._cadence

    def set_active_task(self, active: bool) -> None:
        with self._lock:
            self._active_task = bool(active)
            if active:
                self._game_active = True

    def set_game_active(self, active: bool) -> None:
        with self._lock:
            prev = self._game_active
            self._game_active = bool(active)
        if prev != bool(active):
            logger.info(f"MacOSHostMouseGuard game_active={bool(active)}")

    def start(self, active_task: bool = False) -> bool:
        if sys.platform != "darwin" or not self._bridge.available:
            return False
        with self._lock:
            self._active_task = bool(active_task)
            if self._thread is not None and self._thread.is_alive():
                return True
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run, name="MacOSHostMouseGuard", daemon=True
            )
            self._thread.start()
            return True

    def pulse_unlock(self) -> None:
        if sys.platform != "darwin" or not self._bridge.available:
            return
        if self._console_check() and self._frontmost_provider() != SCREEN_SHARING_BUNDLE:
            self._bridge.force_reassociate_and_show(force_toggle=True)

    def stop(self) -> None:
        with self._lock:
            thread = self._thread
            self._thread = None
            self._cadence = "stopped"
        self._stop_event.set()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        if sys.platform == "darwin" and self._bridge.available and self._console_check():
            self._bridge.force_reassociate_and_show(force_toggle=False)

    def _run(self) -> None:
        bg_err = self._bridge.enable_background_cursor_control()
        with self._lock:
            self._bg_prop_err = bg_err
        logger.info(f"MacOSHostMouseGuard started bgPropErr={bg_err}")

        initialized = False
        prev_pos: tuple[float, float] | None = None
        prev_hid = 0
        last_share_front = False
        last_front_check = 0.0
        share_front = False
        last_console_check = 0.0
        on_console = False
        burst_until = 0.0
        last_unlock_at = 0.0
        last_log_at = 0.0
        pending_log_unlocks = 0
        stall_start_at = 0.0
        stall_ticks = 0
        last_escalate_at = 0.0

        while not self._stop_event.is_set():
            now = time.monotonic()

            if now - last_console_check >= 1.0:
                on_console = bool(self._console_check())
                last_console_check = now

            with self._lock:
                active_task = self._active_task
                game_active = self._game_active

            if now - last_front_check >= 0.15:
                share_front = self._frontmost_provider() == SCREEN_SHARING_BUNDLE
                last_front_check = now
                if last_share_front and not share_front and on_console and game_active:
                    burst_until = now + 1.0
                    assoc_err, show_err = self._bridge.force_reassociate_and_show(force_toggle=True)
                    with self._lock:
                        self._unlock_count += 1
                    logger.info(
                        f"MacOSHostMouseGuard unlock reason=leave_share assocErr={assoc_err} showErr={show_err}"
                    )
                    last_unlock_at = now
                last_share_front = share_front

            if not game_active:
                initialized = False
                stall_start_at = 0.0
                stall_ticks = 0
                interval = 0.25
                cadence = "standby"
            elif not on_console or share_front:
                initialized = False
                stall_start_at = 0.0
                stall_ticks = 0
                interval = 0.05
                cadence = "paused"
            else:
                pos = self._bridge.cursor_location()
                hid, any_button_down = self._bridge.pointer_hid_counter()
                if pos is not None:
                    if not initialized:
                        prev_pos = pos
                        prev_hid = hid
                        initialized = True
                    else:
                        hid_delta = (hid - prev_hid) & 0xFFFFFFFF
                        cursor_moved = pos != prev_pos
                        if cursor_moved:
                            if stall_ticks >= 3:
                                dur_ms = round((now - stall_start_at) * 1000)
                                logger.info(
                                    f"MacOSHostMouseGuard stall recovered durMs={dur_ms} ticks={stall_ticks}"
                                )
                            stall_start_at = 0.0
                            stall_ticks = 0
                        elif hid_delta > 0:
                            if stall_ticks == 0:
                                stall_start_at = now
                            stall_ticks += 1
                            burst_until = now + 1.0
                            if now - last_unlock_at >= 0.004:
                                assoc_err, show_err = self._bridge.force_reassociate_and_show(force_toggle=True)
                                with self._lock:
                                    self._unlock_count += 1
                                    total = self._unlock_count
                                pending_log_unlocks += 1
                                if now - last_log_at >= 0.5:
                                    batch = pending_log_unlocks
                                    pending_log_unlocks = 0
                                    last_log_at = now
                                    logger.info(
                                        f"MacOSHostMouseGuard unlock reason=stall_hid batch={batch} total={total} "
                                        f"assocErr={assoc_err} showErr={show_err}"
                                    )
                                last_unlock_at = now

                            # Level-2 escalation: if Level-1 CGS still hasn't broken a sustained
                            # freeze after 120 ms, trigger a 30 ms cursor-environment refresh
                            # without switching Spaces (parity with HostMouseGuard.swift).
                            if (
                                not any_button_down
                                and stall_ticks >= 6
                                and (now - stall_start_at >= 0.12)
                                and (now - last_escalate_at >= 1.5)
                            ):
                                last_escalate_at = now
                                dur_ms = round((now - stall_start_at) * 1000)
                                with self._lock:
                                    self._level2_count += 1
                                    l2_total = self._level2_count
                                if self._escalate_handler is not None:
                                    via = str(self._escalate_handler() or "custom")
                                else:
                                    via = _escalate_cursor_environment(pulse_cb=self.pulse_unlock)
                                logger.info(
                                    f"MacOSHostMouseGuard level2 escalate via={via} durMs={dur_ms} "
                                    f"ticks={stall_ticks} totalL2={l2_total}"
                                )
                        prev_pos = pos
                        prev_hid = hid

                if now < burst_until:
                    interval = 0.005
                    cadence = "burst_200Hz"
                elif active_task:
                    interval = 0.020
                    cadence = "active_50Hz"
                else:
                    interval = 0.050
                    cadence = "idle_20Hz"

            with self._lock:
                self._cadence = cadence
            self._stop_event.wait(interval)
