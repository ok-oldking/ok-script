"""Time PP-OCRv6 on one in-memory WGC frame. Never log text or save pixels."""
import argparse
import json
import threading
from time import perf_counter_ns
from types import SimpleNamespace

import numpy as np
import win32gui
from onnxocr.onnx_paddleocr import ONNXPaddleOcr
from onnxocr.predict_system import get_rotate_crop_image, sorted_boxes

from benchmarks.wgc import enable_physical_pixels
from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod


def capture_once(hwnd):
    enable_physical_pixels()
    rect = win32gui.GetClientRect(hwnd)
    w, h = rect[2:]
    if win32gui.IsIconic(hwnd) or not w or not h:
        raise RuntimeError("An updating, non-minimized window is required")
    window = SimpleNamespace(hwnd=hwnd, width=w, height=h, exists=True,
                             capture_target_signature=(hwnd, rect), app_exit_event=threading.Event())
    capture = WindowsGraphicsCaptureMethod(window, backend="native")
    try:
        frame = capture.get_frame()
        if frame is None or frame.shape != (h, w, 3) or frame.std() < 1:
            raise RuntimeError("Missing, resized or blank capture")
        return frame
    finally:
        capture.close()


def measure(model, frame, crops, region, repeats, short_model=None):
    def compare(name, functions, count):
        # Prewarm each mode and compare text without recording its contents.
        results = {key: fn() for key, fn in functions.items()}
        reference = next(iter(results.values()))
        matches = {key: sum(a == b for a, b in zip(reference, texts))
                   for key, texts in results.items()}
        times = {key: [] for key in functions}
        keys = list(functions)
        for i in range(count):
            for key in (keys if i % 2 == 0 else reversed(keys)):
                start = perf_counter_ns()
                functions[key]()
                times[key].append((perf_counter_ns() - start) / 1e6)
        print(json.dumps(dict(case=name, repeats=count, lines={k: len(v) for k, v in results.items()},
                              matching_text=matches,
                              median_ms={k: round(float(np.median(v)), 4) for k, v in times.items()})),
              flush=True)

    def recognize(engine, images):
        return [text for text, _ in engine.ocr(images, det=False)[0]]

    def detect(engine, image):
        return [text for _, (text, _) in engine.ocr(image)[0]]

    modes = {
        "sequential": lambda: [recognize(model, image)[0] for image in crops],
        "batch": lambda: recognize(model, crops),
    }
    if short_model:
        modes["short_batch"] = lambda: recognize(short_model, crops)
    compare("six known lines", modes, repeats * 3)
    compare("first line crop", {"detect": lambda: detect(model, crops[0]),
                                "direct": lambda: recognize(model, crops[0])}, repeats * 4)
    compare("region", {"detect": lambda: detect(model, region)}, repeats * 4)
    compare("full", {"detect": lambda: detect(model, frame)}, repeats)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("hwnd", type=lambda s: int(s, 0))
    parser.add_argument("--region", nargs=4, type=int, required=True, metavar=("X", "Y", "W", "H"))
    parser.add_argument("--npu", action="store_true", help="Also run OpenVINO on an Intel NPU")
    parser.add_argument("--repeats", type=int, default=6)
    args = parser.parse_args()
    frame = capture_once(args.hwnd)
    x, y, w, h = args.region
    if args.repeats < 1 or not (0 <= x < x+w <= frame.shape[1] and 0 <= y < y+h <= frame.shape[0]):
        parser.error("Use positive repeats and a region inside the window")
    region = frame[y:y+h, x:x+w]
    cpu = ONNXPaddleOcr(use_angle_cls=False, use_openvino=False, use_npu=False)
    crops = []
    for box in sorted_boxes(cpu.text_detector(frame)):
        crop = get_rotate_crop_image(frame, box)
        if 1.4 < crop.shape[1] / crop.shape[0] < 6.5:
            crops.append(crop)
        if len(crops) == 6:
            break
    if len(crops) != 6:
        raise RuntimeError("This benchmark needs six short text lines")
    print("ONNX Runtime CPU", frame.shape, flush=True)
    measure(cpu, frame, crops, region, args.repeats)
    if args.npu:
        options = dict(use_angle_cls=False, use_openvino=True, use_npu=True)
        npu = ONNXPaddleOcr(**options)
        short = ONNXPaddleOcr(npu_short_lines=True, **options)
        if not all(getattr(p, "is_npu", False) for m in (npu, short)
                   for p in (m.text_detector, m.text_recognizer)) or short.text_recognizer._short is None:
            raise RuntimeError("OpenVINO NPU or its short-line model is unavailable")
        print("OpenVINO NPU", frame.shape, flush=True)
        measure(npu, frame, crops, region, args.repeats, short)


if __name__ == "__main__":
    main()
