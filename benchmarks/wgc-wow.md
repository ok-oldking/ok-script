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
