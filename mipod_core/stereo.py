"""Fixed internal endpoint for the two managed speakers."""
import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def request_service(endpoint, action=None, timeout=12):
    token_path = os.environ.get('MIPOD_STEREO_TOKEN_FILE')
    if not token_path:
        return 503, {'error': 'stereo_not_configured'}
    try:
        token = Path(token_path).read_text().strip()
        body = None if action is None else json.dumps(action if isinstance(action, dict) else {'action': action}).encode()
        req = Request('http://stereo-agent:18766/' + endpoint, data=body,
                      headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        with urlopen(req, timeout=timeout) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code if error.code in (409, 400) else 503, {'error': 'stereo_busy' if error.code == 409 else 'stereo_unavailable'}
    except (OSError, ValueError, URLError):
        return 503, {'error': 'stereo_unavailable'}


def request_stereo(action=None):
    return request_service("stereo", action)

def request_player(action=None):
    # Starting a playlist loads it on the speaker; allow the agent's 40 s budget.
    # The agent queues player commands behind its lock (up to 20 s) before acting.
    play = isinstance(action, dict) and action.get("action") == "play"
    return request_service("player", action, timeout=70 if play else 12 if action is None else 30)


def request_ambient(payload=None):
    from .ambient import normalize_ambient, ambient_snapshot
    if payload is not None:
        payload = normalize_ambient(payload)
    token_path = os.environ.get('MIPOD_STEREO_TOKEN_FILE')
    if not token_path:
        return 503, {'error': 'ambient_unavailable'}
    try:
        token = Path(token_path).read_text().strip()
        request = Request('http://stereo-agent:18766/ambient',
                          data=None if payload is None else json.dumps(payload).encode(),
                          headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        # Ambient stop confirmation can take longer than the legacy player call.
        try:
            response = urlopen(request, timeout=70)
        except HTTPError as error:
            if error.code == 409:
                error.close()
                return 409, {'error': 'operation_in_progress'}
            if error.code != 503:
                error.close()
                return 503, {'error': 'ambient_unavailable'}
            response = error
        with response:
            raw = response.read(8193)
            if len(raw) > 8192:
                raise ValueError('oversized response')
            snapshot = ambient_snapshot(json.loads(raw))
            if response.code != 200 and snapshot['ok']:
                raise ValueError('inconsistent acknowledgement')
            return (200 if snapshot['ok'] else 503), snapshot
    except (OSError, ValueError, URLError):
        return 503, {'error': 'ambient_unavailable'}
