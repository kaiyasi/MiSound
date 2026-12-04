"""Run inside the HA container; credentials stay in memory and are never printed."""
import asyncio
import json
import os
from pathlib import Path
import aiohttp

HISTORY_TEMPLATE = r'''{% set rows = state_attr('sensor.mipod_voice_conversations', 'entries') or [] %}
{% set labels = {'processing':'處理中','speaking':'朗讀中','complete':'已回覆','error':'錯誤','interrupted':'已中斷'} %}
{% if not rows %}尚無對話紀錄。請喚醒小愛並說一句話，新對話就會出現在這裡。{% endif %}
{% for item in (rows | reverse | list)[:50] %}
### {{ as_timestamp(item.updated_at) | timestamp_custom('%m/%d %H:%M:%S', true) }} · {{ labels.get(item.status, item.status) }}{% if item.source == 'test' %} · 測試{% endif %}
**音響聽到**
<pre>{{ item.heard | e if item.heard else '（沒有辨識出文字）' }}</pre>
**小愛回覆**
<pre>{{ item.reply | e if item.reply else '（等待回覆）' }}</pre>
{% if item.error %}**狀態說明：** {{ item.error | e }}{% endif %}
---
{% endfor %}'''

DASHBOARD = {
    'title': '小愛對話紀錄',
    'views': [{'title': '對話', 'path': 'history', 'icon': 'mdi:chat-processing', 'cards': [
        {'type': 'markdown', 'title': '小愛對話紀錄', 'content': '查看音響辨識到的文字與小愛回覆。保留最近 100 筆，這裡顯示最新 50 筆；新對話會自動更新。'},
        {'type': 'markdown', 'title': '最近對話', 'content': HISTORY_TEMPLATE},
        {'type': 'button', 'name': '清除對話紀錄', 'icon': 'mdi:delete-outline',
         'tap_action': {'action': 'call-service', 'service': 'mipod_voice.clear_conversations',
                        'confirmation': {'text': '確定清除所有小愛對話紀錄？'}}},
    ]}],
}

async def authenticate(session):
    auth = json.loads(Path('/config/.storage/auth').read_text())['data']
    users = {u['id'] for u in auth['users'] if u.get('is_active') and not u.get('system_generated')}
    refresh = next(t for t in reversed(auth['refresh_tokens']) if t['user_id'] in users and t.get('client_id') == os.environ.get('MISOUND_PUBLIC_URL', 'https://home.example.com') + '/')
    async with session.post('http://127.0.0.1:8123/auth/token', data={
        'grant_type': 'refresh_token', 'refresh_token': refresh['token'], 'client_id': refresh['client_id']}) as response:
        response.raise_for_status()
        return (await response.json())['access_token']

async def main():
    async with aiohttp.ClientSession() as session:
        token = await authenticate(session)
        async with session.ws_connect('http://127.0.0.1:8123/api/websocket') as ws:
            await ws.receive_json()
            await ws.send_json({'type': 'auth', 'access_token': token})
            assert (await ws.receive_json())['type'] == 'auth_ok'
            sequence = 0
            async def request(data):
                nonlocal sequence
                sequence += 1
                await ws.send_json({'id': sequence, **data})
                while True:
                    reply = await ws.receive_json()
                    if reply.get('id') == sequence:
                        if not reply.get('success'):
                            raise RuntimeError(reply.get('error'))
                        return reply.get('result')
            dashboards = await request({'type': 'lovelace/dashboards/list'})
            if not any(d.get('url_path') == 'mipod-conversations' for d in dashboards):
                await request({'type': 'lovelace/dashboards/create', 'url_path': 'mipod-conversations',
                    'title': '小愛對話紀錄', 'icon': 'mdi:chat-processing', 'show_in_sidebar': True,
                    'require_admin': False, 'mode': 'storage'})
            await request({'type': 'lovelace/config/save', 'url_path': 'mipod-conversations', 'config': DASHBOARD})
        headers = {'Authorization': 'Bearer ' + token}
        async with session.post('http://127.0.0.1:8123/api/template', headers=headers, json={'template': HISTORY_TEMPLATE}) as response:
            response.raise_for_status()
            rendered = await response.text()
            assert 'TemplateError' not in rendered
        print('Dashboard installed and template rendered: /mipod-conversations/history')

if __name__ == '__main__':
    asyncio.run(main())
