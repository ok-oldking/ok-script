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
        yield lambda timeout: win32event.WaitForSingleObject(process, timeout) == win32event.WAIT_OBJECT_0
    finally:
        process.Close()


def require_idle(executor):
    if (executor is None or executor.current_task is not None or executor.current_job is not None
            or executor.exclusive_owner is not None or executor._job_queue
            or any(t.running or t.enabled and not executor.paused for t in executor.get_all_tasks())):
        raise AgentBusy('agent busy: stop active tasks and jobs before retrying')


def retire_idle(client, executor, project, session, info, current):
    """Use a single authenticated control exchange. Never reconnect to send a retirement."""
    key = protocol.project_key(project)
    expected = {k: info.get(k) for k in ('pid', 'session', 'project', 'instance', 'elevated')}
    if (info.get('retire_idle') is not True or not expected['instance'] or expected['project'] != key
            or expected['session'] != session or expected['elevated'] is not False
            or protocol.project_key(client.project_dir) != key):
        raise AgentError('cannot confirm agent identity or idle retirement support')

    def check_current():
        if (not current() or win_api.child_session_id() != session
                or host.settings().get('elevate', True) is not True):
            raise AgentError('agent recovery cancelled: session or elevation policy changed')
        require_idle(executor)

    def matches(reply):
        return (isinstance(reply, dict) and reply.get('ok') is True and not reply.get('error')
                and all(reply.get(k) == v for k, v in expected.items()))

    check_current()
    with client._lock:
        identity = client._identity()
        if (identity is None or identity.pid != expected['pid'] or identity.instance != expected['instance']
                or identity.session != session or not identity.require_admin or client.connection_id is not None):
            raise AgentError('agent changed before recovery')
        with _ordinary_process(identity.pid, session) as exited:
            with socket.create_connection((protocol.HOST, identity.port), timeout=CONNECT_TIMEOUT) as conn, \
                    conn.makefile('rb') as reader:
                protocol.send_message(conn, dict(cmd='hello', token=identity.token, version=protocol.PROTOCOL_VERSION))
                hello, _ = protocol.read_message(reader)
                if not matches(hello) or hello.get('retire_idle') is not True:
                    raise AgentError('agent changed or cannot retire safely')
                check_current()
                if client._identity() != identity or exited(0):
                    raise AgentError('agent changed during recovery')
                protocol.send_message(conn, dict(expected, cmd='retire_idle'))
                reply, _ = protocol.read_message(reader)
                if not matches(reply) or reply.get('retiring') is not True:
                    if isinstance(reply, dict) and reply.get('busy') is True:
                        raise AgentBusy('agent refused recovery: another client or input is active')
                    raise AgentError('agent refused recovery: identity or elevation policy changed')
            # Process exit also releases the session-local singleton handle.
            if not exited(5000):
                raise AgentError('timed out waiting for the original agent to exit')
            check_current()
            try:
                os.stat(protocol.agent_file(project))
            except FileNotFoundError:
                return
            raise AgentError('agent state still exists or has been replaced')
