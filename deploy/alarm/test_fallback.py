"""No sound device: assert fallback shutdown reaps even a TERM-ignoring sink."""
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest

SCRIPT = Path(__file__).with_name('fallback.sh').resolve()


class FallbackShutdownTests(unittest.TestCase):
    def test_shutdown_reaps_output_before_acknowledging(self):
        for stop_signal in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=stop_signal), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                sink = root / 'aplay'
                sink.write_text('#!/usr/bin/env python3\nimport os, signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nopen(os.environ["FALLBACK_TEST_PID"], "w").write(str(os.getpid()))\nwhile True: time.sleep(1)\n')
                sink.chmod(0o700)
                marker = root / 'pid'
                environment = dict(os.environ, PATH=str(root) + ':' + os.environ['PATH'], FALLBACK_TEST_PID=str(marker))
                process = subprocess.Popen(['sh', str(SCRIPT)], env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                child = None
                try:
                    deadline = time.monotonic() + 5
                    while not marker.exists() and time.monotonic() < deadline:
                        self.assertIsNone(process.poll())
                        time.sleep(0.01)
                    self.assertTrue(marker.exists(), 'fake output did not start')
                    child = int(marker.read_text())
                    process.send_signal(stop_signal)
                    self.assertEqual(process.wait(timeout=3), 0)
                    # wait() in the supervisor must have reaped this exact child.
                    self.assertFalse(Path(f'/proc/{child}').exists(), 'output survived acknowledged shutdown')
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=3)
                    if child is not None:
                        try:
                            os.kill(child, signal.SIGKILL)
                        except ProcessLookupError:
                            pass


    def test_native_supervisor_preserves_tone_gap_and_closes_sink_after_crash(self):
        import wave
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / 'fallback-player'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-O2', str(SCRIPT.with_name('fallback-player.c')), '-o', str(binary)], check=True)
            asset = root / 'fallback.wav'
            subprocess.run(['python3', str(SCRIPT.with_name('make-fallback.py')), str(asset)], check=True, stdout=subprocess.DEVNULL)
            with wave.open(str(asset), 'rb') as source:
                self.assertEqual(source.getframerate(), 16000)
                tone = source.readframes(source.getnframes())
            cycle = tone + bytes(32000)
            expected = cycle * 2 + cycle[:1024]
            sink = root / 'aplay'
            sink.write_text('''#!/usr/bin/env python3
import os, signal, sys, time
assert sys.argv[sys.argv.index('-r') + 1] == '16000'
signal.signal(signal.SIGTERM, signal.SIG_IGN)
open(os.environ['FALLBACK_TEST_PID'], 'w').write(str(os.getpid()))
remaining = int(os.environ['CAPTURE_BYTES'])
with open(os.environ['CAPTURE_PATH'], 'wb') as output:
    while remaining:
        data = os.read(0, min(8192, remaining))
        if not data: sys.exit(3)
        output.write(data)
        remaining -= len(data)
while True: time.sleep(1)
''')
            sink.chmod(0o700)
            marker, capture = root / 'pid', root / 'capture'
            environment = dict(os.environ, PATH=str(root) + ':' + os.environ['PATH'], FALLBACK_TEST_PID=str(marker), CAPTURE_PATH=str(capture), CAPTURE_BYTES=str(len(expected)))
            for stop_signal in (signal.SIGTERM, signal.SIGKILL):
                with self.subTest(signal=stop_signal):
                    process = subprocess.Popen([str(binary), str(asset)], env=environment, stderr=subprocess.DEVNULL)
                    child = None
                    try:
                        deadline = time.monotonic() + 5
                        while time.monotonic() < deadline:
                            if capture.exists() and capture.stat().st_size == len(expected):
                                break
                            self.assertIsNone(process.poll())
                            time.sleep(0.01)
                        self.assertEqual(capture.read_bytes(), expected)
                        child = int(marker.read_text())
                        process.send_signal(stop_signal)
                        process.wait(timeout=3)
                        deadline = time.monotonic() + 3
                        while time.monotonic() < deadline:
                            try:
                                state = Path(f'/proc/{child}/stat').read_text().split(') ')[1].split()[0]
                            except FileNotFoundError:
                                break
                            if state == 'Z':
                                break
                            time.sleep(0.01)
                        else:
                            self.fail('output survived supervisor shutdown')
                        if stop_signal == signal.SIGTERM:
                            self.assertEqual(process.returncode, 0)
                            self.assertFalse(Path(f'/proc/{child}').exists())
                    finally:
                        if process.poll() is None:
                            process.kill()
                            process.wait(timeout=3)
                        if child is not None:
                            try: os.kill(child, signal.SIGKILL)
                            except ProcessLookupError: pass
                        marker.unlink(missing_ok=True)
                        capture.unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main()
