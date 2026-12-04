import json
import unittest

from native_status import IDS, reconcile


def report(pod, **changes):
    info = {'current_device_id': IDS[pod], 'group_id': '123', 'left_device_id': IDS['pod-2'],
            'right_device_id': IDS['pod-1'], 'server_device_id': IDS['pod-2'], 'stereo_status': 1, 'channel_switch': 1}
    info.update(changes)
    return json.dumps({'code': 0, 'data': json.dumps({'stereoInfo': info})})


class NativeStatusTest(unittest.TestCase):
    def test_agreeing_reports_and_actual_server(self):
        result = reconcile({pod: report(pod) for pod in IDS})
        self.assertEqual((result['state'], result['left'], result['right'], result['server']),
                         ('reported', 'pod-2', 'pod-1', 'pod-2'))

    def test_disagreement_does_not_claim_a_group(self):
        self.assertEqual(reconcile({'pod-1': report('pod-1'), 'pod-2': report('pod-2', server_device_id=IDS['pod-1'])}), {'state': 'unknown'})

    def test_channel_switch_must_be_consistent_and_numeric(self):
        self.assertEqual(reconcile({'pod-1': report('pod-1'), 'pod-2': report('pod-2', channel_switch=0)}), {'state': 'unknown'})
        self.assertEqual(reconcile({pod: report(pod, channel_switch=True) for pod in IDS}), {'state': 'unknown'})
        self.assertEqual(reconcile({'pod-1': report('pod-1'), 'pod-2': report('pod-2', channel_switch=True)}), {'state': 'unknown'})
        self.assertEqual(reconcile({'pod-1': report('pod-1'), 'pod-2': report('pod-2', stereo_status=True)}), {'state': 'unknown'})

    def test_unexpected_device_and_bad_response_fail(self):
        with self.assertRaises(ValueError):
            reconcile({'pod-1': report('pod-1', current_device_id='other'), 'pod-2': report('pod-2')})
        with self.assertRaises(ValueError):
            reconcile({'pod-1': '{}', 'pod-2': report('pod-2')})
