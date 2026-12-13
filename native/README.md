# Native Windows Graphics Capture

Build the optional `ok-script-native` wheel separately from the Python framework.
The extension uses C++20, C++/WinRT, D3D11 and a Shader Model 5 compute shader.
The tested build uses MSVC 2022 x64, Windows SDK 10.0.26100.0 and Python 3.12.
From the repository root in PowerShell, install it into the environment that runs ok-script.

```powershell
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install ./native
& $py -m pytest tests/test_wgc_backends.py tests/test_windows_graphics_capture.py tests/test_windows_graphics_hdr.py
```

Existing `WGC` and `WGC_HDR` configurations work unchanged. Set `OK_WGC_BACKEND`
before starting the process to select the WGC implementation.

| Value | Behavior |
| --- | --- |
| `auto` (default) | Try the extension, then use Python if the module cannot load or native startup fails. |
| `python` | Use the ctypes implementation. |
| `native` | Require the extension for WGC. The application's normal fallback to other configured capture methods still applies. |

The framework owns window selection, busy handling, probe timeouts, cropping and
child-window composition. Each session drains frame events and only converts a
frame on request. Native callbacks run without Python. The GPU packs four BGR
pixels into three 32-bit words, applying the Python HDR transfer function for
FP16 input. Readback copies into an independently owned array before unmapping.
The client crop can be a strided view. On supported Windows versions both
implementations request a zero minimum update interval.

## Live benchmark

Use an existing, non-minimized window. Keep its size, foreground state and
rendering settings stable. No input is sent and no screenshots are saved.

```powershell
$window = (Get-Process -Name Wow).MainWindowHandle
& $py -m benchmarks.wgc $window --frames 240 --warmup 20
& $py -m benchmarks.wgc $window --frames 240 --warmup 20 --hdr
```

The default order is Python, native, native, Python. For the pre-refactor baseline,
copy `benchmarks/wgc.py` to the same relative path in a checkout of the old code
and pass `--backends baseline` there. Each line reports capture throughput,
get-frame latency, process CPU time across threads per frame and foreground count.
The change check samples every 32nd pixel in each direction. It estimates how
often the image changes and cannot measure the game's internal render rate.
CPU time excludes the game process and GPU work. The HDR option tests the
FP16 capture and tone-mapping path regardless of the display's HDR settings.
