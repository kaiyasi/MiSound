import importlib.util
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

spec = importlib.util.spec_from_file_location('make_assets', Path(__file__).with_name('make-assets.py'))
assets = importlib.util.module_from_spec(spec)
spec.loader.exec_module(assets)


class LoopPlayerTests(unittest.TestCase):
    def test_continuous_raw_stream_and_stop(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            binary = root / 'player'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-O2',
                            str(Path(__file__).with_name('loop-player.c')), '-o', str(binary)], check=True)
            assets.build(root / 'assets')
            capture = root / 'capture'
            marker = root / 'stopped'
            # Fake output sink exercises the actual process/pipe; no sound device.
            sink = root / 'aplay'
            sink.write_text('''#!/usr/bin/env python3
import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN if os.environ.get('IGNORE_TERM') else lambda *_: (Path(os.environ['STOP_MARKER']).write_text('stopped'), sys.exit(0)))
size = int(os.environ['CAPTURE_BYTES'])
with open(os.environ['CAPTURE_PATH'], 'wb') as output:
    while size:
        data = os.read(0, min(size, 8192))
        if not data: sys.exit(3)
        output.write(data)
        size -= len(data)
while True: time.sleep(0.1)
''')
            sink.chmod(0o755)
            expected = assets.pcm('deep')
            environment = dict(os.environ, PATH=str(root) + ':' + os.environ['PATH'],
                               CAPTURE_PATH=str(capture), CAPTURE_BYTES=str(len(expected)*2+4096),
                               STOP_MARKER=str(marker))
            child = subprocess.Popen([str(binary), str(root / 'assets/deep.wav')], env=environment)
            try:
                deadline = time.monotonic()+5
                while time.monotonic()<deadline:
                    if capture.exists() and capture.stat().st_size == len(expected)*2+4096:
                        break
                    self.assertIsNone(child.poll())
                    time.sleep(0.02)
                self.assertEqual(capture.read_bytes(), expected*2+expected[:4096])
                child.send_signal(signal.SIGTERM)
                self.assertEqual(child.wait(timeout=3), 0)
                self.assertEqual(marker.read_text(), 'stopped')
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=3)
            # Abrupt supervisor death must also stop its output process.
            capture.unlink()
            marker.unlink()
            child = subprocess.Popen([str(binary), str(root / 'assets/deep.wav')], env=environment)
            try:
                deadline = time.monotonic()+5
                while time.monotonic()<deadline:
                    if capture.exists() and capture.stat().st_size == len(expected)*2+4096: break
                    self.assertIsNone(child.poll())
                    time.sleep(0.02)
                self.assertEqual(capture.stat().st_size, len(expected)*2+4096)
                child.kill()
                child.wait(timeout=3)
                deadline = time.monotonic()+3
                while not marker.exists() and time.monotonic()<deadline: time.sleep(0.02)
                self.assertEqual(marker.read_text(), 'stopped')
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=3)
            # Losing the controller must stop the whole controller -> loop ->
            # sink chain, not merely handle the loop process itself dying.
            capture.unlink()
            marker.unlink()
            controller = subprocess.Popen([
                sys.executable, '-c',
                'import subprocess,sys,time; '
                'child=subprocess.Popen(sys.argv[1:]); '
                'print(child.pid,flush=True); time.sleep(30)',
                str(binary), str(root / 'assets/deep.wav')],
                env=environment, stdout=subprocess.PIPE, text=True)
            try:
                self.assertTrue(controller.stdout.readline().strip().isdigit())
                deadline = time.monotonic()+5
                while time.monotonic()<deadline:
                    if capture.exists() and capture.stat().st_size == len(expected)*2+4096: break
                    self.assertIsNone(controller.poll())
                    time.sleep(0.02)
                self.assertEqual(capture.stat().st_size, len(expected)*2+4096)
                controller.kill()
                controller.wait(timeout=3)
                deadline = time.monotonic()+3
                while not marker.exists() and time.monotonic()<deadline: time.sleep(0.02)
                self.assertEqual(marker.read_text(), 'stopped')
            finally:
                if controller.poll() is None:
                    controller.terminate()
                    controller.wait(timeout=3)
                controller.stdout.close()
            # A wedged output sink cannot keep the supervisor alive indefinitely.
            capture.unlink()
            child = subprocess.Popen([str(binary), str(root / 'assets/deep.wav')],
                                     env=dict(environment, IGNORE_TERM='1'))
            try:
                deadline = time.monotonic()+5
                while time.monotonic()<deadline:
                    if capture.exists() and capture.stat().st_size == len(expected)*2+4096: break
                    self.assertIsNone(child.poll())
                    time.sleep(0.02)
                self.assertEqual(capture.stat().st_size, len(expected)*2+4096)
                child.terminate()
                self.assertEqual(child.wait(timeout=3), 0)
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=3)
            for path in [root / 'missing.wav', root / 'invalid.wav', root / 'link.wav']:
                if path.name == 'invalid.wav': path.write_bytes(b'invalid')
                if path.name == 'link.wav': path.symlink_to(root / 'assets/deep.wav')
                completed = subprocess.run([str(binary), str(path)], env=environment, capture_output=True, timeout=3)
                self.assertNotEqual(completed.returncode, 0)


if __name__ == '__main__':
    unittest.main()
