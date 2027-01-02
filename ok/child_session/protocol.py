"""Wire format and shared files between the host and the child-session agent.

Each request is one JSON line. Each reply is one JSON line; when it has ``len`` > 0,
that many bytes of payload follow (a raw BGR frame). The first request on a connection
must be ``hello`` with the agent's token. Windows status
messages identify the agent process with ``agent_pid``.

Both sessions belong to the same Windows user, so they share ``%LOCALAPPDATA%``:
- ``<key>.agent.json`` — written by the agent: port, token, pid, session, elevated.
- ``<key>.config.json`` — written by the host: game window and startup-app settings the
  agent needs before the host connects.
"""

import hashlib
import json
import os
import re
import socket
import tempfile
import time
from contextlib import contextmanager

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 8192 * 8192 * 3
HOST = '127.0.0.1'
ADMIN_REQUIRED = 'child-session agent lacks required admin rights'

RELEASE_COMMANDS = frozenset({'key_up', 'mouse_up'})
INPUT_COMMANDS = RELEASE_COMMANDS | {'click', 'mouse_down', 'move', 'move_relative', 'scroll',
                                    'swipe', 'key_down', 'send_key', 'input_text'}


class AgentError(Exception):
    """The agent replied with an error, or could not be reached."""


class InputOutcomeUnknown(AgentError):
    """Input may already have taken effect. Never retry it automatically."""


def agent_identity_issue(reply, session, project, agent_pid=None):
    """Legacy agents authenticate through the project's state file but omit project and PID."""
    if type(session) is not int or type(reply.get('session')) is not int or reply['session'] != session:
        return f'agent does not match child session {session}'
    if 'project' in reply and reply['project'] != project_key(project):
        return 'agent belongs to a different project'
    # Only legacy reports without any process or project identity may omit agent_pid.
    if any(key in reply for key in ('project', 'instance', 'agent_pid', 'pid')):
        reported = reply.get('agent_pid')
        if type(reported) is not int or reported <= 0 or (agent_pid is not None and reported != agent_pid):
            return 'child-session agent instance changed'
    return None


def agent_issue(reply, session, project, elevate, *, agent_pid=None, window=False):
    """Check a Windows hello, ping or window report. Only window reports may omit ok."""
    if not isinstance(reply, dict) or reply.get('error') or reply.get('ok', window) is not True:
        return 'invalid child-session agent response'
    issue = agent_identity_issue(reply, session, project, agent_pid)
    if issue:
        return issue
    if type(reply.get('elevated')) is not bool:
        return 'invalid child-session agent elevation'
    if elevate is not False and not reply['elevated']:
        return ADMIN_REQUIRED
    return None


def state_dir() -> str:
    base = os.environ.get('LOCALAPPDATA') or tempfile.gettempdir()
    path = os.path.join(base, 'ok-script', 'child_session')
    os.makedirs(path, exist_ok=True)
    return path


def project_key(project_dir: str) -> str:
    normalized = os.path.normcase(os.path.abspath(project_dir))
    return hashlib.sha1(normalized.encode('utf-8')).hexdigest()[:12]


def agent_file(project_dir: str) -> str:
    return os.path.join(state_dir(), f'{project_key(project_dir)}.agent.json')


def config_file(project_dir: str) -> str:
    return os.path.join(state_dir(), f'{project_key(project_dir)}.config.json')


def config_lock(project_dir: str):
    """Serialize host config replacement with agent admission across Windows sessions.

    Lock a stable sibling file because the config itself is atomically replaced.
    Closing the handle releases the byte lock, including on process exit.
    """
    return _file_lock(config_file(project_dir) + '.lock', 0.25, 0.005)


def launch_lock(project_dir: str, session: int):
    """Coordinate the two launchers without blocking agent admission or config writes."""
    return _file_lock(os.path.join(state_dir(), f'{project_key(project_dir)}.{session}.launch.lock'), 45, 0.1)


def published_instance(project_dir, session):
    state = read_json(agent_file(project_dir))
    if not isinstance(state, dict) or state.get('session') != session or state.get('elevated') is not True:
        return None
    instance = state.get('instance')
    return instance if isinstance(instance, str) and instance else None


def wait_for_publication(project_dir, session, cancelled=None, *, previous_instance=None):
    """Give a scheduled process time to publish before another launcher requests UAC.

    This only coalesces launch requests. A live handshake still decides readiness.
    """
    # A crashed agent may have left its state file in this same session.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not (cancelled and cancelled()):
        instance = published_instance(project_dir, session)
        if instance and instance != previous_instance:
            return
        time.sleep(0.1)


@contextmanager
def _file_lock(path, timeout, interval):
    import msvcrt
    with open(path, 'a+b') as lock:
        lock.seek(0)
        deadline = time.monotonic() + timeout
        while True:
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(interval)
        yield


def read_json(path: str):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_json(path: str, data) -> None:
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def class_patterns_to_json(patterns):
    """``top_hwnd_class`` as JSON: a string stays an exact class name, a compiled
    pattern becomes ``{'regex': pattern}``. None when not configured."""
    if patterns is None:
        return None
    if not isinstance(patterns, (list, tuple)):
        patterns = [patterns]
    result = []
    for pattern in patterns:
        if isinstance(pattern, str):
            result.append(pattern)
        elif hasattr(pattern, 'pattern'):
            result.append({'regex': pattern.pattern})
    return result or None


def class_patterns_from_json(patterns):
    """The reverse of ``class_patterns_to_json``, in the form ``find_hwnd`` matches."""
    if not patterns:
        return None
    result = []
    for pattern in patterns:
        if isinstance(pattern, str):
            result.append(pattern)
        elif isinstance(pattern, dict) and isinstance(pattern.get('regex'), str):
            result.append(re.compile(pattern['regex']))
    return result or None


def _encode_message(message: dict, payload: bytes | None = None) -> bytes:
    if payload:
        message = dict(message, len=len(payload))
    data = json.dumps(message, ensure_ascii=False).encode('utf-8') + b'\n'
    return data + payload if payload else data


def send_message(sock: socket.socket, message: dict, payload: bytes | None = None) -> None:
    sock.sendall(_encode_message(message, payload))


def _unique_fields(pairs):
    # json.loads normally keeps the last value, hiding conflicting input
    # parameters or an earlier "unknown": true in an acknowledgement.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('duplicate message field')
    return fields


def parse_message_line(line: bytes) -> dict:
    """A partial write followed by EOF must never count as a request or an ack."""
    if not line.endswith(b'\n'):
        raise ValueError('incomplete message')
    try:
        message = json.loads(line, object_pairs_hook=_unique_fields)
    except RecursionError as exc:
        raise ValueError('invalid message nesting') from exc
    if not isinstance(message, dict):
        raise ValueError('invalid message')
    return message


def read_message(reader, *, allow_payload=True, max_payload=MAX_FRAME_BYTES):
    """Read one reply from a binary file object; returns ``(message, payload)``."""
    line = reader.readline()
    if not line:
        raise ConnectionError('agent closed the connection')
    message = parse_message_line(line)
    length = message.get('len', 0)
    if type(length) is not int or not 0 <= length <= max_payload or (length and not allow_payload):
        raise ValueError('invalid agent payload length')
    payload = b''
    while len(payload) < length:
        chunk = reader.read(length - len(payload))
        if not chunk:
            raise ConnectionError('agent closed the connection during a payload')
        payload += chunk
    return message, payload
