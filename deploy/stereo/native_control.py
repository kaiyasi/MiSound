"""Reversible native stereo changes for the two configured speakers."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import time

from native_status import IDS, reconcile


def query(root, number):
    result = subprocess.run([str(root / f'deploy/cloudflared/ssh-speaker-{number}.sh'),
                             'ubus call miplay query_device_groupInfo'],
                            capture_output=True, text=True, timeout=12, check=True)
    outer = json.loads(result.stdout)
    if type(outer) is not dict or outer.get('code') != 0 or type(outer.get('data')) is not str:
        raise ValueError('invalid report')
    data = json.loads(outer['data'])
    if type(data) is not dict or type(data.get('stereoInfo')) is not dict:
        raise ValueError('invalid group')
    return data


def reports(root):
    return {n: query(root, n) for n in (1, 2)}


def grouped(data):
    wrapped = {f'pod-{n}': json.dumps({'code': 0, 'data': json.dumps(v)}) for n, v in data.items()}
    result = reconcile(wrapped)
    if result['state'] != 'reported' or result['stereo_status'] != 1:
        raise ValueError('group state unavailable')
    return result


def save(path, data):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix='.native-', dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
        d = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(d)
        finally: os.close(d)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)


def send(root, n, data):
    payload = dict(data)
    payload['seq'] = str(int(time.time() * 1000))
    arg = json.dumps({'groupInfo': json.dumps(payload, separators=(',', ':'))}, separators=(',', ':'))
    result = subprocess.run([str(root / f'deploy/cloudflared/ssh-speaker-{n}.sh'),
                             'ubus call miplay change_speaker_group ' + shlex.quote(arg)],
                            capture_output=True, text=True, timeout=12, check=True)
    reply = json.loads(result.stdout)
    if type(reply) is not dict or reply.get('code') != 0:
        raise RuntimeError('device did not accept request')


def operate(root, path, action):
    current = reports(root)
    if action == 'disconnect':
        grouped(current)
        save(path, current)
        for n in (2, 1):
            payload = dict(current[n]); payload['stereoInfo'] = {}
            send(root, n, payload)
        after = reports(root)
        if any(after[n]['stereoInfo'] for n in (1, 2)):
            raise RuntimeError('group state not confirmed')
        return
    if action == 'reconnect':
        with open(path) as f: raw = json.load(f)
        saved = {n: raw[str(n)] for n in (1, 2)}
        grouped(saved)
        for n in (1, 2):
            info = current[n]['stereoInfo']
            if info and any(info.get(k) != saved[n]['stereoInfo'].get(k) for k in ('group_id', 'current_device_id', 'left_device_id', 'right_device_id', 'server_device_id')):
                raise ValueError('another group is active')
        for n in (2, 1): send(root, n, saved[n])
        observed = grouped(reports(root))
        expected = grouped(saved)
        if observed != expected: raise RuntimeError('restored group not confirmed')
        return
    raise ValueError('invalid action')
