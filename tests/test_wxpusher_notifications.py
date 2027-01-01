"""Transport-free tests for the optional WxPusher reminder."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ok.notification.manager import NotificationManager
from ok.notification.providers import WxPusherProvider
from ok.util.GlobalConfig import (
    SYSTEM_NOTIFICATION_ENABLED, WXPUSHER_NOTIFICATION_ENABLED, create_notification_options,
)


TOKEN = 'SPT_placeholder'
ENV = 'OK_SCRIPT_WXPUSHER_SPT'
ACCEPTED = {'code': 1000, 'success': True, 'data': [{'code': 1000}]}


def _manager():
    manager = object.__new__(NotificationManager)
    manager.config = dict(create_notification_options().default_config)
    manager.app_name = 'Local app'
    manager.pipeline = SimpleNamespace(stop_event=SimpleNamespace(is_set=lambda: False), submit=Mock())
    return manager


def test_wxpusher_is_opt_in_and_keeps_token_out_of_settings(monkeypatch):
    monkeypatch.setenv(ENV, TOKEN)
    manager = _manager()
    assert manager.config[WXPUSHER_NOTIFICATION_ENABLED] is False
    assert TOKEN not in str(manager.config)
    assert ENV in create_notification_options().config_description[WXPUSHER_NOTIFICATION_ENABLED]
    assert not manager.external_provider_enabled
    with patch('ok.notification.providers.requests.post') as post:
        manager.submit('Title', 'Message')
        manager.pipeline.submit.assert_not_called()
        manager._send('Title', 'Message', [])
        post.assert_not_called()


def test_wxpusher_only_dispatches_once_without_notification_details():
    manager = _manager()
    manager.config[SYSTEM_NOTIFICATION_ENABLED] = False
    manager.config[WXPUSHER_NOTIFICATION_ENABLED] = True
    manager.pipeline.submit.side_effect = manager._send
    image = object()

    with patch('ok.notification.manager.WxPusherProvider') as provider:
        manager.submit('Private title', 'Private message', [image])

    manager.pipeline.submit.assert_called_once()
    provider.assert_called_once_with()
    provider.return_value.send.assert_called_once_with()


def test_wxpusher_manager_sends_only_a_fixed_reminder(monkeypatch):
    monkeypatch.setenv(ENV, f'  {TOKEN}  ')
    manager = _manager()
    manager.config[WXPUSHER_NOTIFICATION_ENABLED] = True
    assert manager.external_provider_enabled
    with patch('ok.notification.providers.requests.post') as post:
        post.return_value.status_code = 200
        post.return_value.json.return_value = ACCEPTED
        manager._send('Private title', 'Private message', [object()])

    post.assert_called_once_with(
        'https://wxpusher.zjiecode.com/api/send/message/simple-push',
        json={'spt': TOKEN, 'contentType': 1,
              'content': 'ok-script 有新通知，请打开应用查看。\nNew ok-script notification. Open the app for details.'},
        timeout=(3, 5), allow_redirects=False)


@pytest.mark.parametrize('token', [None, '', 'AT_placeholder', 'SPT_', 'SPT_one;SPT_two'])
def test_wxpusher_requires_one_personal_token(monkeypatch, token):
    if token is None:
        monkeypatch.delenv(ENV, raising=False)
    else:
        monkeypatch.setenv(ENV, token)
    with patch('ok.notification.providers.requests.post') as post:
        assert WxPusherProvider().send() is False
        post.assert_not_called()


@pytest.mark.parametrize(('status', 'payload', 'accepted'), [
    (200, ACCEPTED, True),
    (302, ACCEPTED, False),
    (503, ACCEPTED, False),
    (200, None, False),
    (200, {'code': 1001, 'msg': TOKEN}, False),
    (200, {**ACCEPTED, 'success': False}, False),
    (200, {'code': 1000, 'data': []}, False),
    (200, {'code': 1000, 'data': [None]}, False),
    (200, {'code': 1000, 'data': [{'code': 1000}, {'code': 1000}]}, False),
    (200, {'code': 1000, 'data': [{'code': 1001, 'msg': TOKEN}]}, False),
    (200, {'code': 1000, 'data': [{'code': 1000, 'success': False}]}, False),
])
def test_wxpusher_checks_both_statuses(monkeypatch, status, payload, accepted):
    monkeypatch.setenv(ENV, TOKEN)
    with patch('ok.notification.providers.requests.post') as post, patch('ok.notification.providers.logger') as log:
        post.return_value.status_code = status
        post.return_value.json.return_value = payload
        assert WxPusherProvider().send() is accepted
        post.assert_called_once()
        assert TOKEN not in str(log.mock_calls)


@pytest.mark.parametrize('bad_json', [False, True])
def test_wxpusher_errors_hide_credentials_and_do_not_retry(monkeypatch, bad_json):
    monkeypatch.setenv(ENV, TOKEN)
    with patch('ok.notification.providers.requests.post') as post, patch('ok.notification.providers.logger') as log:
        if bad_json:
            post.return_value.status_code = 200
            post.return_value.json.side_effect = ValueError(TOKEN)
        else:
            post.side_effect = OSError(TOKEN)
        assert WxPusherProvider().send() is False
        post.assert_called_once()
        log.warning.assert_called_once()
        assert TOKEN not in str(log.mock_calls)
