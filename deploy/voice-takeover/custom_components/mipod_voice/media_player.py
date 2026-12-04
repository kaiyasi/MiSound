"""The speaker's paired Spotify player, controlled through a private bridge."""
import asyncio
from datetime import timedelta
from aiohttp import ClientTimeout, web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.media_player import MediaPlayerEntity, MediaPlayerEntityFeature, MediaPlayerState
from homeassistant.components.media_player.const import MediaClass, MediaType
from homeassistant.components.media_player.browse_media import BrowseMedia
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, CoordinatorEntity, UpdateFailed
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
import logging

DOMAIN="mipod_voice"
LOGGER=logging.getLogger(__name__)

async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    settings=hass.data[DOMAIN]["spotify_settings"]
    async def request(payload):
        try:
            async with async_get_clientsession(hass).post(settings["spotify_url"]+"/control",
                    json=payload, headers={"Authorization":"Bearer "+settings["spotify_token"]},
                    timeout=ClientTimeout(total=22)) as response:
                response.raise_for_status()
                data=await response.json()
                if isinstance(data,dict) and data.get("error") and (payload["action"] != "status" or "playing" not in data): raise HomeAssistantError("音響音樂操作失敗，請稍後再試。")
                return data
        except HomeAssistantError: raise
        except Exception: raise HomeAssistantError("音響目前無法連線。") from None
    async def update():
        try: return await request({"action":"status"})
        except HomeAssistantError as error: raise UpdateFailed(str(error)) from None
    coordinator=DataUpdateCoordinator(hass,LOGGER,name="MiPod Spotify",update_method=update,update_interval=timedelta(seconds=2))
    await coordinator.async_refresh()
    entity=MiPodSpotify(coordinator,request)
    async_add_entities([entity])
    class LiveMusic(HomeAssistantView):
        url='/api/mipod_voice/music';name='api:mipod_voice:music';requires_auth=True
        async def get(self,request):
            data=coordinator.data or {}
            return web.json_response({'available':coordinator.last_update_success,'state':str(entity.state)if coordinator.last_update_success else'unavailable','attributes':{
                'media_title':entity.media_title,'media_content_id':entity.media_content_id,
                'media_duration':entity.media_duration,'media_position':entity.media_position,
                'media_position_updated_at':entity.media_position_updated_at.isoformat(),
                'entity_picture':entity.media_image_url,**entity.extra_state_attributes}})
    hass.http.register_view(LiveMusic)
    from .music_search import register_music_search
    await register_music_search(hass,settings,request)


class MiPodSpotify(CoordinatorEntity,MediaPlayerEntity):
    _attr_unique_id="mipod_spotify"
    _attr_name="MiPod Spotify"
    _attr_icon="mdi:spotify"
    _attr_supported_features=(MediaPlayerEntityFeature.PLAY | MediaPlayerEntityFeature.PAUSE |
        MediaPlayerEntityFeature.STOP | MediaPlayerEntityFeature.NEXT_TRACK |
        MediaPlayerEntityFeature.PREVIOUS_TRACK | MediaPlayerEntityFeature.PLAY_MEDIA |
        MediaPlayerEntityFeature.BROWSE_MEDIA)
    def __init__(self,coordinator,request):
        super().__init__(coordinator)
        self.request=request
        self._position_updated_at=dt_util.utcnow()
    @property
    def state(self):
        data=self.coordinator.data or {}
        if data.get("playing"):
            audio=data.get("audio_output")
            if audio and audio.get("age_ms",0)>5000: return MediaPlayerState.BUFFERING
            return MediaPlayerState.PLAYING
        if data.get("paused"): return MediaPlayerState.PAUSED
        return MediaPlayerState.IDLE
    @property
    def media_title(self): return ((self.coordinator.data or {}).get("current") or {}).get("name")
    @property
    def media_content_id(self): return ((self.coordinator.data or {}).get("current") or {}).get("id")
    @property
    def media_content_type(self): return MediaType.MUSIC
    @property
    def media_duration(self):
        value=((self.coordinator.data or {}).get("current") or {}).get("duration_ms")
        return value/1000 if value else None
    @property
    def media_image_url(self): return ((self.coordinator.data or {}).get("current") or {}).get("image_url")
    @property
    def media_position(self):
        value=(self.coordinator.data or {}).get("position_ms")
        return value/1000 if value is not None else None
    @property
    def media_position_updated_at(self): return self._position_updated_at
    def _handle_coordinator_update(self):
        self._position_updated_at=dt_util.utcnow()
        super()._handle_coordinator_update()
    @property
    def extra_state_attributes(self):
        data=self.coordinator.data or {}
        return {k:data.get(k) for k in ["mode","pool_size","chart_sources","shuffle","repeat","recommendation_count","recommendation_error","audio_output","volume","queued_tracks"]}
    async def command(self,action,**kwargs):
        before=await self.request({"action":"status"})
        if action == "resume" and not before.get("playing") and not before.get("paused"):
            # A disconnected Connect session ignores play; loading reactivates it.
            uri=(before.get("current") or {}).get("id")
            action="play"
            kwargs={"song_id":uri or "spotify:playlist:37i9dQZF1DWWqC43bGTcPc"}
        await self.request({"action":action,**kwargs})
        for _ in range(16):
            await asyncio.sleep(0.5)
            data=await self.request({"action":"status"})
            self.coordinator.async_set_updated_data(data)
            if action in {"pause","stop"}:
                ready=not data.get("playing")
            elif action in {"next","previous","play"}:
                ready=data.get("playing") and data.get("play_request_id") != before.get("play_request_id")
            else:
                ready=data.get("playing")
            if ready and action not in {"pause","stop"}:
                audio=data.get("audio_output")
                if audio is not None:
                    ready=(audio.get("age_ms",999999)<3000 and audio.get("peak",0)>0
                        and audio.get("at_ms") != (before.get("audio_output") or {}).get("at_ms"))
            if ready: return
        raise HomeAssistantError("音響尚未完成播放操作，請查看狀態後再試。")
    async def async_media_play(self): await self.command("resume")
    async def async_media_pause(self): await self.command("pause")
    async def async_media_stop(self): await self.command("stop")
    async def async_media_next_track(self): await self.command("next")
    async def async_media_previous_track(self): await self.command("previous")
    async def async_play_media(self,media_type,media_id,**kwargs): await self.command("play",song_id=media_id)
    async def async_browse_media(self,media_content_type=None,media_content_id=None):
        result=await self.request({"action":"list_playlists"})
        entries=[{"name":"華語熱門榜","id":"spotify:playlist:37i9dQZF1DWWqC43bGTcPc"},
            {"name":"全球前 50","id":"spotify:playlist:37i9dQZEVXbMDoHDwVN2tF"},
            {"name":"日本前 50","id":"spotify:playlist:37i9dQZEVXbKXQ4mDTEBXq"}]+result.get("playlists",[])
        children=[BrowseMedia(media_class=MediaClass.PLAYLIST,media_content_id=p["id"],
            media_content_type=MediaType.PLAYLIST,title=p["name"],can_play=True,can_expand=False) for p in entries]
        return BrowseMedia(media_class=MediaClass.DIRECTORY,media_content_id="mipod-library",
            media_content_type="library",title="MiPod Spotify 歌單",can_play=False,can_expand=True,children=children)
