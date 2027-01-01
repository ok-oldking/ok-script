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
