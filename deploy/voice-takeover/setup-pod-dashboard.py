"""Install MiPod's unified UI. Run inside HA; authentication stays in memory."""
import asyncio
import importlib.util
import json
import os
from datetime import datetime
from pathlib import Path
import aiohttp

VERSION='20261021-1'
spec=importlib.util.spec_from_file_location('music_dashboard','/tmp/setup-music-dashboard.py')
m=importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
DASHBOARDS=[('mipod-home','小愛中控','overview','home','mdi:speaker'),
 ('mipod-music','小愛音樂','music','music','mdi:spotify'),
 ('mipod-alarms','小愛鬧鐘','alarms','alarms','mdi:alarm'),
 ('mipod-conversations','小愛對話紀錄','history','history','mdi:chat-processing')]

async def main():
 backup=Path('/config/mipod-backups')/('ui-'+datetime.now().strftime('%Y%m%d-%H%M%S'))
 backup.mkdir(parents=True,exist_ok=True)
 async with aiohttp.ClientSession() as session:
  token=await m.authenticate(session)
  async with session.ws_connect('http://127.0.0.1:8123/api/websocket') as ws:
   await ws.receive_json();await ws.send_json({'type':'auth','access_token':token})
   assert(await ws.receive_json())['type']=='auth_ok'
   seq=0
   async def request(data):
    nonlocal seq
    seq+=1;await ws.send_json({'id':seq,**data})
    while True:
     r=await ws.receive_json()
     if r.get('id')==seq:
      if not r.get('success'):raise RuntimeError(r.get('error'))
      return r.get('result')
   resources=await request({'type':'lovelace/resources'})
   for name in ('alarm-card.js','pod-dashboard.js'):
    url='/mipod-static/'+name
    existing=next((r for r in resources if r.get('url','').split('?')[0]==url),None)
    payload={'url':url+'?v='+VERSION,'res_type':'module'}
    if existing:await request({'type':'lovelace/resources/update','resource_id':existing['id'],**payload})
    else:await request({'type':'lovelace/resources/create',**payload})
   dashboards=await request({'type':'lovelace/dashboards/list'})
   for slug,title,path,page,icon in DASHBOARDS:
    if any(d.get('url_path')==slug for d in dashboards):
     previous=await request({'type':'lovelace/config','url_path':slug})
     dest=backup/(slug+'.json');dest.write_text(json.dumps(previous,ensure_ascii=False,indent=2));os.chmod(dest,0o600)
    else:
     await request({'type':'lovelace/dashboards/create','url_path':slug,'title':title,'icon':icon,'show_in_sidebar':True,'require_admin':False,'mode':'storage'})
    config={'title':title,'views':[{'title':title,'path':path,'icon':icon,'panel':True,'background':'#f9f5ef','cards':[{'type':'custom:mipod-dashboard','page':page}]}]}
    await request({'type':'lovelace/config/save','url_path':slug,'config':config})
 print('MiPod UI installed; previous dashboard layouts backed up under /config/mipod-backups')

if __name__=='__main__':asyncio.run(main())
