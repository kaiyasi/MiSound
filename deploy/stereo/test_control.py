import contextlib
import importlib.util
import io
import pathlib
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('stereo_control',pathlib.Path(__file__).with_name('control.py'))
control=importlib.util.module_from_spec(spec)
spec.loader.exec_module(control)
class DeploymentTests(unittest.TestCase):
    def test_wrong_device_rejected(self):
        with patch.object(control,'ssh',return_value='00:00:00:00:00:00\n inet 10.0.0.1/24'):
            with self.assertRaisesRegex(RuntimeError,'MAC mismatch'): control.identity(1)
    def test_partial_enable_rolls_back_both_devices(self):
        calls=[]
        def install(n,ip):
            if n==2: raise RuntimeError('transfer failed')
        with patch('sys.argv',['control','enable']), patch.object(control,'identity',return_value='10.0.0.1'), patch.object(control,'install',side_effect=install), patch.object(control,'restore',side_effect=lambda n:calls.append(n)):
            with self.assertRaisesRegex(RuntimeError,'transfer failed'): control.main()
        self.assertEqual(calls,[2,1])
    def test_unknown_action_has_no_remote_effect(self):
        with patch('sys.argv',['control','shell']), patch.object(control,'ssh') as remote, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit): control.main()
        remote.assert_not_called()
if __name__=='__main__': unittest.main()
