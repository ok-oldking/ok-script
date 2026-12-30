"""macOS Child Session agent running inside the secondary Aqua user session (e.g. ``wwbot``).

Implements the same JSON-line + raw-BGR-frame wire protocol as Windows
``ok/child_session/agent_server.py`` so the official host OK-WW Qt GUI can use
``ChildSessionCaptureMethod`` and ``ChildSessionInteraction`` transparently on
macOS without modifying any task code.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback

import numpy as np

from ok.child_session import protocol
from ok.device.capture_methods.screencapturekit import (
    CaptureStreamState,
    ScreenCaptureKitCaptureMethod,
)
from ok.device.interaction_methods.foreground_safety import ForegroundInputError
from ok.device.interaction_methods.quartz import (
    QuartzForegroundInteraction,
)
from ok.device.services.macos_permissions import MacOSPermissionBackend
from ok.device.services.permissions import PermissionKind, PermissionService
from ok.device.window_target import WindowMatchHints
from ok.device.window_target.macos import MacOSWindowDiscovery, MacOSWindowTarget
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

AGENT_VERSION = 1
DEFAULT_BUNDLE_ID = "com.kurogame.mingchao"
DEFAULT_APP_PATHS = ("/Applications/鸣潮.app", "/Applications/Wuthering Waves.app")
DEFAULT_APP_NAMES = ("鸣潮", "鳴潮", "Wuthering Waves")
DEFAULT_TITLE_PATTERNS = (r"^(?:鸣潮|鳴潮|Wuthering Waves)(?:\s.*)?$",)


def _off_console_session_check(*, quartz=None, getuid=None, console_uid=None):
    """Return a live check ensuring the agent runs in an off-console Aqua session.

    Unlike ``session_isolation_check(owner_uid)`` which pins one console owner UID,
    the child-session agent only needs to guarantee it is NOT on the physical console
    so ``PyObjCQuartzEventSink`` always routes via ``kCGSessionEventTap`` and fails
    closed if the user ever fast-switches the physical screen into this account.
    """
    def check():
        try:
            q = quartz
            if q is None:
                import Quartz as q
            current_uid = getuid() if getuid is not None else os.getuid()
            owner = console_uid() if console_uid is not None else os.stat("/dev/console").st_uid
            session = q.CGSessionCopyCurrentDictionary()
            isolated = (
                current_uid != owner
                and session is not None
                and session.get(q.kCGSessionOnConsoleKey) in (False,)
            )
        except Exception as error:
            raise ForegroundInputError(
                "MAC_SESSION_ISOLATION_LOST",
                f"cannot verify off-console graphical session: {error}",
            ) from error
        if not isolated:
            raise ForegroundInputError(
                "MAC_SESSION_ISOLATION_LOST",
                "agent is running on the physical console session",
            )
    return check


def _current_user() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return str(os.getuid())


class MacOSChildAgent:
    """Serves ScreenCaptureKit frames and Quartz session input over loopback TCP."""

    def __init__(
        self,
        project_dir: str,
        *,
        bundle_ids: tuple[str, ...] = (DEFAULT_BUNDLE_ID,),
        app_names: tuple[str, ...] = DEFAULT_APP_NAMES,
        title_patterns: tuple[str, ...] = DEFAULT_TITLE_PATTERNS,
        allow_console_session: bool = False,
    ) -> None:
        self.project_dir = os.path.abspath(project_dir)
        self.exit_event = threading.Event()
        self.token = secrets.token_hex(16)
        self.uid = os.getuid()
        self.user = _current_user()
        self.session = self.uid
        self.elevated = False
        self.allow_console_session = allow_console_session

        self.hints = WindowMatchHints.from_mapping({
            "bundle_identifiers": list(bundle_ids),
            "application_names": list(app_names),
            "title_patterns": list(title_patterns),
        })
        self.permissions = PermissionService(MacOSPermissionBackend())
        self.discovery = MacOSWindowDiscovery()
        self.target: MacOSWindowTarget | None = None
        self._capture: ScreenCaptureKitCaptureMethod | None = None
        self._interaction: QuartzForegroundInteraction | None = None
        self._lock = threading.RLock()
        self._agent_path = protocol.agent_file(self.project_dir)

    def _ensure_target(self) -> bool:
        if self.target is not None:
            try:
                if self.target.exists():
                    return True
                self.target.refresh()
                if self.target.exists():
                    return True
            except Exception as exc:
                logger.debug(f"macos child agent target refresh failed: {exc}")
            self.target = None
        try:
            selection = self.discovery.select(self.hints)
            if selection.selected is not None:
                self.target = self.discovery.bind(selection.selected, self.hints)
                return self.target.exists()
        except Exception as exc:
            logger.debug(f"macos child agent target discovery failed: {exc}")
        return False

    def _ensure_capture(self) -> ScreenCaptureKitCaptureMethod | None:
        with self._lock:
            if not self.permissions.status(PermissionKind.SCREEN_RECORDING).granted:
                return None
            if not self._ensure_target():
                return None
            needs_new = self._capture is None or self._capture.target is not self.target
            if not needs_new and self._capture is not None:
                try:
                    state = self._capture.diagnostics().state
                    if state in (CaptureStreamState.CLOSED, CaptureStreamState.FATAL):
                        needs_new = True
                except Exception:
                    pass
            if needs_new:
                if self._interaction is not None:
                    self._interaction.on_destroy()
                    self._interaction = None
                if self._capture is not None:
                    self._capture.close()
                self._capture = ScreenCaptureKitCaptureMethod(
                    self.exit_event,
                    self.target,
                    self.permissions,
                )
            return self._capture

    def _ensure_interaction(self) -> QuartzForegroundInteraction | None:
        with self._lock:
            capture = self._ensure_capture()
            if capture is None:
                return None
            if (
                self._interaction is None
                or self._interaction.capture is not capture
                or getattr(self._interaction, "release_failed", False)
            ):
                if self._interaction is not None:
                    self._interaction.on_destroy()
                check = None if self.allow_console_session else _off_console_session_check()
                self._interaction = QuartzForegroundInteraction(
                    capture,
                    self.target,
                    self.permissions,
                    exit_event=self.exit_event,
                    session_check=check,
                )
            return self._interaction

    def _prepare_input(self) -> QuartzForegroundInteraction:
        interaction = self._ensure_interaction()
        target = self.target
        if interaction is None or target is None:
            raise RuntimeError("game window not found in macOS child session")
        capture = interaction.capture
        if not capture.connected():
            capture.wait_until_ready(timeout=4.0)
        if not target.is_foreground():
            target.request_activation()
            target.wait_for_observed_activation(0.8, poll_interval=0.03)
        if not interaction.guard.is_open:
            interaction.on_run()
        return interaction

    def window_info(self) -> dict:
        with self._lock:
            screen_ok = self.permissions.status(PermissionKind.SCREEN_RECORDING).granted
            input_ok = self.permissions.status(PermissionKind.ACCESSIBILITY).granted
            # Never invoke ScreenCaptureKit discovery while Screen Recording is not
            # granted; otherwise periodic status polling would spam macOS TCC prompts.
            exists = self._ensure_target() if screen_ok else False
            info = {
                "platform": "darwin",
                "user": self.user,
                "uid": self.uid,
                "session": self.session,
                "elevated": False,
                "screen_access": screen_ok,
                "input_access": input_ok,
                "hwnd": 0,
                "exists": exists,
            }
            if exists and self.target is not None and self.target.snapshot.candidate is not None:
                cand = self.target.snapshot.candidate
                geo = getattr(cand, "content_geometry", None) or getattr(cand, "outer_geometry", None)
                w = int(getattr(geo, "width", 0) or 0)
                h = int(getattr(geo, "height", 0) or 0)
                cap_geo = getattr(self._capture, "geometry", None) if self._capture is not None else None
                if cap_geo is not None and cap_geo.frame_width > 0 and cap_geo.frame_height > 0:
                    w = int(cap_geo.frame_width)
                    h = int(cap_geo.frame_height)
                info.update(
                    hwnd=int(cand.window_id or 0),
                    pid=int(cand.process_id or 0),
                    title=cand.title or cand.application_name or "鸣潮",
                    width=w,
                    height=h,
                    foreground=bool(self.target.is_foreground()),
                    bundle_identifier=cand.bundle_identifier,
                )
            return info

    def launch_game(self, width: int = 1920, height: int = 1080) -> dict:
        bundle_id = self.hints.bundle_identifiers[0] if self.hints.bundle_identifiers else DEFAULT_BUNDLE_ID
        game_args = ["-windowed", f"-ResX={int(width)}", f"-ResY={int(height)}"]
        # Prefer NSWorkspace (matching v0.4 engine._open_game) so Launch Services
        # opens /Applications/鸣潮.app cleanly inside this Aqua user session and
        # returns any concrete launch error synchronously.
        try:
            from AppKit import NSWorkspace, NSWorkspaceOpenConfiguration
            from Foundation import NSURL

            ws = NSWorkspace.sharedWorkspace()
            url = ws.URLForApplicationWithBundleIdentifier_(bundle_id)
            if url is None:
                for candidate_path in DEFAULT_APP_PATHS:
                    if os.path.exists(candidate_path):
                        url = NSURL.fileURLWithPath_(candidate_path)
                        break
            if url is not None:
                cfg = NSWorkspaceOpenConfiguration.configuration()
                cfg.setArguments_(game_args)
                cfg.setCreatesNewApplicationInstance_(False)
                cfg.setActivates_(True)
                finished = threading.Event()
                outcome: list[object] = []

                def _complete(_app, error):
                    outcome.append(error)
                    finished.set()

                ws.openApplicationAtURL_configuration_completionHandler_(url, cfg, _complete)
                if not finished.wait(15.0):
                    return {"error": "timed out waiting for NSWorkspace to launch game"}
                if outcome and outcome[0] is not None:
                    return {"error": f"NSWorkspace launch failed: {outcome[0]}"}
                logger.info(f"macos child agent launched {url.path()} ({width}x{height})")
                return {"ok": True}
        except Exception as exc:
            logger.warning(f"NSWorkspace launch failed, falling back to /usr/bin/open: {exc}")

        fallback_app = next((p for p in DEFAULT_APP_PATHS if os.path.exists(p)), None)
        if fallback_app is not None:
            cmd = ["/usr/bin/open", "-a", fallback_app, "--args", *game_args]
        else:
            cmd = ["/usr/bin/open", "-b", bundle_id, "--args", *game_args]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if res.returncode != 0:
                err = (res.stderr or res.stdout or f"exit={res.returncode}").strip()
                logger.warning(f"macos child agent /usr/bin/open failed: {err}")
                return {"error": f"failed to launch game: {err}"}
            logger.info(f"macos child agent launched {bundle_id} via open ({width}x{height})")
            return {"ok": True}
        except (OSError, subprocess.SubprocessError) as exc:
            return {"error": f"failed to launch game: {exc}"}

    def frame(self):
        capture = self._ensure_capture()
        if capture is None:
            return None
        try:
            if not capture.connected():
                capture.wait_until_ready(timeout=4.0)
            frame = capture.do_get_frame()
            if frame is None:
                capture.wait_until_ready(timeout=2.0)
                frame = capture.do_get_frame()
            return frame
        except Exception as exc:
            logger.warning(f"macos child agent frame error: {exc}")
            return None

    def handle(self, cmd: str, req: dict):
        if cmd in ("hello", "ping"):
            return {
                "ok": True,
                "version": AGENT_VERSION,
                "platform": "darwin",
                "capabilities": ["quit_game", "preview_frame", "release_all"],
                "user": self.user,
                "uid": self.uid,
                "session": self.session,
                "elevated": False,
            }, None

        if cmd == "configure":
            window_spec = req.get("macos") or req.get("window") or {}
            bundles = window_spec.get("bundle_identifiers")
            names = window_spec.get("application_names")
            patterns = window_spec.get("title_patterns")
            if bundles or names or patterns:
                with self._lock:
                    self.hints = WindowMatchHints.from_mapping({
                        "bundle_identifiers": list(bundles or self.hints.bundle_identifiers),
                        "application_names": list(names or self.hints.application_names),
                        "title_patterns": list(patterns or self.hints.title_patterns),
                    })
                    self.target = None
            return {"ok": True}, None

        if cmd == "window_info":
            return self.window_info(), None

        if cmd == "launch":
            w = int(req.get("width") or 1920)
            h = int(req.get("height") or 1080)
            return self.launch_game(w, h), None

        if cmd == "front":
            if not self._ensure_target() or self.target is None:
                return {"ok": False}, None
            ok = bool(self.target.request_activation())
            if ok:
                self.target.wait_for_observed_activation(0.6, poll_interval=0.03)
            return {"ok": ok}, None

        if cmd == "frame":
            if not self._ensure_target():
                return {"error": "game window not found in the child session"}, None
            img = self.frame()
            if img is None:
                return {"ok": False, "w": 0, "h": 0}, None
            if not img.flags["C_CONTIGUOUS"]:
                img = np.ascontiguousarray(img)
            return {"ok": True, "w": int(img.shape[1]), "h": int(img.shape[0])}, memoryview(img).cast("B")

        if cmd == "preview_frame":
            if not self.permissions.status(PermissionKind.SCREEN_RECORDING).granted:
                return {"ok": False, "w": 0, "h": 0, "fmt": "jpeg"}, None
            if not self._ensure_target():
                return {"ok": False, "w": 0, "h": 0, "fmt": "jpeg"}, None
            img = self.frame()
            if img is None:
                return {"ok": False, "w": 0, "h": 0, "fmt": "jpeg"}, None
            import cv2

            h, w = img.shape[:2]
            max_w = max(320, min(1920, int(req.get("max_width") or 1280)))
            quality = max(40, min(95, int(req.get("quality") or 80)))
            if w > max_w:
                new_h = max(1, round(h * max_w / w))
                img = cv2.resize(img, (max_w, new_h), interpolation=cv2.INTER_LINEAR)
                h, w = img.shape[:2]
            ok_enc, encoded = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
            if not ok_enc:
                return {"ok": False, "w": 0, "h": 0, "fmt": "jpeg"}, None
            return {"ok": True, "w": int(w), "h": int(h), "fmt": "jpeg"}, encoded.tobytes()

        if cmd == "release_all":
            with self._lock:
                if self._interaction is not None:
                    self._interaction.release_all()
            return {"ok": True}, None

        if cmd == "quit_game":
            force = bool(req.get("force", False))
            with self._lock:
                if self._interaction is not None:
                    self._interaction.release_all()
                if self._capture is not None:
                    try:
                        self._capture.close()
                    except Exception:
                        pass
                    self._capture = None
            target_pid = None
            if self.target is not None:
                snap = self.target.snapshot()
                if snap is not None:
                    target_pid = snap.process_id
            if target_pid is None and self.permissions.status(PermissionKind.SCREEN_RECORDING).granted:
                try:
                    found = self.discovery.select(self.spec)
                    if found is not None:
                        target_pid = found.process_id
                except Exception:
                    pass
            if not target_pid:
                return {"ok": True, "terminated": False, "reason": "not_running"}, None
            import signal as _sig
            try:
                os.kill(int(target_pid), _sig.SIGTERM)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        os.kill(int(target_pid), 0)
                    except ProcessLookupError:
                        return {"ok": True, "terminated": True, "pid": int(target_pid), "forced": False}, None
                    time.sleep(0.1)
                if force:
                    os.kill(int(target_pid), _sig.SIGKILL)
                    return {"ok": True, "terminated": True, "pid": int(target_pid), "forced": True}, None
            except ProcessLookupError:
                return {"ok": True, "terminated": True, "pid": int(target_pid), "forced": False}, None
            except OSError as exc:
                return {"ok": False, "error": str(exc)}, None
            return {"ok": True, "terminated": False, "pid": int(target_pid), "forced": False}, None

        if cmd == "quit":
            self.exit_event.set()
            return {"ok": True}, None

        # Input commands
        if cmd in (
            "click",
            "mouse_down",
            "mouse_up",
            "move",
            "move_relative",
            "scroll",
            "swipe",
            "key_down",
            "key_up",
            "send_key",
            "input_text",
        ):
            try:
                if cmd in ("mouse_up", "key_up") and self._interaction is not None:
                    inter = self._interaction
                else:
                    inter = self._prepare_input()
                if cmd == "click":
                    inter.click(
                        x=int(req.get("x", -1)),
                        y=int(req.get("y", -1)),
                        key=str(req.get("key", "left")),
                        down_time=float(req.get("down_time", 0.05)),
                    )
                elif cmd == "mouse_down":
                    inter.mouse_down(
                        x=int(req.get("x", -1)),
                        y=int(req.get("y", -1)),
                        key=str(req.get("key", "left")),
                    )
                elif cmd == "mouse_up":
                    inter.mouse_up(key=str(req.get("key", "left")))
                elif cmd == "move":
                    inter.move(int(req["x"]), int(req["y"]))
                elif cmd == "move_relative":
                    cur_x, cur_y = inter.get_cursor_position()
                    geom = getattr(inter.capture, "geometry", None)
                    if geom is not None and geom.global_content_geometry.width > 0 and geom.global_content_geometry.height > 0:
                        scale_x = geom.frame_width / geom.global_content_geometry.width
                        scale_y = geom.frame_height / geom.global_content_geometry.height
                    else:
                        scale_x = scale_y = 1.0
                    dx_pt = float(req["dx"]) / max(scale_x, 0.01)
                    dy_pt = float(req["dy"]) / max(scale_y, 0.01)
                    inter.set_cursor_position((round(cur_x + dx_pt), round(cur_y + dy_pt)))
                elif cmd == "scroll":
                    inter.scroll(
                        int(req.get("x", -1)),
                        int(req.get("y", -1)),
                        int(req["amount"]),
                    )
                elif cmd == "swipe":
                    inter.swipe(
                        int(req["from_x"]),
                        int(req["from_y"]),
                        int(req["to_x"]),
                        int(req["to_y"]),
                        float(req.get("duration", 0.5)) * 1000.0,
                        float(req.get("settle_time", 0.0)),
                    )
                elif cmd == "key_down":
                    inter.send_key_down(str(req["key"]))
                elif cmd == "key_up":
                    inter.send_key_up(str(req["key"]))
                elif cmd == "send_key":
                    inter.send_key(str(req["key"]), down_time=float(req.get("down_time", 0.02)))
                elif cmd == "input_text":
                    for ch in str(req.get("text") or ""):
                        inter.send_key(ch, down_time=0.02)
                return {"ok": True}, None
            except Exception as exc:
                logger.warning(f"macos child agent input {cmd} failed: {exc}")
                return {"error": str(exc)}, None

        return {"error": f"unknown command {cmd}"}, None

    def serve_connection(self, conn: socket.socket) -> None:
        reader = conn.makefile("rb")
        authed = False
        try:
            while not self.exit_event.is_set():
                line = reader.readline()
                if not line:
                    return
                req = json.loads(line)
                cmd = req.pop("cmd", None)
                if not authed:
                    if cmd != "hello" or req.get("token") != self.token:
                        protocol.send_message(conn, {"error": "unauthorized"})
                        return
                    authed = True
                try:
                    reply, payload = self.handle(cmd, req)
                except Exception as exc:
                    logger.error(f"macos child agent command {cmd} crashed: {traceback.format_exc()}")
                    reply, payload = {"error": str(exc)}, None
                protocol.send_message(conn, reply, payload)
        except (OSError, ValueError):
            pass
        finally:
            try:
                reader.close()
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass

    def serve_forever(self, port: int = 0) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((protocol.HOST, port))
        actual_port = srv.getsockname()[1]
        srv.listen(8)
        srv.settimeout(0.5)

        protocol.write_json(
            self._agent_path,
            {
                "version": AGENT_VERSION,
                "platform": "darwin",
                "port": actual_port,
                "token": self.token,
                "pid": os.getpid(),
                "uid": self.uid,
                "user": self.user,
                "session": self.session,
                "elevated": False,
                "project_dir": self.project_dir,
            },
        )
        logger.info(
            f"macOS child-session agent listening on 127.0.0.1:{actual_port} "
            f"user={self.user}(uid={self.uid}) state={self._agent_path}"
        )

        try:
            while not self.exit_event.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(
                    target=self.serve_connection,
                    args=(conn,),
                    name="MacOSChildAgentConn",
                    daemon=True,
                ).start()
        finally:
            srv.close()
            self.close()

    def close(self) -> None:
        self.exit_event.set()
        with self._lock:
            if self._interaction is not None:
                try:
                    self._interaction.on_destroy()
                except Exception:
                    pass
                self._interaction = None
            if self._capture is not None:
                try:
                    self._capture.close()
                except Exception:
                    pass
                self._capture = None
        try:
            current = protocol.read_json(self._agent_path)
            if current and current.get("pid") == os.getpid():
                os.unlink(self._agent_path)
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    import logging

    parser = argparse.ArgumentParser(description="OK-Script macOS Child Session Agent")
    parser.add_argument(
        "--project",
        default=os.environ.get("OK_CHILD_SESSION_PROJECT") or "/Users/Shared/OK-WW-Official",
        help="Project directory key shared with host",
    )
    parser.add_argument("--port", type=int, default=0, help="Loopback TCP port (0 = ephemeral)")
    parser.add_argument(
        "--allow-console",
        action="store_true",
        help="Allow running in the physical console session (for local testing only)",
    )
    args, _unknown = parser.parse_known_args(argv)

    log_dir = protocol.state_dir()
    log_path = os.path.join(log_dir, f"macos_agent_{_current_user()}.log")
    try:
        handler = logging.FileHandler(log_path, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging.INFO)
        os.chmod(log_path, 0o644)
    except OSError:
        pass

    agent = MacOSChildAgent(args.project, allow_console_session=args.allow_console)

    def _handle_sig(_signum, _frame):
        agent.exit_event.set()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)
    agent.serve_forever(port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
