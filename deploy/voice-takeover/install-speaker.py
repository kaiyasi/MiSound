"""Install prepared files over the existing SSH tunnel, without exposing keys.

Does not start the agent or change the boot entry. Run after build/tests and ASR
health checks, then use start-agent.sh for its coordinated microphone handoff.
"""
import io
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PRIVATE = ROOT / ".runtime/voice-private"
BINARY = ROOT / ".runtime/voice-build/armv7-unknown-linux-gnueabihf/release/xiaoai-agent"
SSH = ROOT / "deploy/cloudflared/ssh-speaker.sh"
FILES = {
    "speak.sh": (ROOT / "deploy/voice-takeover/speak.sh", 0o700),
    "xiaoai-agent": (BINARY, 0o700),
    "start-agent.sh": (ROOT / "xiaoai-agent/start-agent.sh", 0o700),
    "agent.yaml": (PRIVATE / "agent.yaml", 0o600),
    "secrets.env": (PRIVATE / "secrets.env", 0o600),
    "boot-agent.sh": (ROOT / "deploy/voice-takeover/boot-agent.sh", 0o700),
    "disable-agent.sh": (ROOT / "deploy/voice-takeover/disable-agent.sh", 0o700),
}
data = io.BytesIO()
with tarfile.open(fileobj=data, mode="w") as archive:
    for name, (path, mode) in FILES.items():
        entry = tarfile.TarInfo(name)
        content = path.read_bytes()
        entry.size = len(content)
        entry.mode = mode
        archive.addfile(entry, io.BytesIO(content))
install = '''set -e
umask 077
test ! -f /tmp/xiaoai-agent/xiaoai-agent.pid
mkdir -p /data/open-xiaoai /data/open-xiaoai/.install
chmod 700 /data/open-xiaoai
tar -xf - -C /data/open-xiaoai/.install
for f in /data/open-xiaoai/.install/*; do mv "$f" /data/open-xiaoai/; done
'''
subprocess.run([str(SSH), install], input=data.getvalue(), check=True)
subprocess.run([str(SSH), "cd /data/open-xiaoai && set -a && . ./secrets.env && set +a && ./xiaoai-agent -c ./agent.yaml --check-config"], check=True)
print("Speaker files installed and validated; voice takeover has not started.")
