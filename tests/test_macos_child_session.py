"""Portable socket tests, plus an opt-in Swift integration test on macOS."""
import os
from pathlib import Path
import socket
import subprocess
import sys
from unittest.mock import Mock

import pytest

from ok.child_session import protocol
from ok.child_session.macos_agent import MacOSAgentClient
from ok.child_session.protocol import AgentError
from ok.device.interaction_methods.child_session import ChildSessionInteraction


def client(tmp_path):
    return MacOSAgentClient(dict(socket_path=str(tmp_path / "agent.sock"), agent_uid=502),
                            dict(bundle_identifiers=["org.example.fixture"], title_patterns=["^Test$"]))


def test_target_required(tmp_path):
    with pytest.raises(ValueError, match="application"):
        MacOSAgentClient(dict(socket_path=str(tmp_path / "agent.sock"), agent_uid=502), {})


def test_swift_status_and_lost_input_reply_on_shared_transport(tmp_path, monkeypatch):
    import ok.child_session as package
    import ok.child_session.macos_agent as module

    agent = client(tmp_path)
    host, remote = socket.socketpair()
    other, replacement = socket.socketpair()
    with host, remote, other, replacement, remote.makefile("rb") as reader:
        # Only substitute the Unix endpoint and OS identity calls. Exchange real wire messages.
        sockets = [Mock(wraps=s, connect=Mock()) for s in (host, other)]
        factory = Mock(side_effect=sockets)
        monkeypatch.setattr(socket, "AF_UNIX", 1, raising=False)
        monkeypatch.setattr(socket, "socket", factory)
        monkeypatch.setattr(module, "_peer_uid", lambda s: 502)
        monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
        for name in ("host", "win_api"):
            monkeypatch.setattr(package, name, object(), raising=False)
        monkeypatch.setattr(protocol, "read_json", Mock(side_effect=AssertionError("Windows state read")))
        protocol.send_message(remote, {"ok": True, "platform": "darwin", "capabilities": ["quit_game"]})
        protocol.send_message(remote, {"ok": True})
        protocol.send_message(remote, {"ok": True, "exists": True, "pid": 123, "foreground": True})
        assert agent.wait_until_reachable(3)
        connection = agent.connection_id
        assert connection is not None and agent.capabilities == {"quit_game"}
        info = agent.probe(window=True)
        assert info["foreground"] and info["_connection"] is connection
        remote.shutdown(socket.SHUT_WR)
        with pytest.raises(AgentError, match="closed"):
            ChildSessionInteraction(None, client=agent).send_key_down("a")
        assert [protocol.read_message(reader)[0]["cmd"] for _ in range(4)] == [
            "hello", "ping", "window_info", "key_down"]
        assert agent.attempts == 1 and factory.call_count == 1
        assert agent.connection_id is agent._sock is agent._reader is None
        assert not agent.capabilities and not agent.quit_game()
        protocol.send_message(replacement, {"ok": True, "platform": "darwin"})
        protocol.send_message(replacement, {"ok": True})
        assert agent.try_call("ping") == {"ok": True}
        assert agent.connection_id is not None and agent.connection_id is not connection
        assert not agent.quit_game()
        agent.close()


def test_shared_agent_imports_do_not_load_windows_backends():
    source = """
import builtins
import ok
from ok.util import os_support
os_support.IS_WINDOWS = False
original = builtins.__import__
def check(name, globals=None, locals=None, fromlist=(), level=0):
    if (globals or {}).get('__name__', '').startswith('ok.'):
        assert name not in {'winreg', 'msvcrt', 'win32api', 'win32security', 'win32event'}, name
        if name == 'ok.child_session':
            assert not set(fromlist or ()) & {'host', 'win_api', 'launcher'}
    return original(name, globals, locals, fromlist, level)
builtins.__import__ = check
from ok.child_session import client, protocol, macos_agent
from ok.device.capture_methods import child_session
from ok.device.interaction_methods import child_session
from ok.ui.qt import child_session
from ok.core import start_controller
"""
    subprocess.run([sys.executable, "-c", source], check=True, timeout=30)


def test_hello_passes_host_target_and_rejects_wrong_user(tmp_path, monkeypatch):
    import ok.child_session.macos_agent as module
    agent = client(tmp_path)
    peer = Mock()
    monkeypatch.setattr(socket, "AF_UNIX", 1, raising=False)
    monkeypatch.setattr(socket, "socket", Mock(return_value=peer))
    monkeypatch.setattr(module, "_peer_uid", lambda s: 999)
    with pytest.raises(AgentError, match="owner"):
        agent._connect()
    peer.sendall.assert_not_called()
    peer.close.assert_called_once()
    monkeypatch.setattr(module, "_peer_uid", lambda s: 502)
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    peer.makefile.return_value.readline.return_value = b'{"ok":true,"platform":"darwin"}\n'
    agent._connect()
    import json
    hello = json.loads(peer.sendall.call_args.args[0])
    assert hello["bundle_identifiers"] == ["org.example.fixture"]
    assert hello["title_patterns"] == ["^Test$"]
    assert not agent.quit_game()
    peer.sendall.assert_called_once()
    agent.capabilities = {"quit_game"}
    peer.makefile.return_value.readline.return_value = b'{"error":"target changed"}\n'
    assert not agent.quit_game()
    assert json.loads(peer.sendall.call_args.args[0]) == {"cmd": "quit_game"}
    agent.close()
    peer.makefile.return_value.close.assert_called_once()


def test_complete_and_truncated_frames_and_no_replay(tmp_path):
    agent = client(tmp_path)
    host, remote = socket.socketpair()
    agent._sock, agent._reader = host, host.makefile("rb")
    with remote:
        protocol.send_message(remote, {"w": 2, "h": 1}, b"abcdef")
        frame = agent.frame()
        protocol.send_message(remote, {"w": 1, "h": 2}, b"uvwxyz")
        assert agent.frame().shape == (2, 1, 3)
        assert frame.tobytes() == b"abcdef"
        remote.sendall(b'{"w": 2, "h": 1, "len": 6}\nabc')
        remote.shutdown(socket.SHUT_WR)
        with pytest.raises(AgentError, match="during a payload"):
            agent.frame()
        assert agent._sock is None
    agent._connect = Mock(side_effect=OSError("disconnected"))
    with pytest.raises(AgentError):
        ChildSessionInteraction(None, client=agent).send_key_down("a")
    agent._connect.assert_called_once()


def test_wrong_frame_size_closes_connection(tmp_path):
    agent = client(tmp_path)
    agent.request = Mock(return_value=({"w": 2, "h": 1}, b"abc"))
    agent.close = Mock()
    with pytest.raises(AgentError, match="length"):
        agent.frame()
    agent.close.assert_called_once()


@pytest.mark.skipif(sys.platform != "darwin" or not os.environ.get("OK_TEST_SWIFT"),
                    reason="opt-in macOS Swift integration")
def test_swift_socket_and_isolation(tmp_path):
    src = Path(__file__).parents[1] / "macos_child_agent"
    binary = tmp_path / "test-agent"
    subprocess.run(["swiftc", "-parse-as-library", "-D", "INTEGRATION_TEST",
                    "-target", "arm64-apple-macosx15.0", *src.glob("*.swift"),
                    src / "tests" / "Fixture.swift", "-o", binary], check=True)
    host, remote = socket.socketpair()
    with host, remote, subprocess.Popen([binary, str(remote.fileno())], pass_fds=(remote.fileno(),)) as child:
        remote.close()
        host.settimeout(5)
        with host.makefile("rb") as reader:
            protocol.send_message(host, {"cmd": "hello", "version": 1})
            assert "identity" in protocol.read_message(reader)[0]["error"]
            protocol.send_message(host, dict(client(tmp_path).target, cmd="hello", version=1))
            assert protocol.read_message(reader)[0]["capabilities"] == ["quit_game"]
            for cmd in ("ping", "frame", "key_down", "quit_game"):
                protocol.send_message(host, {"cmd": cmd})
                assert "isolated session" in protocol.read_message(reader)[0]["error"]
            host.shutdown(socket.SHUT_WR)
            assert child.wait(timeout=5) == 0
