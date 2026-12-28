"""Time WGC on an existing window, without activating it or saving pixels."""
import argparse
import ctypes
import json
import threading
import time
from types import SimpleNamespace

import numpy as np
import win32gui

from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
from ok.device.capture_methods.windows_graphics_hdr import WindowsGraphicsCaptureHDRMethod
from ok.feature.Box import Box


def enable_physical_pixels():
    # DPI_AWARENESS_CONTEXT is a pointer-sized pseudo-handle. Passing -4 as
    # a default ctypes int can silently leave 64-bit callers DPI virtualized.
    set_context = ctypes.WinDLL('user32', use_last_error=True).SetThreadDpiAwarenessContext
    set_context.argtypes = [ctypes.c_void_p]
    set_context.restype = ctypes.c_void_p
    if not set_context(-4):
        raise ctypes.WinError(ctypes.get_last_error())


def measure(hwnd, backend, hdr, count, warmup, region=None):
    if not win32gui.IsWindow(hwnd) or win32gui.IsIconic(hwnd):
        raise RuntimeError("Window missing or minimized")
    rect = win32gui.GetClientRect(hwnd)
    width, height = rect[2:]
    if region:
        x, y, rw, rh = region
        if not (0 <= x < x + rw <= width and 0 <= y < y + rh <= height):
            raise ValueError("Region must fit inside the client area")
        box = Box(*region)
    else:
        rw, rh = width, height
    window = SimpleNamespace(hwnd=hwnd, width=width, height=height, exists=True,
                             capture_target_signature=(hwnd, rect), app_exit_event=threading.Event())
    capture_type = WindowsGraphicsCaptureHDRMethod if hdr else WindowsGraphicsCaptureMethod
    implementation = 'native' if backend == 'native-region' else backend
    capture = capture_type(window, **({} if backend == 'baseline' else {'backend': implementation}))
    samples = []
    foreground = 0
    changes = 0
    try:
        def read():
            if backend == 'native-region':
                frame = capture.get_region(box, (width, height))
            else:
                frame = capture.get_frame()
                if region and frame is not None:
                    frame = frame[y:y+rh, x:x+rw]
            if not isinstance(frame, np.ndarray) or frame.shape != (rh, rw, 3) or frame.dtype != np.uint8:
                raise RuntimeError(f"Invalid frame {getattr(frame, 'shape', None)}, expected {rw}x{rh}")
            return frame

        for _ in range(warmup):
            first = read()
        reference = first.copy()
        previous = first[::32, ::32].copy()
        cpu = time.process_time()
        start = time.perf_counter()
        for _ in range(count):
            foreground += win32gui.GetForegroundWindow() == hwnd
            before = time.perf_counter()
            last = read()
            samples.append((time.perf_counter() - before) * 1000)
            sample = last[::32, ::32]
            changes += int(not np.array_equal(sample, previous))
            previous = sample.copy()
        elapsed = time.perf_counter() - start
        cpu_ms = (time.process_time() - cpu) * 1000 / count
        if not np.array_equal(reference, first) or last.std() < 1 or win32gui.GetClientRect(hwnd) != rect:
            raise RuntimeError("Frame overwritten, blank, or target resized")
        stats = getattr(capture.session, 'stats', None) if implementation == 'native' else None
        print(json.dumps(dict(backend=backend, hdr=hdr, size=[width, height], region=region, frames=count,
                              contiguous=bool(last.flags.c_contiguous), native_stats=stats() if stats else None,
                              foreground=foreground, fps=round(count / elapsed, 2),
                              p50_ms=round(float(np.median(samples)), 3),
                              p95_ms=round(float(np.percentile(samples, 95)), 3),
                              cpu_ms_per_frame=round(cpu_ms, 3),
                              changed_samples=changes,
                              bgr_mean=last.mean(axis=(0, 1)).round(1).tolist())), flush=True)
    finally:
        capture.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('hwnd', type=lambda s: int(s, 0))
    parser.add_argument('--backends', nargs='+', choices=['baseline', 'python', 'native', 'native-region'],
                        default=['python', 'native', 'native', 'python'])
    parser.add_argument('--region', nargs=4, type=int, metavar=('X', 'Y', 'WIDTH', 'HEIGHT'))
    parser.add_argument('--frames', type=int, default=120)
    parser.add_argument('--warmup', type=int, default=12)
    parser.add_argument('--hdr', action='store_true')
    args = parser.parse_args()
    if args.frames < 1 or args.warmup < 1:
        parser.error("frames and warmup must be positive")
    if 'native-region' in args.backends and not args.region:
        parser.error("native-region requires --region X Y WIDTH HEIGHT")
    if 'baseline' in args.backends and hasattr(WindowsGraphicsCaptureMethod, '_open_session'):
        parser.error("Run baseline in a checkout of the original implementation")
    enable_physical_pixels()
    for name in args.backends:
        measure(args.hwnd, name, args.hdr, args.frames, args.warmup, args.region)
