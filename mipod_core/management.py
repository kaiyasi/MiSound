"""Bounded access to existing HA entities and integration entries."""
import re
from .automation import _request, lights

ENTITY = re.compile(r'(light|switch|input_boolean|automation)\.[a-z0-9_]{1,160}\Z')
ENTRY = re.compile(r'[A-Za-z0-9_-]{1,80}\Z')

_AREA_TEMPLATE = ("{% for s in states if s.domain in ['light','switch','input_boolean','automation'] %}"
                  "{{ s.entity_id }}\t{{ area_name(s.entity_id) or '' }}\n{% endfor %}")


def _areas():
    """HA area names per entity; empty when the template API is unavailable."""
    code, body = _request('/api/template', {'template': _AREA_TEMPLATE}, method='POST', raw=True)
    if code != 200 or not isinstance(body, bytes):
        return {}
    result = {}
    for line in body.decode('utf-8', 'replace').splitlines():
        entity, _, area = line.partition('\t')
        if ENTITY.fullmatch(entity):
            result[entity] = area.strip()[:100]
    return result


def entities(with_areas=False):
    code, data = _request('/api/states')
    if code != 200 or not isinstance(data, list):
        return 503, {'error': 'entities_unavailable'}
    areas = _areas() if with_areas else {}
    rows = []
    for row in data:
        if not isinstance(row, dict) or not isinstance(row.get('entity_id'), str) or not ENTITY.fullmatch(row['entity_id']):
            continue
        attrs = row.get('attributes') or {}
        rows.append({'entity_id':row['entity_id'], 'name':str(attrs.get('friendly_name') or row['entity_id'])[:200],
                     'state':str(row.get('state', 'unknown'))[:80], 'area':areas.get(row['entity_id'], ''), 'controllable':not row['entity_id'].startswith('input_boolean.mipod_')})
    return 200, {'ok':True, 'entities':rows}

def integrations():
    code, data = _request('/api/config/config_entries/entry')
    if code != 200 or not isinstance(data, list):
        return 503, {'error':'integrations_unavailable'}
    rows=[]
    for row in data:
        if not isinstance(row, dict) or not isinstance(row.get('entry_id'), str) or not ENTRY.fullmatch(row['entry_id']):
            continue
        item = {k:str(row.get(k, ''))[:200] for k in ('entry_id','title','domain','state')}
        item['supports_options'] = row.get('supports_options') is True
        item['supports_reconfigure'] = row.get('supports_reconfigure') is True
        rows.append(item)
    return 200, {'ok':True, 'integrations':rows}

def integration_handlers():
    """Expose only valid handler identifiers, never integration configuration."""
    code, data = _request('/api/config/config_entries/flow_handlers')
    if code != 200 or not isinstance(data, list):
        return 503, {'error': 'integration_handlers_unavailable'}
    handlers = sorted({item for item in data if isinstance(item, str) and re.fullmatch(r'[a-z0-9_]{1,80}', item)})
    return 200, {'ok': True, 'handlers': handlers}

def normalize_management(name, payload):
    if not isinstance(payload, dict): raise ValueError('invalid request')
    if name=='entities' and set(payload)=={'entity_id','on'} and isinstance(payload['entity_id'],str) and ENTITY.fullmatch(payload['entity_id']) and type(payload['on']) is bool:
        return dict(payload)
    if name=='entities' and set(payload)=={'entity_id','action'} and isinstance(payload['entity_id'],str) and ENTITY.fullmatch(payload['entity_id']) and payload['entity_id'].startswith('automation.') and payload['action']=='trigger':
        return dict(payload)
    if name=='integrations' and set(payload)=={'entry_id','action'} and payload['action']=='reload' and isinstance(payload['entry_id'],str) and ENTRY.fullmatch(payload['entry_id']):
        return dict(payload)
    raise ValueError('invalid action')

def management(name, payload=None):
    read={'entities':entities,'integrations':integrations}
    if name not in read: raise ValueError('invalid endpoint')
    if payload is None: return entities(with_areas=True) if name=='entities' else read[name]()
    payload=normalize_management(name,payload)
    # Require an existing, currently observable target before every write.
    code, snapshot=read[name]()
    if code!=200:return code,snapshot
    key='entity_id' if name=='entities' else 'entry_id'
    target=next((r for r in snapshot[name] if r[key]==payload[key]),None)
    if target is None:return 404,{'error':'target_not_found'}
    if name=='entities':
        if target['state'] not in ('on','off') or not target['controllable']:return 409,{'error':'entity_unavailable'}
        if payload.get('action') == 'trigger':
            code,data=_request('/api/services/automation/trigger',{'entity_id':payload[key], 'skip_condition':False},method='POST',timeout=30)
            return (200, {'ok':True,'accepted':True}) if code==200 and isinstance(data,list) else (503, {'error':'operation_unconfirmed'})
        if payload[key] in ('light.mipod_dadeng', 'light.mipod_xuanguan'):
            code, data = lights({'light':payload[key].removeprefix('light.mipod_'), 'on':payload['on']})
            return (200, {'ok':True,'accepted':True}) if code==200 and data.get('ok') is True else (503, {'error':'operation_unconfirmed'})
        domain=payload[key].split('.')[0]
        code,data=_request('/api/services/'+domain+('/turn_on' if payload['on'] else '/turn_off'),{'entity_id':payload[key]},method='POST',timeout=30)
        accepted=code==200 and isinstance(data,list)
    else:
        code,data=_request('/api/config/config_entries/entry/'+payload[key]+'/reload',{},method='POST',timeout=60)
        accepted=code==200 and isinstance(data,dict) and data.get('require_restart') is False
    if not accepted:return 503,{'error':'operation_unconfirmed'}
    # Acknowledgement is not a claim that the entity has reached its target state.
    return 200,{'ok':True,'accepted':True}
