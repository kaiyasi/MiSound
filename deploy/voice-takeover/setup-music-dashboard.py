"""Install the HA music view; keep credentials in memory."""
import asyncio,json,os
from pathlib import Path
import aiohttp
async def authenticate(session):
    auth = json.loads(Path('/config/.storage/auth').read_text())['data']
    users = {u['id'] for u in auth['users'] if u.get('is_active') and not u.get('system_generated')}
    refresh = next(t for t in reversed(auth['refresh_tokens']) if t['user_id'] in users and t.get('client_id') == os.environ.get('MISOUND_PUBLIC_URL', 'https://home.example.com') + '/')
    async with session.post('http://127.0.0.1:8123/auth/token', data={
        'grant_type': 'refresh_token', 'refresh_token': refresh['token'], 'client_id': refresh['client_id']}) as response:
        response.raise_for_status()
        return (await response.json())['access_token']

async def main():
 settings=json.loads(Path('/config/mipod_voice_secret.json').read_text())
 async with aiohttp.ClientSession() as session:
  token=await authenticate(session)
  try:
   async with session.post(settings['spotify_url']+'/control',json={'action':'list_playlists'},headers={'Authorization':'Bearer '+settings['spotify_token']},timeout=aiohttp.ClientTimeout(total=8)) as r:
    r.raise_for_status(); result=await r.json()
    if not isinstance(result.get('playlists'),list): raise ValueError('Spotify library temporarily unavailable')
    playlists=result['playlists']
  except (aiohttp.ClientError,asyncio.TimeoutError,ValueError):
   # Keep the existing account buttons while the speaker is offline.
   stored=json.loads(Path('/config/.storage/lovelace.mipod_music').read_text())['data']['config']
   chart_ids={'spotify:playlist:37i9dQZF1DWWqC43bGTcPc','spotify:playlist:37i9dQZEVXbMDoHDwVN2tF','spotify:playlist:37i9dQZEVXbKXQ4mDTEBXq'}
   playlists=[]
   for view in stored.get('views',[]):
    for grid in view.get('cards',[]):
     for card in grid.get('cards',[]):
      uri=card.get('tap_action',{}).get('data',{}).get('media_content_id')
      if uri and uri not in chart_ids: playlists.append({'name':card['name'],'id':uri})
  entries=[{'name':'華語熱門榜','id':'spotify:playlist:37i9dQZF1DWWqC43bGTcPc'},
    {'name':'全球前 50','id':'spotify:playlist:37i9dQZEVXbMDoHDwVN2tF'},
    {'name':'日本前 50','id':'spotify:playlist:37i9dQZEVXbKXQ4mDTEBXq'}]+playlists
  cards=[{'type':'markdown','title':'小愛 Spotify','content':"""{% set p='media_player.mipod_spotify' %}
{% set state=states(p) %}
{% if state in ['unavailable','unknown'] %}
⚠️ 音響目前無法連線，歌單與播放控制暫時無法使用。請先確認音響已開機並連上網路。
{% elif state == 'buffering' %}
⏳ 音訊輸出暫停或正在緩衝，尚未確認開始播放。
{% elif (state_attr(p,'recommendation_count') or 0) > 0 %}
播放模式：相似歌曲混播，包含 {{ state_attr(p,'recommendation_count') }} 首額外推薦歌曲。
{% elif state_attr(p,'recommendation_error') %}
Spotify 暫未提供額外推薦，目前只播放歌單內的歌曲。
{% else %}
點選歌單開始播放；「瀏覽媒體」可讀取最新歌單。
{% endif %}"""},
    {'type':'media-control','entity':'media_player.mipod_spotify'},
    {'type':'grid','columns':2,'square':False,'cards':[
      {'type':'button','name':p['name'],'icon':'mdi:playlist-music','tap_action':{'action':'call-service',
       'service':'media_player.play_media','target':{'entity_id':'media_player.mipod_spotify'},
       'data':{'media_content_type':'playlist','media_content_id':p['id']}}} for p in entries]}]
  dashboard={'title':'小愛音樂','views':[{'title':'Spotify','path':'music','icon':'mdi:spotify','cards':cards}]}
  async with session.ws_connect('http://127.0.0.1:8123/api/websocket') as ws:
   await ws.receive_json(); await ws.send_json({'type':'auth','access_token':token})
   assert (await ws.receive_json())['type']=='auth_ok'
   sequence=0
   async def request(data):
    nonlocal sequence
    sequence+=1
    await ws.send_json({'id':sequence,**data})
    while True:
     response=await ws.receive_json()
     if response.get('id')==sequence:
      if not response.get('success'): raise RuntimeError(response.get('error'))
      return response.get('result')
   dashboards=await request({'type':'lovelace/dashboards/list'})
   if not any(d.get('url_path')=='mipod-music' for d in dashboards):
    await request({'type':'lovelace/dashboards/create','url_path':'mipod-music','title':'小愛音樂','icon':'mdi:spotify','show_in_sidebar':True,'require_admin':False,'mode':'storage'})
   await request({'type':'lovelace/config/save','url_path':'mipod-music','config':dashboard})
  print('Music dashboard created; account playlists:',len(playlists))
if __name__=='__main__': asyncio.run(main())
