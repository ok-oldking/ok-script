"""Client for the optional macOS agent. The agent runs in an existing Aqua session."""
from dataclasses import asdict
import os
import socket

from ok.child_session import protocol
from ok.child_session.client import AgentClient, CALL_TIMEOUT
from ok.child_session.protocol import AgentError
from ok.device.window_target.selection import WindowMatchHints


def _peer_uid(sock):
    # Darwin exposes getpeereid in libc but not in Python's socket module.
    import ctypes

    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    if ctypes.CDLL(None).getpeereid(sock.fileno(), ctypes.byref(uid), ctypes.byref(gid)):
        raise AgentError("cannot verify child agent owner")
    return uid.value


class MacOSAgentClient(AgentClient):
    # A disconnected command may already have posted an event. Never replay it.
    attempts = 1
    strict_input = True
    windows_session = False

    def __init__(self, config, target):
        path = config.get("socket_path")
        uid = config.get("agent_uid")
        if not path or not os.path.isabs(path) or type(uid) is not int or uid <= 0:
            raise ValueError("child_session needs an absolute socket_path and positive agent_uid")
        hints = WindowMatchHints.from_mapping(target)
        if not (hints.bundle_identifiers or hints.application_names) or hints.allowed_layers != (0,):
            raise ValueError("Child Session requires a configured application and layer zero")
        super().__init__(os.path.dirname(path))
        self.path = path
        self.uid = uid
        self.target = asdict(hints)
        self.capabilities = frozenset()

    def _connect(self):
        if self._sock is not None:
            return
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock = sock
        try:
            sock.settimeout(CALL_TIMEOUT)
            sock.connect(self.path)
            if _peer_uid(sock) != self.uid or self.uid == os.getuid():
                raise AgentError("unexpected child agent owner")
            self._reader = sock.makefile("rb")
            protocol.send_message(sock, dict(self.target, cmd="hello", version=protocol.PROTOCOL_VERSION))
            reply, _ = protocol.read_message(self._reader)
            if not reply.get("ok") or reply.get("platform") != "darwin":
                raise AgentError(reply.get("error") or "invalid child agent handshake")
            self.capabilities = frozenset(reply.get("capabilities", ()))
            self.connection_id = object()
        except Exception:
            self.close()
            raise

    def close(self):
        with self._lock:
            super().close()
            self.capabilities = frozenset()

    def quit_game(self):
        """Only request a graceful quit of the bound target, never kill a local fallback."""
        with self._lock:
            if self._sock is None or "quit_game" not in self.capabilities:
                return False
            return bool((self.try_call("quit_game") or {}).get("ok"))

    def frame(self):
        reply, payload = self.request("frame")
        w, h = reply.get("w"), reply.get("h")
        if (type(w) is not int or type(h) is not int or not 0 < w <= 8192 or not 0 < h <= 8192
                or len(payload) != w * h * 3):
            self.close()
            raise AgentError("invalid child frame dimensions or length")
        import numpy as np
        return np.frombuffer(payload, np.uint8).reshape(h, w, 3).copy()
