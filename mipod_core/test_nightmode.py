import unittest
from unittest.mock import patch
from .automation import nightmode, normalize_nightmode

class NightmodeTests(unittest.TestCase):
    def setUp(self):
        self.payload = dict(enabled=True, dim_light=True, lower_volume=False, start='23:00', stop='07:00')

    def test_cross_midnight_and_strict_validation(self):
        self.assertEqual(normalize_nightmode(self.payload), self.payload)
        for changes in ({'enabled': 1}, {'start': '24:00'}, {'stop': '23:00'}, {'extra': True}, {'start': None}):
            with self.assertRaises(ValueError):
                normalize_nightmode({**self.payload, **changes})

    @patch('mipod_core.automation._request')
    def test_read_filters_and_write_requires_exact_confirmation(self, request):
        request.return_value = 200, {'ok': True, **self.payload, 'private': 'omitted'}
        self.assertEqual(nightmode()[1], {'ok': True, **self.payload, 'device': 'pod-1'})
        self.assertEqual(nightmode(self.payload)[0], 200)
        request.return_value = 200, {'ok': True, **self.payload, 'enabled': False}
        self.assertEqual(nightmode(self.payload)[0], 503)
        self.assertEqual(request.call_count, 3)

    @patch('mipod_core.automation._request')
    def test_invalid_upstream_is_unavailable_without_retry(self, request):
        for data in ({}, {'ok': True}, {'ok': False}, []):
            request.return_value = 200, data
            self.assertEqual(nightmode()[0], 503)
        self.assertEqual(request.call_count, 4)
