# World of Warcraft capture comparison

The benchmark measured `get_frame()` with a 1920×1080 WoW client on Windows
build 26300 using Python 3.12. The window stayed in the background throughout
the timed runs. The benchmark sent no input and did not instrument the game.

**DPI correction.** This replaces the earlier 1280×720 results. At 150% display
scaling the original script passed an incorrectly sized DPI context handle
and measured a crop. With per-monitor DPI awareness enabled, the WGC surface
was 1924×1127. The 1920×1080 crop starting at (2, 45) matched the client
origin and size measured independently with Win32 and DWM.

| Mode | Implementation | FPS by run | Combined FPS | Mean of run p95s (ms) | Process CPU ms/frame |
| --- | --- | --- | ---: | ---: | ---: |
| SDR | Original Python | 50.41, 55.09 | 52.65 | 27.28 | 9.57 |
| SDR | Updated Python | 114.78, 112.90 | 113.83 | 14.07 | 11.52 |
| SDR | Native 0.1.0 | 100.62, 107.86, 108.42, 110.37 | 106.69 | 14.58 | 3.06 |
| SDR | Native 0.1.1 | 117.20, 109.77, 110.17, 111.72 | 112.14 | 14.09 | 1.89 |
| FP16 | Original Python | 31.45, 25.55 | 28.19 | 40.35 | 30.92 |
| FP16 | Updated Python | 28.31, 26.33 | 27.28 | 42.51 | 32.81 |
| FP16 | Native 0.1.0 | 84.13, 81.10, 90.45, 86.51 | 85.41 | 16.91 | 3.92 |
| FP16 | Native 0.1.1 | 95.24, 79.76, 87.29, 78.44 | 84.67 | 17.32 | 2.28 |

The native comparison alternated 0.1.0 (A) and 0.1.1 (B) in ABBA and BAAB
order for each capture mode. Each process warmed up for 12 frames. Native
runs measured 240 frames each. The two Python implementations ran for 120
frames each before and in reverse order after the native runs. The original
Python code came from `4b34a3e`. Updated Python and both native builds request
a zero minimum WGC update interval. Combined FPS divides total frames by total
elapsed time per implementation and mode.

Across 4,800 measured frames, version 0.1.1 used 38% less process CPU time
per SDR frame and 42% less per FP16 frame than version 0.1.0. Combined SDR
throughput increased by 5.1% and FP16 throughput decreased by 0.9%. The run
ranges overlap in both modes. The most consistent change was the CPU saving.

Version 0.1.1 used three output buffer allocations and one shader view per run
including warm-up. Cropping before packing reduced GPU readback from 6,505,044
to 6,220,800 bytes per frame. Client pixels were contiguous in every updated
native run. The retained frame stayed unchanged during every run.

The benchmark includes a sparse pixel-change check and excludes startup, GPU
cost and game-process CPU time. Capture throughput can vary with the scene
and scheduling. It does not measure the game's own rendering rate. The FP16
path includes HDR-to-SDR conversion regardless of the display's HDR setting.

See [build and benchmark instructions](../native/README.md) and the
[benchmark script](wgc.py).

## Vision and recognition in 0.2.0

[The vision benchmark](vision.py) used a fresh 1920×1080 WoW frame for
the CPU comparison. The table reports median wall time over 15 repetitions
after warm-up. The reference uses OpenCV and NumPy with the native helpers
disabled. The template reference calls the eight searches sequentially.

| CPU operation | Reference (ms) | Optimized (ms) |
| --- | ---: | ---: |
| Full-frame color percentage | 1.546 | 0.232 |
| Suppression of 8,625 candidate positions | 3.296 | 0.667 |
| Eight 16×16 grayscale templates in one 640×360 area | 29.097 | 8.445 |

The live test used native SDR WGC on 960 new frames with WoW in the
background. Each frame included one full-client color check and four 16×16
templates, each in a 96×96 search region. The CPU path used the SIMD color
counter and OpenCV squared differences. The GPU path used the same color
and template inputs on the packed D3D11 buffer. Each run warmed up for 12
frames then measured 240 frames in CPU, GPU, GPU, CPU order.

| Recognition path | FPS by run | Combined FPS | Process CPU ms/frame | GPU readback bytes/frame |
| --- | --- | ---: | ---: | ---: |
| CPU after frame download | 117.48, 95.17 | 105.15 | 3.65 | 6,220,800 |
| GPU with result download | 121.85, 117.47 | 119.62 | 1.01 | 40 |

This workload used 72% less process CPU time with GPU recognition. Readback
counts exclude query uploads. The runs used different live game frames, so
scene changes can affect FPS. Deterministic shader tests compare the results
against exhaustive CPU calculations on identical input, including HDR,
non-aligned crops and tied template scores.

## Fresh OCR region, native 0.3.0

The WoW client ran in the background at 1920×1080. Each of four SDR runs
used a new session, 12 warm-up frames and 200 measured frames. Both paths
return the rectangle at (1300, 400) with a size of 320×48. The full path
downloads the client and takes a NumPy slice. The region path crops on the
GPU before packing. Times cover capture only.

```powershell
$py = ".\.venv\Scripts\python.exe"
$window = (Get-Process -Name Wow).MainWindowHandle
& $py -m benchmarks.wgc $window --backends native native-region native-region native --region 1300 400 320 48 --frames 200 --warmup 12
```

| Capture path | CPU ms/frame by run | Mean CPU ms/frame | Median wait ms by run | Readback bytes/frame |
| --- | --- | ---: | --- | ---: |
| Full client then slice | 1.953, 2.344 | 2.149 | 11.334, 6.345 | 6,220,800 |
| Client region only | 1.172, 0.547 | 0.860 | 7.002, 6.296 | 46,080 |

The region used 99.26% fewer readback bytes and about 60% less process CPU
time. The wait includes the next WGC arrival, so it varies with the game.
Both paths allocated three CPU buffers per session including warm-up.
Alternating different region sizes inside one session can recreate buffers.

In a separate live check, the two detected labels had identical text,
coordinates and confidence when the same region pixels went through
`ocr(fresh_region=True)` and the explicit full-frame path. The next capture
returned the full 1920×1080 image. The test saved no game pixels.

## Historical comparison of fused OCR and shared inputs, native 0.4.0

The baseline commits were `2db44ea` in ok-script and `a4000f9` in OnnxOCR.
The timing harness took one 1920×1080 SDR frame from the running WoW window
and reused the same pixels for every path. It alternated run order, warmed
each case, and compared tensors or OCR outputs before timing. The baseline
used the previous OpenCV/NumPy pipeline and original inference API with both
optimizations disabled. Separate engines kept each queue's sharing mode
fixed. Initialization and capture time were excluded.

| Backend and workload | Repeats per mode | Baseline median ms | Fused + shared median ms |
| --- | ---: | ---: | ---: |
| CPU, prepare detector input | 60 | 10.395 | 2.612 |
| CPU, prepare six text lines | 200 | 0.465 | 0.157 |
| CPU, recognize six text lines | 24 | 46.666 | 49.138 |
| CPU, OCR on 320×48, two labels | 32 | 43.691 | 42.502 |
| CPU, full OCR, 84 labels | 8 | 1,567.925 | 1,545.973 |
| NPU, prepare detector input on CPU | 60 | 12.452 | 3.206 |
| NPU, prepare six text lines on CPU | 200 | 0.951 | 0.423 |
| NPU, recognize six text lines | 24 | 64.605 | 65.204 |
| NPU, OCR on 320×48, two labels | 32 | 51.126 | 51.252 |
| NPU, full OCR, 79 labels | 8 | 1,038.831 | 1,019.640 |

For six-line recognition, enabling only the fused kernel measured 46.074 ms
on CPU and 64.897 ms on NPU. Enabling only shared inputs measured 46.718
and 65.317 ms. The largest gain was in detector preprocessing. Inference
dominates total time and this run showed no consistent latency win for
shared inputs alone. Timings vary with the game and background load.
Compare within each backend because the two backends can detect different
lines. Agreement with the prior implementation is a regression check,
not a measure of recognition accuracy on unlabeled WoW images.

In separate checks against the actual OnnxOCR baseline source, ONNX Runtime
CPU, OpenVINO CPU and Intel NPU each matched the old text, boxes and scores
on their respective WoW frames. All three read 60/60 labeled synthetic
lines correctly after Unicode normalization and removing whitespace.

## Python OCR and native capture 0.5.0

The comparison used OnnxOCR `f41ba02` and the 0.4.0 extension as the old
path. Both engines processed the same 1920×1080 WoW frame, switching order
each iteration. The Python path uses OpenCV lookup tables and decodes
compatible OpenVINO outputs while the inference queue still owns them.
Timings exclude capture, model initialization and warm-up.

| Workload | Runs per path | Previous median ms | Python median ms |
| --- | ---: | ---: | ---: |
| CPU, prepare detector input | 50 | 3.313 | 2.900 |
| CPU, recognize six crops | 16 | 63.559 | 63.592 |
| CPU, 320×48 region with detection | 14 | 25.152 | 26.077 |
| CPU, full screen, 65 labels | 5 | 858.016 | 842.925 |
| NPU, recognize six crops | 16 | 49.258 | 23.267 |
| NPU, 320×48 region with detection | 14 | 36.613 | 28.265 |
| NPU, full screen, 68 labels | 5 | 784.940 | 331.024 |

Both default backends matched their previous results exactly, including
coordinates and scores. Both recognized all 60 labeled synthetic lines.
CPU differences were small relative to the variation between runs. The main
NPU gain came from eliminating large recognition output copies and joins.
The separate opt-in 320-pixel NPU model changed 13 of 70 crop readings
compared with the standard model. These crops have no ground truth.

On a second frame, six known lines took 90.74 ms sequentially and 56.43 ms
batched on CPU. On NPU the same calls took 17.22 and 16.84 ms. Batching
preserved all six strings on each backend. For the first line, skipping
detection reduced CPU time from 20.72 to 16.33 ms and NPU time from 22.78
to 2.72 ms. Each backend returned the same string with and without detection.

The current benchmark compares sequential and batched recognition, direct
reading and detection on one crop, and region and full OCR on one frame.
Omit `--npu` for CPU-only benchmarking. Pick a region inside the target
window and a scene with at least six short text lines.

```powershell
$py = ".\.venv\Scripts\python.exe"
$window = (Get-Process -Name Wow).MainWindowHandle
& $py -m benchmarks.ocr $window --region 1300 400 320 48 --repeats 8 --npu
```

For the sibling checkouts used here, the OnnxOCR environment contains the
inference runtimes and only the framework environment needs the capture wheel.
The following runs with OnnxOCR's NumPy and OpenCV and adds the framework's
Windows dependencies for this process only.

```powershell
Push-Location ..\OnnxOCR
try {
    $py = ".\.venv\Scripts\python.exe"
    $window = (Get-Process -Name Wow).MainWindowHandle
    @'
import pathlib, site, sys
root = pathlib.Path("../ok-script").resolve()
sys.path.insert(0, str(root))
site.addsitedir(str(root / ".venv/Lib/site-packages"))
from benchmarks.ocr import main
main()
'@ | & $py -u - $window --region 1300 400 320 48 --repeats 8 --npu
} finally {
    Pop-Location
}
```

## Native WGC readback and recovery in 0.5.1

On a 1920×1080 background WoW window, four SDR sessions ran in 0.5.0,
0.5.1, 0.5.1, 0.5.0 order. Each process warmed up for 10 frames and
measured 120. The game scene changed during the runs. The FPS ranges
overlap, so these short checks cannot establish a throughput gain.

| Version | FPS by run | Combined FPS | Process CPU ms/frame by run |
| --- | --- | ---: | --- |
| 0.5.0 | 88.09, 68.44 | 77.03 | 1.953, 1.432 |
| 0.5.1 | 86.27, 77.80 | 81.82 | 1.432, 1.042 |

The linked project's interpreter then loaded the shared 0.5.1 build.
In 120 iterations, each cancelled full capture was followed by a successful
63×45 region request. Median cancellation time was 0.019 ms. Another
240 full frames completed on the same session. The session reported zero
slow readbacks and zero readback timeouts. Separate FP16 checks also
completed 100 full and 100 region captures without a readback timeout.

A separate temporary build simulated a busy staging buffer by returning
`DXGI_ERROR_WAS_STILL_DRAWING` and leaving the wait event unsignalled.
The frame call returned no frame after about 262 ms, including frame arrival.
Simulating `DXGI_ERROR_DEVICE_REMOVED` also retired the session. In both
cases the connection check reopened capture after the retry delay and the
next request returned a valid frame. Repeating the busy test for GPU
recognition and a region raised the delay from 0.5 to 1 second. Successful
capture reset the backoff. These checks exercise capture recovery without
inducing a real driver fault or establishing the cause of a game freeze.

## Windows ML on WoW

One 1920×1080 WGC frame, PP-OCRv6 small, Intel Core Ultra 9 386H,
Intel AI Boost NPU and RTX 5090 Laptop GPU. Each backend ran in a
separate process. Calls ran one at a time, rotating the starting backend
each round. Medians in milliseconds exclude capture, process communication,
model initialization and a warm-up for each case.

| Backend | One line (24) | Six lines (18) | 320×48 region (18) | Full frame (6) | Full labels |
| --- | ---: | ---: | ---: | ---: | ---: |
| OpenVINO NPU | 5.63 | 35.71 | 58.48 | 443.82 | 68 |
| Windows ML OpenVINO NPU | 6.70 | 40.52 | 61.80 | 624.74 | 68 |
| Windows ML DirectML GPU | 7.39 | 53.16 | 54.77 | 649.43 | 68 |
| OpenVINO CPU | 11.76 | 52.61 | 36.42 | 825.89 | 63 |
| Windows ML CPU | 14.43 | 58.06 | 40.58 | 938.82 | 63 |
| ONNX Runtime CPU | 16.05 | 62.01 | 43.33 | 1012.04 | 63 |

Line cases skip detection. The region at (740, 0) included three returned
labels. Both accelerators used a 960×960 detector and a 960×48 recognizer
with batch size one. CPU paths used dynamic shapes and batches of up to six.
These are pipeline comparisons. Device type, model shape, runtime version
and amount of detected text can all affect the numbers.

On the same 69 crops from the ONNX Runtime CPU detector, both Windows ML
accelerators agreed with direct OpenVINO NPU on 69 strings. All CPU paths
agreed with each other and matched the NPU on 55 strings. Including detection,
each Windows ML accelerator shared 67 of 68 returned strings with direct
OpenVINO NPU, counting duplicate occurrences without requiring the same order
or coordinates. The frame has no ground truth.

The machine ran OpenVINO 2026.4.1, ONNX Runtime 1.24.4 and Windows ML
1.25.2. Windows ML assigned all 242 detector and 286 recognizer nodes to
the requested accelerator. The catalog could not prepare the Intel provider
on this machine. The benchmark used the registered Windows workload package
1.8.95.0 via its installed plugin path. Use an installed, trusted provider
only. Omit `--plugin` when the catalog already reports the provider ready.

### Reproduce with the sibling checkouts

Use the OnnxOCR checkout with `onnx_session_factory`, its existing Python 3.12
environment, and the ok-script capture wheel as above. Install the matching
[Windows App SDK runtime](https://learn.microsoft.com/en-us/windows/ai/new-windows-ml/distributing-your-app).
For this experiment the Windows ML packages live in an isolated directory
because the two ONNX Runtime wheels share a module name. Install once into
an empty directory. The existing environment supplies NumPy and the ordinary
ONNX Runtime dependencies.

```powershell
Push-Location ..\OnnxOCR
try {
    $py = ".\.venv\Scripts\python.exe"
    $sdk = ".\.venv\winml-sdk"
    if (-not (Test-Path $sdk)) {
        & $py -m pip install --target $sdk --only-binary=:all: --no-deps `
            wasdk-Microsoft.Windows.AI.MachineLearning==2.3.0 `
            wasdk-Microsoft.Windows.ApplicationModel.DynamicDependency.Bootstrap==2.3.0 `
            onnxruntime-windowsml==1.25.2.202605110140 winrt-runtime==3.2.1 `
            winrt-Windows.Foundation==3.2.1 winrt-Windows.Foundation.Collections==3.2.1 `
            winrt-Windows.ApplicationModel==3.2.1 typing_extensions
    }
    $window = (Get-Process -Name Wow).MainWindowHandle
    $package = Get-AppxPackage WindowsWorkload.EP.Intel.OpenVINO.Framework.1.8
    $plugin = Join-Path $package.InstallLocation "ExecutionProvider\onnxruntime_providers_openvino_plugin.dll"
    $previous = $env:PYTHONPATH
    try {
        $env:PYTHONPATH = (Resolve-Path ..\ok-script).Path
        & $py -u -m benchmarks.ocr_windows_ml $window --winml $sdk --gpu 0 `
            --capture-site ..\ok-script\.venv\Lib\site-packages --plugin $plugin --repeats 6
    } finally {
        $env:PYTHONPATH = $previous
    }
} finally {
    Pop-Location
}
```
