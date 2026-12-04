"""Search and explicit queue gateway over the existing Spotify owner."""
import re
import unicodedata
from .automation import _request

URI = re.compile(r'spotify:track:[A-Za-z0-9]{22}\Z')

def normalize_music(payload):
    if not isinstance(payload, dict):
        raise ValueError('invalid request')
    if payload.get('action') == 'search' and set(payload) == {'action', 'query'}:
        query = payload['query']
        if not isinstance(query, str):
            raise ValueError('invalid query')
        query = query.strip()
        if not 2 <= len(query) <= 180 or any(unicodedata.category(c).startswith('C') for c in query):
            raise ValueError('invalid query')
        return {'action': 'search', 'query': query}
    if (payload.get('action') == 'queue' and set(payload) == {'action', 'song_id'}
            and isinstance(payload['song_id'], str) and URI.fullmatch(payload['song_id'])):
        return dict(payload)
    raise ValueError('invalid command')

def track(row):
    if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
            or not URI.fullmatch(row['id']) or not isinstance(row.get('name'), str) or not row['name']):
        raise ValueError('invalid track')
    result = {'id': row['id'], 'name': row['name'][:300]}
    result['artists'] = [a[:160] for a in row.get('artists', [])[:10] if isinstance(a, str)] if isinstance(row.get('artists'), list) else []
    if isinstance(row.get('album'), str): result['album'] = row['album'][:300]
    duration = row.get('duration_ms')
    if type(duration) is int and 0 < duration <= 604800000: result['duration_ms'] = duration
    return result

def music(payload):
    payload = normalize_music(payload)
    search = payload['action'] == 'search'
    forwarded = {'query': payload['query'], 'mode': 'title'} if search else payload
    code, data = _request('/api/mipod_voice/music_search', forwarded)
    if code != 200: return code, {'error': 'music_unavailable'}
    try:
        if not isinstance(data, dict): raise ValueError()
        if search:
            if data.get('ok') is not True or not isinstance(data.get('tracks'), list): raise ValueError()
            return 200, {'ok': True, 'tracks': [track(row) for row in data['tracks'][:5]]}
        if data.get('queued') is not True: raise ValueError()
        song = track(data.get('song'))
        if song['id'] != payload['song_id']: raise ValueError()
        return 200, {'ok': True, 'queued': True, 'song': song}
    except (ValueError, TypeError):
        return 503, {'error': 'music_unavailable'}
