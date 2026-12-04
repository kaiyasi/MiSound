"""Run in HA. Register the local alarm card and a dedicated dashboard."""
import asyncio,importlib.util
import aiohttp
spec=importlib.util.spec_from_file_location('music_dashboard','/tmp/setup-music-dashboard.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
RESOURCE='/mipod-static/alarm-card.js?v=20261020-1'
async def main():
 async with aiohttp.ClientSession() as session:
  token=await m.authenticate(session)
  async with session.ws_connect('http://127.0.0.1:8123/api/websocket') as ws:
   await ws.receive_json();await ws.send_json({'type':'auth','access_token':token});assert(await ws.receive_json())['type']=='auth_ok'
   seq=0
   async def request(data):
    nonlocal seq
    seq+=1;await ws.send_json({'id':seq,**data})
    while True:
     response=await ws.receive_json()
     if response.get('id')==seq:
      if not response.get('success'):raise RuntimeError(response.get('error'))
      return response.get('result')
   resources=await request({'type':'lovelace/resources'})
   existing=next((r for r in resources if r.get('url','').split('?')[0]=='/mipod-static/alarm-card.js'),None)
   if existing:
    await request({'type':'lovelace/resources/update','resource_id':existing['id'],'url':RESOURCE,'res_type':'module'})
   else:await request({'type':'lovelace/resources/create','url':RESOURCE,'res_type':'module'})
   dashboards=await request({'type':'lovelace/dashboards/list'})
   if not any(d.get('url_path')=='mipod-alarms' for d in dashboards):
    await request({'type':'lovelace/dashboards/create','url_path':'mipod-alarms','title':'小愛鬧鐘','icon':'mdi:alarm','show_in_sidebar':True,'require_admin':False,'mode':'storage'})
   await request({'type':'lovelace/config/save','url_path':'mipod-alarms','config':{'title':'小愛鬧鐘','views':[{'title':'鬧鐘','path':'alarms','icon':'mdi:alarm','cards':[{'type':'custom:mipod-alarm-card'}]}]}})
  print('Alarm dashboard configured: /mipod-alarms/alarms')
if __name__=='__main__':asyncio.run(main())
