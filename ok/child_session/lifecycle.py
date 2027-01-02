"""Optional Windows startup isolation. The separate owner survives a host crash."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

if __name__ == '__main__' and not __package__:
    # Portable Python may ignore the working directory and PYTHONPATH.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ok.child_session import protocol, startup_entries as entries, win_api


def directory():
    return Path(protocol.state_dir()) / 'startup-isolation'


def pending():
    return (directory() / 'pending.json').exists()


def _idle():
    import win32ts
    console = win_api.current_session_id()
    return (console > 0 and console == win32ts.WTSGetActiveConsoleSessionId()
            and win_api.child_session_id(strict=True) is None
            and all(row['SessionId'] in (0, console) or row['State'] == 6
                    for row in win32ts.WTSEnumerateSessions()))


def _write(path, data):
    protocol.write_json(path, data)
    if protocol.read_json(path) != data:
        raise OSError('Cannot verify startup state')


def _save(records):
    import win32crypt
    blob = win32crypt.CryptProtectData(json.dumps(records).encode(), 'ok-script startup', None, None, None, 1)
    _write(directory() / 'pending.json', {'data': base64.b64encode(blob).decode()})
    if _load() != records:
        raise OSError('Cannot verify backup')


def _load():
    import win32crypt
    saved = protocol.read_json(directory() / 'pending.json')
    description, data = win32crypt.CryptUnprotectData(base64.b64decode(saved['data'], validate=True),
                                                      None, None, None, 1)
    if description != 'ok-script startup':
        raise ValueError('Invalid startup backup')
    return json.loads(data)


def backup_stamp():
    return (directory() / 'pending.json').stat().st_mtime_ns


def unconfirmed_runs():
    """Expose names only, never the saved Run command or its arguments."""
    return [(r['row'][1], r['row'][2]) for r in _load()
            if r['row'][0] == 'Run' and r.get('intent') and not r.get('applied') and not r.get('done')]


def _held(index):
    return directory() / f'held-{index}.lnk'


def _apply(rows):
    if not rows or pending() or any(directory().glob('held-*.lnk')) or not _idle():
        raise RuntimeError('Startup isolation requires an idle console')
    current, errors = entries.scan({row[0] for row in rows})
    if errors or len({(r[0], r[1].casefold()) for r in rows}) != len(rows):
        raise ValueError('Incomplete or ambiguous selection')
    records = [dict(row=list(row), original=current[tuple(row)]) for row in rows]
    for index, record in enumerate(records):
        if not _idle():
            raise RuntimeError('Windows session changed')
        # Persist intent first. A crash between a write and its verification must
        # not be interpreted as permission to recreate a deleted Run value.
        record['intent'] = True
        _save(records)
        entries.change(record, _held(index))
        _save(records)


def _restore():
    records = _load()
    for index in reversed(range(len(records))):
        record = records[index]
        if not record.get('intent') or record.get('done'):
            continue
        if not _idle():
            return False
        try:
            entries.change(record, _held(index), restore=True)
        except Exception:
            continue  # Keep the journal and still restore unrelated items.
        record['done'] = True
        _save(records)
    if any(r.get('intent') and not r.get('done') for r in records):
        return False
    (directory() / 'pending.json').unlink()
    return True


def _wait_for_logoff():
    # Neither an RDP disconnect nor a failed WTS query proves sign-out.
    while True:
        try:
            if _idle():
                time.sleep(1)
                if _idle():
                    return
        except Exception:
            pass
        time.sleep(1)


def _watch(owner, prefix):
    import win32event
    while win32event.WaitForSingleObject(owner, 250) == 258:
        if prefix.with_suffix('.end').exists():
            break
        if prefix.with_suffix('.connected').exists():
            try:
                if _idle():
                    break
            except Exception:
                continue


def _digest(rows):
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def _worker(parent, token, digest):
    import msvcrt
    import win32api
    import win32event
    if uuid.UUID(token).hex != token:
        raise ValueError('Invalid startup request')
    prefix = directory() / token
    with (directory() / 'owner.lock').open('a+b') as lock:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        if not parent:
            if pending() and _idle():
                _wait_for_logoff()
                _restore()
            return
        if pending():
            raise RuntimeError('Unresolved startup backup')
        owner = win32api.OpenProcess(0x100000, False, parent)
        try:
            rows = protocol.read_json(prefix.with_suffix('.request'))
            if _digest(rows) != digest:
                raise ValueError('Startup request changed')
            if win32event.WaitForSingleObject(owner, 0) != 258 or prefix.with_suffix('.end').exists():
                return
            _apply(rows)
            prefix.with_suffix('.ready').touch(exist_ok=False)
            _watch(owner, prefix)
        finally:
            owner.Close()
            if pending():
                _wait_for_logoff()
                _restore()
            for suffix in ('.request', '.ready', '.connected', '.end'):
                prefix.with_suffix(suffix).unlink(missing_ok=True)


def _launch(parent, token, digest='-'):
    return subprocess.Popen([sys.executable, '-I', '-B', str(Path(__file__).resolve()), str(parent), token, digest],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW)


def recover():
    if pending():
        return _launch(0, uuid.uuid4().hex)


class StartupIsolation:
    """One confirmed selection. The host never writes Windows startup settings."""

    def __init__(self, rows):
        self.rows = [list(row) for row in rows]
        self.prefix = directory() / uuid.uuid4().hex
        self.process = None
        self.session_id = None

    def prepare(self):
        if not self.rows or pending() or not _idle():
            raise RuntimeError('Startup isolation unavailable')
        directory().mkdir(parents=True, exist_ok=True)
        request = self.prefix.with_suffix('.request')
        _write(request, self.rows)
        try:
            self.process = _launch(os.getpid(), self.prefix.name, _digest(self.rows))
        except Exception:
            request.unlink(missing_ok=True)
            raise

    def ready(self):
        if self.process.poll() is not None:
            raise RuntimeError('Startup preparation failed')
        if not self.prefix.with_suffix('.ready').exists():
            return False
        records = _load()
        if (self.rows != [r['row'] for r in records] or not all(r.get('applied') for r in records)
                or not _idle() or self.process.poll() is not None):
            raise RuntimeError('Startup verification failed')
        return True

    def connected(self):
        self.session_id = win_api.child_session_id(strict=True)
        self.prefix.with_suffix('.connected').touch()

    def can_reconnect(self):
        # Restarting TermService drops the viewer, not necessarily the session.
        return (self.session_id is not None and self.process.poll() is None
                and win_api.child_session_id(strict=True) == self.session_id
                and pending() and not self.prefix.with_suffix('.end').exists())

    def release(self):
        if self.process is not None and self.process.poll() is None:
            self.prefix.with_suffix('.end').touch()


if __name__ == '__main__':
    _worker(int(sys.argv[1]), sys.argv[2], sys.argv[3])
