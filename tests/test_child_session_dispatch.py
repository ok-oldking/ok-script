"""Deterministic host revocation races, without a desktop or a live agent."""

import io
import json
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ok.child_session import client, protocol


class Peer:
    """One binary transport per handshake. Account separately for writes and effects."""

    def __init__(self, state):
        self.state = state
        self.reader = io.BytesIO()

    def settimeout(self, timeout):
        pass

    def makefile(self, mode):
        assert mode == 'rb'
        return self.reader

    def close(self):
        self.reader.close()

    def sendall(self, data):
        state = self.state
        state.writes.append((self, data))
        request, payload = protocol.read_message(io.BytesIO(data), allow_payload=False)
        cmd = request['cmd']
        state.received.append(cmd)
        identity = dict(state.status, instance=state.info['instance'])
        if cmd in ('hello', 'ping'):
            if cmd == 'hello':
                assert request['token'] == state.info['token'] and request['require_admin']
            reply = identity
        elif cmd == 'window_info':
            state.window()
            reply = dict(identity, exists=True, hwnd=4, width=17, height=11)
        else:
            state.effects.append(cmd)
            state.after_effect()
            if state.lose_reply:
                return
            reply = dict(ok=True)
        self.reader.seek(0)
        self.reader.truncate()
        if cmd == 'click' and state.receipt is not None:
            self.reader.write(state.receipt)
            self.reader.seek(0)
            return
        self.reader.write(json.dumps(reply).encode() + b'\n')
        self.reader.seek(0)


@pytest.fixture
def wire(monkeypatch):
    import ok.child_session as package

    state = SimpleNamespace(info=dict(pid=5, port=123, token='auth', session=2, instance='first'),
                            status=dict(ok=True, agent_pid=5, session=2, elevated=True,
                                        project=protocol.project_key('project')),
                            writes=[], received=[], effects=[], after_effect=Mock(), window=Mock(),
                            lose_reply=False, receipt=None)
    state.host = Mock(settings=lambda: {'elevate': True})
    monkeypatch.setattr(package, 'host', state.host, raising=False)
    monkeypatch.setattr(package, 'win_api', Mock(child_session_id=lambda: 2), raising=False)
    monkeypatch.setattr(socket, 'create_connection', lambda *args, **kwargs: Peer(state))
    monkeypatch.setattr(client.AgentClient, 'agent_info', lambda self: state.info.copy())
    state.agent = client.AgentClient('project')
    yield state
    state.agent.close()
    assert [protocol.parse_message_line(data)['cmd'] for _, data in state.writes] == state.received


class Pause:
    """Stop the worker on the nth visit to a system or transport boundary."""

    def __init__(self, visit=1):
        self.remaining = visit
        self.entered = threading.Event()
        self.resume = threading.Event()

    def __call__(self):
        self.remaining -= 1
        if not self.remaining:
            self.entered.set()
            assert self.resume.wait(5)

    def race(self, action, interrupt):
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(action)
            try:
                assert self.entered.wait(3)
                interrupt()
            finally:
                self.resume.set()
            return pending.exception(3)


@pytest.mark.parametrize('cmd', ['hello', 'ping', 'window_info'])
@pytest.mark.parametrize('invalid', ['missing', 'mismatch'])
def test_matching_pid_cannot_substitute_for_agent_pid(wire, cmd, invalid):
    if cmd != 'hello':
        wire.agent.call('ping')
    wire.status['pid'] = wire.info['pid']
    if invalid == 'missing':
        del wire.status['agent_pid']
    else:
        wire.status['agent_pid'] += 1
    with pytest.raises(client.AgentNotReady):
        wire.agent.call('click' if cmd == 'hello' else cmd)
    assert wire.agent.connection_id is None
    assert wire.received == (['hello'] if cmd == 'hello' else ['hello', 'ping', cmd])
    assert not wire.effects


def test_window_pid_does_not_change_the_authenticated_agent(wire):
    wire.agent.call('ping')
    connection = wire.agent.connection_id
    wire.status['pid'] = 99
    window = wire.agent.call('window_info')
    assert window['pid'] == 99 and window['agent_pid'] == wire.info['pid']
    wire.agent.call('click', expected_connection=connection)
    assert wire.received == ['hello', 'ping', 'window_info', 'click']
    assert wire.effects == ['click']


@pytest.mark.parametrize('phase', ['initial', 'handshake', 'identity', 'policy', 'encode', 'ping'])
def test_revocation_before_write_or_status_publication(wire, monkeypatch, phase):
    agent = wire.agent
    if phase not in ('initial', 'handshake'):
        agent.call('ping')
    pause = Pause(2 if phase in ('handshake', 'identity', 'policy') else 3 if phase == 'ping' else 1)
    if phase == 'policy':
        monkeypatch.setattr(wire.host, 'settings', lambda: pause() or {'elevate': True})
    elif phase == 'encode':
        dumps = json.dumps

        def encode(message, **kwargs):
            if isinstance(message, dict) and message.get('cmd') == 'click':
                pause()
            return dumps(message, **kwargs)

        monkeypatch.setattr(json, 'dumps', encode)
    else:
        monkeypatch.setattr(agent, 'agent_info', lambda: pause() or wire.info.copy())

    action = Mock(side_effect=lambda: agent.call('ping' if phase == 'ping' else 'click'))
    error = pause.race(action, agent.invalidate_connection)
    action.assert_called_once_with()
    assert (wire.received.count('click'), wire.effects) == (0, [])
    assert isinstance(error, client.AgentNotReady)
    assert agent.connection_id is None
    assert agent.call('click')['ok']
    assert wire.received[-2:] == ['hello', 'click']
    assert wire.effects == ['click']


@contextmanager
def queued_request(agent, monkeypatch, cmd, **params):
    """Hold the real I/O lock until the worker has captured its dispatch state."""
    original_io = agent._io
    waiting = threading.Event()

    def observed_io():
        waiting.set()
        return original_io()

    with ThreadPoolExecutor(1) as pool, agent._lock, monkeypatch.context() as patch:
        patch.setattr(agent, '_io', observed_io)
        pending = pool.submit(agent.call, cmd, **params)
        assert waiting.wait(3)
        yield pending


@pytest.mark.parametrize('down,up,key', [('key_down', 'key_up', 'a'), ('mouse_down', 'mouse_up', 'left')])
def test_queued_release_cannot_take_over_replacement_press(wire, monkeypatch, down, up, key):
    agent = wire.agent
    agent.call(down, key=key)
    agent.invalidate_connection()
    with queued_request(agent, monkeypatch, up, key=key) as pending:
        wire.info['instance'] = 'second'
        agent.call(down, key=key)
        replacement = agent.connection_id
    assert isinstance(pending.exception(), client.AgentNotReady)
    assert up not in wire.received
    assert agent.connection_id is replacement
    agent.call(up, key=key)
    assert wire.effects == [down, down, up]


@pytest.mark.parametrize('change', ['invalidate', 'reconnect', 'instance', 'agent_pid'])
@pytest.mark.parametrize('cmd', ['launch', 'key_up', 'mouse_up'])
def test_queued_command_requires_original_connection_or_same_agent_cleanup(wire, monkeypatch, change, cmd):
    agent = wire.agent
    release = cmd in protocol.RELEASE_COMMANDS
    params = dict(key='a' if cmd == 'key_up' else 'left') if release else dict(path='app.exe')
    if release:
        agent.call(cmd.replace('_up', '_down'), **params)
    else:
        agent.call('ping')
    with queued_request(agent, monkeypatch, cmd, **params) as pending:
        if change == 'invalidate':
            agent.invalidate_connection()
        else:
            agent.close()
            if change == 'instance':
                wire.info['instance'] = 'second'
            elif change == 'agent_pid':
                wire.info['pid'] = wire.status['agent_pid'] = 6
            agent.call('ping')
    error = pending.exception()
    replaced = change in ('instance', 'agent_pid')
    if release and not replaced:
        assert error is None and wire.received.count(cmd) == wire.effects.count(cmd) == 1
        return
    if replaced:
        assert agent.connection_id is not None
    assert cmd not in wire.received and cmd not in wire.effects
    assert isinstance(error, client.AgentNotReady)
    if not release:
        assert agent.call('launch', path='app.exe')['ok']
        assert wire.effects == ['launch']


def test_same_port_and_pid_cannot_transfer_a_pending_click(wire, monkeypatch):
    agent = wire.agent
    agent.call('ping')
    pause = Pause()
    monkeypatch.setattr(agent, 'agent_info', lambda: pause() or wire.info.copy())
    error = pause.race(lambda: agent.call('click'), lambda: wire.info.update(instance='second'))
    assert not wire.effects and 'click' not in wire.received
    assert isinstance(error, client.AgentNotReady)
    assert agent.call('ping')['instance'] == 'second'
    assert agent.call('click')['ok']
    assert wire.effects == ['click']


@pytest.mark.parametrize('lost', [False, True])
def test_revocation_after_effect_preserves_receipt_or_unknown(wire, lost):
    agent = wire.agent
    wire.lose_reply = lost
    pause = Pause()
    wire.after_effect.side_effect = pause
    action = Mock(side_effect=lambda: agent.call('move_relative', dx=1, dy=-2))

    def disconnect():
        sock = wire.writes[-1][0]
        agent.invalidate_connection()
        agent.invalidate_connection()
        assert not sock.reader.closed

    error = pause.race(action, disconnect)
    action.assert_called_once_with()
    assert wire.writes[-1][0].reader.closed
    assert wire.received == ['hello', 'move_relative']
    assert wire.effects == ['move_relative']
    assert isinstance(error, protocol.InputOutcomeUnknown) if lost else error is None


@pytest.mark.parametrize('down,up', [('key_down', 'key_up'), ('mouse_down', 'mouse_up')])
def test_explicit_release_after_disconnect_reauthenticates(wire, down, up):
    wire.agent.call(down, key='a')
    wire.agent.invalidate_connection()
    wire.agent.call(up, key='a')
    assert wire.received == ['hello', down, 'hello', up]
    assert wire.effects == [down, up]


@pytest.mark.parametrize('down,up,key', [('key_down', 'key_up', 'a'), ('mouse_down', 'mouse_up', 'left')])
@pytest.mark.parametrize('reconnected', [False, True])
def test_late_release_cannot_follow_a_replacement_agent(wire, down, up, key, reconnected):
    agent = wire.agent
    agent.call(down, key=key)
    agent.invalidate_connection()
    wire.info['instance'] = 'second'
    if reconnected:
        agent.call('ping')
    with pytest.raises(client.AgentNotReady):
        agent.call(up, key=key)
    assert up not in wire.received

    # A fresh press on the replacement owns its own release.
    agent.call(down, key=key)
    agent.call(up, key=key)
    assert wire.effects == [down, down, up]


@pytest.mark.parametrize('key,up,alias', [('lctrl', 'key_up', 'ctrl_l'), ('mouse4', 'mouse_up', 'xbutton1')])
def test_release_alias_checks_owner_until_confirmed(wire, key, up, alias):
    wire.agent.call('key_down', key=key)
    wire.agent.invalidate_connection()
    wire.info['instance'] = 'second'
    with pytest.raises(client.AgentNotReady):
        wire.agent.call(up, key=alias)
    wire.info['instance'] = 'first'
    wire.agent.call(up, key=alias)
    wire.agent.invalidate_connection()
    wire.info['instance'] = 'second'
    # A standalone release has no outstanding press to bind it to the old agent.
    wire.agent.call(up, key=alias)
    assert wire.effects == ['key_down', up, up]


def test_unconfirmed_press_retains_its_owner_across_other_inputs(wire):
    wire.lose_reply = True
    with pytest.raises(protocol.InputOutcomeUnknown):
        wire.agent.call('key_down', key='a')
    wire.lose_reply = False
    wire.info['instance'] = 'second'
    wire.agent.call('key_down', key='b')
    wire.agent.call('key_up', key='b')
    with pytest.raises(client.AgentNotReady):
        wire.agent.call('key_up', key='a')
    assert wire.effects == ['key_down', 'key_down', 'key_up']


def test_encoding_failure_is_not_an_unknown_input(wire):
    with pytest.raises(protocol.AgentError) as error:
        wire.agent.call('input_text', text='\ud800')
    assert not isinstance(error.value, protocol.InputOutcomeUnknown)
    assert wire.received == ['hello']
    assert wire.agent.call('input_text', text='ok')['ok']
    assert wire.effects == ['input_text']


def test_stale_expected_connection_does_not_close_the_new_one(wire):
    agent = wire.agent
    agent.call('ping')
    old = agent.connection_id
    agent.invalidate_connection()
    agent.call('ping')
    current = agent.connection_id
    with pytest.raises(client.AgentNotReady):
        agent.call('launch', expected_connection=old)
    assert current is not None and agent.connection_id is current
    assert agent.call('click', expected_connection=current)['ok']
    assert wire.effects == ['click']


@pytest.mark.parametrize('receipt', [
    b'{"ok":true}', b'{"ok":true,"ok":true}\n', b'{"ok":true,"unknown":true}\n',
    b'{"ok":true,"error":"failed"}\n', b'{"ok":true,"len":1}\nx', b'{"ok":1}\n', b'{}\n',
])
def test_ambiguous_input_receipt_is_never_replayed(wire, receipt):
    wire.receipt = receipt
    with pytest.raises(protocol.InputOutcomeUnknown):
        wire.agent.call('click')
    assert wire.effects == ['click']
    assert wire.agent.connection_id is None


def test_explicit_rejection_is_not_an_unknown_outcome(wire):
    wire.receipt = b'{"error":"not in front"}\n'
    with pytest.raises(protocol.AgentError, match='not in front') as error:
        wire.agent.call('click')
    assert not isinstance(error.value, protocol.InputOutcomeUnknown)
    assert wire.received == ['hello', 'click']


def test_window_reply_cannot_be_cached_under_a_replacement_connection(wire, monkeypatch):
    from ok.device.capture_methods.child_session import ChildSessionWindow

    window = ChildSessionWindow(wire.agent, threading.Event())
    pause = Pause()
    read = wire.agent.window_info_with_connection

    def delayed():
        result = read()
        pause()
        return result

    monkeypatch.setattr(wire.agent, 'window_info_with_connection', delayed)
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(window.info)
        try:
            assert pause.entered.wait(2)
            wire.agent.close()
            wire.agent.call('ping')
        finally:
            pause.resume.set()
        assert result.result(2) == {}
    assert window.width == 17
    assert wire.received.count('window_info') == 2


def test_disconnect_during_window_query_discards_the_reply(wire):
    pause = Pause()
    wire.window.side_effect = pause
    error = pause.race(lambda: wire.agent.call('window_info'), wire.agent.invalidate_connection)
    assert isinstance(error, client.AgentNotReady)
    assert wire.received == ['hello', 'window_info']
    assert wire.agent.connection_id is None


@pytest.mark.parametrize('width, length', [(True, 3), (2, 3), (-1, 3)])
def test_invalid_frame_cannot_be_published(wire, monkeypatch, width, length):
    monkeypatch.setattr(wire.agent, 'request', lambda cmd: (dict(w=width, h=1), bytes(length)))
    with pytest.raises(protocol.AgentError, match='invalid child frame'):
        wire.agent.frame()
