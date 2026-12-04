"""Validate commands for the existing speaker-owned alarm scheduler."""
import datetime
import re

ID = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')
PLAYLIST = re.compile(r'spotify:playlist:[A-Za-z0-9]{22}\Z')


def normalize_alarm(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get('action'), str):
        raise ValueError('invalid alarm command')
    action = payload['action']
    if action in {'list', 'ack', 'test'} and set(payload) == {'action'}:
        return dict(payload)
    if action == 'snooze' and set(payload) == {'action', 'seconds'} and type(payload['seconds']) is int and payload['seconds'] == 300:
        return dict(payload)
    if action in {'enable', 'disable', 'delete', 'skip'} and set(payload) == {'action', 'id'} and isinstance(payload['id'], str) and ID.fullmatch(payload['id']):
        return dict(payload)
    if action != 'upsert' or set(payload) != {'action', 'schedule'}:
        raise ValueError('unsupported alarm command')
    s = payload['schedule']
    fields = {'id', 'name', 'hour', 'minute', 'weekdays', 'date', 'enabled', 'music_mode', 'music_query', 'playlist_uri', 'start_volume', 'max_volume', 'fade_seconds', 'skip_dates'}
    if not isinstance(s, dict) or set(s) != fields:
        raise ValueError('invalid schedule fields')
    if not isinstance(s['id'], str) or (s['id'] and not ID.fullmatch(s['id'])):
        raise ValueError('invalid id')
    for key, limit in [('name', 40), ('music_query', 120)]:
        if not isinstance(s[key], str) or len(s[key]) > limit or any(ord(c) < 32 for c in s[key]):
            raise ValueError('invalid text')
    if not s['name'].strip() or type(s['enabled']) is not bool:
        raise ValueError('invalid name or enabled')
    for key, low, high in [('hour', 0, 23), ('minute', 0, 59), ('start_volume', 1, 85), ('max_volume', 1, 85), ('fade_seconds', 30, 900)]:
        if type(s[key]) is not int or not low <= s[key] <= high:
            raise ValueError('invalid number')
    if s['start_volume'] > s['max_volume']:
        raise ValueError('invalid volume range')
    days = s['weekdays']
    if not isinstance(days, list) or len(days) > 7 or any(type(d) is not int or not 1 <= d <= 7 for d in days) or len(set(days)) != len(days):
        raise ValueError('invalid weekdays')
    def valid_date(value):
        if not isinstance(value, str) or datetime.date.fromisoformat(value).isoformat() != value:
            raise ValueError('invalid date')
    if s['date'] is not None:
        valid_date(s['date'])
    elif not days:
        raise ValueError('missing weekdays')
    if not isinstance(s['skip_dates'], list) or len(s['skip_dates']) > 60:
        raise ValueError('invalid skip dates')
    for day in s['skip_dates']:
        valid_date(day)
    if s['music_mode'] not in ('auto', 'playlist') or not isinstance(s['playlist_uri'], str):
        raise ValueError('invalid music mode')
    if s['playlist_uri'] and not PLAYLIST.fullmatch(s['playlist_uri']):
        raise ValueError('invalid playlist')
    if s['music_mode'] == 'playlist' and not s['playlist_uri']:
        raise ValueError('missing playlist')
    return {'action': action, 'schedule': dict(s)}
