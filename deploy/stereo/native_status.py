"""Read and reconcile the two speakers' native miplay group reports."""
import json

IDS = {
    'pod-1': '853235d7-44d4-495c-ac0b-0587229d8ed2',
    'pod-2': '5dae3964-e07d-4677-aa12-600ce7f00f9a',
}


def reconcile(reports):
    if set(reports) != set(IDS):
        raise ValueError('incomplete native reports')
    parsed = {}
    for pod, response in reports.items():
        outer = json.loads(response)
        if not isinstance(outer, dict) or outer.get('code') != 0 or not isinstance(outer.get('data'), str):
            raise ValueError('invalid native report')
        data = json.loads(outer['data'])
        info = data.get('stereoInfo') if isinstance(data, dict) else None
        if not isinstance(info, dict) or (info and info.get('current_device_id') != IDS[pod]):
            raise ValueError('unexpected native device')
        parsed[pod] = info
    if all(not parsed[pod] for pod in IDS):
        return {'state': 'ungrouped'}
    keys = ('group_id', 'left_device_id', 'right_device_id', 'server_device_id', 'stereo_status', 'channel_switch')
    first, second = parsed['pod-1'], parsed['pod-2']
    consistent = all(key in first and first[key] == second.get(key) for key in keys)
    members = (first.get('left_device_id'), first.get('right_device_id'))
    expected_pair = all(isinstance(member, str) for member in members) and set(members) == set(IDS.values())
    valid_server = first.get('server_device_id') in IDS.values()
    if (not consistent or not expected_pair or not valid_server
            or not isinstance(first.get('group_id'), str) or not first['group_id']
            or any(type(info.get(key)) is not int for info in (first, second)
                   for key in ('stereo_status', 'channel_switch'))):
        return {'state': 'unknown'}
    return {
        'state': 'reported',
        'group_id': first['group_id'],
        'stereo_status': first['stereo_status'],
        'left': next(pod for pod, identity in IDS.items() if identity == first['left_device_id']),
        'right': next(pod for pod, identity in IDS.items() if identity == first['right_device_id']),
        'server': next(pod for pod, identity in IDS.items() if identity == first['server_device_id']),
    }
