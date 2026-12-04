import sys
sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
import importlib.util
import pathlib
import types
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('stereo_agent', pathlib.Path(__file__).with_name('agent.py'))
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)

class PlayerTests(unittest.TestCase):
    def test_native_status_queries_both_fixed_hosts_read_only(self):
        from test_native_status import report
        replies = [types.SimpleNamespace(returncode=0, stdout=report('pod-1')),
                   types.SimpleNamespace(returncode=0, stdout=report('pod-2'))]
        with patch.object(agent.subprocess, 'run', side_effect=replies) as remote:
            result = agent.native_snapshot()
        self.assertEqual(result['server'], 'pod-2')
        self.assertTrue(result['observed_at'])
        self.assertEqual([call.args[0][1] for call in remote.call_args_list],
                         ['ubus call miplay query_device_groupInfo'] * 2)
        self.assertTrue(remote.call_args_list[0].args[0][0].endswith('ssh-speaker-1.sh'))
        self.assertTrue(remote.call_args_list[1].args[0][0].endswith('ssh-speaker-2.sh'))

    def test_rejects_unknown_action_without_ssh(self):
        with patch.object(agent.subprocess, 'run') as remote:
            with self.assertRaises(ValueError): agent.player('shell')
        remote.assert_not_called()

    def test_status_omits_internal_audio_data(self):
        reply = types.SimpleNamespace(returncode=0, stdout='{"playing":true,"paused":false,"current":{"name":"Song","id":"abc","image_url":"private"},"audio_output":{"bytes":12}}')
        with patch.object(agent.subprocess, 'run', return_value=reply) as remote:
            data = agent.player()
        self.assertTrue(data.pop('observed_at'))
        self.assertEqual(data, {'playing': True, 'paused': False, 'current': {'name':'Song','id':'abc'}})
        self.assertIn('127.0.0.1:12010/control', remote.call_args.args[0][1])
        self.assertTrue(remote.call_args.args[0][0].endswith('ssh-speaker-1.sh'))

    def test_failed_ssh_is_not_reported_as_success(self):
        with patch.object(agent.subprocess, 'run', return_value=types.SimpleNamespace(returncode=1)):
            with self.assertRaises(RuntimeError): agent.player('pause')

if __name__ == '__main__': unittest.main()

class AlarmGatewayTests(unittest.TestCase):
    def test_invalid_command_never_calls_ssh(self):
        with patch.object(agent.subprocess, 'run') as remote:
            with self.assertRaises(ValueError): agent.alarm_request({'action':'speaker_volume','volume':100})
        remote.assert_not_called()
    def test_list_targets_first_speaker_without_clock_or_mutation(self):
        reply=types.SimpleNamespace(returncode=0,stdout='{"ok":true,"schedules":[]}')
        with patch.object(agent.subprocess, 'run',return_value=reply) as remote:
            self.assertTrue(agent.alarm_request()['available'])
        command=remote.call_args.args[0]
        self.assertTrue(command[0].endswith('ssh-speaker-1.sh'))
        self.assertIn('127.0.0.1:12012/alarms',command[1])
        self.assertNotIn('clock_now',command[1])
    def test_failure_never_claims_available(self):
        with patch.object(agent.subprocess, 'run',return_value=types.SimpleNamespace(returncode=1)):
            with self.assertRaises(RuntimeError): agent.alarm_request()

class PlayerProgressTests(unittest.TestCase):
    def response(self, data):
        return patch.object(agent.subprocess, 'run', return_value=types.SimpleNamespace(returncode=0, stdout=__import__('json').dumps(data)))
    def test_progress_is_actual_bounded_integer(self):
        with self.response({'playing':True,'paused':False,'position_ms':12001,'current':{'duration_ms':90000}}):
            data=agent.player()
        self.assertEqual(data['position_ms'],12001)
        self.assertEqual(data['current']['duration_ms'],90000)
    def test_invalid_progress_stays_unknown(self):
        for value in [True,-1,1.2,604800001,None]:
            with self.response({'playing':False,'paused':True,'position_ms':value,'current':{'duration_ms':value}}):
                data=agent.player()
            self.assertNotIn('position_ms',data)
            self.assertNotIn('duration_ms',data['current'])
    def test_error_reply_never_enables_controls(self):
        with self.response({'error':'offline'}):
            with self.assertRaises(ValueError):agent.player()

class MusicQueueTests(unittest.TestCase):
    def snapshot(self):
        return {'source': 'spotify_connect', 'scope': 'loaded_window', 'observed_at_ms': 1,
                'context_uri': '', 'current': None, 'next': [], 'previous': []}

    def test_read_distinguishes_unknown_from_observed_empty_and_strips_metadata(self):
        import json
        for queue in (None, self.snapshot()):
            reply = types.SimpleNamespace(returncode=0, stdout=json.dumps({'queue': queue, 'tracks': [
                {'id': 'spotify:track:' + 'a' * 22, 'name': 'song', 'artists': ['artist'], 'secret': 'omit'}]}))
            with patch.object(agent.subprocess, 'run', return_value=reply) as remote:
                status, result = agent.music_queue()
                self.assertEqual(status, 200)
                self.assertEqual(result['queue'], queue)
                self.assertNotIn('secret', result['tracks'][0])
                self.assertEqual(remote.call_count, 1)

    def test_edit_conflict_and_unknown_results_are_never_retried(self):
        import json
        command = {'action': 'queue_edit', 'expected': self.snapshot(), 'order': []}
        for reply, status, result in [
            ({'applied': True}, 200, {'applied': True}),
            ({'error': 'queue changed; refresh before editing'}, 409, {'error': 'queue_changed'}),
            ({'error': 'private upstream failure'}, 503, {'error': 'queue_unavailable'}),
        ]:
            with self.subTest(reply=reply), patch.object(agent.subprocess, 'run', return_value=types.SimpleNamespace(returncode=0, stdout=json.dumps(reply))) as remote:
                self.assertEqual(agent.music_queue(command), (status, result))
                self.assertEqual(remote.call_count, 1)

    def test_invalid_edit_never_reaches_speaker(self):
        with patch.object(agent.subprocess, 'run') as remote:
            with self.assertRaises(ValueError):
                agent.music_queue({'action': 'queue_edit', 'expected': self.snapshot(), 'order': [0]})
            remote.assert_not_called()
