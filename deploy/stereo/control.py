#!/usr/bin/env python3
"""Fixed-host, reversible MiPod stereo deployment over verified SSH."""
import argparse, hashlib, io, json, os, pathlib, subprocess, tarfile
ROOT = pathlib.Path(os.environ.get('MIPOD_STEREO_ROOT', pathlib.Path(__file__).resolve().parents[2]))
HERE = pathlib.Path(__file__).resolve().parent
BINARY_SHA256 = {'snapclient': 'cdb79ccfa736588572ba20e6304eef4665fb0b089589b9a4a74dd58a108113c4', 'snapserver': 'bddbfa173040a3e38847708f27075b20cef418891598a9d46dcc1c8d1e47fc37'}
# Wi-Fi MAC of each speaker, checked before any change so a wrong host is never touched.
MACS = {1: os.environ.get('MISOUND_POD1_MAC', '').lower(), 2: os.environ.get('MISOUND_POD2_MAC', '').lower()}
def ssh(n, command, data=None):
    p = subprocess.run([str(ROOT / f'deploy/cloudflared/ssh-speaker-{n}.sh'), command], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
    if p.returncode:
        raise RuntimeError(f'pod-{n}: {p.stderr.decode(errors="replace")[-600:]}')
    return p.stdout.decode()
def identity(n):
    out = ssh(n, 'cat /sys/class/net/wlan0/address; ip -4 addr show dev wlan0').splitlines()
    if out[0].lower() != MACS[n]: raise RuntimeError(f'pod-{n}: MAC mismatch')
    return next(line.split()[1].split('/')[0] for line in out if line.strip().startswith('inet '))
def restore(n):
    return ssh(n, '''set -e
b=/data/mipod/stereo
[ -d "$b/backup" ] || exit 0
[ ! -x "$b/stereo-service" ] || "$b/stereo-service" stop
rm -f "$b/enabled"
/data/mipod/spotify/spotify-service stop
cp -p "$b/backup/run.sh" /data/mipod/spotify/run.sh
cp -p "$b/backup/spotify-service" /data/mipod/spotify/spotify-service
cp -p "$b/backup/hook" /data/debug_skwifi_hq.sh
if [ -s /data/mipod/spotify/state/credentials.json ]; then /data/mipod/spotify/spotify-service start; fi
''')
def install(n, address):
    # Capture once, before changing any original file. No credentials are included.
    ssh(n, '''set -e
umask 077
b=/data/mipod/stereo
mkdir -p "$b"
if [ ! -d "$b/backup" ]; then
 mkdir "$b/backup.pending"
 cp -p /data/mipod/spotify/run.sh "$b/backup.pending/run.sh"
 cp -p /data/mipod/spotify/spotify-service "$b/backup.pending/spotify-service"
 cp -p /data/debug_skwifi_hq.sh "$b/backup.pending/hook"
 cp -p /etc/asound.conf "$b/backup.pending/asound.conf"
 sha256sum "$b/backup.pending/"* > "$b/backup.pending/SHA256SUMS"
 mv "$b/backup.pending" "$b/backup"
fi
''')
    for name, expected in BINARY_SHA256.items():
        if hashlib.sha256((ROOT / '.runtime/snapcast-source/bin' / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError(f'Binary checksum mismatch: {name}')
    if hashlib.sha256((ROOT / '.runtime/stereo-probe/audio-router').read_bytes()).hexdigest() != 'f7c171190a01c57806b242ddebec8e11a0f37a10d1c7f4ba8040859390e6c2ff':
        raise RuntimeError('Binary checksum mismatch: audio-router')
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        for name in ['supervise.sh', 'stereo-service', 'write-audio.sh', 'bt-audio.sh', 'bluetooth-route.sh']:
            tar.add(HERE / name, arcname=name)
        tar.add(ROOT / '.runtime/stereo-probe/audio-router', arcname='audio-router')
        for name in (['snapclient', 'snapserver'] if n == 1 else ['snapclient']):
            tar.add(ROOT / '.runtime/snapcast-source/bin' / name, arcname=name)
    ssh(n, 'set -e; tar xzf - -C /data/mipod/stereo; chmod 700 /data/mipod/stereo/*.sh /data/mipod/stereo/stereo-service /data/mipod/stereo/snap* /data/mipod/stereo/audio-router', buf.getvalue())
    original = ssh(n, 'cat /data/mipod/stereo/backup/run.sh')
    service = ssh(n, 'cat /data/mipod/stereo/backup/spotify-service')
    hook = ssh(n, 'cat /data/mipod/stereo/backup/hook')
    if n == 1:
        old = "'aplay -q -D default -t raw -f S16_LE -r 44100 -c 2'"
        if old not in original: raise RuntimeError('Unexpected Spotify output configuration')
        original = original.replace(old, "'/data/mipod/stereo/write-audio.sh'")
    else:
        service = service.replace('start_service() {', 'start_service() {\n    if [ -f /data/mipod/stereo/enabled ]; then return 0; fi')
    # Start stereo before the existing boot launcher can start Spotify.
    lines = hook.splitlines(True)
    lines.insert(1, '[ ! -x /data/mipod/stereo/stereo-service ] || /data/mipod/stereo/stereo-service start\n')
    hook = ''.join(lines)
    for target, content in [('spotify/run.sh',original),('spotify/spotify-service',service)]:
        ssh(n, f'cat > /data/mipod/{target}; chmod 700 /data/mipod/{target}', content.encode())
    ssh(n, 'cat > /data/debug_skwifi_hq.sh; chmod 700 /data/debug_skwifi_hq.sh', hook.encode())
    role = 'leader' if n == 1 else 'follower'
    for name in (['snapclient', 'snapserver'] if n == 1 else ['snapclient']):
        actual = ssh(n, f'sha256sum /data/mipod/stereo/{name}').split()[0]
        if actual != BINARY_SHA256[name]: raise RuntimeError(f'pod-{n}: deployed checksum mismatch')
    ssh(n, f'''set -e
b=/data/mipod/stereo
printf '%s\\n' {role} > "$b/role"
printf '%s\\n' {2-n} > "$b/channel"
printf '%s\\n' {address} > "$b/server-address"
touch "$b/enabled"
# Preserve the existing Bluetooth mode; Spotify management must not change it.
# Only terminate the previously verified temporary probe executables.
for name in snapclient snapserver; do
 for p in $(pidof "$name" 2>/dev/null); do
  case "$(readlink /proc/$p/exe)" in /tmp/mipod-snap-test/*) kill "$p";; esac
 done
done
/data/mipod/spotify/spotify-service stop
"$b/stereo-service" restart
''')
def main():
    ap=argparse.ArgumentParser(); ap.add_argument('action', choices=['enable','disable','status','reconcile','swap']); args=ap.parse_args()
    # Observing (status/reconcile) must not hide a reachable pod behind an unpowered one.
    observe=args.action in ('status','reconcile')
    addresses={}
    for n in MACS:
        try: addresses[n]=identity(n)
        except (RuntimeError, OSError, subprocess.TimeoutExpired, StopIteration, IndexError):
            if not observe: raise
    if args.action == 'enable':
        changed=[]
        try:
            for n in MACS:
                changed.append(n); install(n,addresses[1])
            ssh(1,'/data/mipod/spotify/spotify-service start')
        except Exception:
            for n in reversed(changed): restore(n)
            raise
    elif args.action == 'disable':
        for n in reversed(MACS): restore(n)
    elif args.action == 'reconcile' and 1 in addresses and 2 in addresses:
        ssh(2, f'''b=/data/mipod/stereo; [ ! -f "$b/enabled" ] || if [ "$(cat "$b/server-address")" != {addresses[1]} ]; then printf '%s\\n' {addresses[1]} > "$b/server-address"; "$b/stereo-service" restart; fi''')
    elif args.action == 'swap':
        for n in MACS:
            ssh(n, '''b=/data/mipod/stereo; [ -f "$b/enabled" ] || exit 1; old=$(cat "$b/channel"); case "$old" in 0) echo 1;; 1) echo 0;; *) exit 2;; esac > "$b/channel"; "$b/stereo-service" restart''')
    result={'synchronization_error_ms':None,'devices':{}}
    for n in addresses:
        raw=ssh(n, '''b=/data/mipod/stereo
if [ -f "$b/enabled" ]; then echo enabled; else echo disabled; fi
cat "$b/role" "$b/channel" 2>/dev/null
for name in librespot snapclient snapserver; do printf '%s=' "$name"; pidof "$name" || echo; done
if [ -f "$b/bluetooth-enabled" ]; then echo bluetooth_mode=snapcast; else echo bluetooth_mode=native; fi
true''').splitlines()
        fields=dict(line.split('=',1) for line in raw if '=' in line)
        result['devices'][f'pod-{n}']={'address':addresses[n], 'enabled':raw[0]=='enabled', 'role':raw[1] if len(raw)>1 else None, 'channel':raw[2] if len(raw)>2 else None, 'bluetooth_mode':fields.pop('bluetooth_mode', 'unknown'), 'processes':fields}
    print(json.dumps(result,ensure_ascii=False,indent=2))
if __name__=='__main__': main()
