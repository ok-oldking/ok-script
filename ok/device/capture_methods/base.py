from ok.task.exceptions import CaptureBusyException, CaptureException

# How long a one-off capture (debug screenshot, template capture) waits for
# another caller, usually the task executor, to finish its frame request.
CAPTURE_BUSY_WAIT = 5.0


class BaseCaptureMethod:
    name = "None"
    description = ""
    # Frames only come while the game window is in front (it reads the screen, not the window).
    foreground_only = False

    def __init__(self):
        self._size = (0, 0)
        self.exit_event = None

    def close(self):
        pass

    @property
    def width(self):
        self.measure_if_0()
        return self._size[0]

    @property
    def height(self):
        return self._size[1]

    def get_name(self):
        return self.name

    def measure_if_0(self):
        if self._size[0] == 0:
            self.get_frame()

    def get_frame(self, busy_wait=0):
        """Capture a frame.

        :param busy_wait: Seconds to wait when another caller owns the capture.
            The default 0 returns None immediately. The task executor waits
            briefly; one-off captures should wait longer.
        """
        if self.exit_event.is_set():
            return
        try:
            if busy_wait > 0:
                frame = self.do_get_frame_wait(busy_wait)
            else:
                frame = self.do_get_frame()
            if frame is not None:
                if frame.shape[0] <= 10 or frame.shape[1] <= 10:
                    return None
                self._size = (frame.shape[1], frame.shape[0])
                if frame.shape[2] == 4:
                    frame = frame[:, :, :3]
            return frame
        except CaptureBusyException:
            # Normal backpressure: another caller owns the capture request.
            # Report "no frame this round" and let callers retry on their own
            # schedule instead of raising a capture error.
            return None
        except Exception as e:
            raise CaptureException(str(e)) from e

    def __str__(self):
        # Use the last measured size: formatting for a log line must not capture a frame.
        return f'{self.get_name()}_{self._size[0]}x{self._size[1]}'

    def do_get_frame(self):
        pass

    def do_get_frame_wait(self, timeout):
        # Only capture methods that can report CaptureBusyException need to
        # override this.
        return self.do_get_frame()

    def draw_rectangle(self):
        pass

    def clickable(self):
        pass

    def connected(self):
        pass



class BaseWindowsCaptureMethod(BaseCaptureMethod):

    def __init__(self, hwnd_window):
        super().__init__()
        self._hwnd_window = hwnd_window

    @property
    def hwnd_window(self):
        return self._hwnd_window

    @hwnd_window.setter
    def hwnd_window(self, hwnd_window):
        self._hwnd_window = hwnd_window

    def get_frame(self, busy_wait=0):
        frame = super().get_frame(busy_wait)
        report = getattr(self._hwnd_window, 'report_frame_size', None)
        if frame is not None and report is not None:
            # Lets a --resize size be restored when the game changes its window size.
            report(frame.shape[1], frame.shape[0])
        return frame

    def connected(self):
        return self._hwnd_window is not None and self._hwnd_window.exists and self._hwnd_window.hwnd > 0

    def get_abs_cords(self, x, y):
        return self._hwnd_window.get_abs_cords(x, y)

    def clickable(self):
        return self._hwnd_window is not None and self._hwnd_window.visible
