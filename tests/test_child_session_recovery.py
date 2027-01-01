"""Exercise Windows agent admission over isolated sockets with no live desktop."""
import os
import socket
import sys
import threading
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

if sys.platform != 'win32':
    pytest.skip('Windows agent admission requires Win32 process tokens and file locks', allow_module_level=True)

from ok.child_session import agent_server, host, protocol, recovery, win_api
from ok.child_session.client import AgentClient
from ok.child_session.protocol import AgentError


@pytest.mark.parametrize('mismatch', ['user', 'session', 'elevated', None])
def test_pin_only_an_ordinary_process_for_the_same_user_and_session(monkeypatch, mismatch):
    import win32api
    import win32event
    import win32security

    process = Mock()
    monkeypatch.setattr(win32api, 'OpenProcess', Mock(return_value=process))
    monkeypatch.setattr(win_api, 'process_session_id', lambda pid: 43 if mismatch == 'session' else 42)
    monkeypatch.setattr(win32security, 'OpenProcessToken', lambda handle, rights: Mock(handle=handle))
    monkeypatch.setattr(win32security, 'ConvertSidToStringSid', str)

    def query(token, field):
        if field == win32security.TokenElevation:
            return int(mismatch == 'elevated')
        return ('another' if mismatch == 'user' and token.handle is process else 'owner'), 0

    monkeypatch.setattr(win32security, 'GetTokenInformation', query)
    monkeypatch.setattr(win32event, 'WaitForSingleObject', lambda handle, timeout: win32event.WAIT_OBJECT_0)
    with pytest.raises(AgentError) if mismatch else nullcontext():
        with recovery._ordinary_process(7, 42) as exited:
            assert not mismatch and exited(100)
    process.Close.assert_called_once()


@pytest.fixture
def pair(tmp_path, monkeypatch):
    project = str(tmp_path)
    monkeypatch.setattr(protocol, 'state_dir', lambda: project)
    monkeypatch.setattr(win_api, 'current_session_id', lambda: 42)
    monkeypatch.setattr(win_api, 'child_session_id', lambda: 42)
    monkeypatch.setattr(win_api, 'is_elevated', lambda: False)
    monkeypatch.setattr(host, 'settings', lambda: {'elevate': True})
    monkeypatch.setattr('ok.child_session.agent_input.Input', Mock())
    host.write_agent_config(project, {}, [], elevate=True)
    agent = agent_server.Agent(project, Mock())
    agent.window = Mock(hwnd=1)
    client = AgentClient(project)
    state = dict(agent._identity(), port=12345, token=agent.token)
    path = protocol.agent_file(project)
    protocol.write_json(path, state)
    executor = SimpleNamespace(current_task=None, current_job=None, exclusive_owner=None, _job_queue=[],
                               get_all_tasks=lambda: [], paused=True)
    threads = []
    sockets = []

    def connect(*args, **kwargs):
        local, remote = socket.socketpair()
        local.settimeout(2)
        sockets.append(local)
        worker = threading.Thread(target=agent.serve_connection, args=(remote,), daemon=True)
        threads.append(worker)
        worker.start()
        return local

    def join():
        threads[-1].join(2)
        assert not threads[-1].is_alive()

    def exited(timeout):
        if timeout == 0:
            return False
        join()
        assert agent.exit_event.is_set()
        os.remove(path)
        return True

    monkeypatch.setattr(socket, 'create_connection', connect)
    process = Mock(side_effect=exited)
    monkeypatch.setattr(recovery, '_ordinary_process', lambda pid, session: nullcontext(process))
    info = client.probe()
    join()
    assert info['retire_idle'] and info['elevated'] is False and 'token' not in info
    assert client.connection_id is None

    def retire():
        recovery.retire_idle(client, executor, project, 42, info, lambda: True)

    try:
        yield SimpleNamespace(agent=agent, executor=executor, project=project, state=state, path=path,
                              connect=connect, join=join, exited=exited, process=process, info=info, retire=retire)
    finally:
        client.close()
        for sock in sockets:
            sock.close()
        for thread in threads:
            thread.join(3)
            assert not thread.is_alive()


def test_idle_agent_stops_admitting_clients_and_releases_its_state(pair):
    pair.retire()
    assert pair.agent.exit_event.is_set()
    assert not os.path.exists(pair.path)
    assert not pair.agent._clients
    assert pair.process.call_args.args == (5000,)


@pytest.mark.parametrize('attr', ['current_task', 'current_job', 'exclusive_owner', '_job_queue'])
def test_local_work_prevents_retirement(pair, attr):
    setattr(pair.executor, attr, object())
    with pytest.raises(AgentError, match='busy'):
        pair.retire()
    pair.process.assert_not_called()
    assert not pair.agent.exit_event.is_set()


@pytest.mark.parametrize('command', ['frame', 'click', 'ping'])
def test_connected_client_and_inflight_work_prevent_retirement(pair, command):
    started, resume = threading.Event(), threading.Event()

    def block(*args):
        started.set()
        assert resume.wait(3)

    pair.agent.frame = block
    pair.agent.input.click.side_effect = block
    with pair.connect() as sock, sock.makefile('rb') as reader:
        protocol.send_message(sock, dict(cmd='hello', token=pair.agent.token))
        assert protocol.read_message(reader)[0]['ok']
        protocol.send_message(sock, {'cmd': command})
        if command == 'ping':
            assert protocol.read_message(reader)[0]['ok']
        else:
            assert started.wait(2)
        try:
            with pytest.raises(AgentError, match='refused'):
                pair.retire()
            assert not pair.agent.exit_event.is_set()
        finally:
            resume.set()
        if command != 'ping':
            protocol.read_message(reader)


def test_held_input_prevents_retirement_even_after_disconnect(pair):
    pair.agent.handle('key_down', {'key': 'a'})
    with pytest.raises(AgentError, match='refused'):
        pair.retire()
    assert not pair.agent.exit_event.is_set()
    pair.agent.handle('key_up', {'key': 'a'})
    pair.join()
    pair.retire()


@pytest.mark.parametrize('change', ['instance', 'project', 'legacy', 'policy', 'session', 'during', 'after'])
def test_recovery_stops_when_identity_or_policy_changes(pair, change, monkeypatch):
    if change == 'project':
        pair.info['project'] = protocol.project_key('other')
    elif change == 'legacy':
        pair.info.pop('retire_idle')
    elif change == 'policy':
        host.write_agent_config(pair.project, {}, [], elevate=False)
    elif change == 'session':
        monkeypatch.setattr(win_api, 'child_session_id', lambda: 43)
    elif change == 'instance':
        protocol.write_json(pair.path, dict(pair.state, instance='replacement'))
    elif change == 'during':
        original = pair.agent._retire_idle

        def replace(conn, req):
            protocol.write_json(pair.path, dict(pair.state, token='replacement'))
            return original(conn, req)
        pair.agent._retire_idle = replace
    else:
        def replace_after_exit(timeout):
            if timeout:
                pair.exited(timeout)
                protocol.write_json(pair.path, dict(pair.state, instance='replacement'))
            return bool(timeout)
        pair.process.side_effect = replace_after_exit
    with pytest.raises(AgentError):
        pair.retire()
    pair.join()
    assert os.path.exists(pair.path)
    assert pair.agent.exit_event.is_set() == (change == 'after')


def test_exit_timeout_never_removes_the_original_state(pair):
    pair.process.side_effect = lambda timeout: False
    with pytest.raises(AgentError, match='timed out'):
        pair.retire()
    assert protocol.read_json(pair.path) == pair.state


def test_simultaneous_clients_cannot_both_claim_idle_retirement(pair):
    sockets = [pair.connect(), pair.connect()]
    readers = [sock.makefile('rb') for sock in sockets]
    try:
        for sock, reader in zip(sockets, readers):
            protocol.send_message(sock, dict(cmd='hello', token=pair.agent.token))
            assert protocol.read_message(reader)[0]['ok']
        for sock in sockets:
            protocol.send_message(sock, dict(pair.agent._identity(), cmd='retire_idle'))
        results = [protocol.read_message(reader)[0] for reader in readers]
        assert sum(reply.get('retiring') is True for reply in results) <= 1
        assert any('busy' in reply.get('error', '') for reply in results)
    finally:
        for reader in readers:
            reader.close()
