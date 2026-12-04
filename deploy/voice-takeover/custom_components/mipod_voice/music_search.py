"""Search public song metadata and lyric references; playback stays on Spotify."""
import asyncio,hmac
from urllib.parse import urlsplit
from aiohttp import web,ClientTimeout
from homeassistant.components.http import HomeAssistantView
from homeassistant.helpers.aiohttp_client import async_get_clientsession

async def register_music_search(hass,settings,request_player):
    async def search(data):
        if not isinstance(data,dict):raise web.HTTPBadRequest()
        query=data.get('query','');mode=data.get('mode','title')
        if not isinstance(query,str)or not 2<=len(query.strip())<=180 or mode not in ('title','lyrics'):raise web.HTTPBadRequest(text='請輸入 2 至 180 字的歌曲、歌手或歌詞。')
        query=query.strip()
        async def references():
            if mode!='lyrics'or not settings.get('search_url'):return []
            try:
                async with async_get_clientsession(hass).get(settings['search_url']+'/search',params={'q':query+' 歌詞 歌名','format':'json','language':'zh-TW'},timeout=ClientTimeout(total=7))as r:
                    r.raise_for_status();d=await r.json()
                return [{'title':str(x.get('title',''))[:160],'url':str(x.get('url','')),'content':str(x.get('content',''))[:350]}for x in d.get('results',[])[:4]if urlsplit(str(x.get('url',''))).scheme in ('http','https')]
            except Exception:return []
        tracks,sources=await asyncio.gather(request_player({'action':'search','query':query}),references())
        if not isinstance(tracks,list):raise web.HTTPServiceUnavailable(text='Spotify 搜尋暫時無法使用。')
        # References can prioritize candidates, but never count as an automatic identity confirmation.
        if sources:
            evidence=' '.join(x['title']+' '+x['content']for x in sources).casefold()
            tracks.sort(key=lambda t:-int(len(t.get('name',''))>=2 and t.get('name','').casefold()in evidence))
        return {'ok':True,'query':query,'mode':mode,'tracks':tracks,'sources':sources,'requires_selection':mode=='lyrics','text':'請確認歌名與歌手後播放。'if mode=='lyrics'else'請選擇歌曲。'}
    class MusicSearch(HomeAssistantView):
        url='/api/mipod_voice/music_search';name='api:mipod_voice:music_search';requires_auth=True
        async def post(self,request):
            if request.content_length is None or request.content_length>4096:raise web.HTTPBadRequest()
            data=await request.json()
            if not isinstance(data,dict):raise web.HTTPBadRequest()
            if data.get('action')=='queue':
                result=await request_player({'action':'queue','song_id':data.get('song_id','')})
                return web.json_response(result)
            return web.json_response(await search(data))
    class VoiceSearch(HomeAssistantView):
        url='/api/mipod_voice/music_search/voice';name='api:mipod_voice:music_search:voice';requires_auth=False
        async def post(self,request):
            if not hmac.compare_digest(request.headers.get('Authorization',''),'Bearer '+settings['token']):raise web.HTTPUnauthorized()
            if request.content_length is None or request.content_length>4096:raise web.HTTPBadRequest()
            return web.json_response(await search(await request.json()))
    hass.http.register_view(MusicSearch);hass.http.register_view(VoiceSearch)
