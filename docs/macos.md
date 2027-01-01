# macOS window automation

Use native arm64 Python 3.12 on Apple Silicon with macOS 13 or newer.
The `qt` extra needs macOS 14 or newer because of its published wheels.
From a checkout, build a local package in an isolated environment.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
OK_SCRIPT_BUILD_VERSION=0.0.0+local python -m pip install '.[default,macos,qt]' opencv-python pytest
```

Omit `qt` for headless use. Install only one OpenCV distribution.
The foreground backend works independently of the optional Swift app.

## Foreground setup

Add these entries to the consuming application's config, replacing the example bundle ID.

```python
config["macos"] = {"bundle_identifiers": ["org.example.app"], "minimum_width": 100}
config["macos_capture_area"] = "window"
```

The default `content` mode requires one matching standard Accessibility window
and a verifiable title bar. Use `window` for the entire frame including chrome.
Use `fullscreen` only for AX fullscreen clients whose capture surface includes
a retracted title bar. This mode requires a unique full-width, same-process
bar touching the top edge from above and complete screen geometry. It offsets
the capture source only, rejects clipped samples, and keeps the foreground gate.
Coordinates are frame pixels. The provider maps them to global logical points.

Start the target yourself and leave it visible. In the connection menu choose
ScreenCaptureKit and switch back to the target before running a task. For
ambiguous matches, inspect `manager.discover_macos_windows().candidates` locally
and use `manager.prepare_macos_capture(manual_window_id=...)` with the chosen ID.
Preparation waits for a fresh frame and leaves input disarmed. Focus loss or
a changed binding requires explicit restart.

Check `manager.macos_permission_status()` before starting. Only the user should
grant Screen Recording and Accessibility to the actual launching application
in System Settings → Privacy & Security. Recheck from that same environment.
An SSH process may have different permissions from a desktop terminal.

## Optional native Child Session

Requires macOS 15+, the Swift toolchain, and an existing second signed-in Aqua
session. The user manages both logins and grants permissions to the helper.
Build separately with `bash macos_child_agent/build.sh`. The default signature
is ad hoc. Set `OK_CODESIGN_IDENTITY` for an existing signing identity.

In the second session launch the following executable with a new, short socket
path in an existing restricted directory accessible to both users. Substitute
the host user's numeric UID for 501.

```sh
macos_child_agent/build/OKChildAgent.app/Contents/MacOS/OKChildAgent /path/to/agent.sock 501
```

On the host set `config["child_session"] = {"socket_path": "/path/to/agent.sock", "agent_uid": 502}`
with the helper user's actual UID. Use the Child Session page to check the
connection and select ChildSession in the connection menu. The helper requires
the host to own the console, the helper to be off-console, and one visible
layer-zero window matching the configured bundle or app name and title patterns.
The target must be foreground in its session for input. Fetch a frame before
input and keep capture running. Frames expire after two seconds. Each reply
owns its BGR bytes. Closing the host connection releases held input and leaves
the other user signed in. The agent never logs in or starts the target.

## Check the installed package

```sh
python -I -m pytest -q tests/test_macos*.py tests/test_quartz*.py tests/test_screencapturekit*.py
OK_TEST_SWIFT=1 python -I -m pytest -q tests/test_macos_child_session.py
python -I tests/macos_window_smoke.py
```

The Swift test uses a local socket fixture and does not require another user.
The smoke check creates two disposable windows, checks owner, bounds, scale
and resize, and closes them. With permission it also checks colors, fresh
frames and coordinate mapping. A denied result verifies only the permission
guard and window metadata. No desktop input is sent by these commands.

For interactive verification use a disposable target with a key-event counter.
Check a single key down/up pair and release on focus loss before trying a game.
On a game use only an agreed reversible control on an idle screen.

Based on Silhouette-my's [PR #175](https://github.com/ok-oldking/ok-script/pull/175)
at `0aa3cfcefdb86d9afd7bef6879bef89ecc008e77`.
