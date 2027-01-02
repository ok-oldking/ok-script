# Native capture and vision

## Linked projects

Projects that link their `ok` folder to this checkout automatically share a
local build. Editable installations use the same lookup. From the framework
root, build once for each Windows CPython minor version and architecture
you use. The tested environment has MSVC 2022 x64, Windows SDK 10.0.26100.0
and Python 3.12.

```powershell
.\.venv\Scripts\python.exe native\build_local.py
```

The script builds a wheel, checks its extension in a separate process and
places only the matching binary in `ok/_bin/`. Pass `--no-build-isolation`
to use an existing environment with setuptools and pybind11. After a C++
change, close processes using the binary, rebuild and restart the apps.
Changing Python source alone requires no rebuild. A new checkout needs its
own build because Git and framework distributions exclude `ok/_bin/`.

From a linked project's root, check which module the framework selected.

```powershell
.\.venv\Scripts\python.exe -c "from ok import _native; print(getattr(_native.native, '__file__', 'Python fallback'))"
```

On first load the framework looks for the interpreter's exact tagged file,
such as `ok/_bin/ok_script_native.cp312-win_amd64.pyd`, then tries the
installed wheel. If both are unavailable the default backend uses Python.
The process reuses an already imported `ok_script_native` module to avoid
loading two copies. To check the active WGC session inside a running task,
inspect `type(self.executor.method.session)`. Native WGC reports
`ok_script_native.WGCSession`. This selection preserves the project's
choice of capture method.

## Installed projects

Starting with the 3.0.27b3 beta, the Windows x64 CPython 3.11 through 3.14
wheels include the capture and vision extension. A normal install selects
the matching wheel. No compiler or separate native download is needed.

```powershell
.\.venv\Scripts\python.exe -m pip install "ok-script[default]==3.0.27b3"
.\.venv\Scripts\python.exe -c "from ok import _native; print(_native.native.__file__)"
```

The portable wheel keeps the Python fallback. The standalone native build
is still available for development. From the framework source directory,
these commands install and test it in the framework environment.

```powershell
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install ./native
& $py -m pytest tests/test_wgc_backends.py tests/test_windows_graphics_capture.py tests/test_windows_graphics_hdr.py
& $py -m pytest tests/test_native_vision.py tests/test_native_desktop.py tests/test_feature_batch.py tests/test_gpu_recognition.py
```

## GitHub Actions builds

The release workflow runs when a `v*` version tag is pushed.
Windows jobs set `OK_SCRIPT_BUILD_NATIVE=1` for `python -m build --wheel`.
They compile the extension from source into `ok/_bin/` inside each platform
wheel. Git and source archives exclude locally compiled binaries. Ubuntu
builds the portable wheel and source archive. Each job installs its wheel
and checks it outside the checkout's import path. The publish job requires
all six files and uploads them to the existing `ok-script` project. Run live WGC tests on a Windows desktop with a GPU.

## Capture selection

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

## Native frame timestamps

After requesting a frame, call `session.wait_with_timestamp(timeout)` **instead
of** `session.wait(timeout)` to consume the result and its WGC
`SystemRelativeTime` together. The second value is an integer in 100 ns ticks
on the system performance counter timeline, not Unix time. Only full or region
images carry timestamps. GPU recognition results, `None` and the resize sentinel
`[]` return `None` for the timestamp. If metadata is unavailable, the image is
still returned with a `None` timestamp. Older native builds only provide `wait()`.

In Python, check `WindowsGraphicsCaptureMethod.supports_native_timestamps()`
and set `capture.on_frame_timestamp` to a callable taking `(image, ticks)`.
It runs synchronously on the final client image or region before return.
Keep it short. Callback exceptions are logged and the image is still returned.
Without a callback the capture method continues to use `wait()`.

## GPU stalls and recovery in 0.5.1

The native session queues a copy into a private texture and returns the
Windows capture frame before packing pixels or running recognition. Full
frames, regions and GPU recognition results use
[nonblocking D3D11 maps](https://learn.microsoft.com/en-us/windows/win32/api/d3d11/ne-d3d11-d3d11_map_flag).
When the staging buffer is busy, a
[DXGI completion event](https://learn.microsoft.com/en-us/windows/win32/api/dxgi1_2/nf-dxgi1_2-idxgidevice2-enqueuesetevent)
lets the callback sleep and check for cancellation every 5 ms. Cancelling invalidates the
request so that a late result cannot replace a newer one.

The 250 ms deadline applies to staging readback. It excludes waiting for
a new capture frame, shader compilation and time inside driver calls that
Windows cannot interrupt. It cannot prevent a game or driver hang.

- Readbacks taking at least 50 ms increment `slow_readbacks`. The wrapper
  logs a warning at most once every five seconds per capture method.
- A readback timeout increments `readback_timeouts`. The failed session
  reports the error and the device removal HRESULT when available. The
  framework logs the reason and returns no frame for that request.
- A later request creates a fresh session after a 0.5 second delay.
  Consecutive failures double the delay up to five seconds. A successful
  frame resets the backoff. A normal cancellation leaves the session usable.

Both counters are per session and available via `session.stats()`.

## Reading fixed text regions with OnnxOCR

Version 0.5.0 keeps capture and vision in the native wheel. OnnxOCR handles
preprocessing in Python using OpenCV and NumPy, independently of this wheel.
For tightly cropped, horizontal, single-line labels, pass `det=False` to
`ocr`, `wait_ocr` or `wait_click_ocr`. Returned boxes cover the supplied
regions. Keep detection enabled when you need to locate text within a panel.

```python
from ok.feature.Box import Box

timer = Box(50, 60, 90, 24)
counter = Box(200, 60, 120, 24)
reading = self.ocr(box=timer, det=False, fresh_region=True)
timer_text, counter_text = self.ocr_batch([timer, counter], threshold=0.8)
```

`ocr_batch` reads all regions from one cached or supplied frame. It returns
one Box or None per input, in order. Each region must contain a single line.
The OnnxOCR option `npu_short_lines` is off by default because different
padding can change predictions. Enable it in the library's `params` only
after checking your labels with OpenVINO on an Intel NPU.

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
