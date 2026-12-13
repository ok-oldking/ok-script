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


def measure(models, frame, crops, region, repeats):
    native = models[0].text_detector._native_preprocess
    if not native or not models[0].text_recognizer._native_preprocess:
        raise RuntimeError("Install ok-script-native >= 0.4 in the OCR environment")

    def select(mode):
        # Sharing is fixed for the lifetime of an inference queue.
        model = models[int(mode in ("shared", "both"))]
        det, rec = model.text_detector, model.text_recognizer
        for predictor in (det, rec):
            predictor._native_preprocess = native if mode in ("fused", "both") else None
        return model

    def compare(name, fn, count, modes=("baseline", "both"), tensor=False):
        # Compare before timing. A recognizer can overwrite its previous batch.
        times = {key: [] for key in modes}
        for key in modes:
            result = fn(select(key))
            if key == "baseline":
                reference = result.copy() if tensor else result
            elif tensor:
                if not np.array_equal(reference, result):
                    raise AssertionError(f"{name} tensor changed in {key}")
            elif result != reference:
                raise AssertionError(f"{name} OCR result changed in {key}")
        for i in range(count):
            # Reverse each pair to balance transient load and warm-up.
            for key in (modes if i % 2 == 0 else modes[::-1]):
                model = select(key)
                start = perf_counter_ns()
                fn(model)
                times[key].append((perf_counter_ns() - start) / 1e6)
        print(json.dumps(dict(case=name, repeats=count, lines=None if tensor else len(reference[0]),
                              median_ms={k: round(float(np.median(v)), 4) for k, v in times.items()})),
              flush=True)

    compare("detector input", lambda m: m.text_detector._prepare_input(frame)[0], 60, tensor=True)
    compare("six line inputs", lambda m: m.text_recognizer._build_batch(crops, 320 / 48), 200, tensor=True)
    compare("six lines", lambda m: m.ocr(crops, det=False), repeats * 3,
            modes=("baseline", "fused", "shared", "both"))
    compare("region", lambda m: m.ocr(region), repeats * 4)
    compare("full", lambda m: m.ocr(frame), repeats)


def engines(npu):
    return [ONNXPaddleOcr(use_angle_cls=False, use_openvino=npu, use_npu=npu,
                          share_inputs=share) for share in (False, True)]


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
    cpu = engines(False)
    crops = []
    for box in sorted_boxes(cpu[0].text_detector(frame)):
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
        npu = engines(True)
        if not all(getattr(p, "is_npu", False) for m in npu for p in (m.text_detector, m.text_recognizer)):
            raise RuntimeError("OpenVINO fell back to CPU")
        print("OpenVINO NPU", frame.shape, flush=True)
        measure(npu, frame, crops, region, args.repeats)


if __name__ == "__main__":
    main()
