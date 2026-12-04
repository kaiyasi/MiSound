"""Public ambient commands and bounded observations; internal preemption stays private."""
import re

ASSETS = frozenset({'white', 'soft', 'deep'})


def normalize_ambient(payload):
    if type(payload) is not dict:
        raise ValueError('invalid ambient request')
    action = payload.get('action')
    fields = {'status': {'action'}, 'stop': {'action'},
              'start': {'action', 'asset'} | ({'minutes'} if 'minutes' in payload else set()),
              'volume': {'action', 'instance', 'generation', 'volume'}}
    if type(action) is not str or action not in fields or set(payload) != fields[action]:
        raise ValueError('invalid ambient request')
    if action == 'start' and (type(payload['asset']) is not str or payload['asset'] not in ASSETS):
        raise ValueError('invalid asset')
    if action == 'start' and 'minutes' in payload and (type(payload['minutes']) is not int or not 1 <= payload['minutes'] <= 720):
        raise ValueError('invalid minutes')
    if action == 'volume':
        validate_identity(payload)
        if type(payload['volume']) is not int or not 0 <= payload['volume'] <= 100:
            raise ValueError('invalid volume')
    return dict(payload)


def validate_identity(state):
    if type(state.get('instance')) is not str or re.fullmatch('[0-9a-f]{32}', state['instance']) is None:
        raise ValueError('invalid instance')
    if type(state.get('generation')) is not int or not 0 <= state['generation'] <= 2**64 - 1:
        raise ValueError('invalid generation')


def ambient_snapshot(payload):
    if type(payload) is not dict or type(payload.get('ok')) is not bool:
        raise ValueError('invalid ambient response')
    state = payload.get('state')
    if type(state) is not dict:
        raise ValueError('missing ambient state')
    validate_identity(state)
    asset = state.get('asset')
    if 'asset' not in state or (asset is not None and (type(asset) is not str or asset not in ASSETS)):
        raise ValueError('invalid ambient asset')
    ends = state.get('ends_in_s')
    if ends is not None and (type(ends) is not int or not 0 <= ends <= 720 * 60):
        raise ValueError('invalid timer')
    result = {'ok': payload['ok'], 'state': {key: state[key] for key in ('instance', 'generation', 'asset')}}
    result['state']['ends_in_s'] = ends
    if not result['ok']:
        result['error'] = 'ambient_unconfirmed'
    return result
