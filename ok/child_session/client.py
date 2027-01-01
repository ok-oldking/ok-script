"""Host-side client for the child-session agent."""

import socket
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

    attempts = 2

    def __init__(self, project_dir: str):
        self.project_dir = project_dir
        self._lock = threading.RLock()
        self._sock = None
        self._reader = None
        self._agent = None
        self.last_error = None

    def agent_info(self):
        """The agent's state file (port, pid, session, elevated), or None."""
        return protocol.read_json(protocol.agent_file(self.project_dir))

    def close(self):
        with self._lock:
            if self._reader is not None:
                try:
                    self._reader.close()
                except OSError:
                    pass
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
            self._sock = None
            self._reader = None
            self._agent = None

    def _connect(self):
        from ok.child_session import host, win_api

        info = self.agent_info()
        if not isinstance(info, dict) or not info.get('port') or not info.get('token'):
            self.close()
            raise AgentError('child-session agent is not running')
        require_admin = host.settings().get('elevate', True) is not False
        identity = (info.get('pid'), info['port'], info['token'], info.get('session'), require_admin)
        if self._sock is not None and self._agent == identity:
            return
        self.close()
        try:
            self._sock = socket.create_connection((protocol.HOST, int(info['port'])), timeout=CONNECT_TIMEOUT)
        except OSError as e:
            raise AgentError(f'cannot reach the child-session agent: {e}') from e
        try:
            self._sock.settimeout(CALL_TIMEOUT)
            self._reader = self._sock.makefile('rb')
            protocol.send_message(self._sock, {'cmd': 'hello', 'token': info['token'],
                                               'version': protocol.PROTOCOL_VERSION})
            reply, _ = protocol.read_message(self._reader)
            if not isinstance(reply, dict) or reply.get('error') or reply.get('ok') is not True:
                raise AgentError('invalid child-session agent handshake')
            session = win_api.child_session_id()
            if (type(reply.get('session')) is not int or reply['session'] != session
                    or type(info.get('session')) is not int or info['session'] != session):
                raise AgentError(f'agent handshake does not match child session {session}')
            if type(reply.get('elevated')) is not bool:
                raise AgentError('agent handshake is missing valid elevation information')
            if not reply['elevated'] and (require_admin or host.settings().get('elevate', True) is not False):
                raise AgentError(f'agent in session {session} lacks required admin rights')
        except Exception:
            self.close()
            raise
        self._agent = identity
        logger.info(f'connected to child-session agent pid={info.get("pid")} session={reply.get("session")} '
                    f'elevated={reply.get("elevated")}')

    def request(self, cmd: str, **kwargs):
        """Send one command; returns ``(reply, payload)``. Raises AgentError."""
        with self._lock:
            for attempt in range(1, self.attempts + 1):
                try:
                    self._connect()
                    protocol.send_message(self._sock, dict(kwargs, cmd=cmd))
                    reply, payload = protocol.read_message(self._reader)
                    break
                except AgentError as e:
                    self.last_error = str(e)
                    raise
                except (OSError, ConnectionError, ValueError) as e:
                    self.close()
                    if attempt == self.attempts:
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
        reply, payload = self.request('frame')
        if not payload:
            return None
        return np.frombuffer(payload, np.uint8).reshape(reply['h'], reply['w'], 3)

    def wait_until_reachable(self, timeout: float, exit_event=None, cancelled=None) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if (exit_event is not None and exit_event.is_set()) or (cancelled and cancelled()):
                return False
            if self.try_call('ping') is not None:
                return True
            time.sleep(1)
        return False
