"""Unit and loopback tests for macOS Child Session agent, host guard, and DeviceManager."""

from __future__ import annotations

import os
import threading
import time

import numpy as np
import pytest

from ok.child_session import protocol
from ok.child_session.client import AgentClient
from ok.child_session.macos_agent import MacOSChildAgent, _off_console_session_check
from ok.device.capabilities import DeviceCapabilities
from ok.device.capture_methods.screencapturekit import CaptureDiagnostics, CaptureStreamState
from ok.device.capture_methods.screencapturekit_core import CaptureGeometry, PixelRect
from ok.device.interaction_methods.child_session import ChildSessionInteraction
from ok.device.interaction_methods.foreground_safety import ForegroundInputError
from ok.device.interaction_methods.quartz import QuartzForegroundInteraction
from ok.device.services.macos_mouse_guard import MacOSHostMouseGuard
from ok.device.window_target.base import WindowCoordinateSpace, WindowGeometry


class _FakeTarget:
    def __init__(self):
        self.activated = 0
        self.fg = True

    def exists(self):
        return True

    def refresh(self):
        return True

    def is_foreground(self):
        return self.fg

    def request_activation(self):
        self.activated += 1
        self.fg = True
        return True

    def wait_for_observed_activation(self, timeout, poll_interval=0.05):
        return True

    @property
    def snapshot(self):
        class _Geo:
            width = 1920
            height = 1080

        class _Cand:
            window_id = 42
            process_id = 1234
            title = "鸣潮"
            application_name = "鸣潮"
            bundle_identifier = "com.kurogame.mingchao"
            content_geometry = _Geo()
            outer_geometry = _Geo()

        class _Snap:
            candidate = _Cand()

        return _Snap()


class _FakeCapture:
    def __init__(self, target):
        self.target = target
        self._frame = np.zeros((16, 24, 3), dtype=np.uint8)
        self._frame[0, 0] = [10, 20, 30]
        outer = WindowGeometry(0, 0, 1920, 1080, WindowCoordinateSpace.MACOS_GLOBAL_LOGICAL_POINTS)
        self.geometry = CaptureGeometry(
            target_generation=1,
            capture_generation=1,
            outer_geometry=outer,
            global_content_geometry=outer,
            raw_frame_width=1920,
            raw_frame_height=1080,
            content_rect_pixels=PixelRect(0, 0, 1920, 1080),
            frame_width=1920,
            frame_height=1080,
            display_scale=1.0,
        )

    def connected(self):
        return True

    def wait_until_ready(self, timeout=8.0):
        return None

    def await_fresh_frame(self, timeout=8.0):
        return None

    def diagnostics(self):
        return CaptureDiagnostics(
            state=CaptureStreamState.RUNNING,
            target_generation=1,
            capture_generation=1,
            frames_received=10,
            frames_published=10,
            frames_overwritten=0,
            frames_dropped_incomplete=0,
            frames_dropped_stale=0,
            frame_conversion_errors=0,
            geometry_invalidations=0,
            rebuilds=0,
            fps=30.0,
            frame_age_seconds=0.02,
            storage_size=1,
            geometry=self.geometry,
            last_error=None,
            frame_sequence=10,
            captured_monotonic=time.monotonic(),
            frame_geometry=self.geometry,
        )

    def do_get_frame(self):
        return self._frame

    def close(self):
        pass


class _FakeInteraction:
    class _Guard:
        is_open = False

    def __init__(self, capture):
        self.capture = capture
        self.guard = self._Guard()
        self.calls = []
        self.release_failed = False

    def on_run(self):
        self.guard.is_open = True
        self.calls.append(("on_run",))

    def click(self, x=-1, y=-1, key="left", down_time=0.05):
        self.calls.append(("click", x, y, key))

    def send_key(self, key, down_time=0.02):
        self.calls.append(("send_key", key))

    def get_cursor_position(self):
        return (100.0, 200.0)

    def set_cursor_position(self, pos):
        self.calls.append(("set_cursor_position", pos))

    def release_all(self):
        self.calls.append(("release_all",))

    def on_destroy(self):
        pass


def test_macos_child_agent_loopback_protocol(tmp_path, monkeypatch):
    monkeypatch.setenv("OK_CHILD_SESSION_DIR", str(tmp_path))
    project = str(tmp_path / "proj")
    os.makedirs(project, exist_ok=True)

    agent = MacOSChildAgent(project, allow_console_session=True)
    agent.target = _FakeTarget()
    fake_cap = _FakeCapture(agent.target)
    fake_inter = _FakeInteraction(fake_cap)
    agent._capture = fake_cap
    agent._interaction = fake_inter

    class _Perm:
        granted = True

    agent.permissions = type(
        "FakePermSvc",
        (),
        {
            "status": lambda self, kind: _Perm(),
        },
    )()

    t = threading.Thread(target=agent.serve_forever, kwargs={"port": 0}, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 5.0
        while not os.path.exists(protocol.agent_file(project)) and time.monotonic() < deadline:
            time.sleep(0.02)
        client = AgentClient(project)
        pong = client.call("ping")
        assert pong["ok"] is True
        assert pong["platform"] == "darwin"

        info = client.call("window_info")
        assert info["exists"] is True
        assert info["width"] == 1920
        assert info["height"] == 1080
        assert info["screen_access"] is True

        frame = client.frame()
        assert frame is not None
        assert frame.shape == (16, 24, 3)
        assert list(frame[0, 0]) == [10, 20, 30]

        prev_reply, prev_bytes = client.request("preview_frame", max_width=640, quality=75)
        assert prev_reply["ok"] is True
        assert prev_reply["fmt"] == "jpeg"
        assert prev_bytes[:2] == b"\xff\xd8"

        assert client.call("click", x=100, y=200, key="left")["ok"] is True
        assert client.call("send_key", key="e")["ok"] is True
        assert client.call("move_relative", dx=10, dy=-20)["ok"] is True
        assert ("on_run",) in fake_inter.calls
        assert ("click", 100, 200, "left") in fake_inter.calls
        assert ("send_key", "e") in fake_inter.calls
        assert ("set_cursor_position", (110, 180)) in fake_inter.calls

        assert client.call("quit")["ok"] is True
        client.close()
    finally:
        agent.exit_event.set()
        t.join(timeout=2.0)


def test_macos_child_agent_real_quartz_interaction_arms_and_sends(tmp_path):
    class _FakeQuartz:
        kCGSessionOnConsoleKey = "kCGSSessionOnConsoleKey"

        def __init__(self, on_console: bool):
            self._on_console = on_console

        def CGSessionCopyCurrentDictionary(self):
            return {self.kCGSessionOnConsoleKey: self._on_console}

    off_console = _off_console_session_check(
        quartz=_FakeQuartz(False), getuid=lambda: 502, console_uid=lambda: 501
    )
    off_console()  # must succeed

    on_console = _off_console_session_check(
        quartz=_FakeQuartz(True), getuid=lambda: 502, console_uid=lambda: 501
    )
    with pytest.raises(ForegroundInputError):
        on_console()

    same_uid = _off_console_session_check(
        quartz=_FakeQuartz(False), getuid=lambda: 501, console_uid=lambda: 501
    )
    with pytest.raises(ForegroundInputError):
        same_uid()

    # Exercise real QuartzForegroundInteraction + ForegroundGuard via MacOSChildAgent._prepare_input
    target = _FakeTarget()

    class _RealSnap:
        exists = True
        generation = 1
        candidate = target.snapshot.candidate

    target_obj = type(
        "_RealishTarget",
        (_FakeTarget,),
        {"snapshot": property(lambda self: _RealSnap())},
    )()
    cap = _FakeCapture(target_obj)

    class _Perm:
        granted = True
        detail = ""
        state = type("_S", (), {"value": "granted"})()

    perms = type("_PermSvc", (), {"status": lambda self, kind: _Perm()})()

    posted = []

    class _FakeSink:
        def key_event(self, code, down):
            posted.append(("key", code, down))

        def cursor_position(self):
            return (50.0, 60.0)

        def mouse_move(self, pos, button=None):
            posted.append(("move", pos, button))

        def mouse_button(self, button, down, pos):
            posted.append(("btn", button, down, pos))

        def scroll(self, amount):
            posted.append(("scroll", amount))

    agent = MacOSChildAgent(str(tmp_path), allow_console_session=False)
    agent.target = target_obj
    agent.permissions = perms
    agent._capture = cap
    agent._interaction = QuartzForegroundInteraction(
        cap,
        target_obj,
        perms,
        event_sink=_FakeSink(),
        exit_event=agent.exit_event,
        session_check=off_console,
        sleep=lambda _s: None,
    )
    try:
        assert agent._interaction.guard.is_open is False
        reply, _ = agent.handle("send_key", {"key": "esc", "down_time": 0.01})
        assert reply == {"ok": True}
        assert agent._interaction.guard.is_open is True
        assert any(ev[0] == "key" and ev[2] is True for ev in posted)
        assert any(ev[0] == "key" and ev[2] is False for ev in posted)

        reply, _ = agent.handle("move_relative", {"dx": 20, "dy": -10})
        assert reply == {"ok": True}
        assert ("move", (70.0, 50.0), None) in posted
    finally:
        agent.close()


def test_macos_child_agent_skips_discovery_when_screen_permission_missing(tmp_path):
    agent = MacOSChildAgent(str(tmp_path), allow_console_session=True)
    discovery_called = []

    class _NoDiscovery:
        def select(self, *_args, **_kwargs):
            discovery_called.append(True)
            raise AssertionError("discovery must not run when screen recording is not granted")

    class _Denied:
        granted = False

    agent.discovery = _NoDiscovery()
    agent.permissions = type("_P", (), {"status": lambda self, kind: _Denied()})()
    info = agent.window_info()
    assert info["exists"] is False
    assert info["screen_access"] is False
    assert discovery_called == []


def test_child_session_interaction_declares_full_capabilities():
    req = DeviceCapabilities(
        keyboard_tap=True,
        keyboard_hold=True,
        absolute_mouse=True,
        mouse_left=True,
        mouse_right=True,
        mouse_middle=True,
        mouse_button_hold=True,
        scroll=True,
        relative_mouse=True,
        foreground_only=True,
    )
    assert ChildSessionInteraction.capabilities.supports(req)


def test_macos_host_mouse_guard_lifecycle():
    guard = MacOSHostMouseGuard(frontmost_provider=lambda: "com.apple.finder", console_check=lambda: True)
    started = guard.start(active_task=False)
    try:
        if started:
            time.sleep(0.08)
            assert guard.running is True
            assert guard.cadence in ("idle_20Hz", "burst_200Hz")
            guard.set_active_task(True)
            time.sleep(0.08)
            assert guard.cadence in ("active_50Hz", "burst_200Hz")
    finally:
        guard.stop()
    assert guard.running is False
    assert guard.cadence == "stopped"


def test_macos_host_mouse_guard_escalates_sustained_stall():
    escalated = []
    hid_counter = [0]

    class _FakeBridge:
        available = True

        def enable_background_cursor_control(self):
            return 0

        def cursor_location(self):
            return (500.0, 500.0)

        def pointer_hid_counter(self):
            hid_counter[0] += 3
            return (hid_counter[0], False)

        def force_reassociate_and_show(self, force_toggle=True):
            return (0, 0)

    guard = MacOSHostMouseGuard(
        frontmost_provider=lambda: "com.apple.finder",
        console_check=lambda: True,
        escalate_handler=lambda: (escalated.append(True), "fake")[1],
    )
    guard._bridge = _FakeBridge()
    assert guard.start(active_task=True) is True
    try:
        deadline = time.monotonic() + 1.0
        while not escalated and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(escalated) >= 1
        assert guard.level2_count >= 1
        assert guard.unlock_count >= 6
    finally:
        guard.stop()


def test_agent_client_reads_zero_copy_mmap_frame_ring(tmp_path, monkeypatch):
    import json
    import socket
    import struct

    monkeypatch.setenv("OK_CHILD_SESSION_DIR", str(tmp_path))
    project = str(tmp_path / "shm_proj")
    os.makedirs(project, exist_ok=True)
    shm_path = protocol.shm_file(project)
    slot_stride = 4096
    total_size = protocol.SHM_HEADER_SIZE + 2 * slot_stride

    w, h = 16, 8
    img0 = np.full((h, w, 3), [11, 22, 33], dtype=np.uint8)
    img1 = np.full((h, w, 3), [44, 55, 66], dtype=np.uint8)
    with open(shm_path, "wb") as f:
        header = struct.pack("<4sIIIQIIIIQ16s", protocol.SHM_MAGIC, 1, 2, slot_stride, 1, 0, w, h, w * 3, 123, b"\x00" * 16)
        assert len(header) == protocol.SHM_HEADER_SIZE
        buf = bytearray(total_size)
        buf[: protocol.SHM_HEADER_SIZE] = header
        buf[protocol.SHM_HEADER_SIZE : protocol.SHM_HEADER_SIZE + img0.nbytes] = img0.tobytes()
        s1 = protocol.SHM_HEADER_SIZE + slot_stride
        buf[s1 : s1 + img1.nbytes] = img1.tobytes()
        f.write(buf)

    token = "deadbeef"
    slot_seq = [0]
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind((protocol.HOST, 0))
    port = srv.getsockname()[1]
    srv.listen(2)
    protocol.write_json(
        protocol.agent_file(project),
        {"version": 1, "port": port, "token": token, "pid": os.getpid(), "shm": True, "shm_path": shm_path},
    )

    stop = threading.Event()

    def _serve():
        conn, _ = srv.accept()
        reader = conn.makefile("rb")
        try:
            while not stop.is_set():
                line = reader.readline()
                if not line:
                    break
                req = json.loads(line)
                cmd = req.get("cmd")
                if cmd == "hello":
                    protocol.send_message(
                        conn,
                        {"ok": True, "version": 1, "shm": True, "shm_path": shm_path, "shm_stride": slot_stride},
                    )
                elif cmd == "frame_shm":
                    last_seq = int(req.get("last_seq") or 0)
                    if last_seq > 0 and last_seq == slot_seq[0]:
                        protocol.send_message(
                            conn,
                            {"ok": True, "shm": True, "unchanged": True, "seq": slot_seq[0], "w": w, "h": h},
                        )
                        continue
                    slot = slot_seq[0] % 2
                    slot_seq[0] += 1
                    protocol.send_message(
                        conn,
                        {"ok": True, "shm": True, "shm_path": shm_path, "shm_stride": slot_stride, "slot": slot, "seq": slot_seq[0], "w": w, "h": h},
                    )
        finally:
            reader.close()
            conn.close()
            srv.close()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    client = AgentClient(project)
    try:
        f0 = client.frame()
        f1 = client.frame()
        assert f0 is not None and f1 is not None
        assert f0.shape == (h, w, 3)
        assert list(f0[0, 0]) == [11, 22, 33]
        assert list(f1[0, 0]) == [44, 55, 66]
        # Returned frames are independent owned arrays (safe to mutate in tasks)
        f0[0, 0] = [99, 99, 99]
        assert list(f1[0, 0]) == [44, 55, 66]

        # Zero-copy mmap preview with downscale and last_seq unchanged dedup
        pv, seq, ow, oh, unchanged = client.frame_shm_preview(max_width=8, last_seq=0)
        assert unchanged is False
        assert ow == w and oh == h and seq == 3
        assert pv is not None and pv.shape == (4, 8, 3)

        pv2, seq2, ow2, oh2, unchanged2 = client.frame_shm_preview(max_width=8, last_seq=seq)
        assert unchanged2 is True
        assert pv2 is None and seq2 == seq and ow2 == w and oh2 == h
    finally:
        stop.set()
        client.close()
        t.join(timeout=2.0)


def test_device_manager_stop_hwnd_terminates_child_session_game():
    from ok.device.DeviceManager import DeviceManager

    calls = []

    class _FakeClient:
        def supports(self, capability):
            return capability == "quit_game"

        def try_call(self, cmd, **kwargs):
            calls.append((cmd, kwargs))
            return {"ok": True, "terminated": True}

    dm = object.__new__(DeviceManager)
    dm.hwnd_window = type("_W", (), {"is_child_session": True, "exe_full_path": None})()
    dm.child_session_client = lambda: _FakeClient()

    dm.stop_hwnd()
    assert calls == [("quit_game", {"force": True})]


def test_agent_client_capabilities_from_hello(tmp_path):
    import socket
    from ok.child_session import protocol
    from ok.child_session.client import AgentClient

    cases = [
        ({"ok": True, "version": 1, "session": 2, "elevated": False}, False),
        ({"ok": True, "version": 1, "platform": "darwin", "session": 502, "elevated": False}, True),
        (
            {
                "ok": True,
                "version": 1,
                "platform": "darwin",
                "capabilities": ["quit_game", "frame_shm"],
                "session": 502,
                "elevated": False,
            },
            True,
        ),
        (
            {
                "ok": True,
                "version": 1,
                "platform": "darwin",
                "capabilities": ["frame_shm"],
                "session": 502,
                "elevated": False,
            },
            False,
        ),
    ]
    for idx, (hello_reply, expected_quit) in enumerate(cases):
        project = str(tmp_path / f"proj_{idx}")
        os.makedirs(project, exist_ok=True)
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind((protocol.HOST, 0))
        port = srv.getsockname()[1]
        srv.listen(1)
        token = f"tok-{idx}"
        protocol.write_json(protocol.agent_file(project), {"port": port, "token": token, "pid": 1000 + idx})

        def _serve(sock=srv, reply=hello_reply):
            try:
                conn, _ = sock.accept()
                with conn:
                    reader = conn.makefile("rb")
                    protocol.read_message(reader)
                    protocol.send_message(conn, reply)
            finally:
                sock.close()

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        client = AgentClient(project)
        try:
            assert client.supports("quit_game") is expected_quit
        finally:
            client.close()
            t.join(timeout=2.0)


def test_macos_host_mouse_guard_pauses_when_no_game_running():
    escalated = []
    hid_counter = [0]

    class _FakeBridge:
        available = True

        def enable_background_cursor_control(self):
            return 0

        def cursor_location(self):
            return (500.0, 500.0)

        def pointer_hid_counter(self):
            hid_counter[0] += 3
            return (hid_counter[0], False)

        def force_reassociate_and_show(self, force_toggle=True):
            return (0, 0)

    guard = MacOSHostMouseGuard(
        frontmost_provider=lambda: "com.apple.finder",
        console_check=lambda: True,
        escalate_handler=lambda: (escalated.append(True), "fake")[1],
    )
    guard._bridge = _FakeBridge()
    guard.set_game_active(False)
    assert guard.start(active_task=False) is True
    try:
        time.sleep(0.25)
        assert guard.cadence == "standby"
        assert guard.unlock_count == 0
        assert guard.level2_count == 0
        assert escalated == []

        # Re-enabling game_active resumes stall detection and Level-2 recovery.
        guard.set_game_active(True)
        deadline = time.monotonic() + 1.5
        while not escalated and time.monotonic() < deadline:
            time.sleep(0.02)
        assert guard.unlock_count >= 6
        assert guard.level2_count >= 1
    finally:
        guard.stop()


def test_macos_native_window_chrome_helpers(monkeypatch):
    import sys
    import types
    from ok.ui.qt.kit.theme import Backdrop, backdrop_supported
    from ok.ui.qt.util.pyappify_startup import display_version

    monkeypatch.setattr(sys, "platform", "darwin")
    assert backdrop_supported(Backdrop.MICA) is True
    assert backdrop_supported(Backdrop.ACRYLIC) is True
    assert backdrop_supported(Backdrop.NONE) is True

    monkeypatch.setenv("OK_APP_VERSION", "v4.0.2")
    assert display_version("dev", types.SimpleNamespace(app_ref="pr/macos-child-session")) == "v4.0.2"
    monkeypatch.delenv("OK_APP_VERSION", raising=False)
    assert display_version("dev", types.SimpleNamespace(app_ref="pr/macos-child-session")) == "pr/macos-child-session"
