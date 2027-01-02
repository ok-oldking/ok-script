"""Host-side client for the child-session agent."""

import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import BinaryIO

import numpy as np

from ok.child_session import protocol
from ok.child_session.protocol import AgentError, InputOutcomeUnknown
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

CONNECT_TIMEOUT = 3
CALL_TIMEOUT = 15
_RETRYABLE = frozenset({'ping', 'window_info', 'top_windows', 'frame'})


def _hold_key(cmd, params):
    """Match the agent's keyboard aliases and shared mouse side buttons."""
    from ok.child_session.agent_input import KEY_MAP
    from ok.device.interaction_methods.keys import get_mouse_button

    key = params.get('key', 'left')
    button = get_mouse_button(key)
    if button:
        return 'mouse', button
    if cmd.startswith('mouse_'):
        return 'mouse', key if key in ('right', 'middle') else 'left'
    key = str(key).lower()
    return 'key', KEY_MAP.get(key, key)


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
        self._sock: socket.socket | None = None
        self._reader: BinaryIO | None = None
        self._agent = None
        # Holds outlive sockets. Only a confirmed release or a new press replaces ownership.
        self._hold_owners: dict[tuple, _AgentIdentity] = {}
        # Preserve the last WTS-verified identity across a socket close for sign-out only.
        self._verified_agent = None
        # Order revocation and admission without holding this lock across I/O.
        self._dispatch_lock = threading.Lock()
        self._generation = self._socket_generation = 0
        self.connection_id: object | None = None
        self.last_error: str | None = None

    def agent_info(self):
        """The agent's state file (port, pid, session, elevated), or None."""
        return protocol.read_json(protocol.agent_file(self.project_dir))

    @property
    def verified_session(self):
        """Snapshot the last verified sign-out target without waiting for a pending call."""
        agent = self._verified_agent
        return agent.identity.session if agent is not None else None

    def invalidate_connection(self):
        """Cancel pending commands. A write already admitted may still take effect."""
        with self._dispatch_lock:
            self._generation += 1
            self.connection_id = None

        self._close_revoked()

    @contextmanager
    def _io(self):
        try:
            with self._lock:
                yield
        finally:
            # Check after unlocking so a concurrent invalidation cannot miss the handoff.
            self._close_revoked()

    def _close_revoked(self):
        if self._socket_generation != self._generation and self._lock.acquire(blocking=False):
            try:
                if self._socket_generation != self._generation:
                    self.close()
            finally:
                self._lock.release()

    def close(self):
        with self._lock:
            with self._dispatch_lock:
                if self.windows_session and self.connection_id is not None:
                    self._generation += 1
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

    def _check_generation(self, generation):
        if generation != self._generation:
            raise AgentNotReady('child-session connection changed before command dispatch')

    def _identity(self):
        from ok.child_session import host
        info = self.agent_info()
        if (not isinstance(info, dict) or type(info.get('port')) is not int or not 0 < info['port'] <= 65535
                or type(info.get('pid')) is not int or info['pid'] <= 0 or type(info.get('session')) is not int
                or not isinstance(info.get('token'), str) or not info['token']
                or ('instance' in info and (not isinstance(info['instance'], str) or not info['instance']))
                or ('project' in info and info['project'] != protocol.project_key(self.project_dir))):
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

    def _live_session(self, identity):
        from ok.child_session import win_api
        session = win_api.child_session_id()
        if self._identity() != identity:
            self._verified_agent = None
            raise AgentNotReady('child-session agent changed')
        return session

    def _validate_status(self, reply, identity, *, window=False, sign_out=False):
        session = self._live_session(identity)
        # Keep the last verified elevation across reconnects for sign-out.
        verified = self._verified_agent
        if (not isinstance(reply, dict) or reply.get('instance') != identity.instance
                or (identity.instance is not None and ('project' not in reply or 'agent_pid' not in reply))
                or reply.get('unknown', False) is not False
                or (verified is not None and verified.identity == identity
                    and reply.get('elevated') is not verified.elevated)):
            self._verified_agent = None
            raise AgentNotReady('child session, agent or elevation requirement changed')
        issue = protocol.agent_issue(reply, identity.session, self.project_dir, identity.require_admin,
                                     agent_pid=identity.agent_pid, window=window)
        if issue:
            self._verified_agent = None
        self._check_session(identity, session, sign_out=sign_out)
        self._check_generation(self._socket_generation)
        if issue:
            raise AgentNotReady(issue, reply)
        self._verified_agent = _VerifiedAgent(identity, reply['elevated'])

    def _connect(self, *, sign_out=False, expected_session=None):
        from ok.child_session import win_api

        generation = self._generation
        identity = self._identity()
        self._check_generation(generation)
        if self._verified_agent is not None and identity != self._verified_agent.identity:
            self._verified_agent = None
        if identity is None:
            self.close()
            raise AgentError('child-session agent is not running')
        if expected_session is not None and (type(expected_session) is not int
                                             or identity.session != expected_session):
            self._verified_agent = None
            raise AgentNotReady('sign-out target session changed')
        if self._sock is not None and self._agent == identity and self._socket_generation == self._generation:
            self._check_session(identity, win_api.child_session_id(), sign_out=sign_out)
            return
        self.close()
        self._socket_generation = self._generation
        try:
            self._sock = socket.create_connection((protocol.HOST, identity.port), timeout=CONNECT_TIMEOUT)
        except OSError as e:
            raise AgentError(f'cannot reach the child-session agent: {e}') from e
        try:
            self._sock.settimeout(CALL_TIMEOUT)
            self._reader = self._sock.makefile('rb')
            reply, _ = self._exchange('hello', token=identity.token, require_admin=identity.require_admin,
                                      version=protocol.PROTOCOL_VERSION)
            self._validate_status(reply, identity, sign_out=sign_out)
            with self._dispatch_lock:
                self._check_generation(self._socket_generation)
                self._agent = identity
                self.connection_id = object()
        except BaseException:
            self.close()
            raise
        logger.info(f'connected to child-session agent, agent_pid={identity.agent_pid} session={identity.session} '
                    f'elevated={reply.get("elevated")}')

    def _check_agent(self, *, sign_out=False):
        identity = self._agent
        if identity is None or self.connection_id is None or self._sock is None:
            raise AgentNotReady('missing authenticated agent identity')
        self._check_session(identity, self._live_session(identity), sign_out=sign_out)
        self._check_generation(self._socket_generation)

    def _prepare(self, cmd, params):
        # Even serialization can yield. Finish fallible preparation before
        # admitting a write so a local failure is never an unknown outcome.
        try:
            data = protocol._encode_message(dict(params, cmd=cmd))
            if self.windows_session and (cmd != 'hello' or self._agent is not None):
                self._check_agent(sign_out=cmd == 'sign_out')
        except (OSError, TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise AgentError(f'child-session {cmd} preparation failed') from exc
        return data

    def _exchange(self, cmd, /, **params):
        sock, connection = self._sock, self.connection_id
        try:
            if sock is None:
                raise AgentNotReady('missing child-session socket')
            data = self._prepare(cmd, params)
            if self.windows_session:
                with self._dispatch_lock:
                    self._check_generation(self._socket_generation)
                    if self._sock is not sock or self.connection_id is not connection:
                        raise AgentNotReady('child-session connection changed during authorization')
            # Admission above commits this one write. Revocation may now run,
            # but cannot replace the socket or discard an input acknowledgement.
            sock.sendall(data)
            reply, payload = protocol.read_message(self._reader, allow_payload=cmd == 'frame')
            if self.windows_session and self._agent is not None and cmd in ('hello', 'ping', 'window_info'):
                self._validate_status(reply, self._agent, window=cmd == 'window_info')
            elif self.windows_session and cmd == 'frame':
                self._check_agent()
            if self.windows_session and cmd == 'launch' and (
                    reply.get('unknown', False) is not False or (reply.get('ok') is True and 'error' in reply)
                    or (reply.get('ok') is not True and not reply.get('error'))):
                self.close()
                raise AgentError(f'unconfirmed {cmd} response')
        except AgentNotReady:
            self.close()
            raise
        return reply, payload

    def request(self, cmd: str, *, expected_connection=None, **kwargs):
        """Send one command; returns ``(reply, payload)``. Raises AgentError."""
        # A failed write or missing reply does not tell us whether the agent acted.
        generation = self._generation
        # Snapshot the hold before waiting for I/O. Even while disconnected,
        # a replacement agent may press the same key before this release runs.
        release_key = release_owner = None
        if self.windows_session and cmd in protocol.RELEASE_COMMANDS:
            release_key = _hold_key(cmd, kwargs)
            release_owner = self._hold_owners.get(release_key, self._agent)
        attempts = self.attempts if cmd in _RETRYABLE else 1
        with self._io():
            # A stale caller has no claim on a newer client's authenticated socket.
            if expected_connection is not None and self.connection_id is not expected_connection:
                raise AgentNotReady('child-session connection changed before command dispatch')
            if release_key is not None:
                # A press in flight when we queued may have just completed.
                owner = self._hold_owners.get(release_key)
                release_owner = release_owner or owner
                if release_owner is not None and (owner not in (None, release_owner)
                                                  or self._agent not in (None, release_owner)):
                    raise AgentNotReady('child-session agent changed before release')
            pinned = self.windows_session and cmd not in _RETRYABLE and release_owner is None
            if pinned:
                self._check_generation(generation)
            is_input = self.windows_session and (cmd in protocol.INPUT_COMMANDS or cmd == 'front')
            for attempt in range(1, attempts + 1):
                try:
                    if self.windows_session and cmd == 'sign_out':
                        self._connect(sign_out=True, expected_session=kwargs.pop('expected_session', None))
                    else:
                        self._connect()
                    if pinned:
                        self._check_generation(generation)
                    if release_owner is not None and self._agent != release_owner:
                        raise AgentNotReady('child-session agent changed before release')
                    if expected_connection is not None and self.connection_id is not expected_connection:
                        raise AgentNotReady('child-session connection changed before command dispatch')
                    if is_input:
                        return self._input_once(cmd, kwargs, release_key)
                    reply, payload = self._exchange(cmd, **kwargs)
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

    def _input_once(self, cmd, params, release_key):
        # From sendall onwards, even a failed write may have reached the agent.
        # Input commands always have a single attempt.
        press = _hold_key(cmd, params) if cmd in ('key_down', 'mouse_down') else None
        try:
            reply, payload = self._exchange(cmd, **params)
            error = reply.get('error')
            accepted = reply.get('ok') is True and 'error' not in reply
            rejected = (reply.get('ok', False) is False and isinstance(error, str) and bool(error.strip()))
            if cmd == 'front' and reply.get('ok') is False and 'error' not in reply:
                rejected = True  # Legacy foreground query returns a boolean.
            if payload or reply.get('unknown', False) is not False or not (accepted or rejected):
                raise ValueError('unconfirmed input')
        except (OSError, ValueError) as exc:
            if press is not None:
                self._hold_owners[press] = self._agent
            self.close()
            self.last_error = f'child-session {cmd} outcome unknown, input was not retried'
            logger.error(self.last_error)
            raise InputOutcomeUnknown(self.last_error) from exc
        if error:
            self.last_error = error
            raise AgentError(error)
        if press is not None:
            self._hold_owners[press] = self._agent
        elif release_key is not None:
            self._hold_owners.pop(release_key, None)
        self.last_error = None
        return reply, payload

    def call(self, cmd: str, **kwargs) -> dict:
        return self.request(cmd, **kwargs)[0]

    def window_info_with_connection(self):
        """Read the reply and its owner before another request can reconnect."""
        with self._io():
            info = self.call('window_info')
            connection = self.connection_id
            if connection is None:
                raise AgentNotReady('window connection revoked')
            return info, connection

    def try_call(self, cmd: str, **kwargs):
        try:
            return self.call(cmd, **kwargs)
        except AgentError:
            return None

    def probe(self, *, window=False):
        """Keep an unsuitable agent visible to the UI without authorizing commands."""
        with self._io():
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
        w, h = reply.get('w'), reply.get('h')
        if (type(w) is not int or type(h) is not int or w <= 0 or h <= 0 or len(payload) != w * h * 3
                or reply.get('ok', True) is not True or reply.get('unknown', False) is not False):
            raise AgentError('invalid child frame dimensions or length')
        return np.frombuffer(payload, np.uint8).reshape(h, w, 3)

    def wait_until_reachable(self, timeout: float, exit_event=None, cancelled=None) -> bool:
        def stopped():
            return (exit_event is not None and exit_event.is_set()) or (cancelled and cancelled())

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if stopped():
                return False
            # Each platform validates its own handshake and ping.
            status = self.probe()
            # Only an authenticated report from the expected agent can require manual retry.
            if status and status.get('error') == protocol.ADMIN_REQUIRED:
                return False
            if status is not None and status.get('_connection') is not None:
                return time.monotonic() < deadline and not stopped()
            time.sleep(1)
        return False
