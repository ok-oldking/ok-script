"""Wire format and shared files between the host and the child-session agent.

Each request is one JSON line. Each reply is one JSON line; when it has ``len`` > 0,
that many bytes of payload follow (a raw BGR frame). The first request on a connection
must be ``hello`` with the agent's token.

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
import sys
import tempfile

PROTOCOL_VERSION = 1
HOST = '127.0.0.1'
SHM_MAGIC = b'OKSH'
SHM_VERSION = 1
SHM_HEADER_SIZE = 64


class AgentError(Exception):
    """The agent replied with an error, or could not be reached."""


def project_dir() -> str:
    override = os.environ.get('OK_CHILD_SESSION_PROJECT')
    if override:
        return os.path.abspath(override)
    return os.path.abspath(os.getcwd())


def state_dir() -> str:
    override = os.environ.get('OK_CHILD_SESSION_DIR')
    if override:
        os.makedirs(override, exist_ok=True)
        return override
    if sys.platform == 'darwin':
        path = '/Users/Shared/ok-script/child_session'
        os.makedirs(path, exist_ok=True)
        try:
            os.chmod('/Users/Shared/ok-script', 0o777)
            os.chmod(path, 0o777)
        except OSError:
            pass
        return path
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


def shm_file(project_dir: str) -> str:
    return os.path.join(state_dir(), f'{project_key(project_dir)}.frames.shm')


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
    if sys.platform == 'darwin':
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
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


def send_message(sock: socket.socket, message: dict, payload=None) -> None:
    if payload:
        message = dict(message, len=len(payload))
    data = json.dumps(message, ensure_ascii=False).encode('utf-8') + b'\n'
    sock.sendall(data)
    if payload:
        sock.sendall(payload)


def read_message(reader):
    """Read one reply from a binary file object; returns ``(message, payload)``."""
    line = reader.readline()
    if not line:
        raise ConnectionError('agent closed the connection')
    message = json.loads(line)
    length = int(message.get('len') or 0)
    if length <= 0:
        return message, b''
    buf = bytearray(length)
    view = memoryview(buf)
    received = 0
    while received < length:
        n = reader.readinto(view[received:])
        if not n:
            raise ConnectionError('agent closed the connection during a payload')
        received += n
    return message, buf
