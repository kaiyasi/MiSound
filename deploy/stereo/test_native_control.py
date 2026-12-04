import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import native_control as control
from test_native_status import report

class ControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'backup.json'
        self.current = {n: json.loads(json.loads(report('pod-' + str(n)))['data']) for n in (1, 2)}
        self.original = {n: json.loads(json.dumps(v)) for n, v in self.current.items()}
    def read(self, root):
        return {n: json.loads(json.dumps(v)) for n,v in self.current.items()}
    def send(self, root, n, data):
        self.current[n] = json.loads(json.dumps(data))
    def test_disconnect_persists_then_restores(self):
        with patch.object(control, 'reports', side_effect=self.read), patch.object(control, 'send', side_effect=self.send):
            control.operate(Path('/app'), self.path, 'disconnect')
            self.assertEqual([self.current[n]['stereoInfo'] for n in (1, 2)], [{}, {}])
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
            control.operate(Path('/app'), self.path, 'reconnect')
            self.assertEqual(self.current, self.original)
    def test_partial_disconnect_can_be_recovered(self):
        def fail_second(root, n, data):
            if n == 1: raise TimeoutError()
            self.send(root, n, data)
        with patch.object(control, 'reports', side_effect=self.read), patch.object(control, 'send', side_effect=fail_second):
            with self.assertRaises(TimeoutError): control.operate(Path('/app'), self.path, 'disconnect')
        with patch.object(control, 'reports', side_effect=self.read), patch.object(control, 'send', side_effect=self.send):
            control.operate(Path('/app'), self.path, 'reconnect')
        self.assertEqual(self.current, self.original)

    def test_unknown_group_is_never_overwritten(self):
        control.save(self.path, self.original)
        self.current[1]['stereoInfo']['group_id'] = 'other'
        with patch.object(control, 'reports', side_effect=self.read), patch.object(control, 'send') as send:
            with self.assertRaises(ValueError): control.operate(Path('/app'), self.path, 'reconnect')
            send.assert_not_called()
    def test_backup_failure_blocks_disconnect(self):
        with patch.object(control, 'reports', side_effect=self.read), patch.object(control, 'save', side_effect=OSError()), patch.object(control, 'send') as send:
            with self.assertRaises(OSError): control.operate(Path('/app'), self.path, 'disconnect')
            send.assert_not_called()

if __name__ == '__main__': unittest.main()
