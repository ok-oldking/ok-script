import unittest
from unittest.mock import Mock, call, patch

from comtypes import COMError
from pycaw.utils import AudioUtilities

from ok.device.capture_methods import hwnd_window as window


def not_found():
    return COMError(-2147023728, 'Element not found', None)


class TestWindowMute(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(window._audio_retry_after, clear=True))
        self.clock = self.enterContext(patch.object(window.time, 'monotonic', return_value=100))
        self.warn = self.enterContext(patch.object(window.logger, 'warning'))
        self.pid = self.enterContext(patch.object(window.win32process, 'GetWindowThreadProcessId',
                                                  return_value=(1, 10)))
        self.sessions = self.enterContext(patch.object(AudioUtilities, 'GetAllSessions'))
        self.speakers = self.enterContext(patch.object(AudioUtilities, 'GetSpeakers', side_effect=not_found()))
        self.session = Mock()
        self.session.Process.pid = 10
        self.set_mute = self.session._ctl.QueryInterface.return_value.SetMute

    def test_missing_endpoint_backs_off_and_recovers_on_next_poll_after_deadline(self):
        self.sessions.side_effect = [not_found(), [self.session], not_found()]
        for second in range(0, 60, 2):
            self.clock.return_value = 100 + second
            window.set_mute_state(1, 1)
        self.warn.assert_called_once()
        self.sessions.assert_called_once()
        self.clock.return_value = 160
        window.set_mute_state(1, 1)
        self.set_mute.assert_called_once_with(1, None)
        window.set_mute_state(1, 1)
        self.assertEqual(2, self.warn.call_count)

    def test_unmute_retries_immediately_and_clears_backoff_on_recovery(self):
        self.sessions.side_effect = [not_found(), not_found(), [self.session], [self.session]]
        for mute in (1, 0, 0, 1):
            window.set_mute_state(1, mute)
        self.warn.assert_called_once()
        self.assertEqual([call(0, None), call(1, None)], self.set_mute.call_args_list)

    def test_another_window_and_reused_handle_are_independent(self):
        self.sessions.side_effect = [not_found(), [self.session], [self.session], [self.session]]
        window.set_mute_state(1, 1)
        window.set_mute_state(2, 1)
        window.set_mute_state(2, 0)
        window.set_mute_state(1, 1)
        self.assertEqual(3, self.sessions.call_count)
        self.pid.return_value = (1, 20)
        self.session.Process.pid = 20
        window.set_mute_state(1, 1)
        self.assertEqual([call(1, None), call(0, None), call(1, None)], self.set_mute.call_args_list)

    def test_transient_enumeration_errors_do_not_back_off(self):
        self.speakers.side_effect = None  # A default endpoint exists.
        self.sessions.side_effect = [RuntimeError('busy'), not_found(), [self.session], [self.session]]
        for mute in (1, 1, 1, 0):
            window.set_mute_state(1, mute)
        self.speakers.assert_called_once()
        self.assertEqual(2, self.warn.call_count)
        self.assertIn('busy', self.warn.call_args_list[0].args[0])
        self.assertEqual([call(1, None), call(0, None)], self.set_mute.call_args_list)

    def test_volume_failure_with_same_hresult_does_not_block_unmute_or_next_mute(self):
        self.sessions.return_value = [self.session]
        self.set_mute.side_effect = [not_found(), None, None]
        for mute in (1, 0, 1):
            window.set_mute_state(1, mute)
        self.speakers.assert_not_called()
        self.warn.assert_called_once()
        self.assertIn('set_mute_state failed', self.warn.call_args.args[0])
        self.assertEqual([call(1, None), call(0, None), call(1, None)], self.set_mute.call_args_list)
