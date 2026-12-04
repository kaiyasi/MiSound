import copy
import unittest
from mipod_core.queue_snapshot import queue_snapshot, normalize_queue_edit


class QueueSnapshotTests(unittest.TestCase):
    def sample(self):
        row = {'id': 'spotify:track:' + 'a' * 22, 'provider': 'queue', 'private': 'omit'}
        return {'source': 'spotify_connect', 'scope': 'loaded_window', 'observed_at_ms': 10,
                'context_uri': 'spotify:playlist:' + 'b' * 22,
                'current': row, 'next': [row, row], 'previous': [], 'secret': 'omit'}

    def test_preserves_duplicates_and_order_without_private_metadata(self):
        value = queue_snapshot(self.sample())
        self.assertEqual(len(value['next']), 2)
        self.assertEqual(value['next'][0], value['next'][1])
        self.assertNotIn('private', value['current'])
        self.assertNotIn('secret', value)

    def test_missing_observation_and_observed_empty_are_distinct(self):
        self.assertIsNone(queue_snapshot(None))
        value = self.sample()
        value.update(current=None, next=[])
        self.assertEqual(queue_snapshot(value)['next'], [])

    def test_rejects_partial_or_malformed_observations(self):
        for field, value in [('source', 'local_guess'), ('scope', 'complete'),
                             ('observed_at_ms', True), ('next', [{}]), ('previous', None),
                             ('next', self.sample()['next'] * 501)]:
            sample = copy.deepcopy(self.sample())
            sample[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                queue_snapshot(sample)

    def test_edit_selects_occurrences_and_rejects_duplicate_or_invalid_indices(self):
        expected = self.sample()
        result = normalize_queue_edit({'action': 'queue_edit', 'expected': expected, 'order': [1, 0]})
        self.assertEqual(result['order'], [1, 0])
        for order in ([0, 0], [True], [-1], [2], [0.0], '0'):
            with self.subTest(order=order), self.assertRaises(ValueError):
                normalize_queue_edit({'action': 'queue_edit', 'expected': expected, 'order': order})

    def test_context_delimiters_cannot_be_removed_or_crossed(self):
        expected = self.sample()
        expected['next'] = [expected['next'][0], {'id': 'spotify:delimiter', 'provider': 'context'}, expected['next'][1]]
        for order in ([0, 1, 2], [1], [0, 1], [1, 2]):
            normalize_queue_edit({'action': 'queue_edit', 'expected': expected, 'order': list(order)})
        for order in ([], [0, 2], [2, 1, 0], [1, 0], [2, 1]):
            with self.subTest(order=order), self.assertRaises(ValueError):
                normalize_queue_edit({'action': 'queue_edit', 'expected': expected, 'order': order})
