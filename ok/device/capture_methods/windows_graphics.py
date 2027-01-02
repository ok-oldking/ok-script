import math
import os
import threading
import time
from typing import Callable, Protocol

import numpy as np
import win32gui

from ok import _native
from ok.capture.windows.python_wgc import PythonWGCSession, PythonHDRSession
from ok.feature.Box import Box
from ok.util.logger import Logger
from ok.util.window import WINDOWS_BUILD_NUMBER, WGC_NO_BORDER_MIN_BUILD

from ok.device.capture_methods import bitblt
from ok.device.capture_methods.base import BaseWindowsCaptureMethod
from ok.device.capture_methods.bitblt_utils import (
    clean_up_bitblt,
    composite_hwnds,
    get_crop_point,
)
from ok.task.exceptions import CaptureBusyException

logger = Logger.get_logger(__name__)

WGC_FRAME_WAIT_TIMEOUT = 4.0
# Direct WGC sessions (including live tests) must request this before
# StartCapture. One session requiring a border affects every capture of the window.
WGC_REQUEST_BORDERLESS = WINDOWS_BUILD_NUMBER >= WGC_NO_BORDER_MIN_BUILD


class _Session(Protocol):
    """A single open WGC target with at most one outstanding request."""

    @property
    def closed(self) -> bool: ...

    @property
    def stale(self) -> bool: ...

    def request(self) -> None:
        """Discard old frames and request conversion of the next arrival."""

    def wait(self, timeout: float) -> np.ndarray | None:
        """Return independent BGR(A) pixels or None while the request is pending."""

    def cancel(self) -> None:
        """Wake waiters and discard pending or unconsumed output."""

    def close(self) -> None: ...


class WindowsGraphicsCaptureMethod(BaseWindowsCaptureMethod):
    name = "Windows Graphics Capture"
    description = "Fast, support HDR (not AutoHDR)"

    hdr = False
    # Opt in to the presentation time of the final image, after crop/composition.
    on_frame_timestamp: Callable[[np.ndarray, int], None] | None = None

    @staticmethod
    def supports_native_timestamps():
        try:
            return hasattr(_native.load_native().WGCSession, 'wait_with_timestamp')
        except (ImportError, OSError, AttributeError):
            return False

    def __init__(self, hwnd_window, *, backend=None):
        super().__init__(hwnd_window)
        self.backend = backend or os.environ.get('OK_WGC_BACKEND', 'auto')
        if self.backend not in ('python', 'native', 'auto'):
            raise ValueError(f'Unknown WGC backend: {self.backend}')
        self.lock = threading.RLock()
        self.get_frame_lock = threading.RLock()
        self.exit_event = hwnd_window.app_exit_event
        self.contexts = {}
        self.session: _Session | None = None
        self._frame_cancel_generation = 0
        self.last_start_failure_key = None
        self.last_start_failure_time = 0
        self._gpu_retry_at = 0.0
        self._gpu_failures = 0
        self._next_stall_log = 0.0
        self.capture_target_signature = None
        self.start_or_stop()

    def _open_session(self, hwnd, cursor) -> _Session:
        if self.backend != 'python':
            try:
                native = _native.load_native().WGCSession()
                try:
                    native.start(hwnd, cursor, WGC_REQUEST_BORDERLESS, self.hdr)
                    self._configure_native_crop(native)
                except Exception:
                    native.close()
                    raise
                return native
            except ImportError:
                if self.backend == 'native':
                    raise
            except Exception as exc:
                if self.backend == 'native':
                    raise
                logger.warning(f'Native WGC startup failed, using Python: {exc}')
        session = PythonHDRSession() if self.hdr else PythonWGCSession()
        try:
            session.start(hwnd, cursor, WGC_REQUEST_BORDERLESS)
            return session
        except Exception:
            session.close()
            raise

    def _configure_native_crop(self, session):
        # BrowserWGC and other custom crops depend on their own coordinate
        # systems. Older native wheels only support full-frame readback.
        if type(self).crop_image is not WindowsGraphicsCaptureMethod.crop_image:
            return
        size = getattr(session, 'frame_size', None)
        if size is None:
            return
        width, height = size
        target = self.hwnd_window
        if target.width <= 0 or target.height <= 0:
            return
        left, top = get_crop_point(width, height, target.width, target.height)
        # Only pre-crop when the result is exactly the requested client size.
        # The regular crop then becomes a no-op and still handles resize races.
        if (left >= 0 and top >= 0 and (left or top)
                and width - 2 * left == target.width and height - top - left == target.height):
            session.set_crop(left, top, target.width, target.height)

    @property
    def hwnd_window(self):
        return self._hwnd_window

    @hwnd_window.setter
    def hwnd_window(self, hwnd_window):
        self._hwnd_window = hwnd_window
        try:
            self.start_or_stop()
        except CaptureBusyException:
            # Another request owns get_frame_lock and will validate the latest
            # capture_target_signature before obtaining its next frame.
            logger.debug('WGC target refresh deferred because capture is busy')

    def connected(self):
        # TaskExecutor checks connected() before requesting a frame. Without
        # this path a failed session could permanently block its own retry.
        with self.lock:
            if self.hwnd_window is None or not self.hwnd_window.exists:
                return False
            if self.session is not None:
                if not self.session.closed:
                    return True
                if not self._failure_reason(self.session):
                    return False
            elif not self._gpu_retry_at or time.monotonic() < self._gpu_retry_at:
                return False
            generation = self._frame_cancel_generation
        if not self.get_frame_lock.acquire(blocking=False):
            return False
        try:
            with self.lock:
                return generation == self._frame_cancel_generation and self._start_or_stop()
        finally:
            self.get_frame_lock.release()

    def get_capture_hwnd(self):
        hwnd = getattr(self.hwnd_window, 'hwnd', 0)
        try:
            if hwnd and win32gui.IsWindow(hwnd):
                return hwnd
        except Exception:
            pass
        return 0

    def start_or_stop(self, capture_cursor=False):
        """Start, stop, or refresh WGC without violating the lock order.

        Lifecycle operations and frame requests both acquire get_frame_lock
        before self.lock. A contended lock means another valid WGC operation
        is in progress; it is retryable and must not be reported as a capture
        failure.
        """
        if not self.get_frame_lock.acquire(blocking=False):
            raise CaptureBusyException('Windows Graphics Capture is busy')
        try:
            return self._start_or_stop(capture_cursor)
        finally:
            self.get_frame_lock.release()

    def _start_or_stop(self, capture_cursor=False):
        with self.lock:
            if self.exit_event.is_set():
                logger.warning('start_or_stop exit_event.is_set() return')
                self.close()
                return False
            elif not self.hwnd_window.exists:
                logger.warning('start_or_stop not self.hwnd_window.exists')
                self.close()
                return False

            capture_hwnd = self.get_capture_hwnd()
            if not capture_hwnd:
                logger.warning(f'start_or_stop no valid hwnd: {self.hwnd_window}')
                self.close()
                return False

            target_signature = self.hwnd_window.capture_target_signature
            if self.session is not None:
                if (self.capture_target_signature == target_signature and
                        not self.session.closed and not self.session.stale):
                    return True
                if self._retire_failed_session(self.session):
                    return False
                self.close()

            if self.last_start_failure_key == capture_hwnd and time.time() - self.last_start_failure_time < 5:
                return False
            if time.monotonic() < self._gpu_retry_at:
                return False
            try:
                self.session = self._open_session(capture_hwnd, capture_cursor)
                self.last_start_failure_key = None
                self._gpu_retry_at = 0.0
                self.capture_target_signature = target_signature
                return True
            except Exception as e:
                self.last_start_failure_key = capture_hwnd
                self.last_start_failure_time = time.time()
                logger.error(f'start_or_stop failed: {self.hwnd_window}', exception=e)
                return False

    @staticmethod
    def _failure_reason(session):
        reason = getattr(session, 'failure', None)
        return reason if isinstance(reason, str) else ''

    def _retire_failed_session(self, session):
        """Retire a failed native device, without retrying a cancelled request."""
        reason = self._failure_reason(session)
        if not reason:
            return False
        with self.lock:
            if self.session is not session:
                return True
            # Give the driver time to recover. Repeated failures must not
            # create a new device on every task tick.
            self._gpu_failures = min(self._gpu_failures + 1, 5)
            delay = min(5., .5 * 2 ** (self._gpu_failures - 1))
            logger.warning(f'Native WGC session failed: {reason}. Retrying in {delay:g}s')
            self.close()
            self._gpu_retry_at = time.monotonic() + delay
        return True

    def close(self):
        # Wake a pending request before waiting for the lock protecting GDI composition.
        with self.lock:
            self._frame_cancel_generation += 1
            if self.session is not None:
                self.session.cancel()
        with self.get_frame_lock, self.lock:
            self._gpu_retry_at = 0.0
            if self.session is not None:
                session, self.session = self.session, None
                try:
                    session.close()
                except RuntimeError as exc:
                    logger.warning(f'WGC shutdown failed: {exc}')
            for context in self.contexts.values():
                clean_up_bitblt(context)
            self.contexts.clear()
            self.capture_target_signature = None

    def do_get_frame(self):
        """Capture one frame, or report a retryable busy state.

        Only one caller may own a session request at a time.
        """
        return self.do_get_frame_wait(0)

    def do_get_frame_wait(self, timeout):
        """Like do_get_frame(), but wait up to timeout for the request lock.

        The task executor requests frames almost continuously, so a one-off
        caller on another thread would otherwise nearly always see BUSY. The
        timeout only bounds the lock wait; the frame wait is unchanged.
        """
        if timeout > 0:
            acquired = self.get_frame_lock.acquire(timeout=timeout)
        else:
            acquired = self.get_frame_lock.acquire(blocking=False)
        if not acquired:
            raise CaptureBusyException('Windows Graphics Capture is busy')
        try:
            return self._do_get_frame()
        finally:
            self.get_frame_lock.release()

    def get_frame_for_probe(self, timeout):
        """Try to produce a frame within the caller's absolute time budget.

        Unlike BaseCaptureMethod.get_frame(), this deliberately propagates
        CaptureBusyException so capture-method selection can distinguish BUSY
        from a WGC instance that actually failed to produce a frame.
        """
        timeout = max(0.0, float(timeout))
        deadline = time.monotonic() + timeout

        if not self.get_frame_lock.acquire(timeout=timeout):
            raise CaptureBusyException('Windows Graphics Capture is busy')

        try:
            return self._do_get_frame(frame_deadline=deadline)
        finally:
            self.get_frame_lock.release()

    def recognize_gpu(self, *, colors=(), templates=(), timeout=WGC_FRAME_WAIT_TIMEOUT):
        """Read color fractions and best squared-difference boxes on one fresh WGC frame.

        Each item is (Box, BGR range dict) or (Box, uint8 BGR template). Returns
        (fractions, boxes) in request order, or None on timeout, exit or resize.
        This explicit native path does not modify the task's cached frame.
        """
        def packed(bounds, index):
            channels = [bounds[key][index] for key in 'bgr']
            if not all(isinstance(v, (int, np.integer)) and 0 <= v <= 255 for v in channels):
                raise ValueError('Color channels must be bytes')
            return sum(int(v) << (8 * i) for i, v in enumerate(channels))

        def region(box):
            return box.x, box.y, box.width, box.height

        color_jobs = [(*region(box), packed(bounds, 0), packed(bounds, 1)) for box, bounds in colors]
        template_jobs = [(region(box), image) for box, image in templates]
        if not color_jobs and not template_jobs:
            # Zero queries would make the native session return full pixels.
            return [], []
        timeout = max(0., float(timeout))
        deadline = time.monotonic() + timeout
        if not self.get_frame_lock.acquire(timeout=timeout):
            raise CaptureBusyException('Windows Graphics Capture is busy')
        try:
            answers = self._do_get_frame(deadline, (color_jobs, template_jobs))
        finally:
            self.get_frame_lock.release()
        if not answers:
            return None
        fractions = [answer[0] / (job[2] * job[3]) for answer, job in zip(answers, color_jobs)]
        boxes = []
        for (error, index), ((left, top, width, _), image) in zip(answers[len(color_jobs):], template_jobs):
            h, w = image.shape[:2]
            y, x = divmod(index, width - w + 1)
            confidence = 1 - math.sqrt(error / (w * h * 3)) / 255
            boxes.append(Box(left + x, top + y, w, h, confidence))
        return fractions, boxes

    @property
    def region_size(self):
        """Client dimensions without triggering a full capture to measure them."""
        target = self.hwnd_window
        if (target is None or type(self).crop_image is not WindowsGraphicsCaptureMethod.crop_image
                or len(getattr(target, 'hwnds', None) or []) > 1):
            return None
        return target.width, target.height

    def get_region(self, box, client_size, timeout=WGC_FRAME_WAIT_TIMEOUT):
        """Read a fresh client region. NotImplemented requests full capture fallback.

        None means the capture timed out or was cancelled. Never retry those as a
        second capture or report the region dimensions as the window dimensions.
        """
        w, h = client_size
        if not (0 <= box.x < box.x + box.width <= w and 0 <= box.y < box.y + box.height <= h):
            return NotImplemented
        deadline = time.monotonic() + timeout
        if not self.get_frame_lock.acquire(timeout=timeout):
            return None
        try:
            region = (w, h, box.x, box.y, box.width, box.height)
            frame = self._do_get_frame(deadline, region=region)
            # The native resize sentinel is an empty list.
            if isinstance(frame, list) or self.region_size != client_size:
                return NotImplemented if frame is not None else None
            return frame
        finally:
            self.get_frame_lock.release()

    def _do_get_frame(self, frame_deadline=None, recognition=None, region=None):
        if self.exit_event.is_set():
            return None
        with self.lock:
            if not self.start_or_stop() or self.session is None:
                return None
            session = self.session
            generation = self._frame_cancel_generation
            if region is not None:
                if not hasattr(session, 'request_region') or self.region_size != region[:2]:
                    return NotImplemented
                session.request_region(*region)
            elif recognition is None:
                session.request()
            else:
                if (not hasattr(session, 'request_recognition')
                        or type(self).crop_image is not WindowsGraphicsCaptureMethod.crop_image
                        or len(getattr(self.hwnd_window, 'hwnds', None) or []) > 1):
                    raise NotImplementedError('GPU recognition requires single-window native WGC 0.2 or later')
                session.request_recognition(self.hwnd_window.width, self.hwnd_window.height, *recognition)

        callback = self.on_frame_timestamp if recognition is None else None
        timed_wait = getattr(session, 'wait_with_timestamp', None) if callback is not None else None
        ticks = None
        if frame_deadline is None:
            frame_deadline = time.monotonic() + WGC_FRAME_WAIT_TIMEOUT
        try:
            # ExitEvent cannot wake a native wait. Poll it at most 50 ms apart.
            while not self.exit_event.is_set() and generation == self._frame_cancel_generation:
                remaining = frame_deadline - time.monotonic()
                if remaining <= 0:
                    return None
                if session.closed:
                    self._retire_failed_session(session)
                    return None
                try:
                    timeout = min(remaining, .05)
                    if timed_wait is None:
                        frame = session.wait(timeout)
                    else:
                        frame, ticks = timed_wait(timeout)
                except RuntimeError:
                    if self._retire_failed_session(session):
                        return None
                    raise
                if frame is not None:
                    break
            else:
                return None
        finally:
            if self.session is session:
                session.cancel()

        self._gpu_failures = 0
        take_slow_read = getattr(session, 'take_slow_read', None)
        if take_slow_read is not None:
            elapsed = take_slow_read()
            if isinstance(elapsed, int) and elapsed and time.monotonic() >= self._next_stall_log:
                self._next_stall_log = time.monotonic() + 5
                logger.warning(f'Native WGC GPU readback stalled for {elapsed} ms')

        if recognition is not None:
            return frame
        if region is None:
            frame = self.crop_image(frame)
            frame = composite_hwnds(frame, self.hwnd_window, self.contexts, bitblt.render_full)
            if frame is None or not frame.shape[0] or not frame.shape[1]:
                return None
        if ticks is not None and self.session is session and generation == self._frame_cancel_generation:
            try:
                callback(frame, ticks)
            except Exception:
                logger.exception("WGC frame timestamp callback failed")
        return frame

    def crop_image(self, frame):
        if frame is not None:
            border, title_height = get_crop_point(frame.shape[1], frame.shape[0], self.hwnd_window.width,
                                                  self.hwnd_window.height)
            if border > 0 or title_height > 0:
                height = frame.shape[0]
                width = frame.shape[1]
                x2 = width - border
                y2 = height - border
                return frame[title_height:y2, border:x2]
        return frame
