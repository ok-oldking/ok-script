"""Headless macOS device lifecycle tests; all window and input backends are fake."""
from types import SimpleNamespace
from unittest.mock import Mock
import threading

import pytest

from ok.device.DeviceManager import DeviceManager


def manager_fixture():
    manager = DeviceManager.__new__(DeviceManager)
    manager._device_lifecycle_lock = threading.RLock()
    manager._closing = False
    manager.exit_event = threading.Event()
    manager.macos_window_config = {'bundle_identifiers': ['com.example.game']}
    manager.window_target = None
    manager.window_discovery = None
    manager.permission_service = None
    manager.capture_method = None
    manager.interaction = None
    manager.device_dict = {}
    manager.config = {'preferred': ''}
    manager.executor = None
    manager.hwnd_window = None
    manager._pc_hwnd_window = None
    return manager


@pytest.mark.parametrize('manual_id', [None, 20])
def test_preparation_binds_provider_and_fresh_frame_without_arming_input(manual_id):
    manager = manager_fixture()
    order = []
    manager.bind_macos_window = Mock(side_effect=lambda **kwargs:
        order.append('bind') or SimpleNamespace(selected=object()))
    manager.prepare_macos_device = Mock(side_effect=lambda: order.append('provider'))
    manager.capture_method = SimpleNamespace(wait_until_ready=Mock(
        side_effect=lambda **kwargs: order.append('fresh') or 'packet'))
    manager.interaction = SimpleNamespace(on_run=Mock())
    assert manager.prepare_macos_capture(timeout=3, manual_window_id=manual_id) == 'packet'
    assert order == (['bind'] if manual_id else []) + ['provider', 'fresh']
    manager.capture_method.wait_until_ready.assert_called_once_with(timeout=3)
    manager.interaction.on_run.assert_not_called()


def test_failed_explicit_selection_does_not_create_provider():
    manager = manager_fixture()
    manager.bind_macos_window = Mock(return_value=SimpleNamespace(
        selected=None, status=SimpleNamespace(value='ambiguous')))
    manager.prepare_macos_device = Mock()
    with pytest.raises(RuntimeError, match='ambiguous'):
        manager.prepare_macos_capture(manual_window_id=20)
    manager.prepare_macos_device.assert_not_called()


def test_retired_provider_invalidates_input_before_removal_and_never_rearms():
    manager = manager_fixture()
    calls = []
    capture = SimpleNamespace(invalidate=lambda reason: calls.append(('capture', reason)))
    interaction = SimpleNamespace(invalidate=lambda reason: calls.append(('input', reason)))
    manager.capture_method, manager.interaction = capture, interaction
    manager._invalidate_macos_capture('rebind')
    assert calls == [('input', 'rebind'), ('capture', 'rebind')]
    calls.clear()
    manager._on_macos_capture_input_invalidated(object(), 'old')
    assert calls == []
    manager._on_macos_capture_input_invalidated(capture, 'current')
    assert calls == [('input', 'current')]


def test_close_releases_input_before_capture_and_rejects_new_preparation():
    manager = manager_fixture()
    calls = []
    manager.interaction = SimpleNamespace(on_destroy=lambda: calls.append('input'))
    manager.capture_method = SimpleNamespace(close=lambda: calls.append('capture'))
    manager.end_child_session = Mock()
    manager.close()
    assert calls == ['input', 'capture']
    with pytest.raises(RuntimeError, match='stopping'):
        manager.prepare_macos_capture()


def test_new_macos_window_requires_explicit_unique_selection(monkeypatch):
    import ok.device.DeviceManager as module
    manager = manager_fixture()
    monkeypatch.setattr(module, 'IS_MACOS', True)
    target = SimpleNamespace(exists=lambda: True, snapshot=SimpleNamespace(candidate=SimpleNamespace(
        application_name='Game', title='Game', process_id=10, window_id=20,
        bundle_identifier='com.example.game')))
    candidate = target.snapshot.candidate
    stable = SimpleNamespace(to_mapping=lambda: {'bundle_identifier': 'com.example.game'})
    selection = SimpleNamespace(selected=candidate, stable_hint=stable)
    discovery = SimpleNamespace(select=Mock(return_value=selection), bind=Mock(return_value=target))
    manager.window_discovery = discovery
    manager.permission_service = SimpleNamespace(snapshot=lambda: ())
    assert manager.bind_macos_window(manual_window_id=20) is selection
    assert manager.window_target is target
    assert manager.device_dict['macos']['process_id'] == 10
    assert manager.device_dict['macos']['connected'] is False
    discovery.select.assert_called_once()
    assert discovery.select.call_args.kwargs['manual_window_id'] == 20
    discovery.select.return_value = SimpleNamespace(selected=None, status=SimpleNamespace(value='ambiguous'))
    assert manager.bind_macos_window().selected is None
    assert manager.window_target is None
    assert manager.device_dict['macos']['target_bound'] is False


def test_rebind_new_pid_releases_old_provider_then_publishes_new_frame(monkeypatch):
    import ok.device.DeviceManager as module
    import ok.device.capture_methods.screencapturekit as capture_module
    import ok.device.interaction_methods.quartz as input_module
    monkeypatch.setattr(module, 'IS_MACOS', True)
    manager = manager_fixture()
    order = []

    class Capture:
        def __init__(self, event, target, permissions, on_input_invalidated):
            self.target = target
            self.event = event
            self.callback = on_input_invalidated
            order.append(('create', target.snapshot.candidate.process_id))
        def invalidate(self, reason):
            order.append(('invalidate capture', self.target.snapshot.candidate.process_id))
        def close(self):
            order.append(('close capture', self.target.snapshot.candidate.process_id))
        def wait_until_ready(self, timeout):
            return ('fresh', self.target.snapshot.candidate.process_id)
        def diagnostics(self):
            return SimpleNamespace(state=SimpleNamespace(value='running'))
        def connected(self):
            return True

    class Interaction:
        def __init__(self, capture, target, permissions, **kwargs):
            self.capture, self.target = capture, target
            self.cursor_service = object()
            order.append(('create input', target.snapshot.candidate.process_id))
        def invalidate(self, reason):
            order.append(('invalidate input', self.target.snapshot.candidate.process_id))
        def on_destroy(self):
            order.append(('destroy input', self.target.snapshot.candidate.process_id))

    monkeypatch.setattr(capture_module, 'ScreenCaptureKitCaptureMethod', Capture)
    monkeypatch.setattr(input_module, 'QuartzForegroundInteraction', Interaction)
    def make_target(pid, window):
        candidate = SimpleNamespace(application_name='Game', title='Game',
            process_id=pid, window_id=window, bundle_identifier='com.example.game')
        return SimpleNamespace(exists=lambda: True, snapshot=SimpleNamespace(candidate=candidate))
    first, second = make_target(10, 20), make_target(11, 21)
    by_id = {20: first, 21: second}
    hint = SimpleNamespace(to_mapping=lambda: {'bundle_identifier': 'com.example.game'})
    def select(hints, stable_hint, manual_window_id):
        return SimpleNamespace(selected=by_id[manual_window_id].snapshot.candidate, stable_hint=hint)
    def bind(candidate, hints, stable_hint):
        return by_id[candidate.window_id]
    manager.window_discovery = SimpleNamespace(select=select, bind=bind)
    manager.permission_service = SimpleNamespace(snapshot=lambda: ())
    assert manager.prepare_macos_capture(manual_window_id=20) == ('fresh', 10)
    original = manager.capture_method
    assert manager.prepare_macos_capture(manual_window_id=21) == ('fresh', 11)
    assert manager.capture_method is not original and manager.capture_method.target is second
    assert order.index(('invalidate input', 10)) < order.index(('close capture', 10))
    assert order.index(('close capture', 10)) < order.index(('create', 11))
    assert order.index(('destroy input', 10)) < order.index(('create input', 11))


def test_offline_configuration_does_not_require_session_uid_or_tcc(monkeypatch):
    import ok.device.DeviceManager as module
    monkeypatch.setattr(module, 'IS_MACOS', True)
    monkeypatch.setattr(module, 'Config', lambda name, defaults: defaults.copy())
    monkeypatch.setattr(module, 'Handler', Mock())
    app_config = {'macos': {'bundle_identifiers': ['com.example.game']},
                  'macos_session': {'natural_waveplates_only': True},
                  'supported_resolution': {'ratio': '16:9'}}
    manager = DeviceManager(app_config, exit_event=threading.Event())
    assert manager.macos_session_config == {'natural_waveplates_only': True}
    assert manager.window_discovery is None and manager.permission_service is None
    assert manager.capture_method is None and manager.interaction is None


def test_missing_paired_owner_rejected_before_native_provider(monkeypatch):
    import ok.device.DeviceManager as module
    monkeypatch.setattr(module, 'IS_MACOS', True)
    manager = manager_fixture()
    manager.macos_session_config = {'natural_waveplates_only': True}
    manager.window_target = SimpleNamespace(exists=lambda: True)
    manager._ensure_macos_window_services = Mock()
    manager.device_dict['macos'] = {'device': 'macos'}
    manager.config['preferred'] = 'macos'
    with pytest.raises(ValueError, match='owner_uid'):
        manager._do_start_locked()
    assert manager.capture_method is None and manager.interaction is None


def test_task_title_uses_live_macos_candidate_and_preserves_windows():
    from ok.task.task import BaseTask
    task = BaseTask.__new__(BaseTask)
    target = SimpleNamespace(exists=Mock(return_value=True),
        snapshot=SimpleNamespace(exists=True, candidate=SimpleNamespace(title='鸣潮')))
    manager = SimpleNamespace(hwnd_window=None, window_target=target, macos_window_config={})
    task._executor = SimpleNamespace(device_manager=manager)
    assert task.hwnd_title == '鸣潮'
    target.exists.return_value = False
    assert task.hwnd_title == ''
    target.exists.return_value = True
    target.snapshot.exists = False
    assert task.hwnd_title == ''
    target.snapshot.exists = True
    target.snapshot.candidate = None
    assert task.hwnd_title == ''
    manager.hwnd_window = SimpleNamespace(hwnd_title='Windows title')
    assert task.hwnd_title == 'Windows title'


@pytest.mark.parametrize('bundle,title,match', [
    ('com.example.game', 'Game', True),
    ('com.example.other', 'Game', False),
    ('com.example.game', 'Settings', False),
    (None, 'Game', False),
])
def test_paired_session_rejects_manual_or_stale_hint_for_other_windows(monkeypatch, bundle, title, match):
    import ok.device.DeviceManager as module
    monkeypatch.setattr(module, 'IS_MACOS', True)
    manager = manager_fixture()
    manager.macos_session_config = {'owner_uid': 501}
    manager.macos_window_config = {'bundle_identifiers': ['com.example.game'],
                                   'title_patterns': ['^Game$']}
    manager.macos_permission_status = lambda: ()
    candidate = SimpleNamespace(bundle_identifier=bundle, application_name='Game', title=title)
    manager.window_target = SimpleNamespace(exists=lambda: True,
        snapshot=SimpleNamespace(exists=True, candidate=candidate))
    manager._do_start_locked = Mock()
    if match:
        manager.prepare_macos_device()
        manager._do_start_locked.assert_called_once()
    else:
        with pytest.raises(RuntimeError, match='MAC_GAME_WINDOW_'):
            manager.prepare_macos_device()
        manager._do_start_locked.assert_not_called()


@pytest.mark.parametrize("denied", ["screen-recording", "accessibility"])
def test_denied_before_window_selection_or_refresh(monkeypatch, denied):
    import ok.device.DeviceManager as module
    from ok.device.services.permissions import PermissionService

    monkeypatch.setattr(module, 'IS_MACOS', True)
    manager = manager_fixture()
    backend = Mock(available=True, preflight=lambda kind: kind.value != denied)
    manager.permission_service = PermissionService(backend)
    manager.window_discovery = Mock()
    manager.interaction = Mock()
    with pytest.raises(PermissionError, match=denied):
        manager.prepare_macos_capture(manual_window_id=20)
    manager.window_discovery.select.assert_not_called()
    manager.window_target = Mock()
    with pytest.raises(PermissionError, match=denied):
        manager.prepare_macos_device()
    manager.window_target.exists.assert_not_called()
    manager.interaction.invalidate.assert_called()
    backend.request.assert_not_called()


def test_child_selection_uses_remote_only_and_disconnects_on_switch(monkeypatch):
    import ok.device.DeviceManager as module
    monkeypatch.setattr(module, 'IS_MACOS', True)
    manager = manager_fixture()
    manager.child_session_config = {'agent_uid': 502}
    manager._child_session_client = client = Mock()
    client.window_info_with_connection.return_value = (dict(exists=True, width=80, height=60), client.connection_id)
    client.quit_game.return_value = False
    manager.config.update(preferred='macos', capture='ChildSession')
    manager.update_macos_device()
    manager._do_start_locked(notify=False)
    assert manager.uses_child_session()
    assert manager.capture_method.client is client and manager.interaction.client is client
    assert manager.stop_hwnd() is False
    client.quit_game.assert_called_once()
    assert manager.window_discovery is None
    manager.config['capture'] = 'ScreenCaptureKit'
    manager._do_start_locked(notify=False)
    client.close.assert_called_once()
    assert manager.hwnd_window is None and manager.interaction is None
