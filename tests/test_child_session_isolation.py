"""No login, live startup keys, tasks or applications required."""
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(os.name == 'nt', 'Windows child sessions')
class TestIsolation(unittest.TestCase):
    def setUp(self):
        from ok.child_session import lifecycle, startup_entries
        self.life = lifecycle
        self.entries = startup_entries
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(lifecycle, 'directory', return_value=self.root))
        self.idle = self.enterContext(patch.object(lifecycle, '_idle', return_value=True))
        self.enterContext(patch.object(startup_entries.host, 'startup_folder', return_value=str(self.root)))
        self.link = self.root / 'Example.lnk'
        self.link.write_bytes(b'original')
        self.row = ('Startup', self.link.name, 'Example.exe', 'digest')
        self.scan = self.enterContext(patch.object(startup_entries, 'scan', return_value=({
            self.row: [str(self.link), startup_entries._fingerprint(self.link)]}, [])))

    def test_round_trip_and_disconnected_session(self):
        self.life._apply([self.row])
        self.assertFalse(self.link.exists())
        self.idle.return_value = False
        self.assertFalse(self.life._restore())
        self.assertTrue(self.life.pending())
        self.idle.return_value = True
        self.assertTrue(self.life._restore())
        self.assertEqual(self.link.read_bytes(), b'original')
        self.assertFalse(self.life.pending())

    def test_worker_restores_on_host_exit(self):
        token = '1' * 32
        rows = [list(self.row)]
        self.life._write(self.root / (token + '.request'), rows)
        with patch('win32api.OpenProcess'), patch('win32event.WaitForSingleObject', side_effect=[258, 0]), \
                patch('time.sleep'):
            self.life._worker(123, token, self.life._digest(rows))
        self.assertFalse(self.life.pending())
        self.assertEqual(self.link.read_bytes(), b'original')
        self.assertFalse(self.life._held(0).exists())

    def test_changed_request_is_rejected(self):
        token = '2' * 32
        self.life._write(self.root / (token + '.request'), [list(self.row)])
        with patch('win32api.OpenProcess'), self.assertRaisesRegex(ValueError, 'request changed'):
            self.life._worker(123, token, self.life._digest([]))
        self.scan.assert_not_called()

    def test_conflict_keeps_both_copies(self):
        self.life._apply([self.row])
        self.link.write_bytes(b'changed')
        self.assertFalse(self.life._restore())
        self.assertEqual(self.link.read_bytes(), b'changed')
        self.assertEqual(self.life._held(0).read_bytes(), b'original')
        with self.assertRaises(RuntimeError):
            self.life._apply([self.row])

    def test_crash_after_run_deletion_restores_other_items_without_guessing(self):
        row = ('Run', 'Example', 'Example.exe', 'hash')
        original = ['Example.exe --private', 1]
        self.scan.return_value[0][row] = original
        values = {'Example': original}
        save = self.life._save

        def interrupted(records):
            if records[1].get('applied'):
                raise SystemExit('worker stopped before receipt')
            save(records)

        def query(key, name):
            if name not in values:
                raise FileNotFoundError
            return values[name]

        with patch.object(self.entries, 'winreg') as reg:
            reg.REG_SZ = 1
            reg.QueryValueEx.side_effect = query
            reg.DeleteValue.side_effect = lambda key, name: values.pop(name)
            with patch.object(self.life, '_save', side_effect=interrupted), self.assertRaises(SystemExit):
                self.life._apply([self.row, row])
            self.assertFalse(values)
            self.assertFalse(self.link.exists())
            self.assertNotIn('applied', self.life._load()[1])
            for _ in range(2):
                self.assertFalse(self.life._restore())
                self.assertEqual(self.life.unconfirmed_runs(), [('Example', 'Example.exe')])
                self.assertEqual(self.link.read_bytes(), b'original')
                self.assertFalse(values)
            values['Example'] = ['user edit', 1]
            self.assertFalse(self.life._restore())
            self.assertEqual(values['Example'], ['user edit', 1])
            values['Example'] = original
            self.assertTrue(self.life._restore())
            self.assertFalse(self.life.pending())
            reg.SetValueEx.assert_not_called()
            reg.DeleteValue.assert_called_once()

    def test_crash_after_rename_before_receipt(self):
        save = self.life._save
        with patch.object(self.life, '_save', side_effect=lambda r: save(r) if self.link.exists()
                          else self.fail('simulated crash')):
            with self.assertRaisesRegex(AssertionError, 'simulated crash'):
                self.life._apply([self.row])
        self.assertTrue(self.life._restore())
        self.assertEqual(self.link.read_bytes(), b'original')

    def test_reconnect_checks_child_identity_and_live_worker(self):
        worker = self.life.StartupIsolation([self.row])
        worker.process = Mock()
        worker.process.poll.return_value = None
        with (patch.object(self.life.win_api, 'child_session_id', return_value=17) as child,
              patch.object(self.life, 'pending', return_value=True)):
            worker.connected()
            self.assertTrue(worker.can_reconnect())
            child.return_value = 18
            self.assertFalse(worker.can_reconnect())
            child.return_value = 17
            worker.release()
            self.assertFalse(worker.can_reconnect())

    def test_owner_exit_requires_stable_logoff(self):
        with patch('win32event.WaitForSingleObject', side_effect=[258, 0]), patch('time.sleep'):
            self.life._watch(Mock(), self.root / 'owner')
            self.idle.side_effect = [OSError(), False, True, False, True, True]
            self.life._wait_for_logoff()
            self.assertEqual(self.idle.call_count, 6)

    def test_changed_selection_does_not_start(self):
        self.scan.return_value = {}, []
        with self.assertRaises(KeyError):
            self.life._apply([self.row])
        self.assertFalse(self.life.pending())

    def test_protected(self):
        for program in ('ctfmon.exe', 'powershell.exe', 'SecurityHealthSystray.exe'):
            self.assertFalse(self.entries.allowed('Test', program))

    def test_run_preserves_type_and_rejects_user_edit(self):
        command = ['"C:\\Example.exe" --start', 2]
        record = dict(row=['Run', 'Sample', 'Example.exe', 'hash'], original=command)
        with patch.object(self.entries, 'winreg') as reg, patch.object(
                self.entries, '_run', side_effect=[command, None, ['edited', 1], None, command]):
            self.entries.change(record, None)
            with self.assertRaises(ValueError):
                self.entries.change(record, None, restore=True)
            reg.SetValueEx.assert_not_called()
            self.entries.change(record, None, restore=True)
            self.assertEqual(reg.SetValueEx.call_args.args[-2:], (2, command[0]))

    def test_task_com_scope_includes_disable_and_standalone_recovery(self):
        import pythoncom
        task = Mock(Path=r'\Sample', Xml='<Task><Settings/></Task>', Enabled=True)
        record = dict(row=['Task', task.Path, 'Example.exe', 'hash'], original=self.entries._task_identity(task))
        calls = []
        with (patch.object(pythoncom, 'CoInitializeEx', side_effect=lambda mode: calls.append('init')),
              patch.object(pythoncom, 'CoUninitialize', side_effect=lambda: calls.append('release')),
              patch.object(self.entries, '_scheduler', side_effect=lambda: calls.append('task')),
              patch.object(self.entries, '_call', return_value=task)):
            self.entries.change(record, None)
            self.entries.change(record, None, restore=True)
        self.assertEqual(calls, ['init', 'task', 'release'] * 2)

    def test_scan_does_not_uninitialize_existing_mta(self):
        import pythoncom
        changed = pythoncom.com_error(-2147417850, 'RPC_E_CHANGED_MODE', None, None)
        with (patch.object(pythoncom, 'CoInitializeEx', side_effect=changed),
              patch.object(pythoncom, 'CoUninitialize') as release):
            with self.entries._com_scope():
                pass
            release.assert_not_called()

    def test_task_identity_and_state(self):
        task = Mock(Path=r'\Sample', Xml='<Task><Settings/></Task>', Enabled=True)
        record = dict(row=['Task', task.Path, 'Example.exe', 'hash'], original=self.entries._task_identity(task))
        with patch.object(self.entries, '_scheduler'), patch.object(self.entries, '_call', return_value=task):
            self.entries.change(record, None)
            self.assertFalse(task.Enabled)
            task.Xml = '<Task><Settings/><Actions/></Task>'
            with self.assertRaises(ValueError):
                self.entries.change(record, None, restore=True)
            self.assertFalse(task.Enabled)
            task.Xml = '<Task><Settings><Enabled>false</Enabled></Settings></Task>'
            self.entries.change(record, None, restore=True)
            self.assertTrue(task.Enabled)

    def test_msix_detects_external_write(self):
        record = dict(row=['MSIX', 'Example', 'Example.exe', 'digest'], original=['key', 'full', 10])
        with patch.object(self.entries, '_check_package'), patch.object(self.entries, 'winreg') as reg:
            reg.REG_DWORD = 4
            reg.QueryValueEx.side_effect = [(2, 4), (0, 4), (0, 4), (0, 4), (2, 4)]
            reg.QueryInfoKey.side_effect = [(0, 1, t) for t in (10, 11, 12, 11, 13)]
            self.entries.change(record, None)
            with self.assertRaises(ValueError):
                self.entries.change(record, None, restore=True)
            self.assertEqual(reg.SetValueEx.call_count, 1)
            self.entries.change(record, None, restore=True)
            self.assertEqual([c.args[-1] for c in reg.SetValueEx.call_args_list], [0, 2])
