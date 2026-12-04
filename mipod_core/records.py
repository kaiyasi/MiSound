"""Core gateway to the existing conversation and ledger data owner."""
import re
from urllib.parse import parse_qs, urlencode
from .automation import _request


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', value):
        raise ValueError('invalid id')
    return value


def normalize_ledger(data):
    if not isinstance(data, dict):
        raise ValueError('invalid request')
    action = data.get('action')
    fields = {'save': {'action', 'request_id', 'entry'}, 'confirm': {'action', 'draft_id'},
              'cancel': {'action', 'draft_id'}, 'audit': {'action', 'entry_id'},
              'set_budget': {'action', 'month', 'amount_cents'}}
    if not isinstance(action, str) or action not in fields or set(data) != fields[action]:
        raise ValueError('invalid action')
    for key in ('request_id', 'draft_id', 'entry_id'):
        if key in data:
            identifier(data[key])
    if action == 'set_budget':
        from datetime import datetime
        if not isinstance(data['month'], str) or not re.fullmatch(r'\d{4}-\d{2}', data['month']):
            raise ValueError('invalid month')
        datetime.strptime(data['month'] + '-01', '%Y-%m-%d')
        if type(data['amount_cents']) is not int or not 0 <= data['amount_cents'] <= 100_000_000:
            raise ValueError('invalid amount')
    if action == 'save':
        entry = data['entry']
        allowed = {'operation', 'target_id', 'target_revision', 'kind', 'amount_cents', 'entry_date', 'note', 'category', 'payment_method', 'memo'}
        if not isinstance(entry, dict) or set(entry) - allowed:
            raise ValueError('invalid entry')
        operation = entry.get('operation', 'create')
        if operation not in ('create', 'amend', 'void'):
            raise ValueError('invalid operation')
        if operation in ('amend', 'void'):
            identifier(entry.get('target_id'))
            if type(entry.get('target_revision')) is not int or entry['target_revision'] < 1:
                raise ValueError('missing revision')
        elif {'target_id', 'target_revision'} & set(entry):
            raise ValueError('invalid target')
        if operation != 'void':
            if entry.get('kind') not in ('expense', 'income') or type(entry.get('amount_cents')) is not int or not 0 < entry['amount_cents'] <= 100_000_000:
                raise ValueError('invalid amount or kind')
            from datetime import datetime
            if not isinstance(entry.get('entry_date'), str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', entry['entry_date']):
                raise ValueError('invalid date')
            datetime.strptime(entry['entry_date'], '%Y-%m-%d')
            for key, maximum, minimum in [('note',120,1), ('category',40,1), ('payment_method',40,1), ('memo',240,0)]:
                value = entry.get(key, '' if key == 'memo' else None)
                if not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum:
                    raise ValueError('invalid text')
    return data


def ledger_query(query):
    values = parse_qs(query, keep_blank_values=True, max_num_fields=12)
    allowed = {'start','end','month','q','kind','category','source','payment_method','offset','limit'}
    if set(values) - allowed or any(len(v) != 1 or len(v[0]) > 120 for v in values.values()):
        raise ValueError('invalid query')
    for name in ('offset', 'limit'):
        if name in values:
            v = values[name][0]
            if not v.isascii() or not v.isdecimal() or not (0 if name == 'offset' else 1) <= int(v) <= (1_000_000 if name == 'offset' else 200):
                raise ValueError('invalid page')
    return urlencode({key: value[0] for key, value in values.items()})


def ledger(payload=None, query=''):
    if payload is not None:
        payload = normalize_ledger(payload)
    query = ledger_query(query)
    code, data = _request('/api/mipod_voice/ledger' + ('?' + query if query else ''), payload)
    if code == 200 and (not isinstance(data, dict) or data.get('ok') is not True or (payload is None and not isinstance(data.get('entries'), list))):
        return 503, {'error': 'records_unavailable'}
    return code, data


def conversations(payload=None):
    if payload is not None:
        if not isinstance(payload, dict) or set(payload) != {'id'}:
            raise ValueError('invalid request')
        identifier(payload['id'])
        return _request('/api/mipod_voice/conversations', payload, method='DELETE')
    code, data = _request('/api/mipod_voice/conversations')
    if code == 200 and (not isinstance(data, dict) or not isinstance(data.get('entries'), list)):
        return 503, {'error': 'records_unavailable'}
    return code, data


def ledger_download(kind):
    if kind not in ('export', 'backup'):
        raise ValueError('invalid download')
    code, data = _request('/api/mipod_voice/ledger/' + kind, raw=True)
    if code == 200 and (not isinstance(data, bytes) or (kind == 'backup' and not data.startswith(b'SQLite format 3\0'))):
        return 503, {'error': 'records_unavailable'}
    return code, data
