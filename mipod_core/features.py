"""Fixed gateways for existing text chat, intelligence, speech, and settings."""
from urllib.parse import urlencode, parse_qs
from .automation import _request

CITIES = {'taichung', 'taipei', 'hsinchu', 'tainan', 'kaohsiung', 'hualien'}


def text(value, maximum, minimum=1):
    if not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum or '\x00' in value:
        raise ValueError('invalid text')
    return value.strip()


def normalize_feature(name, payload):
    if not isinstance(payload, dict):
        raise ValueError('invalid request')
    if name == 'chat' and set(payload) == {'message'}:
        return {'message': text(payload['message'], 4000)}
    if name == 'speak' and set(payload) == {'text'}:
        return {'text': text(payload['text'], 800)}
    if name == 'intelligence':
        action = payload.get('action')
        if action == 'preferences' and set(payload) == {'action', 'preferences'}:
            prefs = payload['preferences']
            if not isinstance(prefs, dict) or set(prefs) != {'city', 'topics'} or not isinstance(prefs['city'], str) or prefs['city'] not in CITIES:
                raise ValueError('invalid preferences')
            if not isinstance(prefs['topics'], list) or not 1 <= len(prefs['topics']) <= 4:
                raise ValueError('invalid topics')
            return {'action': action, 'preferences': {'city': prefs['city'], 'topics': list(dict.fromkeys(text(t, 60) for t in prefs['topics']))}}
        if action in ('refresh', 'brief') and not set(payload) - {'action', 'topic'}:
            return {'action': action, **({'topic': text(payload['topic'], 60, 0)} if 'topic' in payload else {})}
    raise ValueError('invalid action')


def messages(data):
    if not isinstance(data, list) or len(data) > 40:
        raise ValueError('invalid messages')
    result = []
    for row in data:
        if not isinstance(row, dict) or row.get('role') not in ('user', 'assistant'):
            raise ValueError('invalid message')
        result.append({'role': row['role'], 'content': text(row.get('content'), 32000)})
    return result


def feature(name, method='GET', payload=None, query=''):
    methods = {'chat': {'GET', 'POST', 'DELETE'}, 'speak': {'POST'}, 'intelligence': {'GET', 'POST'}}
    if name not in methods or method not in methods[name]:
        raise ValueError('invalid endpoint')
    if method == 'POST':
        payload = normalize_feature(name, payload)
    elif payload is not None:
        raise ValueError('invalid body')
    suffix = ''
    if query:
        values = parse_qs(query, keep_blank_values=True, max_num_fields=2)
        if name != 'intelligence' or method != 'GET' or set(values) != {'topic'} or len(values['topic']) != 1:
            raise ValueError('invalid query')
        suffix = '?' + urlencode({'topic': text(values['topic'][0], 60)})
    timeout = 380 if method == 'POST' and name in ('chat', 'intelligence') else 100 if name == 'speak' else 50
    code, data = _request('/api/mipod_voice/' + name + suffix, payload, method=method, timeout=timeout)
    if code != 200 or not isinstance(data, dict) or data.get('ok') is not True:
        return code if code != 200 else 503, {'error': name + '_unavailable'}
    try:
        if name == 'chat':
            if method == 'DELETE':
                return 200, {'ok': True}
            result = {'ok': True, 'messages': messages(data['messages'])}
            if method == 'GET':
                if type(data['available']) is not bool:
                    raise ValueError()
                result.update(available=data['available'], model=text(data.get('model', ''), 160, 0))
            return 200, result
        if name == 'speak':
            return 200, {'ok': True}
        # Only the intelligence contract is returned, never other HA metadata.
        keys = ('preferences', 'cities', 'topic', 'weather', 'news', 'search_window', 'timezone', 'ai_available', 'brief', 'brief_at')
        result = {key: data[key] for key in keys}
        normalize_feature('intelligence', {'action': 'preferences', 'preferences': result['preferences']})
        if not isinstance(result['cities'], list) or not isinstance(result['weather'], dict) or not isinstance(result['news'], dict) or type(result['ai_available']) is not bool:
            raise ValueError()
        if result['news'].get('value') is not None and not isinstance(result['news']['value'], list):
            raise ValueError()
        return 200, {'ok': True, **result}
    except (KeyError, TypeError, ValueError):
        return 503, {'error': name + '_unavailable'}


def settings():
    code, data = _request('/api/config')
    if code != 200 or not isinstance(data, dict):
        return 503, {'error': 'settings_unavailable'}
    return 200, {'ok': True, 'location_name': data.get('location_name', ''), 'timezone': data.get('time_zone', ''),
                 'version': data.get('version', ''), 'state': data.get('state', ''), 'executor': 'ha'}
