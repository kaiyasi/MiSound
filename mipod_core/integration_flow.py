"""Session-bound, limited Home Assistant integration configuration flows.

Forms, menus, external authorization and explicit progress refresh are supported. Unknown steps fail closed;
no credentials or flow contents are logged or written to disk.
"""
import datetime
import hashlib
import math
import os
import re
import secrets
import threading
import time
from urllib.parse import urlsplit, parse_qs, urlencode
from .automation import _request
from .management import integration_handlers, integrations

_ID = re.compile(r'[A-Za-z0-9_-]{1,100}\Z')
_FIELD = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,79}\Z')

def _temporal(kind, value):
    formats = {'date': (r'[0-9]{4}-[0-9]{2}-[0-9]{2}', '%Y-%m-%d'),
               'time': (r'[0-9]{2}:[0-9]{2}:[0-9]{2}', '%H:%M:%S'),
               'datetime': (r'[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}', '%Y-%m-%d %H:%M:%S')}
    if kind not in formats or not isinstance(value, str):
        return False
    pattern, fmt = formats[kind]
    if not re.fullmatch(pattern, value):
        return False
    try:
        datetime.datetime.strptime(value, fmt)
    except ValueError:
        return False
    return True

def _flow_request(path, *args, **kwargs):
    # Configured deployment origin, never an incoming Host header.
    origin = os.environ.get('MIPOD_PUBLIC_URL', 'https://home.example.com')
    try:
        parsed = urlsplit(origin)
        valid = (not any(ord(c) <= 32 or ord(c) == 127 for c in origin) and
                 '\\' not in origin and parsed.scheme == 'https' and parsed.hostname and
                 parsed.username is None and parsed.password is None and
                 parsed.port in (None, 443) and parsed.path in ('', '/') and
                 not parsed.query and not parsed.fragment)
    except ValueError:
        valid = False
    if not valid:
        return 503, {'error': 'invalid_public_url'}
    return _request(path, *args, frontend_base=origin.rstrip('/'), **kwargs)


def _external_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 8192 or any(ord(c) <= 32 or ord(c) == 127 for c in value) or '\\' in value:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None or
                parsed.password is not None or parsed.fragment or parsed.port not in (None, 443)):
            return None
        query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=100)
        states = query.get('state', [])
        if states and (len(states) != 1 or not 16 <= len(states[0]) <= 4096):
            return None
        return hashlib.sha256(states[0].encode()).digest() if states else b''
    except (ValueError, UnicodeError):
        return None


def _string_list(value):
    return (isinstance(value, list) and len(value) <= 50 and
            all(isinstance(item, str) and 1 <= len(item) <= 4096 and '\x00' not in item for item in value) and
            sum(map(len, value)) <= 16384)


class IntegrationFlows:
    def __init__(self, request=_flow_request, clock=time.monotonic):
        self.request, self.clock = request, clock
        self.flows = {}
        self.lock = threading.Lock()

    def _owner(self, token):
        return hashlib.sha256(token.encode('utf-8')).digest()

    def _abort(self, base, flow_id):
        return self.request(base + '/' + flow_id, method='DELETE', timeout=10)[0] in (200, 404)

    def _prune(self):
        now = self.clock()
        expired = [k for k, v in self.flows.items() if now - v['time'] >= 900]
        for handle in expired:
            flow = self.flows.pop(handle)
            self._abort(flow['base'], flow['id'])

    def start(self, token, kind, target):
        if kind not in ('add', 'options', 'reconfigure') or not isinstance(target, str) or not _ID.fullmatch(target):
            raise ValueError('invalid flow')
        with self.lock:
            self._prune()
            if len(self.flows) >= 64:
                return 503, {'error': 'flow_limit'}
            code, data = integration_handlers() if kind == 'add' else integrations()
            if code != 200:
                return 503, {'error': 'integrations_unavailable'}
            entry = next((row for row in data.get('integrations', []) if row['entry_id'] == target), None)
            capability = 'supports_reconfigure' if kind == 'reconfigure' else 'supports_options'
            allowed = target in data.get('handlers', []) if kind == 'add' else entry is not None and entry.get(capability) is True
            if not allowed:
                return 404, {'error': 'target_not_found'}
            base = '/api/config/config_entries/' + ('options/' if kind == 'options' else '') + 'flow'
            payload = {'handler': target, 'show_advanced_options': False}
            if kind == 'reconfigure':
                domain = entry.get('domain')
                if not isinstance(domain, str) or not _ID.fullmatch(domain):
                    return 503, {'error': 'integrations_unavailable'}
                payload.update(handler=domain, entry_id=target)
            code, result = self.request(base, payload, method='POST', timeout=30)
            if code != 200:
                return 503, {'error': 'operation_unconfirmed'}
            return self._accept(token, base, result)

    def _accept(self, token, base, result, handle=None, used_states=None):
        used_states = used_states or set()
        if not isinstance(result, dict):
            return 503, {'error': 'operation_unconfirmed'}
        kind = result.get('type')
        if kind in ('create_entry', 'abort'):
            if handle: self.flows.pop(handle, None)
            return 200, {'ok': True, 'type': kind}
        flow_id = result.get('flow_id')
        if not isinstance(flow_id, str) or not _ID.fullmatch(flow_id):
            return 503, {'error': 'operation_unconfirmed'}
        if kind in ('external', 'external_done', 'progress_done'):
            state = _external_url(result.get('url')) if kind == 'external' else b''
            if state is None:
                if handle: self.flows.pop(handle, None)
                self._abort(base, flow_id)
                return 422, {'error': 'unsupported_flow'}
            handle = handle or secrets.token_urlsafe(24)
            self.flows[handle] = {'owner': self._owner(token), 'base': base, 'id': flow_id,
                                  'external': True, 'oauth_state': b'' if state in used_states else state,
                                  'used_states': used_states, 'time': self.clock()}
            response = {'ok': True, 'type': kind, 'handle': handle}
            if kind == 'external': response['url'] = result['url']
            return 200, response
        if kind == 'progress':
            action = result.get('progress_action')
            if not isinstance(action, str) or not _FIELD.fullmatch(action):
                if handle: self.flows.pop(handle, None)
                self._abort(base, flow_id)
                return 422, {'error': 'unsupported_flow'}
            handle = handle or secrets.token_urlsafe(24)
            self.flows[handle] = {'owner': self._owner(token), 'base': base, 'id': flow_id,
                                  'progress': True, 'used_states': used_states, 'time': self.clock()}
            return 200, {'ok': True, 'type': 'progress', 'handle': handle}
        if kind == 'menu':
            raw = result.get('menu_options')
            if isinstance(raw, dict):
                options = [{'id': key, 'label': value} for key, value in raw.items()]
            elif isinstance(raw, list):
                options = [{'id': key, 'label': key} for key in raw]
            else:
                options = []
            if (not 1 <= len(options) <= 50 or any(
                    not isinstance(item['id'], str) or not _FIELD.fullmatch(item['id']) or
                    not isinstance(item['label'], str) or not 1 <= len(item['label']) <= 200
                    for item in options) or len({item['id'] for item in options}) != len(options)):
                self._abort(base, flow_id)
                return 422, {'error': 'unsupported_flow'}
            handle = handle or secrets.token_urlsafe(24)
            self.flows[handle] = {'owner': self._owner(token), 'base': base, 'id': flow_id,
                                  'options': [item['id'] for item in options], 'used_states': used_states, 'time': self.clock()}
            return 200, {'ok': True, 'type': 'menu', 'handle': handle, 'options': options}
        if kind != 'form' or not isinstance(result.get('data_schema'), list):
            if handle: self.flows.pop(handle, None)
            self._abort(base, flow_id)
            return 422, {'error': 'unsupported_flow'}
        fields = []
        for field in result['data_schema']:
            if not isinstance(field, dict) or not isinstance(field.get('name'), str) or not _FIELD.fullmatch(field['name']):
                self._abort(base, flow_id)
                return 422, {'error': 'unsupported_flow'}
            password_selector = False
            multiline_selector = False
            number_bounds = None
            if 'selector' in field:
                selector = field['selector']
                text_config = selector.get('text') if isinstance(selector, dict) and set(selector) == {'text'} else None
                number_config = selector.get('number') if isinstance(selector, dict) and set(selector) == {'number'} else None
                if isinstance(text_config, dict):
                    if (set(text_config) - {'type', 'multiline', 'multiple'} or
                            text_config.get('type', 'text') not in ('text', 'password') or
                            type(text_config.get('multiline', False)) is not bool or type(text_config.get('multiple', False)) is not bool or
                            (text_config.get('multiple', False) and (text_config.get('multiline', False) or text_config.get('type') == 'password' or re.search(r'password|passwd|token|secret|key|credential', field['name'], re.I))) or
                            (text_config.get('type') == 'password' and text_config.get('multiline', False)) or
                            'options' in field or 'type' in field):
                        self._abort(base, flow_id)
                        return 422, {'error': 'unsupported_flow'}
                    password_selector = text_config.get('type') == 'password'
                    multiline_selector = text_config.get('multiline', False)
                    if multiline_selector and re.search(r'password|passwd|token|secret|key|credential', field['name'], re.I):
                        self._abort(base, flow_id)
                        return 422, {'error': 'unsupported_flow'}
                    field = {key: value for key, value in field.items() if key != 'selector'}
                    field['type'] = 'string_list' if text_config.get('multiple', False) else 'string'
                elif isinstance(selector, dict) and len(selector) == 1 and next(iter(selector)) in ('date', 'time', 'datetime'):
                    temporal_type = next(iter(selector))
                    if selector[temporal_type] != {} or 'type' in field or 'options' in field:
                        self._abort(base, flow_id)
                        return 422, {'error': 'unsupported_flow'}
                    field = {key: value for key, value in field.items() if key != 'selector'}
                    field['type'] = temporal_type
                elif isinstance(selector, dict) and set(selector) == {'boolean'} and selector['boolean'] == {}:
                    if 'type' in field or 'options' in field:
                        self._abort(base, flow_id)
                        return 422, {'error': 'unsupported_flow'}
                    field = {key: value for key, value in field.items() if key != 'selector'}
                    field['type'] = 'boolean'
                elif isinstance(number_config, dict):
                    if (set(number_config) - {'min', 'max', 'step', 'mode', 'unit_of_measurement'} or
                            number_config.get('mode', 'box') not in ('box', 'slider') or
                            'type' in field or 'options' in field or any(
                                type(number_config[key]) not in (int, float) or abs(number_config[key]) > 10**12 or not math.isfinite(number_config[key])
                                for key in ('min', 'max', 'step') if key in number_config) or
                            number_config.get('step', 1) <= 0 or
                            ('min' in number_config and 'max' in number_config and number_config['min'] > number_config['max']) or
                            ('unit_of_measurement' in number_config and (not isinstance(number_config['unit_of_measurement'], str) or len(number_config['unit_of_measurement']) > 40))):
                        self._abort(base, flow_id)
                        return 422, {'error': 'unsupported_flow'}
                    number_bounds = {key: number_config[key] for key in ('min', 'max') if key in number_config}
                    field = {key: value for key, value in field.items() if key != 'selector'}
                    field['type'] = 'float'
                else:
                    field = self._normalize_select_selector(field, selector, base, flow_id)
                    if field is None:
                        return 422, {'error': 'unsupported_flow'}
            # Only string-valued serialized In choices are supported here.
            if 'selector' in field or field.get('type') not in ('string', 'string_list', 'integer', 'float', 'boolean', 'select', 'multi_select', 'custom_select', 'date', 'time', 'datetime') or (field.get('type') not in ('select', 'multi_select', 'custom_select') and 'options' in field):
                self._abort(base, flow_id)
                return 422, {'error': 'unsupported_flow'}
            item = {'name': field['name'], 'type': field['type'], 'required': field.get('required') is True}
            if password_selector: item['sensitive'] = True
            if multiline_selector: item['multiline'] = True
            if number_bounds is not None: item.update(number_bounds)
            if item['type'] in ('select', 'multi_select', 'custom_select'):
                options = field.get('options')
                if (not isinstance(options, list) or not 1 <= len(options) <= 100 or any(
                        not isinstance(pair, (list, tuple)) or len(pair) != 2 or
                        not isinstance(pair[0], str) or not 1 <= len(pair[0]) <= 200 or
                        not isinstance(pair[1], str) or not 1 <= len(pair[1]) <= 200
                        for pair in options) or len({pair[0] for pair in options}) != len(options)):
                    self._abort(base, flow_id)
                    return 422, {'error': 'unsupported_flow'}
                item['options'] = [{'value': value, 'label': label} for value, label in options]
            if 'default' in field:
                default = field['default']
                sensitive = password_selector or re.search(r'password|passwd|token|secret|api_key|credential', field['name'], re.I)
                valid = (_temporal(field['type'], default) or
                         (field['type'] == 'string_list' and _string_list(default)) or
                         (field['type'] == 'string' and isinstance(default, str) and len(default) <= 4096) or
                         (field['type'] == 'boolean' and type(default) is bool) or
                         (field['type'] == 'integer' and type(default) is int and abs(default) <= 10**12) or
                         (field['type'] == 'float' and type(default) in (int, float) and abs(default) <= 10**12) or
                         (field['type'] == 'select' and isinstance(default, str) and any(option['value'] == default for option in item['options'])) or
                         (field['type'] == 'custom_select' and isinstance(default, str) and 1 <= len(default) <= 200) or
                         (field['type'] == 'multi_select' and isinstance(default, list) and len(default) == len(set(x for x in default if isinstance(x, str))) and all(isinstance(x, str) and any(option['value'] == x for option in item['options']) for x in default)))
                if sensitive or not valid:
                    self._abort(base, flow_id)
                    return 422, {'error': 'unsupported_flow'}
                if number_bounds is not None and (default < number_bounds.get('min', -10**12) or default > number_bounds.get('max', 10**12)):
                    self._abort(base, flow_id)
                    return 422, {'error': 'unsupported_flow'}
                item['default'] = default
            fields.append(item)
        if len(fields) > 50 or len({x['name'] for x in fields}) != len(fields):
            self._abort(base, flow_id)
            return 422, {'error': 'unsupported_flow'}
        handle = handle or secrets.token_urlsafe(24)
        self.flows[handle] = {'owner': self._owner(token), 'base': base, 'id': flow_id, 'fields': fields, 'used_states': used_states, 'time': self.clock()}
        return 200, {'ok': True, 'type': 'form', 'handle': handle, 'fields': fields, 'has_errors': bool(result.get('errors'))}

    def _normalize_select_selector(self, field, selector, base, flow_id):
        config = selector.get('select') if isinstance(selector, dict) and set(selector) == {'select'} else None
        if (not isinstance(config, dict) or set(config) - {'options', 'multiple', 'custom_value', 'sort', 'mode'} or
                type(config.get('multiple', False)) is not bool or type(config.get('custom_value', False)) is not bool or
                (config.get('multiple', False) and config.get('custom_value', False)) or
                (config.get('custom_value', False) and re.search(r'password|passwd|token|secret|key|credential', field['name'], re.I)) or
                type(config.get('sort', False)) is not bool or config.get('mode', 'dropdown') not in ('dropdown', 'list') or
                not isinstance(config.get('options'), list) or 'options' in field or 'type' in field):
            self._abort(base, flow_id)
            return None
        options = []
        for choice in config['options']:
            if isinstance(choice, str): options.append([choice, choice])
            elif isinstance(choice, dict) and set(choice) == {'value', 'label'}: options.append([choice['value'], choice['label']])
            else:
                self._abort(base, flow_id)
                return None
        if config.get('sort'): options.sort(key=lambda pair: str(pair[1]).casefold())
        normalized = {key: value for key, value in field.items() if key != 'selector'}
        normalized.update(type=('multi_select' if config.get('multiple', False) else 'custom_select' if config.get('custom_value', False) else 'select'), options=options)
        return normalized

    def submit(self, token, handle, values):
        if not isinstance(handle, str) or not _ID.fullmatch(handle) or not isinstance(values, dict):
            raise ValueError('invalid flow')
        with self.lock:
            self._prune()
            flow = self.flows.get(handle)
            if not flow or not secrets.compare_digest(flow['owner'], self._owner(token)):
                return 404, {'error': 'flow_not_found'}
            if flow.get('progress') or flow.get('external'):
                raise ValueError('waiting steps require refresh, not form submission')
            if 'options' in flow:
                if set(values) != {'next_step_id'} or not isinstance(values['next_step_id'], str) or values['next_step_id'] not in flow['options']:
                    raise ValueError('invalid menu selection')
            else:
                fields = {f['name']: f for f in flow['fields']}
                if set(values) - set(fields) or any(f['required'] and name not in values for name, f in fields.items()):
                    raise ValueError('invalid fields')
                for name, value in values.items():
                    kind = fields[name]['type']
                    valid = (_temporal(kind, value) or
                             (kind == 'string_list' and _string_list(value)) or
                             (kind == 'string' and isinstance(value, str) and len(value) <= 4096) or
                             (kind == 'boolean' and type(value) is bool) or
                             (kind == 'integer' and type(value) is int and abs(value) <= 10**12) or
                             (kind == 'float' and type(value) in (int, float) and abs(value) <= 10**12) or
                             (kind == 'select' and isinstance(value, str) and any(option['value'] == value for option in fields[name]['options'])) or
                             (kind == 'custom_select' and isinstance(value, str) and 1 <= len(value) <= 200) or
                             (kind == 'multi_select' and isinstance(value, list) and len(value) == len(set(x for x in value if isinstance(x, str))) and all(isinstance(x, str) and any(option['value'] == x for option in fields[name]['options']) for x in value)))
                    if not valid: raise ValueError('invalid value')
                    if kind in ('multi_select', 'string_list') and fields[name]['required'] and not value:
                        raise ValueError('selection required')
                    if kind in ('integer', 'float') and (value < fields[name].get('min', -10**12) or value > fields[name].get('max', 10**12)):
                        raise ValueError('value outside allowed range')
            # An uncertain submission cannot be safely repeated.
            self.flows.pop(handle, None)
            code, result = self.request(flow['base'] + '/' + flow['id'], values, method='POST', timeout=30)
            if code != 200:
                return 503, {'error': 'operation_unconfirmed'}
            return self._accept(token, flow['base'], result, handle, flow.get('used_states'))

    def refresh(self, token, handle):
        if not isinstance(handle, str) or not _ID.fullmatch(handle):
            raise ValueError('invalid flow')
        with self.lock:
            self._prune()
            flow = self.flows.get(handle)
            if not flow or not secrets.compare_digest(flow['owner'], self._owner(token)):
                return 404, {'error': 'flow_not_found'}
            if not (flow.get('progress') or flow.get('external')):
                raise ValueError('only waiting steps can be refreshed')
            # HA GET invokes async_configure and can advance the integration.
            # Consume the handle before the call: an uncertain result is not retried.
            self.flows.pop(handle, None)
            code, result = self.request(flow['base'] + '/' + flow['id'], timeout=30)
            if code != 200:
                return 503, {'error': 'operation_unconfirmed'}
            return self._accept(token, flow['base'], result, handle, flow.get('used_states'))

    def oauth_callback(self, query):
        # The signed HA state is additionally bound to a live Core-owned flow.
        # Do not forward arbitrary callbacks, duplicate parameters or replays.
        if not isinstance(query, str) or len(query) > 16384:
            return 400
        try:
            values = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
        except ValueError:
            return 400
        if (set(values) - {'state', 'code', 'error', 'error_description', 'error_uri'} or
                any(len(v) != 1 for v in values.values()) or 'state' not in values or
                ('code' in values) == ('error' in values) or
                any(not v[0] or len(v[0]) > 4096 for v in values.values())):
            return 400
        state = hashlib.sha256(values['state'][0].encode()).digest()
        with self.lock:
            self._prune()
            flow = next((f for f in self.flows.values() if f.get('oauth_state') and
                         secrets.compare_digest(f['oauth_state'], state)), None)
            if flow is None:
                return 404
            used = flow.setdefault('used_states', set())
            if len(used) >= 64:
                return 503
            used.add(state)
            flow['oauth_state'] = b''  # Consume before I/O, including unknown outcomes.
            payload = {key: values[key][0] for key in ('state', 'code', 'error') if key in values}
            code, _ = self.request('/auth/external/callback?' + urlencode(payload), raw=True, timeout=30)
            return 200 if code == 200 else 503

    def cancel(self, token, handle):
        if not isinstance(handle, str) or not _ID.fullmatch(handle):
            raise ValueError('invalid flow')
        with self.lock:
            self._prune()
            flow = self.flows.get(handle)
            if not flow or not secrets.compare_digest(flow['owner'], self._owner(token)):
                return 404, {'error': 'flow_not_found'}
            self.flows.pop(handle, None)
            if not self._abort(flow['base'], flow['id']):
                return 503, {'error': 'operation_unconfirmed'}
            return 200, {'ok': True, 'cancelled': True}

    def cancel_owner(self, token):
        owner = self._owner(token)
        with self.lock:
            for handle in [k for k, v in self.flows.items() if secrets.compare_digest(v['owner'], owner)]:
                flow = self.flows.pop(handle)
                self._abort(flow['base'], flow['id'])
