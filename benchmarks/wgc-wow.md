# World of Warcraft capture comparison

WoW ran in the background at 1280×720 on Windows build 26300, with the background
limit set to 160 FPS and reduced graphics quality. The benchmark measured WGC
delivery through `get_frame()` in Python 3.12. The GPU shader ran on the default
D3D11 hardware device. The game was not instrumented.

For each mode, the order was original, Python, native, native, Python, original.
Each process warmed up for 20 frames and measured 240. The original code came
from commit `4b34a3e`. The two updated implementations both request a zero
minimum update interval. The native session also uses two WGC pool buffers
and packs BGR on the GPU. The FP16 path includes HDR-to-SDR conversion.

| Mode | Implementation | FPS by run | Combined FPS | Mean of run p95s (ms) | Process CPU ms/frame |
| --- | --- | --- | ---: | ---: | ---: |
| SDR | Original Python | 55.40, 54.99 | 55.19 | 19.71 | 13.93 |
| SDR | Updated Python | 94.44, 101.04 | 97.63 | 12.98 | 11.30 |
| SDR | Native | 105.10, 99.02 | 101.97 | 12.57 | 3.42 |
| FP16 | Original Python | 26.00, 25.51 | 25.75 | 43.13 | 34.41 |
| FP16 | Updated Python | 26.54, 26.91 | 26.72 | 41.24 | 34.05 |
| FP16 | Native | 108.61, 105.56 | 107.06 | 12.52 | 3.58 |

Combined FPS divides 480 frames by total elapsed time across the two runs.
The sampled pixels changed on all 2,880 measured frames. No foreground frames,
blank frames, shape errors or overwritten retained frames were observed.

The SDR runs overlap in throughput after tuning the interval. The clearest
native advantage in SDR was 70% lower CPU time per frame. For FP16 the native
backend delivered 4.0 times the updated Python throughput with 89% less CPU
time per frame. Scene changes and scheduling can affect these numbers.
The measurements omit GPU cost, startup and impact on the game's frame rate.
The FP16 test does not establish whether Windows HDR or Auto HDR was active.

See [build and benchmark instructions](../native/README.md) and the
[benchmark script](wgc.py).
