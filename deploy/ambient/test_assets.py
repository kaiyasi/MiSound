import hashlib
import importlib.util
import math
from pathlib import Path
import struct
import tempfile
import unittest
import wave

spec = importlib.util.spec_from_file_location('make_assets', Path(__file__).with_name('make-assets.py'))
assets = importlib.util.module_from_spec(spec)
spec.loader.exec_module(assets)


class AssetsTests(unittest.TestCase):
    def test_pcm_levels_periodic_filter_and_reproducibility(self):
        for name in assets.NAMES:
            data = assets.pcm(name)
            self.assertEqual(data, assets.pcm(name))
            values = struct.unpack('<' + 'h' * (len(data) // 2), data)
            self.assertEqual(len(values), assets.RATE * assets.SECONDS)
            self.assertLessEqual(max(map(abs, values)), 16384)
            rms = math.sqrt(sum(value * value for value in values) / len(values)) / 32767
            self.assertGreater(rms, 0.07)
            self.assertLessEqual(rms, 0.101)
            self.assertLess(abs(sum(values) / len(values)), 1)
        original = [0.4, -0.3, 0.8, -0.2]
        filtered = assets.circular_filter(original, 0.92)
        self.assertAlmostEqual(filtered[0], 0.92 * filtered[-1] + 0.08 * original[0])

    def test_wav_manifest_and_refuse_overwrite(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / 'assets'
            manifest = assets.build(directory)
            for name, entry in manifest['files'].items():
                path = directory / name
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), entry['sha256'])
                with wave.open(str(path)) as source:
                    self.assertEqual((source.getnchannels(), source.getsampwidth(), source.getframerate(), source.getnframes()),
                                     (1, 2, assets.RATE, assets.RATE * assets.SECONDS))
            with self.assertRaises(FileExistsError):
                assets.build(directory)
            with self.assertRaises(ValueError):
                assets.pcm('../other')


if __name__ == '__main__':
    unittest.main()
