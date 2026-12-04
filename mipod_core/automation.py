"""Bounded gateway to the existing HA automation owner. Never retries writes."""
import json
import os
import uuid
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from datetime import datetime, timezone
from .schedule_payload import validate_schedule


def normalize_schedule(payload):
    if not isinstance(payload, dict):
        raise ValueError('invalid request')
    action = payload.get('action')
    if action == 'upsert' and set(payload) == {'action', 'schedule'}:
        return {'action': action, 'schedule': validate_schedule(payload['schedule'], now=datetime.now(timezone.utc))}
    if action in {'enable', 'delete'}:
        expected = {'action', 'id', 'enabled'} if action == 'enable' else {'action', 'id'}
        if set(payload) != expected or not isinstance(payload['id'], str):
            raise ValueError('invalid fields')
        identity = str(uuid.UUID(payload['id']))
        if action == 'enable':
            if type(payload['enabled']) is not bool:
                raise ValueError('invalid enabled')
            return {'action': action, 'id': identity, 'enabled': payload['enabled']}
        return {'action': action, 'id': identity}
    raise ValueError('invalid action')


def normalize_light(payload):
    if (not isinstance(payload, dict) or set(payload) not in ({'light', 'on'}, {'action', 'light', 'on'})
            or ('action' in payload and payload['action'] != 'calibrate')
            or payload['light'] not in ('dadeng', 'xuanguan') or type(payload['on']) is not bool):
        raise ValueError('invalid light')
    return dict(payload)


def _request(path, payload=None, control=False, method=None, raw=False, timeout=10, frontend_base=None):
    try:
        secret = json.loads(Path(os.environ['MIPOD_HA_ACCESS_FILE']).read_text())
        token = secret['control_token' if control else 'access_token']
        base = os.environ.get('MIPOD_HA_URL', 'http://homeassistant:8123')
        body = None if payload is None else json.dumps(payload).encode()
        headers = {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}
        if frontend_base is not None:
            headers['HA-Frontend-Base'] = frontend_base
        request = Request(base + path, data=body, headers=headers, method=method)
        with urlopen(request, timeout=timeout) as response:
            if raw:
                body = response.read(16 * 1024 * 1024 + 1)
                if len(body) > 16 * 1024 * 1024:
                    return 503, {'error': 'download_too_large'}
                return response.status, body
            return response.status, json.load(response)
    except HTTPError as error:
        code = error.code if error.code in (400, 404, 409) else 503
        return code, {'error': 'automation_rejected' if code != 503 else 'automation_unavailable'}
    except (KeyError, OSError, ValueError, URLError):
        return 503, {'error': 'automation_unavailable'}


def schedules(payload=None):
    if payload is not None:
        payload = normalize_schedule(payload)
    code, data = _request('/api/mipod_voice/schedules', payload)
    if code == 200 and (not isinstance(data, dict) or data.get('ok') is not True or not isinstance(data.get('schedules'), list)):
        return 503, {'error': 'automation_unavailable'}
    return code, data


def lights(payload=None):
    if payload is not None:
        payload = normalize_light(payload)
        if payload.get('action') == 'calibrate':
            state = 'on' if payload['on'] else 'off'
            path = f"/api/services/script/mipod_{payload['light']}_calibrate_{state}?return_response"
            code, data = _request(path, {}, timeout=30)
            if code != 200:
                return code, {'ok': False, 'error': 'calibration_unavailable'}
            if not isinstance(data, dict) or data.get('service_response') != {'calibrated': state}:
                return 409, {'ok': False, 'error': 'calibration_not_confirmed'}
            return 200, {'ok': True}
        # Use HA's existing shared lock and pulse-control script. Do not bypass
        # its uncertainty checks or issue a second request after a timeout.
        return _request('/api/mipod_voice/control', payload, control=True)
    code, data = _request('/api/states')
    if code != 200 or not isinstance(data, list):
        return 503, {'error': 'automation_unavailable'}
    states = {row.get('entity_id'): row.get('state') for row in data if isinstance(row, dict)}
    result = []
    for slug, name in [('dadeng', '大燈'), ('xuanguan', '玄關燈')]:
        light = states.get('light.mipod_' + slug)
        assumed = states.get('input_boolean.mipod_' + slug + '_assumed_on')
        uncertain = states.get('input_boolean.mipod_' + slug + '_uncertain')
        available = light in ('on', 'off') and assumed in ('on', 'off') and uncertain in ('on', 'off')
        result.append({'id': slug, 'name': name, 'available': available,
                       'uncertain': uncertain != 'off', 'calibration_required': uncertain == 'on',
                       'assumed_on': assumed == 'on'})
    return 200, {'ok': True, 'lights': result, 'executor': 'ha', 'observed_at': datetime.now(timezone.utc).isoformat()}


def normalize_speaker(payload):
    if (not isinstance(payload, dict) or set(payload) != {'volume'}
            or type(payload['volume']) is not int or not 0 <= payload['volume'] <= 100):
        raise ValueError('invalid volume')
    return dict(payload)


def speaker(payload=None):
    if payload is not None:
        payload = normalize_speaker(payload)
    code, data = _request('/api/mipod_voice/speaker', payload)
    if code != 200:
        return code, {'error': 'speaker_unavailable'}
    if not isinstance(data, dict) or data.get('ok') is not True:
        return (409 if payload is not None else 503), {'error': 'speaker_rejected'}
    volume = data.get('native_volume_percent')
    if type(volume) is not int or not 0 <= volume <= 100 or type(data.get('alarm_active')) is not bool:
        return 503, {'error': 'speaker_unavailable'}
    return 200, {'ok': True, 'volume': volume, 'alarm_active': data['alarm_active'],
                 'device': 'pod-1', 'observed_at': datetime.now(timezone.utc).isoformat()}


def normalize_nightmode(payload):
    import re
    if not isinstance(payload, dict) or set(payload) != {'enabled', 'dim_light', 'lower_volume', 'start', 'stop'}:
        raise ValueError('invalid fields')
    if any(type(payload[key]) is not bool for key in ('enabled', 'dim_light', 'lower_volume')):
        raise ValueError('invalid toggle')
    if any(not isinstance(payload[key], str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', payload[key]) for key in ('start', 'stop')):
        raise ValueError('invalid time')
    if payload['start'] == payload['stop']:
        raise ValueError('invalid interval')
    return dict(payload)


def nightmode(payload=None):
    if payload is not None:
        payload = normalize_nightmode(payload)
    code, data = _request('/api/mipod_voice/nightmode', payload)
    if code != 200:
        return code, {'error': 'nightmode_unavailable'}
    try:
        if not isinstance(data, dict) or data.get('ok') is not True:
            raise ValueError()
        result = normalize_nightmode({key: data[key] for key in ('enabled', 'dim_light', 'lower_volume', 'start', 'stop')})
        if payload is not None and result != payload:
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        return 503, {'error': 'nightmode_unavailable'}
    return 200, {'ok': True, **result, 'device': 'pod-1'}
