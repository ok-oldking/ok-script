"""Benchmark one WGC window without activating it or saving its contents."""
import argparse
import json
import statistics
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np
import win32gui

from benchmarks.wgc import enable_physical_pixels
from ok import _native
from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
from ok.feature.Box import Box
from ok.feature.Feature import Feature
from ok.feature.FeatureSet import FeatureSet, filter_and_sort_matches
from ok.util.color import calculate_color_percentage


def median_ms(fn, count=15):
    fn()
    samples = []
    for _ in range(count):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000)
    return round(statistics.median(samples), 3)


def benchmark(hwnd, count):
    enable_physical_pixels()
    if win32gui.IsIconic(hwnd):
        raise RuntimeError('Window is minimized')
    _, _, w, h = win32gui.GetClientRect(hwnd)
    if w < 640 or h < 360:
        raise ValueError('Use a client area of at least 640 x 360')
    target = SimpleNamespace(hwnd=hwnd, width=w, height=h, exists=True,
                             app_exit_event=threading.Event(), capture_target_signature=hwnd)
    capture = WindowsGraphicsCaptureMethod(target, backend='native')
    try:
        frame = capture.get_frame()
        if frame is None or frame.shape != (h, w, 3) or frame.std() < 1:
            raise RuntimeError('Invalid first frame')
        color = dict(b=(32, 180), g=(30, 150), r=(50, 240))
        region = Box(0, 0, 640, 360)
        fs = FeatureSet(False, '', 0, 0)
        fs.width, fs.height = w, h
        templates = []
        gray = cv2.cvtColor(frame[:360, :640], cv2.COLOR_BGR2GRAY)
        for i in range(8):
            # Pick a textured patch in each cell. Constant templates give
            # degenerate normalized correlations (every location ties).
            left, top = 48 + (i % 4) * 144, 48 + (i // 4) * 168
            choices = [(left + dx, top + dy) for dx in range(0, 96, 16) for dy in range(0, 96, 16)]
            x, y = max(choices, key=lambda p: gray[p[1]:p[1]+16, p[0]:p[0]+16].std())
            template = frame[y:y+16, x:x+16].copy()
            fs.feature_dict[str(i)] = Feature(template, x, y)
            if i < 4:
                templates.append((Box(x-40, y-40, 96, 96), template))
        names = list(fs.feature_dict)
        options = dict(box=region, limit=1, use_gray_scale=True)
        scores = cv2.matchTemplate(frame[:360, :640], templates[0][1], cv2.TM_CCOEFF_NORMED)
        threshold = float(np.percentile(scores, 96))
        def color_count():
            return calculate_color_percentage(frame, color)
        def suppress():
            return filter_and_sort_matches(scores, threshold, 16, 16)
        def serial():
            return [fs.find_one_feature(frame, name, **options) for name in names]
        def batch():
            return fs.find_feature(frame, names, **options)
        with patch.object(_native, 'count_color', None), patch.object(_native, 'filter_matches', None), \
                patch.object(_native, 'best_match', None):
            baseline = [median_ms(f) for f in (color_count, suppress, serial)]
            expected = color_count(), suppress()
        assert expected == (color_count(), suppress())
        assert len(batch()) == 8
        current = [median_ms(f) for f in (color_count, suppress, batch)]
        print(json.dumps(dict(size=[w, h], candidates=int(np.count_nonzero(scores >= threshold)),
                              operations=['color', 'suppression', 'eight_templates'],
                              original_ms=baseline, optimized_ms=current)), flush=True)

        def cpu():
            image = capture.get_frame()
            calculate_color_percentage(image, color)
            for box, template in templates:
                area = image[box.y:box.y+box.height, box.x:box.x+box.width]
                cv2.minMaxLoc(cv2.matchTemplate(area, template, cv2.TM_SQDIFF))

        def gpu():
            answer = capture.recognize_gpu(colors=[(Box(0, 0, w, h), color)], templates=templates)
            assert answer and len(answer[1]) == 4

        for fn in (cpu, gpu, gpu, cpu):
            for _ in range(12):
                fn()
            foreground = 0
            start = time.perf_counter()
            cpu_start = time.process_time()
            for _ in range(count):
                foreground += win32gui.GetForegroundWindow() == hwnd
                fn()
            cpu_ms = (time.process_time() - cpu_start) * 1000 / count
            elapsed = time.perf_counter() - start
            assert win32gui.GetClientRect(hwnd)[2:] == (w, h)
            print(json.dumps(dict(path=fn.__name__, frames=count, foreground=foreground,
                                  fps=round(count / elapsed, 2), cpu_ms=round(cpu_ms, 3),
                                  readback=capture.session.stats()['readback_bytes'])), flush=True)
    finally:
        capture.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('hwnd', type=lambda v: int(v, 0))
    parser.add_argument('--frames', type=int, default=240)
    args = parser.parse_args()
    if args.frames <= 0:
        parser.error('frames must be positive')
    benchmark(args.hwnd, args.frames)
