"""Compare PP-OCRv6 backends on one WGC frame, without saving pixels or text."""

import argparse
import atexit
from collections import Counter
from contextlib import ExitStack
import json
import logging
import multiprocessing as mp
from pathlib import Path
import site
from statistics import median
import sys
from time import perf_counter


def windows_factory(mode, args):
    # The Windows ML wheel and ordinary ORT both import as onnxruntime.
    sys.path.insert(0, str(args.winml))
    from winui3.microsoft.windows.applicationmodel.dynamicdependency import bootstrap
    atexit.register(bootstrap.initialize())
    import onnxruntime as ort
    import winui3.microsoft.windows.ai.machinelearning as ml

    if not Path(ort.__file__).is_relative_to(args.winml):
        raise RuntimeError("Expected the isolated onnxruntime-windowsml installation")
    if mode == "win-npu":
        name = "OpenVINOExecutionProvider"
        path = args.plugin
        if not path:
            catalog = ml.ExecutionProviderCatalog.get_default()
            ep = next(p for p in catalog.find_all_providers() if p.name == name)
            if ep.ready_state != ml.ExecutionProviderReadyState.READY:
                raise RuntimeError("Supply --plugin with the installed Windows ML OpenVINO provider")
            path = ep.library_path
        ort.register_execution_provider_library(name, str(path))
        device = next(d for d in ort.get_ep_devices() if d.ep_name == name
                      and d.device.type == ort.OrtHardwareDeviceType.NPU)
    elif mode == "win-gpu":
        name = "DmlExecutionProvider"
        device = next(d for d in ort.get_ep_devices() if d.ep_name == name
                      and d.device.metadata.get("DxgiAdapterNumber") == str(args.gpu))
    else:
        name = "CPUExecutionProvider"
        device = next(d for d in ort.get_ep_devices() if d.ep_name == name)
    print(mode, ort.__version__, device.device.metadata.get("Description"), flush=True)

    def create(model, options):
        options.add_session_config_entry("session.record_ep_graph_assignment_info", "1")
        if mode != "win-cpu":
            # Match the OpenVINO NPU static inputs, including the full line width.
            dims = {"det": (1, 960, 960), "rec": (1, 960)}[Path(model).stem]
            for i, size in enumerate(dims):
                options.add_free_dimension_override_by_name(f"DynamicDimension.{i}", size)
            options.enable_mem_pattern = False
            if mode == "win-npu":
                options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
            options.add_provider_for_devices([device], {})
            session = ort.InferenceSession(str(model), sess_options=options)
            expected = (1, 3, 960, 960) if len(dims) == 3 else (1, 3, 48, 960)
            if tuple(session.get_inputs()[0].shape) != expected:
                raise RuntimeError("Static input override failed")
        else:
            session = ort.InferenceSession(str(model), sess_options=options, providers=[name])
        counts = Counter()
        for part in session.get_provider_graph_assignment_info():
            counts[part.ep_name] += len(part.get_nodes())
        print(mode, Path(model).stem, dict(counts), flush=True)
        if not counts[name] or set(counts) != {name}:
            raise RuntimeError(f"Unexpected graph placement for {mode}")
        return session

    return create


def worker(pipe, mode, args, frame, crops, region):
    logging.disable(logging.INFO)
    factory = windows_factory(mode, args) if mode.startswith("win-") else None
    from onnxocr.onnx_paddleocr import ONNXPaddleOcr
    model = ONNXPaddleOcr(use_angle_cls=False, use_openvino=mode.startswith("ov-"),
                          use_npu=mode == "ov-npu", onnx_session_factory=factory)
    if mode.startswith("ov-"):
        target = mode.split("-")[1].upper()
        for predictor in (model.text_detector, model.text_recognizer):
            devices = predictor.session.get_property("EXECUTION_DEVICES")
            if isinstance(devices, str):
                devices = devices.split(",")
            if not devices or any(d.split(".")[0] != target for d in devices):
                raise RuntimeError(f"Unexpected OpenVINO devices {devices}")
    cases = {"line": (crops[0], False), "six": (crops[:6], False),
             "region": (region, True), "full": (frame, True), "all": (crops, False)}
    with pipe:
        pipe.send(True)
        while (key := pipe.recv()) is not None:
            image, detect = cases[key]
            start = perf_counter()
            result = model.ocr(image, det=detect)[0]
            ms = (perf_counter() - start) * 1000
            texts = [v[1][0] if detect else v[0] for v in result]
            pipe.send((ms, texts))


def stop(process, pipe):
    if process.is_alive():
        try:
            pipe.send(None)
        except OSError:
            pass
    pipe.close()
    process.join(10)
    if process.is_alive():
        process.terminate()
        process.join()


def request(pipe, key):
    pipe.send(key)
    if not pipe.poll(120):
        raise TimeoutError(key)
    return pipe.recv()


def compare(pipes, repeats):
    for key, count in (("line", repeats * 4), ("six", repeats * 3),
                       ("region", repeats * 3), ("full", repeats), ("all", 0)):
        warm = {name: request(pipe, key)[1] for name, pipe in pipes.items()}
        times = {name: [] for name in pipes}
        order = list(pipes)
        for i in range(count):
            for name in order:
                ms, _ = request(pipes[name], key)
                times[name].append(ms)
            order = order[1:] + order[:1]
        for name, texts in warm.items():
            row = dict(case=key, backend=name, count=len(texts), repeats=count)
            if count:
                row["median_ms"] = round(median(times[name]), 3)
            for ref in ("ov-npu", "ov-cpu"):
                if key in ("region", "full"):
                    # Count duplicate labels once per occurrence, independent of detection order.
                    matches = sum((Counter(texts) & Counter(warm[ref])).values())
                else:
                    matches = sum(a == b for a, b in zip(texts, warm[ref], strict=True))
                row[ref] = matches
            print(json.dumps(row), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("hwnd", type=int)
    parser.add_argument("--winml", type=Path, required=True)
    parser.add_argument("--plugin", type=Path)
    parser.add_argument("--capture-site", type=Path)
    parser.add_argument("--gpu", type=int, default=0)
    parser.add_argument("--repeats", type=int, default=6)
    args = parser.parse_args()
    args.winml = args.winml.resolve()
    if args.repeats < 1:
        parser.error("Expected positive repeats")
    if args.capture_site:
        site.addsitedir(str(args.capture_site.resolve()))
    from benchmarks.ocr import ONNXPaddleOcr, capture_once, get_rotate_crop_image, sorted_boxes
    frame = capture_once(args.hwnd)
    cpu = ONNXPaddleOcr(use_angle_cls=False, use_openvino=False, use_npu=False)
    boxes = sorted_boxes(cpu.text_detector(frame))
    crops = [get_rotate_crop_image(frame, b) for b in boxes]
    short = [i for i, c in enumerate(crops) if 1.4 < c.shape[1] / c.shape[0] < 6.5][:6]
    if len(short) < 6 or frame.shape[0] < 48 or frame.shape[1] < 320:
        raise RuntimeError("Need a frame with at least six short labels and a 320x48 region")
    cx, cy = boxes[short[0]].mean(axis=0)
    x = max(0, min(int(cx) - 160, frame.shape[1] - 320))
    y = max(0, min(int(cy) - 24, frame.shape[0] - 48))
    region = frame[y:y+48, x:x+320]
    crops = [crops[i] for i in short] + [c for i, c in enumerate(crops) if i not in short]
    print(frame.shape, len(crops), "crops", "region", x, y, flush=True)
    ctx = mp.get_context("spawn")
    with ExitStack() as stack:
        pipes = {}
        for mode in ("ov-npu", "ov-cpu", "ort-cpu", "win-cpu", "win-npu", "win-gpu"):
            parent, child = ctx.Pipe()
            proc = ctx.Process(target=worker, args=(child, mode, args, frame, crops, region))
            proc.start()
            child.close()
            stack.callback(stop, proc, parent)
            if not parent.poll(180) or not parent.recv():
                raise RuntimeError(f"Failed to initialize {mode}")
            pipes[mode] = parent
        compare(pipes, args.repeats)


if __name__ == "__main__":
    main()
