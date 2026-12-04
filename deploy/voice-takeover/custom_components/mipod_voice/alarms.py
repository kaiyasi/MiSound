"""HA manages alarms; the speaker owns scheduling and the actual ringing session."""
import asyncio
from datetime import timedelta
from pathlib import Path
from aiohttp import ClientTimeout, ClientError, web
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval

ENTITY = "sensor.mipod_alarms"
ACTIONS = {"list", "upsert", "ack", "close", "enable", "disable", "delete", "skip", "snooze", "test"}

async def async_register_alarms(hass, settings):
    lock=asyncio.Lock()
    latest={"ok":False,"available":False,"schedules":[],"active":None,"phase":"offline"}
    async def proxy(path,payload):
        async with async_get_clientsession(hass).post(settings['spotify_url']+path,json=payload,
            headers={'Authorization':'Bearer '+settings['spotify_token']},timeout=ClientTimeout(total=90 if path=='/speak' else 25)) as response:
            response.raise_for_status()
            result=await response.json()
            if not isinstance(result,dict): raise ValueError('invalid alarm response')
            return result
    def publish():
        hass.states.async_set(ENTITY,latest.get('phase','offline') if latest.get('available') else 'unavailable',{
            'friendly_name':'小愛鬧鐘','icon':'mdi:alarm','available':latest.get('available',False),
            'count':len(latest.get('schedules',[])),'active':latest.get('active'),
            'next_at':latest.get('next_at'),'clock_ready':latest.get('clock_ready',False),
            'current_volume':latest.get('current_volume'),'schedules':latest.get('schedules',[]),
            'error':latest.get('error')})
    async def refresh(_now=None):
        nonlocal latest
        if lock.locked(): return
        async with lock:
            try:
                result=await proxy('/alarms',{'action':'list'})
                if not result.get('ok'): raise ValueError('alarm service unavailable')
                latest={**result,'available':True}
            except (TimeoutError,OSError,ValueError,ClientError):
                # The last list is display-only while disconnected; no optimistic writes.
                latest={**latest,'available':False,'phase':'offline','error':'音響目前無法同步，操作尚未送達。'}
            publish()
    class AlarmView(HomeAssistantView):
        url='/api/mipod_voice/alarms'
        name='api:mipod_voice:alarms'
        requires_auth=True
        async def get(self,request):
            return web.json_response(latest)
        async def post(self,request):
            if request.content_length is None or request.content_length>16384: raise web.HTTPBadRequest()
            try:
                data=await request.json()
                if not isinstance(data,dict) or data.get('action') not in ACTIONS: raise ValueError()
                result=await proxy('/alarms',data)
            except (TimeoutError,OSError,ValueError):
                raise web.HTTPServiceUnavailable(text='音響目前無法同步，請稍後再試。') from None
            except Exception:
                raise web.HTTPServiceUnavailable(text='音響目前無法同步，請稍後再試。') from None
            await refresh()
            return web.json_response(result)
    class Playlists(HomeAssistantView):
        url='/api/mipod_voice/alarm_playlists'
        name='api:mipod_voice:alarm_playlists'
        requires_auth=True
        async def get(self,request):
            try:
                result=await proxy('/control',{'action':'list_playlists'})
                return web.json_response({'playlists':result.get('playlists',[])})
            except Exception:
                raise web.HTTPServiceUnavailable(text='Spotify 歌單目前無法讀取。') from None
    class Speaker(HomeAssistantView):
        url='/api/mipod_voice/speaker';name='api:mipod_voice:speaker';requires_auth=True
        async def get(self,request):return web.json_response(await proxy('/speaker',{'action':'status'}))
        async def post(self,request):
            if request.content_length is None or request.content_length>1024:raise web.HTTPBadRequest()
            data=await request.json()
            if not isinstance(data,dict)or type(data.get('volume'))is not int or not 0<=data['volume']<=100:raise web.HTTPBadRequest()
            return web.json_response(await proxy('/speaker',{'action':'volume','volume':data['volume']}))
    class Nightmode(HomeAssistantView):
        url='/api/mipod_voice/nightmode';name='api:mipod_voice:nightmode';requires_auth=True
        async def get(self,request):
            return web.json_response(await proxy('/nightmode',{'action':'status'}))
        async def post(self,request):
            if request.content_length is None or request.content_length>1024:raise web.HTTPBadRequest()
            data=await request.json()
            if not isinstance(data,dict) or set(data)!={'enabled','dim_light','lower_volume','start','stop'}:raise web.HTTPBadRequest()
            return web.json_response(await proxy('/nightmode',{'action':'set',**data}))
    class Speak(HomeAssistantView):
        url='/api/mipod_voice/speak';name='api:mipod_voice:speak';requires_auth=True
        async def post(self,request):
            if request.content_length is None or request.content_length>8192:raise web.HTTPBadRequest()
            data=await request.json()
            if not isinstance(data,dict)or set(data)!={'text'}or not isinstance(data['text'],str)or not 1<=len(data['text'].strip())<=800:raise web.HTTPBadRequest()
            return web.json_response(await proxy('/speak',data))
    hass.http.register_view(Nightmode)
    hass.http.register_view(Speak)
    hass.http.register_view(Speaker)
    await hass.http.async_register_static_paths([StaticPathConfig('/mipod-static/'+name,str(Path(__file__).with_name(name)),False) for name in ('alarm-card.js','pod-dashboard.js','pod-schedules.js','pod-ui.css','pod-panel.js','pod-shell.js','pod-ledger.js','pod-settings.js','pod-music-search.js','pod-chat.js','pod-intelligence.js','camp-fonts.css','camp-ui-400.woff2','camp-ui-800.woff2','FONT-LICENSE.txt')])
    hass.http.register_view(AlarmView)
    hass.http.register_view(Playlists)
    publish()
    unsubscribe=async_track_time_interval(hass,refresh,timedelta(seconds=5))
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP,lambda _event:unsubscribe())
    hass.async_create_task(refresh())
