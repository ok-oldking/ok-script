# Runtime architecture

`ok-script` has one framework-neutral runtime and optional UI adapters.

```
ok/core/          events, task discovery, startup, screenshots, downloads, translations
ok/task/          automation task and executor logic
ok/device/        capture and interaction logic
ok/ui/qt/         PySide6 desktop UI on the built-in widget kit (ok/ui/qt/kit)
ok/gui/           compatibility namespace for existing imports
```

Core modules publish through `ok.core.events.communicate`. An event signal has a
small `connect`, `disconnect`, and `emit` API without depending on a UI toolkit.
The Qt adapter installs a main-thread dispatcher so subscribers run on the UI
thread.

Imported plugin manifests may declare tasks and custom Qt tabs. The Qt adapter
owns page creation and disposal; the core loader and release downloader remain
independent of Qt. See [imported plugins](en/plugins.md) for the opt-in manager,
package format, and task-owned page factories.

## Operating systems

The core (tasks, features, config, executor, device manager, CLI, and MCP
server) imports on any OS. Windows-only code is kept at the edges:

| Layer | Shared | Windows back end |
| --- | --- | --- |
| OS detection | `ok/util/os_support.py`: `CURRENT_OS`, `IS_WINDOWS`, `PlatformNotSupportedError` | |
| Window lookup and geometry | `ok/util/window.py` pure helpers and fallbacks | `ok/util/win32_window.py` |
| Capture | ADB, nemu IPC, image (`ok/device/capture_methods`) | BitBlt, WGC, DXGI, HWND, browser window |
| Input | ADB, Pynput, browser, do-nothing (`ok/device/interaction_methods`) | PostMessage, Genshin, PyDirect |
| Process and instance lock | `ok/util/process.py` (`flock` off Windows) | named mutex, `os.startfile`, shortcuts |
| Notifications | providers, `TraySystemNotifier` | balloon notifier, QQ/WeChat automation |

Rules for platform code:

- Do not import Win32 modules (`win32*`, `pywintypes`, `ctypes.wintypes`,
  `pydirectinput`, `winreg`) at module level in shared modules. Gate them with
  `ok.util.os_support.IS_WINDOWS` or import them inside the function that uses
  them.
- Packages that collect back ends import Windows classes in an `if IS_WINDOWS:`
  block. Elsewhere they bind `unsupported_class` / `unsupported_function`
  stand-ins, so imports and `isinstance` checks keep working and use raises
  `PlatformNotSupportedError`.
- Off Windows, `DeviceManager` ignores the `windows` capture config with a
  warning; ADB and image targets keep working.
- To add an OS, add its back end next to the Windows one, select it in the same
  `IS_*` block, and extend `tests/test_os_support.py`, which imports the core
  with Win32 blocked.

Windows-only dependencies carry a `sys_platform == 'win32'` marker in
`pyproject.toml`.

## Install a mode

```bash
pip install ok-script                # headless core including MCP
pip install "ok-script[default]"     # headless runtime profile
pip install "ok-script[qt]"          # desktop UI
pip install "ok-script[adb]"         # ADB devices
pip install "ok-script[ocr]"         # ONNX OCR
```

OpenCV is not part of any profile. Users must choose the version and exactly one
suitable variant for their application: `opencv-python`,
`opencv-contrib-python`, `opencv-python-headless`, or
`opencv-contrib-python-headless`.

The optional-dependency profiles and local TOML dependency groups have identical
names and requirements. For headless repository development, install:

```bash
pip install --editable . --group default --group dev
```

Add the `qt`, `adb`, or `ocr` group for the use case being developed.

## Run a mode

```bash
ok run_task DailyTask --config src.config:config
ok gui --config src.config:config
ok mcp --config src.config:config
```

GUI startup takes over the registered console instance of the same project
working directory. The instance marker records its PID, creation time, mode,
and interpreter, allowing `pythonw.exe` GUI entry points to replace a development
`python.exe` process even when they use separate launcher scripts. Process
creation time protects against stale markers referring to reused PIDs.

New desktop imports should use `ok.ui.qt`. Existing `ok.gui` imports remain
available as a migration shim.

MCP is included as a required dependency. The localhost development server
provides skill discovery, task execution and reloading, status, cancellation,
screenshots, and runtime shutdown. Installing MCP does not start a server;
enable it explicitly through the CLI, application config, or GUI settings.
See [MCP task development](mcp.md) for the task contract and local artifacts.
