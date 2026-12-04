import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from .stereo import request_ambient


class TimerTests(unittest.TestCase):
    def test_start_accepts_bounded_minutes_and_snapshot_reports_remaining(self):
        from .ambient import normalize_ambient, ambient_snapshot
        self.assertEqual(normalize_ambient({'action': 'start', 'asset': 'soft', 'minutes': 30})['minutes'], 30)
        self.assertNotIn('minutes', normalize_ambient({'action': 'start', 'asset': 'soft'}))
        for bad in (0, 721, '30', True, 1.5):
            with self.assertRaises(ValueError):
                normalize_ambient({'action': 'start', 'asset': 'soft', 'minutes': bad})
        with self.assertRaises(ValueError):
            normalize_ambient({'action': 'stop', 'minutes': 30})
        state = {'instance': 'a'*32, 'generation': 3, 'asset': 'soft', 'ends_in_s': 1799}
        self.assertEqual(ambient_snapshot({'ok': True, 'state': state})['state']['ends_in_s'], 1799)
        with self.assertRaises(ValueError):
            ambient_snapshot({'ok': True, 'state': {**state, 'ends_in_s': -1}})


class TransportTests(unittest.TestCase):
    def test_negative_response_keeps_observation_and_never_retries(self):
        state = {'instance': 'b'*32, 'generation': 8, 'asset': 'deep'}
        with tempfile.TemporaryDirectory() as directory:
            token = Path(directory)/'token'
            token.write_text('test-only')
            with patch.dict('os.environ', {'MIPOD_STEREO_TOKEN_FILE': str(token)}):
                response = HTTPError('http://test', 503, 'unconfirmed', {}, io.BytesIO(json.dumps({'ok': False, 'state': state, 'error': 'private'}).encode()))
                with patch('mipod_core.stereo.urlopen', side_effect=response) as remote:
                    code, result = request_ambient({'action': 'stop'})
                self.assertEqual(code, 503)
                self.assertEqual(result, {'ok': False, 'state': {**state, 'ends_in_s': None}, 'error': 'ambient_unconfirmed'})
                self.assertEqual(remote.call_count, 1)
                self.assertEqual(remote.call_args.kwargs['timeout'], 70)

    def test_malformed_or_excessive_error_body_never_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            token = Path(directory)/'token'
            token.write_text('test-only')
            with patch.dict('os.environ', {'MIPOD_STEREO_TOKEN_FILE': str(token)}):
                for body in (b'private failure', b' '*8193):
                    response = HTTPError('http://test', 503, 'failed', {}, io.BytesIO(body))
                    with patch('mipod_core.stereo.urlopen', side_effect=response) as remote:
                        self.assertEqual(request_ambient(), (503, {'error': 'ambient_unavailable'}))
                        self.assertEqual(remote.call_count, 1)
