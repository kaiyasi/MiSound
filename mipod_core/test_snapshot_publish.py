import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .snapshot_publish import publish


class SnapshotPublishTests(unittest.TestCase):
    def test_flush_failure_does_not_publish(self):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / 'source', Path(folder) / 'target'
            source.write_bytes(b'private')
            with patch('mipod_core.snapshot_publish.os.fsync', side_effect=OSError('disk')):
                with self.assertRaises(OSError):
                    publish(source, target)
            self.assertFalse(target.exists())

    def test_directory_flush_failure_preserves_valid_file_and_reports_error(self):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / 'source', Path(folder) / 'target'
            source.write_bytes(b'private')
            source.chmod(0o600)
            with patch('mipod_core.snapshot_publish.os.fsync', side_effect=[None, OSError('disk')]):
                with self.assertRaises(OSError):
                    publish(source, target)
            self.assertEqual(target.read_bytes(), b'private')
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                publish(source, target)
