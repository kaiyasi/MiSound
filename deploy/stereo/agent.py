"""Private control service; commands serialized, status never invented."""
import datetime
import hmac
import json
import pathlib
import re
import os
import shlex
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from alarm_payload import normalize_alarm
from native_status import reconcile as reconcile_native
from mipod_core.queue_snapshot import queue_snapshot, normalize_queue_edit
from mipod_core.ambient import normalize_ambient, ambient_snapshot
from native_control import operate as native_operate

TOKEN = ''
lock = threading.Lock()
state_lock = threading.Lock()
state = {'status': 'starting', 'devices': {}, 'observed_at': None, 'synchronization_error_ms': None, 'operation': None}
native_state = {'state': 'unknown', 'observed_at': None}
native_operation = None
NATIVE_BACKUP = pathlib.Path(os.environ.get('MIPOD_NATIVE_BACKUP', '/state/native-stereo.json'))
def run(action):
    p = subprocess.run(['python', '/app/deploy/stereo/control.py', action], capture_output=True, text=True, timeout=600)
    if p.returncode: raise RuntimeError('裝置連線或服務操作失敗，請稍後重試。')
    return json.loads(p.stdout)
def update(result):
    with state_lock:
        state.update(result)
        state['status'] = 'observed'
        state['observed_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        state.pop('error', None)
def operation(action):
    try: update(run(action))
    except Exception:
        with state_lock:
            state['status']='degraded'; state['error']='裝置連線或服務操作失敗，請稍後重試。'
    finally:
        with state_lock: state['operation']=None
        lock.release()
def poll():
    while True:
        if lock.acquire(False):
            operation('reconcile')
        time.sleep(30)
def native_snapshot():
    root = pathlib.Path(os.environ.get('MIPOD_STEREO_ROOT', '/app'))
    reports = {}
    for number in (1, 2):
        result = subprocess.run([str(root / f'deploy/cloudflared/ssh-speaker-{number}.sh'),
                                 'ubus call miplay query_device_groupInfo'],
                                capture_output=True, text=True, timeout=15)
        if result.returncode:
            raise RuntimeError('native status unavailable')
        reports[f'pod-{number}'] = result.stdout
    snapshot = reconcile_native(reports)
    snapshot['observed_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return snapshot

def native_poll():
    while True:
        if lock.acquire(False):
            try:
                snapshot = native_snapshot()
            except Exception:
                snapshot = {'state': 'unknown', 'observed_at': None}
            finally:
                with state_lock:
                    native_state.clear()
                    native_state.update(snapshot)
                lock.release()
        time.sleep(30)
def native_work(action):
    global native_operation
    try:
        native_operate(pathlib.Path(os.environ.get('MIPOD_STEREO_ROOT', '/app')), NATIVE_BACKUP, action)
        snapshot = native_snapshot()
        snapshot['last_result'] = 'confirmed'
    except Exception:
        snapshot = {'state': 'unknown', 'observed_at': None, 'last_result': 'unconfirmed'}
    finally:
        with state_lock:
            native_state.clear(); native_state.update(snapshot)
            native_operation = None
        lock.release()

PLAYLIST_URI = re.compile(r'spotify:playlist:[A-Za-z0-9]{22}\Z')

def ambient_request(payload=None):
    command = normalize_ambient({'action': 'status'} if payload is None else payload)
    root = pathlib.Path(os.environ.get('MIPOD_STEREO_ROOT', '/app'))
    remote = '/data/mipod/ambient/mipod-ambient request ' + shlex.quote(json.dumps(command))
    # Starting over Spotify pauses it and reports Reserved until its output
    # supervisor has closed the sink; retry briefly so one click is enough.
    for attempt in range(6):
        result = subprocess.run([str(root / 'deploy/cloudflared/ssh-speaker-1.sh'), remote],
                                capture_output=True, text=True, timeout=65)
        if command['action'] != 'start' or attempt == 5:
            break
        try:
            if json.loads(result.stdout).get('error') != 'Reserved':
                break
        except ValueError:
            break
        time.sleep(1.5)
    # The CLI exits nonzero for a confirmed negative reply too. Preserve its
    # observed state, but never treat a nonzero successful reply as confirmed.
    snapshot = ambient_snapshot(json.loads(result.stdout))
    if result.returncode and snapshot['ok']:
        raise RuntimeError('ambient unavailable')
    if snapshot['ok']:
        observed = snapshot['state']
        if command['action'] == 'stop' and observed['asset'] is not None:
            raise ValueError('unconfirmed stop')
        if command['action'] == 'start' and observed['asset'] != command['asset']:
            raise ValueError('unconfirmed start')
        if command['action'] == 'volume' and (observed['asset'] is None or any(
                observed[key] != command[key] for key in ('instance', 'generation'))):
            raise ValueError('stale volume acknowledgement')
    return (200 if snapshot['ok'] else 503), snapshot

def player_raw(action, request=None):
    request = request or {'action': action}
    root = pathlib.Path(os.environ.get('MIPOD_STEREO_ROOT', '/app'))
    command = "wget -qO- --post-data=" + shlex.quote(json.dumps(request)) + " --header='Content-Type: application/json' http://127.0.0.1:12010/control"
    # Starting a playlist loads it and builds a shuffled pool on the speaker.
    result = subprocess.run([str(root / 'deploy/cloudflared/ssh-speaker-1.sh'), command],
                            capture_output=True, text=True, timeout=40 if action == 'play' else 15)
    if result.returncode:
        raise RuntimeError('player unavailable')
    data = json.loads(result.stdout)
    if not isinstance(data, dict):
        raise ValueError('invalid response')
    return data

def player(action='status', song_id=None, volume=None):
    if action not in {'status', 'pause', 'resume', 'previous', 'next', 'play', 'volume', 'level'}:
        raise ValueError('invalid action')
    if action == 'level':
        if type(volume) is not int or not 0 <= volume <= 100:
            raise ValueError('invalid level')
        set_level(volume)
        return {'accepted': True}
    if (action == 'play') != (song_id is not None) or (song_id is not None and not PLAYLIST_URI.fullmatch(song_id)):
        raise ValueError('invalid playlist')
    if (action == 'volume') != (volume is not None) and action != 'level' or (volume is not None and (type(volume) is not int or not 0 <= volume <= 100)):
        raise ValueError('invalid volume')
    request = ({'action': action, 'song_id': song_id} if song_id is not None
               else {'action': action, 'volume': volume} if volume is not None else {'action': action})
    data = player_raw(action, request)
    if action == 'play':
        # A fresh playlist load can come back paused when Spotify syncs the new
        # Connect session; nudge it once so "play" really starts playback.
        time.sleep(3)
        try:
            if player_raw('status').get('paused') is True:
                player_raw('resume')
        except Exception:
            pass
    if action != 'status':
        return {'accepted': True}
    if type(data.get('playing')) is not bool or type(data.get('paused')) is not bool:
        raise ValueError('invalid player state')
    current = data.get('current')
    snapshot = {'playing': data.get('playing') is True, 'paused': data.get('paused') is True,
            'current': {key: current[key] for key in ('id', 'name', 'duration_ms') if key in current}
                       if isinstance(current, dict) else None}
    if isinstance(snapshot['current'], dict):
        duration = snapshot['current'].get('duration_ms')
        if type(duration) is not int or not 0 < duration <= 604800000:
            snapshot['current'].pop('duration_ms', None)
    if 'native_queue' in data:
        snapshot['native_queue'] = queue_snapshot(data['native_queue'])
    volume = data.get('volume')
    if type(volume) is int and 0 <= volume <= 65535:
        snapshot['spotify_volume'] = round(volume * 100 / 65535)
    with state_lock:
        if volume_state['level'] is not None:
            snapshot['volume_level'] = volume_state['level']
    position = data.get('position_ms')
    if type(position) is int and 0 <= position <= 604800000:
        snapshot['position_ms'] = position
    snapshot['observed_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return snapshot

# ---- unified volume: one 0-100 level drives the speaker (native) and Spotify.
# 0-30: speaker held at its floor (native 0-4 sound identical), Spotify 0-100%.
# 30-100: Spotify at 100%, speaker 4-100. A loop re-aligns whichever side an
# outside source (speaker keys, alarm ramp, night mode, phone app) changed.
SPEAKER_FLOOR = 4
volume_state = {'speaker': None, 'spotify': None, 'level': None, 'observed_at': None}

def level_of(speaker, spotify):
    if speaker <= SPEAKER_FLOOR:
        return round(30 * spotify / 100)
    return min(100, round(30 + (speaker - SPEAKER_FLOOR) * 70 / (100 - SPEAKER_FLOOR)))

def targets_of(level):
    if level <= 30:
        return SPEAKER_FLOOR, round(level * 100 / 30)
    return round(SPEAKER_FLOOR + (level - 30) * (100 - SPEAKER_FLOOR) / 70), 100

def speaker_shell(command, timeout=15):
    root = pathlib.Path(os.environ.get('MIPOD_STEREO_ROOT', '/app'))
    result = subprocess.run([str(root / 'deploy/cloudflared/ssh-speaker-1.sh'), command],
                            capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('speaker unavailable')
    return result.stdout

def read_volumes():
    out = speaker_shell("ubus call mediaplayer player_get_play_status; echo '<<split>>'; "
                        "wget -qO- --post-data='{\"action\":\"status\"}' --header='Content-Type: application/json' http://127.0.0.1:12010/control")
    native, spotify = out.split('<<split>>', 1)
    speaker = json.loads(json.loads(native)['info'])['volume']
    raw = json.loads(spotify).get('volume')
    if type(speaker) is not int or not 0 <= speaker <= 100 or type(raw) is not int or not 0 <= raw <= 65535:
        raise ValueError('invalid volume state')
    return speaker, round(raw * 100 / 65535)

def write_volumes(speaker=None, spotify=None):
    parts = []
    if speaker is not None:
        parts.append("ubus call mediaplayer player_set_volume " + shlex.quote(json.dumps({'volume': speaker})) + " >/dev/null")
    if spotify is not None:
        parts.append("wget -qO- --post-data=" + shlex.quote(json.dumps({'action': 'volume', 'volume': spotify}))
                     + " --header='Content-Type: application/json' http://127.0.0.1:12010/control >/dev/null")
    if parts:
        speaker_shell(' && '.join(parts))

def remember(speaker, spotify):
    with state_lock:
        volume_state.update(speaker=speaker, spotify=spotify, level=level_of(speaker, spotify),
                            observed_at=datetime.datetime.now(datetime.timezone.utc).isoformat())

def align_once():
    """One read-compare-correct pass; caller holds `lock`."""
    speaker, spotify = read_volumes()
    with state_lock:
        last_speaker, last_spotify = volume_state['speaker'], volume_state['spotify']
    if speaker > SPEAKER_FLOOR and spotify != 100:
        if last_speaker is not None and speaker != last_speaker:
            # Speaker moved (keys, alarm ramp, night mode): it leads, Spotify follows.
            write_volumes(spotify=100)
            spotify = 100
        else:
            # Spotify moved (or first sight): scale the whole level by it.
            level = round(level_of(speaker, 100) * spotify / 100)
            speaker, spotify = targets_of(level)
            write_volumes(speaker, spotify)
    remember(speaker, spotify)

def set_level(level):
    speaker, spotify = targets_of(level)
    write_volumes(speaker, spotify)
    remember(speaker, spotify)

def volume_poll():
    while True:
        if lock.acquire(False):
            try:
                align_once()
            except Exception:
                pass
            finally:
                lock.release()
        time.sleep(15)

def alarm_request(payload=None, playlists=False):
    payload = {'action': 'list_playlists'} if playlists else normalize_alarm(payload or {'action': 'list'})
    endpoint = 'http://127.0.0.1:12010/control' if playlists else 'http://127.0.0.1:12012/alarms'
    command = "wget -qO- --post-data=" + shlex.quote(json.dumps(payload)) + " --header='Content-Type: application/json' " + endpoint
    root = pathlib.Path(os.environ.get('MIPOD_STEREO_ROOT', '/app'))
    result = subprocess.run([str(root / 'deploy/cloudflared/ssh-speaker-1.sh'), command], capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise RuntimeError('alarm unavailable')
    data = json.loads(result.stdout)
    if not isinstance(data, dict):
        raise ValueError('invalid alarm reply')
    if playlists:
        return {'playlists': data.get('playlists', [])}
    return {**data, 'available': data.get('ok') is True}

def music_queue(payload=None):
    payload = {'action': 'queue_read'} if payload is None else normalize_queue_edit(payload)
    root = pathlib.Path(os.environ.get('MIPOD_STEREO_ROOT', '/app'))
    command = "wget -qO- --post-data=" + shlex.quote(json.dumps(payload)) + " --header='Content-Type: application/json' http://127.0.0.1:12010/control"
    result = subprocess.run([str(root / 'deploy/cloudflared/ssh-speaker-1.sh'), command], capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise RuntimeError('queue unavailable')
    data = json.loads(result.stdout)
    if not isinstance(data, dict):
        raise ValueError('invalid queue response')
    if payload['action'] == 'queue_read':
        tracks = []
        for row in data.get('tracks', [])[:1000] if isinstance(data.get('tracks'), list) else []:
            if isinstance(row, dict) and isinstance(row.get('id'), str) and isinstance(row.get('name'), str):
                tracks.append({'id': row['id'][:128], 'name': row['name'][:300],
                               'artists': [a[:160] for a in row.get('artists', [])[:10] if isinstance(a, str)] if isinstance(row.get('artists'), list) else []})
        return 200, {'queue': queue_snapshot(data.get('queue')), 'tracks': tracks}
    if data.get('applied') is True:
        return 200, {'applied': True}
    # Failure text is never sent to the browser or interpreted as permission to retry.
    if isinstance(data.get('error'), str) and 'queue changed; refresh before editing' in data['error']:
        return 409, {'error': 'queue_changed'}
    return 503, {'error': 'queue_unavailable'}

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def respond(self,code,data):
        body=json.dumps(data,ensure_ascii=False).encode()
        self.send_response(code); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
    def authorized(self):
        return hmac.compare_digest(self.headers.get('Authorization',''), 'Bearer '+TOKEN)
    def do_GET(self):
        if not self.authorized(): return self.respond(401,{'error':'unauthorized'})
        if self.path == '/native-stereo':
            with state_lock: data = {**native_state, 'operation': native_operation, 'recovery_available': NATIVE_BACKUP.is_file()}
            return self.respond(200, data)
        if self.path in {'/alarms', '/alarm-playlists'}:
            # Read-only snapshots must not contend with the player/status poll.
            # The speaker scheduler serializes its own state; writes below keep
            # the shared operation lock.
            try: return self.respond(200, alarm_request(playlists=self.path == '/alarm-playlists'))
            except Exception: return self.respond(503, {'error': 'alarm_unavailable'})
        if self.path == '/music-queue':
            if not lock.acquire(timeout=8): return self.respond(409, {'error': 'operation_in_progress'})
            try:
                code, data = music_queue()
                return self.respond(code, data)
            except Exception: return self.respond(503, {'error': 'queue_unavailable'})
            finally: lock.release()
        if self.path == '/ambient':
            # Queue behind the volume poll instead of failing fast.
            if not lock.acquire(timeout=8): return self.respond(409, {'error': 'operation_in_progress'})
            try:
                code, data = ambient_request()
                return self.respond(code, data)
            except Exception: return self.respond(503, {'error': 'ambient_unavailable'})
            finally: lock.release()
        if self.path=='/player':
            if not lock.acquire(timeout=8): return self.respond(409,{'error':'operation_in_progress'})
            try: return self.respond(200,player())
            except Exception: return self.respond(503,{'error':'player_unavailable'})
            finally: lock.release()
        if self.path!='/stereo': return self.respond(404,{})
        with state_lock: data=dict(state)
        self.respond(200,data)
    def do_POST(self):
        if not self.authorized(): return self.respond(401,{'error':'unauthorized'})
        if self.path == '/ambient':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 1024: raise ValueError()
                payload = normalize_ambient(json.loads(self.rfile.read(length)))
                if payload['action'] == 'status': raise ValueError()
            except (ValueError, TypeError): return self.respond(400, {'error': 'invalid_request'})
            if not lock.acquire(timeout=20): return self.respond(409, {'error': 'operation_in_progress'})
            try:
                code, data = ambient_request(payload)
                return self.respond(code, data)
            except Exception: return self.respond(503, {'error': 'ambient_unavailable'})
            finally: lock.release()
        if self.path == '/music-queue':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 65536: raise ValueError()
                payload = normalize_queue_edit(json.loads(self.rfile.read(length)))
            except (ValueError, TypeError): return self.respond(400, {'error': 'invalid_request'})
            if not lock.acquire(False): return self.respond(409, {'error': 'operation_in_progress'})
            try:
                code, data = music_queue(payload)
                return self.respond(code, data)
            except Exception: return self.respond(503, {'error': 'queue_unavailable'})
            finally: lock.release()
        if self.path == '/native-stereo':
            global native_operation
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 128: raise ValueError()
                payload = json.loads(self.rfile.read(length))
                if type(payload) is not dict or set(payload) != {'action'} or payload['action'] not in {'disconnect', 'reconnect'}: raise ValueError()
            except (ValueError, TypeError): return self.respond(400, {'error': 'invalid_request'})
            if not lock.acquire(False): return self.respond(409, {'error': 'operation_in_progress'})
            with state_lock:
                native_operation = payload['action']
                native_state.update({'state': 'unknown', 'observed_at': None})
            threading.Thread(target=native_work, args=(payload['action'],), daemon=True).start()
            return self.respond(202, {'accepted': True})
        if self.path == '/alarms':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 16384: raise ValueError()
                payload = normalize_alarm(json.loads(self.rfile.read(length)))
            except (ValueError, TypeError): return self.respond(400, {'error': 'invalid_request'})
            if not lock.acquire(False): return self.respond(409, {'error': 'operation_in_progress'})
            try: return self.respond(200, alarm_request(payload))
            except Exception: return self.respond(503, {'error': 'alarm_unavailable'})
            finally: lock.release()
        if self.path not in {'/stereo','/player'}: return self.respond(404,{})
        actions = {'enable','disable','swap','reconcile'} if self.path=='/stereo' else {'pause','resume','previous','next'}
        try:
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=256: raise ValueError()
            data=json.loads(self.rfile.read(length))
            play = (self.path == '/player' and isinstance(data, dict) and set(data) == {'action', 'song_id'}
                    and data['action'] == 'play' and isinstance(data['song_id'], str) and PLAYLIST_URI.fullmatch(data['song_id']))
            vol = (self.path == '/player' and isinstance(data, dict) and set(data) == {'action', 'volume'}
                   and data['action'] in ('volume', 'level') and type(data['volume']) is int and 0 <= data['volume'] <= 100)
            if not play and not vol and (not isinstance(data,dict) or set(data)!={'action'} or data['action'] not in actions): raise ValueError()
        except (ValueError,TypeError): return self.respond(400,{'error':'invalid_request'})
        if not (lock.acquire(timeout=20) if self.path == '/player' else lock.acquire(False)): return self.respond(409,{'error':'operation_in_progress'})
        if self.path in {'/alarms', '/alarm-playlists'}:
            # Read-only snapshots must not contend with the player/status poll.
            # The speaker scheduler serializes its own state; writes below keep
            # the shared operation lock.
            try: return self.respond(200, alarm_request(playlists=self.path == '/alarm-playlists'))
            except Exception: return self.respond(503, {'error': 'alarm_unavailable'})
        if self.path=='/player':
            try: return self.respond(200,player(data['action'], data.get('song_id'), data.get('volume')))
            except Exception: return self.respond(503,{'error':'player_unavailable'})
            finally: lock.release()
        with state_lock: state['operation']=data['action']
        threading.Thread(target=operation,args=(data['action'],),daemon=True).start()
        self.respond(202,{'accepted':True})
if __name__ == '__main__':
    TOKEN = pathlib.Path('/run/secrets/stereo_token').read_text().strip()
    if not TOKEN: raise RuntimeError('missing token')
    threading.Thread(target=poll,daemon=True).start()
    threading.Thread(target=native_poll,daemon=True).start()
    threading.Thread(target=volume_poll,daemon=True).start()
    ThreadingHTTPServer(('0.0.0.0',18766),Handler).serve_forever()
