"""Host-side client for the child-session agent."""

import socket
import threading
import time
from dataclasses import dataclass, field

import numpy as np

from ok.child_session import protocol
from ok.child_session.protocol import AgentError
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

CONNECT_TIMEOUT = 3
CALL_TIMEOUT = 15


@dataclass(frozen=True)
class _AgentIdentity:
    agent_pid: int
    port: int
    token: str = field(repr=False)
    session: int
    require_admin: bool
    instance: str | None


@dataclass(frozen=True)
class _VerifiedAgent:
    identity: _AgentIdentity
    elevated: bool


class AgentNotReady(AgentError):
    """An agent answered, but cannot be used for business commands."""

    def __init__(self, reason, reply=None):
        super().__init__(reason)
        self.status = {'error': reason}
        if isinstance(reply, dict):
            for field in ('session', 'elevated', 'project', 'agent_pid', 'version', 'instance'):
                if field in reply:
                    self.status[field] = reply[field]


class AgentClient:
    """Thread-safe connection to the agent of one project. Reconnects on demand."""

    attempts = 2
    windows_session = True

    def __init__(self, project_dir: str):
        self.project_dir = project_dir
        self._lock = threading.RLock()
        self._sock = None
        self._reader = None
        self._agent = None
        # Preserve the last WTS-verified identity across a socket close for sign-out only.
        self._verified_agent = None
        self.connection_id = None
        self.last_error = None

    def agent_info(self):
        """The agent's state file (port, pid, session, elevated), or None."""
        return protocol.read_json(protocol.agent_file(self.project_dir))

    @property
    def verified_session(self):
        """Snapshot the last verified sign-out target without waiting for a pending call."""
        agent = self._verified_agent
        return agent.identity.session if agent is not None else None

    def close(self):
        with self._lock:
            self.connection_id = None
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

    def _identity(self):
        from ok.child_session import host
        info = self.agent_info()
        if (not isinstance(info, dict) or type(info.get('port')) is not int or not 0 < info['port'] <= 65535
                or type(info.get('pid')) is not int or info['pid'] <= 0 or type(info.get('session')) is not int
                or not isinstance(info.get('token'), str) or not info['token']):
            return None
        return _AgentIdentity(info['pid'], info['port'], info['token'], info['session'],
                              host.settings().get('elevate', True) is not False, info.get('instance'))

    def _check_session(self, identity, session, *, sign_out=False):
        if type(session) is int and session == identity.session:
            return
        # TermService may be down. Never infer the target from a state file alone.
        verified = self._verified_agent
        if session is None and sign_out and verified is not None and verified.identity == identity:
            return
        if session is not None:
            self._verified_agent = None
        raise AgentNotReady('Windows child session changed')

    def _validate_status(self, reply, identity, *, window=False, sign_out=False):
        from ok.child_session import win_api
        session = win_api.child_session_id()
        # Check the report even if WTS disappeared while the request was in flight.
        # Only a consistent report may preserve a previously verified sign-out target.
        verified = self._verified_agent
        if (self._identity() != identity or not isinstance(reply, dict)
                or reply.get('instance') != identity.instance
                or (verified is not None and verified.identity == identity
                    and reply.get('elevated') is not verified.elevated)):
            self._verified_agent = None
            raise AgentNotReady('child session, agent or elevation requirement changed')
        issue = protocol.agent_issue(reply, identity.session, self.project_dir, identity.require_admin,
                                     agent_pid=identity.agent_pid, window=window)
        if issue:
            self._verified_agent = None
        self._check_session(identity, session, sign_out=sign_out)
        if issue:
            error = AgentNotReady(issue, reply)
            if (identity.require_admin and reply.get('elevated') is False and reply.get('retire_idle') is True
                    and isinstance(identity.instance, str) and identity.instance
                    and reply.get('agent_pid') == identity.agent_pid and 'project' in reply
                    and protocol.agent_issue(reply, identity.session, self.project_dir, False,
                                             agent_pid=identity.agent_pid) is None):
                error.status['retire_idle'] = True
            raise error
        self._verified_agent = _VerifiedAgent(identity, reply['elevated'])

    def _connect(self, *, sign_out=False, expected_session=None):
        from ok.child_session import win_api

        identity = self._identity()
        if self._verified_agent is not None and identity != self._verified_agent.identity:
            self._verified_agent = None
        if identity is None:
            self.close()
            raise AgentError('child-session agent is not running')
        if expected_session is not None and (type(expected_session) is not int
                                             or identity.session != expected_session):
            self._verified_agent = None
            raise AgentNotReady('sign-out target session changed')
        if self._sock is not None and self._agent == identity:
            self._check_session(identity, win_api.child_session_id(), sign_out=sign_out)
            return
        self.close()
        try:
            self._sock = socket.create_connection((protocol.HOST, identity.port), timeout=CONNECT_TIMEOUT)
        except OSError as e:
            raise AgentError(f'cannot reach the child-session agent: {e}') from e
        try:
            self._sock.settimeout(CALL_TIMEOUT)
            self._reader = self._sock.makefile('rb')
            protocol.send_message(self._sock, {'cmd': 'hello', 'token': identity.token,
                                               'require_admin': identity.require_admin,
                                               'version': protocol.PROTOCOL_VERSION})
            reply, _ = protocol.read_message(self._reader)
            self._validate_status(reply, identity, sign_out=sign_out)
        except Exception:
            self.close()
            raise
        self._agent = identity
        self.connection_id = object()
        logger.info(f'connected to child-session agent, agent_pid={identity.agent_pid} session={identity.session} '
                    f'elevated={reply.get("elevated")}')

    def request(self, cmd: str, *, expected_connection=None, **kwargs):
        """Send one command; returns ``(reply, payload)``. Raises AgentError."""
        # A failed write or missing reply does not tell us whether the agent acted.
        attempts = self.attempts if cmd in ('ping', 'window_info', 'top_windows', 'frame') else 1
        with self._lock:
            for attempt in range(1, attempts + 1):
                try:
                    if self.windows_session and cmd == 'sign_out':
                        self._connect(sign_out=True, expected_session=kwargs.pop('expected_session', None))
                    else:
                        self._connect()
                    if expected_connection is not None and self.connection_id is not expected_connection:
                        raise AgentNotReady('child-session connection changed before command dispatch')
                    protocol.send_message(self._sock, dict(kwargs, cmd=cmd))
                    reply, payload = protocol.read_message(self._reader)
                    if self.windows_session and cmd in ('hello', 'ping', 'window_info'):
                        if self._agent is None:
                            raise AgentNotReady('missing authenticated agent identity')
                        self._validate_status(reply, self._agent, window=cmd == 'window_info')
                    break
                except AgentError as e:
                    if isinstance(e, AgentNotReady):
                        self.close()
                    self.last_error = str(e)
                    raise
                except (OSError, ConnectionError, ValueError) as e:
                    self.close()
                    if attempt == attempts:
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

    def probe(self, *, window=False):
        """Keep an unsuitable agent visible to the UI without authorizing commands."""
        with self._lock:
            try:
                info = self.call('window_info' if window else 'ping')
            except AgentNotReady as exc:
                return exc.status
            except AgentError:
                return None
            return dict(info, _connection=self.connection_id)

    def frame(self):
        reply, payload = self.request('frame')
        if not payload:
            return None
        return np.frombuffer(payload, np.uint8).reshape(reply['h'], reply['w'], 3)

    def wait_until_reachable(self, timeout: float, exit_event=None, cancelled=None) -> bool:
        def stopped():
            return (exit_event is not None and exit_event.is_set()) or (cancelled and cancelled())

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if stopped():
                return False
            # Each platform validates its own handshake and ping.
            if self.try_call('ping') is not None:
                return time.monotonic() < deadline and not stopped()
            time.sleep(1)
        return False
