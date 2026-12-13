# Native capture and vision

Build the optional `ok-script-native` wheel separately from the Python framework.
The extension uses C++20, C++/WinRT, D3D11 and a Shader Model 5 compute shader.
The tested build uses MSVC 2022 x64, Windows SDK 10.0.26100.0 and Python 3.12.
From the repository root in PowerShell, install it into the environment that runs ok-script.

```powershell
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install ./native
& $py -m pytest tests/test_wgc_backends.py tests/test_windows_graphics_capture.py tests/test_windows_graphics_hdr.py
& $py -m pytest tests/test_native_vision.py tests/test_native_desktop.py tests/test_feature_batch.py tests/test_gpu_recognition.py
```

Existing `WGC` and `WGC_HDR` configurations work unchanged. Set `OK_WGC_BACKEND`
before starting the process to select the WGC implementation.

| Value | Behavior |
| --- | --- |
| `auto` (default) | Try the extension, then use Python if the module cannot load or native startup fails. |
| `python` | Use the ctypes implementation. |
| `native` | Require the extension for WGC. The application's normal fallback to other configured capture methods still applies. |

The framework owns window selection, busy handling, probe timeouts, crop
geometry and child-window composition. Each session drains frame events and
only converts a frame on request. Native callbacks run without Python. On
supported Windows versions both implementations request a zero minimum update
interval.

Starting with 0.1.1, standard window crops that exactly match the requested
client size use D3D11 `CopySubresourceRegion` before conversion. A private
texture and shader view are reused until the dimensions change. Custom browser
crops, ambiguous geometry and older wheels keep the Python crop. The shader
packs four BGR pixels into three 32-bit words and applies the Python HDR
transfer function for FP16 input.

Each converter keeps up to three output buffers. The NumPy array and its slices
keep the underlying buffer alive and prevent reuse until all references are
released. Retaining more frames allocates temporary buffers. A client crop
performed in Python can still be a strided view.

## Fused OCR preprocessing in 0.4.0

Install this wheel and the updated OnnxOCR in the same environment. The
extension adds `ocr_preprocess` to the existing module. The detector and
recognizer use it automatically for supported uint8 BGR images, including
views with padded rows. One pass performs bilinear resize, normalization,
channel separation and right padding directly into the float32 model input.
Older wheels and unsupported layouts use the OpenCV and NumPy implementation.

Both options below default to true for the updated OnnxOCR. Set
`native_preprocess` to false to compare the Python preprocessing path, or
`share_inputs` to false to compare the original inference API. Create a new
engine when changing the settings. `OK_NATIVE_DISABLE=1` disables the optional
kernel independently of inference and capture.

```python
config["ocr"]["default"] = {
    "lib": "onnxocr",
    "params": {"native_preprocess": True, "share_inputs": True},
}
```

The shared buffers are CPU tensors. WGC still downloads pixels and an
accelerator can transfer them to its own memory. OpenVINO copies completed
outputs so the queue can safely reuse requests.

## Region capture for OCR in 0.3.0

Use `fresh_region=True` to request just the pixels needed for a new OCR
reading. The flag is available on `ocr`, `wait_ocr` and `wait_click_ocr`.

```python
from ok.feature.Box import Box

area = Box(1300, 400, 320, 48)
labels = self.ocr(box=area, fresh_region=True)
```

Native single-window WGC and WGC_HDR crop the client texture before packing
and readback. A 320×48 region transfers 46,080 bytes. Rows are padded to a
multiple of four pixels on the GPU. Returned boxes use full client coordinates.
The OCR model still receives a CPU image and runs its normal detection and
recognition steps.

By default, OCR shares the task frame with other checks. Use the default
when several checks need the same instant. A fresh call waits for a new
capture and leaves the cached frame alone. An explicit `frame=` takes
precedence. The polling helpers skip their preliminary full capture when
using fresh regions. Older wheels, custom crops, composed windows and other
backends use a full capture and slice it. A timeout yields no result.

## Additional accelerators in 0.2.0

All entry points ship in the same extension. The framework detects each feature
individually so older wheels still work. Set `OK_NATIVE_DISABLE=1` before
startup to disable the additional CPU, DXGI and BitBlt accelerators. WGC
continues to use its separate `OK_WGC_BACKEND` setting.

- Color percentage uses inclusive BGR ranges. The native counter accepts
  interleaved byte images, including BGRA views and padded rows. The x64 path
  uses SSE2. Other layouts go through OpenCV.
- Native filtering preserves row-major tie order and rejects overlapping
  matches. `find_feature` with a list reuses preprocessing on identical search
  regions within a call. A pool of up to four workers runs independent OpenCV
  searches. Custom callbacks and screenshots retain sequential execution.
- BitBlt reuses a top-down DIB section per capture context. RenderFull keeps
  its existing PrintWindow implementation. Window BitBlt can yield a solid
  image on GPU-rendered windows. Use WGC for those targets.
- DXGI chooses the adapter for the requested monitor and downloads the
  requested rectangle. It captures visible desktop pixels, including any
  overlapping windows. A region spanning displays yields no frame. Rotated
  outputs and unsupported devices use the existing d3dshot path.

## Optional GPU recognition

Native WGC can evaluate several tests on one fresh frame. Only eight bytes
per query come back from the GPU. This leaves the task's cached frame
unchanged. Inside a task, this call checks a color range and searches for
a BGR template in the same area.

```python
from ok.feature.Box import Box

area = Box(30, 40, 160, 96)
orange = {'r': (180, 255), 'g': (70, 160), 'b': (0, 60)}
result = self.recognize_gpu(colors=[(area, orange)], templates=[(area, template)])
if result is not None:
    fractions, matches = result
    orange_fraction = fractions[0]
    best_box = matches[0]
```

Both lists preserve input order. Templates use the lowest sum of squared
BGR differences with row-major tie breaking. Every template yields one best
box. Its confidence is `1 - RMSE / 255`, with 1 for an exact match. Choose
thresholds for this metric independently of the correlation scores returned
by `find_feature`.

Use 1–128 queries. Each template must be a three-channel uint8 image at most
128×128 and fit inside its search box. The batch budget is 134,217,728 pixel
comparisons, counting each template pixel at each candidate location plus
each color test pixel. Reduce the search area or split larger batches.
Unsupported methods, child-window composition and custom browser crops raise
`NotImplementedError`. A busy request lock raises `CaptureBusyException`.
Timeout, exit or mismatched frame geometry can return `None`.

## Live benchmark

Use an existing, non-minimized window. Keep its size, foreground state and
rendering settings stable. No input is sent and no screenshots are saved.

```powershell
$window = (Get-Process -Name Wow).MainWindowHandle
& $py -m benchmarks.wgc $window --frames 240 --warmup 20
& $py -m benchmarks.wgc $window --frames 240 --warmup 20 --hdr
& $py -m benchmarks.wgc $window --backends native native-region native-region native --region 1300 400 320 48 --frames 200 --warmup 12
& $py -m benchmarks.vision $window --frames 240
```

To run the optional live buffer-lifetime test, set `OK_WGC_TEST_HWND` to the
numeric handle of an updating window at least 70 by 48 pixels in size, then
run `tests/test_wgc_backends.py` with pytest. The test writes sentinels into
local NumPy slices and verifies that subsequent captures leave them intact.
The same setting enables the SDR and HDR live recognition tests. Set
`OK_DESKTOP_TEST=1` to verify DXGI and both BitBlt paths against a temporary
non-activating color window on the desktop.

The default order is Python, native, native, Python. For the pre-refactor baseline,
copy `benchmarks/wgc.py` to the same relative path in a checkout of the old code
and pass `--backends baseline` there. Each line reports capture throughput,
get-frame latency, process CPU time across threads per frame and foreground count.
The script enables per-monitor DPI awareness before measuring the client in
physical pixels. For native wheels that expose statistics, `native_stats` also
reports output buffer allocations and shader view creations since startup
(including warm-up), plus bytes per readback including row padding.
The change check samples every 32nd pixel in each direction. It estimates how
often the image changes and cannot measure the game's internal render rate.
CPU time excludes the game process and GPU work. The HDR option tests the
FP16 capture and tone-mapping path regardless of the display's HDR settings.
