"""Cooperative retirement of an idle Windows agent after an elevation change."""

import os
import socket
from contextlib import contextmanager

from ok.child_session import host, protocol, win_api
from ok.child_session.client import CONNECT_TIMEOUT
from ok.child_session.protocol import AgentError


class AgentBusy(AgentError):
    """Existing work or clients prevent safe retirement."""


@contextmanager
def _ordinary_process(pid, session):
    """Pin the original process for the entire exchange, including the exit wait."""
    import win32api
    import win32con
    import win32event
    import win32process
    import win32security

    def owner(process, *, ordinary=False):
        token = win32security.OpenProcessToken(process, win32security.TOKEN_QUERY)
        try:
            if ordinary and win32security.GetTokenInformation(token, win32security.TokenElevation):
                raise AgentError('agent process is already elevated')
            sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
            return win32security.ConvertSidToStringSid(sid)
        finally:
            token.Close()

    process = win32api.OpenProcess(win32con.SYNCHRONIZE | win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    try:
        if (win_api.process_session_id(pid) != session
                or owner(process, ordinary=True) != owner(win32api.GetCurrentProcess())):
            raise AgentError('agent user or Windows session changed')

        def exited(timeout):
            if win32event.WaitForSingleObject(process, timeout) != win32event.WAIT_OBJECT_0:
                return False
            if win32process.GetExitCodeProcess(process) != 0:
                raise AgentError('original agent exited abnormally')
            return True

        yield exited
    finally:
        process.Close()


def require_idle(executor):
    # Observe both sides of the queue handoff together. A settings change
    # can run on the GUI thread and must not wait behind a busy scheduler.
    lock = getattr(executor, 'lock', None)
    if lock is not None and not lock.acquire(blocking=False):
        raise AgentBusy('agent busy: executor state is changing')
    try:
        if (executor is None or executor.current_task is not None or executor.current_job is not None
                or executor.exclusive_owner is not None or executor._job_queue
                or getattr(executor, 'onetime_task_queue', None)
                or any(t.enabled for t in getattr(executor, 'onetime_tasks', ()))
                or any(t.running or t.enabled and not executor.paused for t in executor.get_all_tasks())):
            raise AgentBusy('agent busy: stop active tasks and jobs before retrying')
    finally:
        if lock is not None:
            lock.release()


@contextmanager
def _reserve_client(client):
    # A business call may be waiting for input or capture. Do not queue behind
    # it and then interpret its recently released socket as an idle observation.
    if not client._lock.acquire(blocking=False):
        raise AgentBusy('agent busy: client request in progress')
    try:
        if client.connection_id is not None:
            raise AgentBusy('agent busy: client still connected')
        yield
    finally:
        client._lock.release()


def retire_idle(client, executor, project, session, info, current):
    """Use a single authenticated control exchange. Never reconnect to send a retirement."""
    key = protocol.project_key(project)
    if (not isinstance(info, dict) or info.get('retire_idle') is not True
            or not isinstance(info.get('instance'), str) or not info['instance']
            or type(info.get('agent_pid')) is not int or info['agent_pid'] <= 0 or info.get('project') != key
            or type(session) is not int or session <= 0 or type(info.get('session')) is not int
            or info['session'] != session or info.get('elevated') is not False
            or protocol.project_key(client.project_dir) != key):
        raise AgentError('cannot confirm agent identity or idle retirement support')
    expected = {k: info[k] for k in ('agent_pid', 'session', 'project', 'instance', 'elevated')}

    def check_current():
        if (not current() or win_api.child_session_id() != session
                or host.settings().get('elevate', True) is not True):
            raise AgentError('agent recovery cancelled: session or elevation policy changed')
        require_idle(executor)

    def matches(reply):
        return (isinstance(reply, dict) and reply.get('ok') is True and 'error' not in reply
                and reply.get('unknown', False) is False and reply.get('busy', False) is False
                and all(type(reply.get(k)) is type(v) and reply[k] == v for k, v in expected.items()))

    check_current()
    identity = client._identity()
    if (identity is None or identity.agent_pid != expected['agent_pid']
            or identity.instance != expected['instance'] or identity.session != session or not identity.require_admin):
        raise AgentError('agent changed before recovery')
    with _ordinary_process(identity.agent_pid, session) as exited:
        try:
            with _reserve_client(client), \
                    socket.create_connection((protocol.HOST, identity.port), timeout=CONNECT_TIMEOUT) as conn, \
                    conn.makefile('rb') as reader:
                check_current()
                if client._identity() != identity:
                    raise AgentError('agent changed before recovery handshake')
                protocol.send_message(conn, dict(cmd='hello', token=identity.token, version=protocol.PROTOCOL_VERSION))
                hello, _ = protocol.read_message(reader, allow_payload=False)
                if not matches(hello) or hello.get('retire_idle') is not True:
                    raise AgentError('agent changed or cannot retire safely')
                check_current()
                if client._identity() != identity or exited(0):
                    raise AgentError('agent changed during recovery')
                protocol.send_message(conn, dict(expected, cmd='retire_idle'))
                reply, _ = protocol.read_message(reader, allow_payload=False)
                if reply.get('busy') is True:
                    raise AgentBusy(f"agent refused recovery: {reply.get('error') or 'agent busy'}")
                if not matches(reply) or reply.get('retiring') is not True:
                    raise AgentError('agent refused recovery: identity or elevation policy changed')
        except (OSError, ValueError) as exc:
            raise AgentError('could not confirm agent retirement') from exc
        # Keep the process pinned, but never hold the business socket lock
        # while waiting for the process and its singleton handle to go away.
        if not exited(5000):
            raise AgentError('timed out waiting for the original agent to exit')
        check_current()
        try:
            os.stat(protocol.agent_file(project))
        except FileNotFoundError:
            return
        raise AgentError('agent state still exists or has been replaced')
