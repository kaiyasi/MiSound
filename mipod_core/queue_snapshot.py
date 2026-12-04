"""Validate Connect's observed queue window without inventing missing tracks."""
import re

_URI = re.compile(r'(?:spotify:(?:track|episode):[A-Za-z0-9]{22}|spotify:delimiter|spotify:local:[^\x00-\x20]{1,1800})\Z')


def queue_snapshot(value):
    if value is None:
        return None
    if (not isinstance(value, dict) or value.get('source') != 'spotify_connect'
            or value.get('scope') != 'loaded_window'
            or type(value.get('observed_at_ms')) is not int
            or value['observed_at_ms'] <= 0):
        raise ValueError('invalid queue observation')

    def item(row):
        if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                or not _URI.fullmatch(row['id'])
                or not isinstance(row.get('provider'), str)
                or len(row['provider']) > 100):
            raise ValueError('invalid queue track')
        return {'id': row['id'], 'provider': row['provider']}

    result = {key: value[key] for key in ('source', 'scope', 'observed_at_ms')}
    context = value.get('context_uri')
    if not isinstance(context, str) or len(context) > 2048:
        raise ValueError('invalid queue context')
    result['context_uri'] = context
    result['current'] = None if value.get('current') is None else item(value['current'])
    for key in ('next', 'previous'):
        rows = value.get(key)
        if not isinstance(rows, list) or len(rows) > 1000:
            raise ValueError('invalid queue window')
        result[key] = [item(row) for row in rows]
    return result


def normalize_queue_edit(payload):
    if not isinstance(payload, dict) or set(payload) != {'action', 'expected', 'order'} or payload['action'] != 'queue_edit':
        raise ValueError('invalid queue command')
    expected = queue_snapshot(payload['expected'])
    if expected is None:
        raise ValueError('queue not observed')
    order = payload['order']
    if (not isinstance(order, list) or len(order) > len(expected['next'])
            or any(type(i) is not int or not 0 <= i < len(expected['next']) for i in order)
            or len(set(order)) != len(order)):
        raise ValueError('invalid queue order')
    # Delimiters separate Connect playback contexts. Keep each boundary and
    # prevent moving tracks across it, even when a caller bypasses the UI.
    boundaries = [i for i, row in enumerate(expected['next']) if row['id'] == 'spotify:delimiter']
    if any(i not in order for i in boundaries):
        raise ValueError('queue boundaries must be preserved')
    segment = 0
    for index in order:
        if expected['next'][index]['id'] == 'spotify:delimiter':
            if index != boundaries[segment]:
                raise ValueError('invalid queue boundary order')
            segment += 1
        elif sum(boundary < index for boundary in boundaries) != segment:
            raise ValueError('tracks cannot cross queue boundaries')
    return {'action': 'queue_edit', 'expected': expected, 'order': list(order)}
