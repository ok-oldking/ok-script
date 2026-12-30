"""Host-side client for the child-session agent."""

import mmap
import os
import socket
import struct
import threading
import time

import numpy as np

from ok.child_session import protocol
from ok.child_session.protocol import AgentError
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

CONNECT_TIMEOUT = 3
CALL_TIMEOUT = 15


class AgentClient:
    """Thread-safe connection to the agent of one project. Reconnects on demand."""

    def __init__(self, project_dir: str):
        self.project_dir = project_dir
        self._lock = threading.RLock()
        self._sock = None
        self._reader = None
        self._agent = None
        self._shm_supported = False
        self._capabilities: frozenset[str] = frozenset()
        self._shm_path = None
        self._shm_stride = 0
        self._shm_fd = None
        self._shm_mmap = None
        self.last_error = None

    @property
    def shm_supported(self) -> bool:
        return self._shm_supported

    @property
    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    def supports(self, capability: str) -> bool:
        with self._lock:
            if self._sock is None:
                try:
                    self._connect()
                except AgentError:
                    return False
            return capability in self._capabilities

    def agent_info(self):
        """The agent's state file (port, pid, session, elevated), or None."""
        return protocol.read_json(protocol.agent_file(self.project_dir))

    def _close_shm(self):
        if self._shm_mmap is not None:
            try:
                self._shm_mmap.close()
            except OSError:
                pass
            self._shm_mmap = None
        if self._shm_fd is not None:
            try:
                os.close(self._shm_fd)
            except OSError:
                pass
            self._shm_fd = None

    def _ensure_shm(self, path: str, stride: int):
        if self._shm_mmap is not None and self._shm_path == path and self._shm_stride == stride:
            return self._shm_mmap
        self._close_shm()
        fd = os.open(path, os.O_RDONLY)
        try:
            mm = mmap.mmap(fd, 0, access=mmap.ACCESS_READ)
        except Exception:
            os.close(fd)
            raise
        if len(mm) < protocol.SHM_HEADER_SIZE or mm[:4] != protocol.SHM_MAGIC:
            mm.close()
            os.close(fd)
            raise OSError('invalid shared frame ring header')
        self._shm_fd = fd
        self._shm_mmap = mm
        self._shm_path = path
        self._shm_stride = stride
        return mm

    def close(self):
        with self._lock:
            self._close_shm()
            self._shm_supported = False
            self._capabilities = frozenset()
            self._shm_path = None
            self._shm_stride = 0
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
            self._sock = None
            self._reader = None
            self._agent = None

    def _connect(self):
        info = self.agent_info()
        if not info or not info.get('port'):
            raise AgentError('child-session agent is not running')
        if self._sock is not None and self._agent == (info.get('pid'), info.get('port')):
            return
        self.close()
        try:
            sock = socket.create_connection((protocol.HOST, int(info['port'])), timeout=CONNECT_TIMEOUT)
        except OSError as e:
            raise AgentError(f'cannot reach the child-session agent: {e}') from e
        sock.settimeout(CALL_TIMEOUT)
        reader = sock.makefile('rb')
        protocol.send_message(sock, {'cmd': 'hello', 'token': info.get('token'),
                                     'version': protocol.PROTOCOL_VERSION})
        reply, _ = protocol.read_message(reader)
        if reply.get('error'):
            sock.close()
            raise AgentError(reply['error'])
        self._sock, self._reader = sock, reader
        self._agent = (info.get('pid'), info.get('port'))
        self._shm_supported = bool(reply.get('shm') and reply.get('shm_path'))
        caps = reply.get('capabilities')
        if isinstance(caps, (list, tuple, set)):
            self._capabilities = frozenset(str(c) for c in caps)
        elif reply.get('platform') == 'darwin':
            self._capabilities = frozenset({'quit_game'})
        else:
            self._capabilities = frozenset()
        if self._shm_supported:
            self._shm_path = str(reply['shm_path'])
            self._shm_stride = int(reply.get('shm_stride') or 0)
        logger.info(f'connected to child-session agent pid={info.get("pid")} session={reply.get("session")} '
                    f'elevated={reply.get("elevated")} shm={self._shm_supported}')

    def request(self, cmd: str, **kwargs):
        """Send one command; returns ``(reply, payload)``. Raises AgentError."""
        with self._lock:
            for attempt in (1, 2):
                try:
                    self._connect()
                    protocol.send_message(self._sock, dict(kwargs, cmd=cmd))
                    reply, payload = protocol.read_message(self._reader)
                    break
                except (OSError, ConnectionError, ValueError) as e:
                    self.close()
                    if attempt == 2:
                        self.last_error = str(e)
                        raise AgentError(f'child-session agent call {cmd} failed: {e}') from e
            if reply.get('error'):
                self.last_error = reply['error']
                raise AgentError(reply['error'])
            self.last_error = None
            return reply, payload

    def call(self, cmd: str, **kwargs) -> dict:
        return self.request(cmd, **kwargs)[0]

    def try_call(self, cmd: str, **kwargs):
        try:
            return self.call(cmd, **kwargs)
        except AgentError:
            return None

    def frame(self):
        with self._lock:
            try:
                self._connect()
            except AgentError:
                raise
            if self._shm_supported:
                try:
                    reply, _ = self.request('frame_shm')
                    if not reply.get('ok'):
                        return None
                    w = int(reply.get('w') or 0)
                    h = int(reply.get('h') or 0)
                    slot = int(reply.get('slot') or 0)
                    shm_path = str(reply.get('shm_path') or self._shm_path or '')
                    stride = int(reply.get('shm_stride') or self._shm_stride or 0)
                    if w <= 0 or h <= 0 or not shm_path or stride <= 0:
                        return None
                    mm = self._ensure_shm(shm_path, stride)
                    offset = protocol.SHM_HEADER_SIZE + slot * stride
                    byte_count = w * h * 3
                    if offset + byte_count > len(mm):
                        return None
                    view = np.frombuffer(mm, dtype=np.uint8, count=byte_count, offset=offset)
                    return view.reshape(h, w, 3).copy()
                except AgentError as exc:
                    if 'unknown command' in str(exc).lower():
                        self._shm_supported = False
                    else:
                        raise
                except OSError as exc:
                    logger.warning(f'child-session shm frame fallback to TCP: {exc}')
                    self._close_shm()
                    self._shm_supported = False
        reply, payload = self.request('frame')
        if not payload:
            return None
        return np.frombuffer(payload, np.uint8).reshape(reply['h'], reply['w'], 3)

    def frame_shm_preview(self, max_width: int = 1280, last_seq: int = 0):
        """Read a downscaled BGR preview directly from the zero-copy mmap ring.

        Returns ``(frame_bgr_or_None, seq, orig_w, orig_h, unchanged)``, or
        ``None`` when the agent does not support ``frame_shm``.
        """
        with self._lock:
            self._connect()
            if not self._shm_supported:
                return None
            try:
                reply, _ = self.request('frame_shm', last_seq=int(last_seq or 0))
            except AgentError as exc:
                if 'unknown command' in str(exc).lower():
                    self._shm_supported = False
                    return None
                raise
            if not reply.get('ok'):
                return (None, int(last_seq or 0), 0, 0, False)
            seq = int(reply.get('seq') or 0)
            w = int(reply.get('w') or 0)
            h = int(reply.get('h') or 0)
            if reply.get('unchanged'):
                return (None, seq or int(last_seq or 0), w, h, True)
            slot = int(reply.get('slot') or 0)
            shm_path = str(reply.get('shm_path') or self._shm_path or '')
            stride = int(reply.get('shm_stride') or self._shm_stride or 0)
            if w <= 0 or h <= 0 or not shm_path or stride <= 0:
                return (None, seq, 0, 0, False)
            try:
                mm = self._ensure_shm(shm_path, stride)
            except OSError as exc:
                logger.warning(f'child-session shm preview fallback to JPEG: {exc}')
                self._close_shm()
                self._shm_supported = False
                return None
            offset = protocol.SHM_HEADER_SIZE + slot * stride
            byte_count = w * h * 3
            if offset + byte_count > len(mm):
                return (None, seq, 0, 0, False)
            view = np.frombuffer(mm, dtype=np.uint8, count=byte_count, offset=offset).reshape(h, w, 3)
            if max_width > 0 and w > max_width:
                dst_w = int(max_width)
                dst_h = max(1, round(h * dst_w / w))
                try:
                    import cv2
                    out = cv2.resize(view, (dst_w, dst_h), interpolation=cv2.INTER_LINEAR)
                except Exception:
                    out = view.copy()
            else:
                out = view.copy()
            return (out, seq, w, h, False)

    def wait_until_reachable(self, timeout: float, exit_event=None, cancelled=None) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if (exit_event is not None and exit_event.is_set()) or (cancelled and cancelled()):
                return False
            if self.try_call('ping') is not None:
                return True
            time.sleep(1)
        return False
