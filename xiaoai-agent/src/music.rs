use std::sync::Arc;

use anyhow::Context;
use rand::RngCore;
use reqwest::Client;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::sync::Mutex;
use tracing::warn;
use url::Url;

use crate::config::{require_music_enabled, timeout_duration, AppConfig, SpotifyConfig};
use crate::device::Device;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Song {
    pub id: String,
    pub name: String,
    pub artists: Vec<String>,
    pub album: String,
    pub duration_ms: Option<u64>,
    pub fee: Option<Value>,
}

#[derive(Debug, Clone, Serialize)]
struct QueueItem {
    song: Song,
    url: String,
}

#[derive(Debug, Default)]
struct MusicState {
    current: Option<QueueItem>,
    queue: Vec<QueueItem>,
    history: Vec<QueueItem>,
    paused: bool,
    interruption: Option<InterruptionAction>,
    interruption_alarm_session: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum InterruptionAction {
    Pause,
    Duck,
    None,
}

pub struct MusicService {
    config: Arc<AppConfig>,
    device: Device,
    client: Client,
    state: Mutex<MusicState>,
    netease_cookie: Mutex<Option<String>>,
}

impl MusicService {
    pub fn new(config: Arc<AppConfig>, device: Device) -> anyhow::Result<Self> {
        Ok(Self {
            config,
            device,
            client: Client::new(),
            state: Mutex::new(MusicState::default()),
            netease_cookie: Mutex::new(None),
        })
    }

    fn is_spotify(&self) -> bool {
        self.config.music.provider == "spotify"
    }

    async fn spotify_request(&self, body: Value) -> Value {
        if !self.config.music.enabled {
            return json!({"error":"music.enabled is false"});
        }
        let result: anyhow::Result<Value> = async {
            let url = Url::parse(&self.config.music.spotify.control_url)?;
            anyhow::ensure!(
                url.scheme() == "http" && url.host_str() == Some("127.0.0.1"),
                "Spotify control must use loopback"
            );
            Ok(self
                .client
                .post(url)
                .timeout(std::time::Duration::from_secs(20))
                .json(&body)
                .send()
                .await?
                .error_for_status()?
                .json()
                .await?)
        }
        .await;
        match result {
            Ok(value) => value,
            Err(err) => json!({"error":err.to_string()}),
        }
    }

    async fn spotify_play(&self, query: &str, song_id: &str) -> Value {
        self.state.lock().await.interruption = None;
        let mut resolved_id = song_id.to_string();
        if song_id.trim().is_empty() {
            if let Some(target) = personal_playlist_alias(&self.config.music.spotify, query) {
                let result = self.personal_playlists(target, true).await;
                if result.get("error").is_some() {
                    return result;
                }
                let matches: Vec<&Value> = result["playlists"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter(|item| {
                        item["name"]
                            .as_str()
                            .is_some_and(|name| name.eq_ignore_ascii_case(target))
                    })
                    .collect();
                if matches.len() != 1 {
                    return json!({"error":"個人歌單別名沒有唯一符合的歌單，請確認名稱；不會改播公開歌單"});
                }
                resolved_id = matches[0]["id"].as_str().unwrap_or("").to_string();
                if resolved_id.is_empty() {
                    return json!({"error":"個人歌單缺少 Spotify URI"});
                }
            }
        }
        let mut request = spotify_play_request(&self.config.music.spotify, query, &resolved_id);
        if request["action"] == "random" {
            request = self.chart_request("random", 10);
        }
        let result = self.spotify_request(request).await;
        self.spotify_confirm_play(result).await
    }

    fn chart_request(&self, action: &str, count: usize) -> Value {
        let cfg = &self.config.music.spotify;
        json!({"action":action,"count":count.clamp(1,30),"chart_uris":[cfg.mandarin_playlist_uri,cfg.global_playlist_uri,cfg.japanese_chart_uri]})
    }

    async fn spotify_confirm_play(&self, result: Value) -> Value {
        if result.get("error").is_some() {
            return result;
        }
        for _ in 0..24 {
            tokio::time::sleep(std::time::Duration::from_millis(500)).await;
            let status = self.spotify_request(json!({"action":"status"})).await;
            if spotify_result_is_playing(&status, &result) {
                return json!({"playing":true,"song":status["current"],"context_uri":result["context_uri"],"mode":result["mode"],"queue_size":result["queue_size"],"continuous":result["continuous"],"sources":result["sources"]});
            }
            if status.get("error").is_some_and(|v| !v.is_null()) {
                return status;
            }
        }
        json!({"error":"Spotify 已收到播放要求，但尚未確認開始播放，請稍後查看狀態"})
    }

    pub async fn search(&self, query: &str, limit: usize) -> Value {
        if self.is_spotify() {
            return self
                .spotify_request(json!({"action":"search","query":query}))
                .await;
        }
        match self.search_inner(query.trim(), limit.clamp(1, 20)).await {
            Ok(songs) => json!(songs),
            Err(err) => json!({"error": err.to_string()}),
        }
    }

    pub async fn search_lyrics(&self, lyrics: &str) -> Value {
        let result:anyhow::Result<Value>=async {
            let cfg=&self.config.home_control;
            anyhow::ensure!(cfg.enabled&&!cfg.token.is_empty(),"歌詞搜尋尚未設定");
            let mut url=Url::parse(&cfg.url)?;url.set_path("/api/mipod_voice/music_search/voice");url.set_query(None);
            Ok(self.client.post(url).bearer_auth(&cfg.token).json(&json!({"mode":"lyrics","query":lyrics})).timeout(std::time::Duration::from_secs(18)).send().await?.error_for_status()?.json().await?)
        }.await;
        match result { Ok(v)=>v,Err(_)=>json!({"error":"歌詞搜尋目前無法完成，請補充歌詞或歌手，不會任意播放其他歌曲"}) }
    }

    pub async fn personal_playlists(&self, query: &str, owned_only: bool) -> Value {
        if !self.is_spotify() {
            return json!({"error":"個人歌單查詢目前僅支援 Spotify"});
        }
        let target = personal_playlist_alias(&self.config.music.spotify, query);
        let mut result = self
            .spotify_request(
                json!({"action":"list_playlists","query":target.unwrap_or(query),"owned_only":owned_only || target.is_some()}),
            )
            .await;
        if let Some(items) = result.get_mut("playlists").and_then(Value::as_array_mut) {
            let matched = items.len();
            items.truncate(20);
            result["matched_count"] = json!(matched);
        }
        result
    }

    pub async fn request_login_code(&self) -> Value {
        match self
            .netease_request("/captcha/sent", &[("phone", self.netease_phone())])
            .await
        {
            Ok(data) => data,
            Err(err) => json!({"error": err.to_string()}),
        }
    }

    pub async fn submit_login_code(&self, code: &str) -> Value {
        let phone = self.netease_phone();
        let verified = self
            .netease_request(
                "/captcha/verify",
                &[("phone", phone.clone()), ("captcha", code.to_string())],
            )
            .await;
        if let Err(err) = verified {
            return json!({"error": err.to_string(), "verified": false});
        }
        let data = self
            .netease_request(
                "/login/cellphone",
                &[("phone", phone), ("captcha", code.to_string())],
            )
            .await;
        match data {
            Ok(data) => {
                self.remember_cookie_from_response(&data).await;
                data
            }
            Err(err) => json!({"error": err.to_string(), "verified": true}),
        }
    }

    pub async fn play_query(&self, query: &str, song_id: &str) -> Value {
        if self.is_spotify() {
            return self.spotify_play(query, song_id).await;
        }
        match self.resolve_one(query, song_id).await {
            Ok(item) => {
                let play = self.device.play_url(&item.url).await;
                match play {
                    Ok(()) => {
                        let mut state = self.state.lock().await;
                        state.current = Some(item.clone());
                        state.queue.clear();
                        state.history.clear();
                        state.paused = false;
                        json!({"playing": true, "song": item.song, "queue_size": state.queue.len()})
                    }
                    Err(err) => json!({"error": err.to_string(), "song": item.song}),
                }
            }
            Err(err) => json!({"error": err.to_string()}),
        }
    }

    pub async fn add_to_queue(&self, queries: &str, song_ids: &str) -> Value {
        if self.is_spotify() {
            let mut added = Vec::new();
            for id in split_many(song_ids) {
                let result = self
                    .spotify_request(json!({"action":"queue","song_id":id}))
                    .await;
                if result.get("error").is_some() {
                    return result;
                }
                added.push(result);
            }
            for query in split_many(queries) {
                let result = self
                    .spotify_request(json!({"action":"queue","query":query}))
                    .await;
                if result.get("error").is_some() {
                    return result;
                }
                added.push(result);
            }
            return json!({"added":added});
        }
        let mut added = Vec::new();
        for id in split_many(song_ids) {
            if let Ok(item) = self.resolve_one("", &id).await {
                added.push(item);
            }
        }
        for query in split_many(queries) {
            if let Ok(item) = self.resolve_one(&query, "").await {
                added.push(item);
            }
        }
        if added.is_empty() {
            return json!({"error": "no playable songs resolved"});
        }
        let start_now;
        {
            let mut state = self.state.lock().await;
            start_now = state.current.is_none();
            state.queue.extend(added.clone());
        }
        if start_now {
            if let Err(err) = self.play_next_from_queue().await {
                return json!({"error": err.to_string()});
            }
        }
        json!({"added": added.iter().map(|item| &item.song).collect::<Vec<_>>()})
    }

    pub async fn add_random(&self, count: usize) -> Value {
        if self.is_spotify() {
            return self
                .spotify_request(self.chart_request("random_queue", count))
                .await;
        }
        match self.random_queue_items(count).await {
            Ok(items) => {
                let mut state = self.state.lock().await;
                let start_now = state.current.is_none();
                state.queue.extend(items.clone());
                drop(state);
                if start_now {
                    if let Err(err) = self.play_next_from_queue().await {
                        return json!({"error": err.to_string()});
                    }
                }
                json!({"added": items.iter().map(|item| &item.song).collect::<Vec<_>>()})
            }
            Err(err) => json!({"error": err.to_string()}),
        }
    }

    pub async fn play_random(&self, count: usize) -> Value {
        if self.is_spotify() {
            self.state.lock().await.interruption = None;
            let result = self
                .spotify_request(self.chart_request("random", count))
                .await;
            return self.spotify_confirm_play(result).await;
        }
        match self.random_queue_items(count).await {
            Ok(items) => {
                {
                    let mut state = self.state.lock().await;
                    state.current = None;
                    state.history.clear();
                    state.queue = items;
                    state.paused = false;
                }

                match self.play_next_from_queue().await {
                    Ok(item) => {
                        let state = self.state.lock().await;
                        json!({
                            "playing": true,
                            "song": item.song,
                            "queue_size": state.queue.len(),
                        })
                    }
                    Err(err) => json!({"error": err.to_string()}),
                }
            }
            Err(err) => json!({"error": err.to_string()}),
        }
    }

    pub async fn next(&self) -> Value {
        if self.is_spotify() {
            self.state.lock().await.interruption = None;
            return self.spotify_request(json!({"action":"next"})).await;
        }
        match self.play_next_from_queue().await {
            Ok(item) => json!({"playing": true, "song": item.song}),
            Err(err) => json!({"error": err.to_string()}),
        }
    }

    pub async fn previous(&self) -> Value {
        if self.is_spotify() {
            self.state.lock().await.interruption = None;
            return self.spotify_request(json!({"action":"previous"})).await;
        }
        match self.play_previous_from_history().await {
            Ok(item) => json!({"playing": true, "song": item.song}),
            Err(err) => json!({"error": err.to_string()}),
        }
    }

    pub async fn pause(&self) -> Value {
        if self.is_spotify() {
            self.state.lock().await.interruption = None;
            return self.spotify_request(json!({"action":"pause"})).await;
        }
        if !self.has_current().await {
            return json!({"paused": false, "error": "no current song"});
        }
        let paused = self.device.pause_audio().await;
        match paused {
            Ok(()) => {
                self.state.lock().await.paused = true;
                json!({"paused": true})
            }
            Err(err) => json!({"paused": false, "error": err.to_string()}),
        }
    }

    pub async fn resume(&self) -> Value {
        if self.is_spotify() {
            self.state.lock().await.interruption = None;
            return self.spotify_request(json!({"action":"resume"})).await;
        }
        if !self.has_current().await {
            return json!({"playing": false, "error": "no current song"});
        }
        let resumed = self.device.resume_audio().await;
        match resumed {
            Ok(()) => {
                self.state.lock().await.paused = false;
                json!({"playing": true})
            }
            Err(err) => json!({"playing": false, "error": err.to_string()}),
        }
    }

    pub async fn stop(&self) -> Value {
        if self.is_spotify() {
            self.state.lock().await.interruption = None;
            return self.spotify_request(json!({"action":"stop"})).await;
        }
        self.restore_after_interruption().await;
        let stopped = self.device.stop_audio().await;
        let mut state = self.state.lock().await;
        state.current = None;
        state.queue.clear();
        state.history.clear();
        state.paused = false;
        state.interruption = None;
        match stopped {
            Ok(()) => json!({"stopped": true}),
            Err(err) => json!({"stopped": false, "error": err.to_string()}),
        }
    }

    pub async fn interrupt_for_wake(&self) -> bool {
        if self.is_spotify() {
            if self.state.lock().await.interruption.is_some() {
                return true;
            }
            let status = self.spotify_request(json!({"action":"status"})).await;
            if status["playing"] != true {
                return false;
            }
            let result = self.spotify_request(json!({"action":"pause"})).await;
            if result.get("error").is_some() {
                return false;
            }
            let mut state=self.state.lock().await;
            state.interruption = Some(InterruptionAction::Pause);
            state.interruption_alarm_session=std::fs::read_to_string("/tmp/mipod-alarm-session").unwrap_or_default();
            return true;
        }
        let mode = self.interruption_mode();
        {
            let state = self.state.lock().await;
            if state.interruption.is_some() {
                return true;
            }
            if state.current.is_none() || state.paused {
                return false;
            }
        }

        match mode {
            InterruptionAction::Pause => {
                if let Err(err) = self.device.pause_audio().await {
                    warn!("failed to pause music for wake interruption: {err:?}");
                    return false;
                }
            }
            InterruptionAction::Duck => {
                if let Err(err) = self.device.duck_audio().await {
                    warn!("failed to duck music for wake interruption: {err:?}");
                    return false;
                }
            }
            InterruptionAction::None => {}
        }

        let mut state = self.state.lock().await;
        if state.current.is_none() {
            return false;
        }
        if mode == InterruptionAction::Pause {
            state.paused = true;
        }
        state.interruption = Some(mode);
        true
    }

    pub async fn restore_after_interruption(&self) {
        if self.is_spotify() {
            let (action,alarm)={let mut state=self.state.lock().await;(state.interruption.take(),std::mem::take(&mut state.interruption_alarm_session))};
            let current=std::fs::read_to_string("/tmp/mipod-alarm-session").unwrap_or_default();
            if action == Some(InterruptionAction::Pause) && current==alarm {
                let _ = self.spotify_request(json!({"action":"resume"})).await;
            }
            return;
        }
        let action = {
            let mut state = self.state.lock().await;
            state.interruption.take()
        };
        match action {
            Some(InterruptionAction::Pause) => {
                if let Err(err) = self.device.resume_audio().await {
                    warn!("failed to resume music after wake interruption: {err:?}");
                    return;
                }
                let mut state = self.state.lock().await;
                if state.current.is_some() {
                    state.paused = false;
                }
            }
            Some(InterruptionAction::Duck) => {
                if let Err(err) = self.device.unduck_audio().await {
                    warn!("failed to restore music volume after wake interruption: {err:?}");
                }
            }
            Some(InterruptionAction::None) | None => {}
        }
    }

    pub async fn status(&self) -> Value {
        if self.is_spotify() {
            return self.spotify_request(json!({"action":"status"})).await;
        }
        let state = self.state.lock().await;
        json!({
            "playing": state.current.is_some(),
            "paused": state.paused,
            "interrupted": state.interruption.is_some(),
            "current": state.current.as_ref().map(|item| &item.song),
            "queue_size": state.queue.len(),
            "queue": state.queue.iter().take(10).map(|item| &item.song).collect::<Vec<_>>(),
        })
    }

    async fn resolve_one(&self, query: &str, song_id: &str) -> anyhow::Result<QueueItem> {
        let song = if !song_id.trim().is_empty() {
            self.song_detail(song_id.trim()).await?
        } else {
            self.search_inner(query, 1)
                .await?
                .into_iter()
                .next()
                .context("no songs found")?
        };
        let url = self.song_url(&song.id).await?;
        Ok(QueueItem { song, url })
    }

    async fn search_inner(&self, query: &str, limit: usize) -> anyhow::Result<Vec<Song>> {
        require_music_enabled(&self.config)?;
        match self.config.music.provider.as_str() {
            "netease" => self.search_netease(query, limit).await,
            "navidrome" => self.search_navidrome(query, limit).await,
            other => anyhow::bail!("Unsupported music provider: {other}"),
        }
    }

    async fn random_songs(&self, limit: usize) -> anyhow::Result<Vec<Song>> {
        require_music_enabled(&self.config)?;
        match self.config.music.provider.as_str() {
            "navidrome" => {
                let data = self
                    .navidrome_request("/rest/getRandomSongs.view", &[("size", limit.to_string())])
                    .await?;
                let songs = data
                    .get("randomSongs")
                    .and_then(|value| value.get("song"))
                    .and_then(Value::as_array)
                    .cloned()
                    .unwrap_or_default();
                Ok(songs.iter().map(parse_navidrome_song).collect())
            }
            _ => self.search_netease("", limit).await,
        }
    }

    async fn random_queue_items(&self, count: usize) -> anyhow::Result<Vec<QueueItem>> {
        let songs = self.random_songs(count.clamp(1, 100)).await?;
        let mut items = Vec::new();
        for song in songs {
            if let Ok(url) = self.song_url(&song.id).await {
                items.push(QueueItem { song, url });
            }
        }
        if items.is_empty() {
            anyhow::bail!("no playable random songs resolved");
        }
        Ok(items)
    }

    async fn song_detail(&self, song_id: &str) -> anyhow::Result<Song> {
        match self.config.music.provider.as_str() {
            "navidrome" => {
                let data = self
                    .navidrome_request("/rest/getSong.view", &[("id", song_id.to_string())])
                    .await?;
                let item = data.get("song").context("song detail not found")?;
                Ok(parse_navidrome_song(item))
            }
            _ => Ok(Song {
                id: song_id.to_string(),
                name: song_id.to_string(),
                artists: vec![],
                album: String::new(),
                duration_ms: None,
                fee: None,
            }),
        }
    }

    async fn song_url(&self, song_id: &str) -> anyhow::Result<String> {
        match self.config.music.provider.as_str() {
            "navidrome" => self.navidrome_stream_url(song_id),
            _ => {
                let data = self
                    .netease_request(
                        "/song/url/v1",
                        &[
                            ("id", song_id.to_string()),
                            ("level", self.config.music.netease.default_level.clone()),
                        ],
                    )
                    .await?;
                data.get("data")
                    .and_then(Value::as_array)
                    .and_then(|items| items.first())
                    .and_then(|item| item.get("url"))
                    .and_then(Value::as_str)
                    .map(ToString::to_string)
                    .context("song has no playable url")
            }
        }
    }

    async fn play_next_from_queue(&self) -> anyhow::Result<QueueItem> {
        let item = {
            let mut state = self.state.lock().await;
            let item = state.queue.first().cloned().context("queue is empty")?;
            state.queue.remove(0);
            if let Some(current) = state.current.take() {
                state.history.push(current);
            }
            state.current = Some(item.clone());
            state.paused = false;
            item
        };
        self.device.play_url(&item.url).await?;
        Ok(item)
    }

    async fn has_current(&self) -> bool {
        self.state.lock().await.current.is_some()
    }

    async fn play_previous_from_history(&self) -> anyhow::Result<QueueItem> {
        let item = {
            let mut state = self.state.lock().await;
            let item = state.history.pop().context("history is empty")?;
            if let Some(current) = state.current.take() {
                state.queue.insert(0, current);
            }
            state.current = Some(item.clone());
            state.paused = false;
            item
        };
        self.device.play_url(&item.url).await?;
        Ok(item)
    }

    fn interruption_mode(&self) -> InterruptionAction {
        match self.config.music.interruption.mode.trim() {
            "duck" | "lower_volume" | "volume" => InterruptionAction::Duck,
            "none" | "keep_playing" => InterruptionAction::None,
            _ => InterruptionAction::Pause,
        }
    }

    async fn search_netease(&self, query: &str, limit: usize) -> anyhow::Result<Vec<Song>> {
        let data = self
            .netease_request(
                "/cloudsearch",
                &[
                    ("keywords", query.to_string()),
                    ("limit", limit.to_string()),
                ],
            )
            .await?;
        let songs = data
            .get("result")
            .and_then(|value| value.get("songs"))
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        Ok(songs.iter().map(parse_netease_song).collect())
    }

    async fn search_navidrome(&self, query: &str, limit: usize) -> anyhow::Result<Vec<Song>> {
        let data = self
            .navidrome_request(
                "/rest/search3.view",
                &[
                    ("query", query.to_string()),
                    ("songCount", limit.to_string()),
                    ("artistCount", "3".to_string()),
                    ("albumCount", "3".to_string()),
                ],
            )
            .await?;
        let songs = data
            .get("searchResult3")
            .and_then(|value| value.get("song"))
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        Ok(songs.iter().map(parse_navidrome_song).collect())
    }

    async fn netease_request(
        &self,
        path: &str,
        params: &[(&str, String)],
    ) -> anyhow::Result<Value> {
        require_music_enabled(&self.config)?;
        self.ensure_netease_server().await?;
        let cookie = self.read_cookie().await;
        let mut url = Url::parse(&self.config.music.netease.api_base_url)?;
        url.set_path(path);
        {
            let mut pairs = url.query_pairs_mut();
            for (key, value) in params {
                if !value.is_empty() {
                    pairs.append_pair(key, value);
                }
            }
            if let Some(cookie) = cookie {
                pairs.append_pair("cookie", &cookie);
            }
        }
        Ok(self
            .client
            .get(url)
            .timeout(timeout_duration(self.config.music.netease.timeout_s))
            .send()
            .await?
            .json::<Value>()
            .await?)
    }

    async fn navidrome_request(
        &self,
        path: &str,
        params: &[(&str, String)],
    ) -> anyhow::Result<Value> {
        let mut url = Url::parse(&self.config.music.navidrome.base_url)?;
        url.set_path(path);
        let (salt, token) = subsonic_token(&self.config.music.navidrome.password);
        {
            let mut pairs = url.query_pairs_mut();
            pairs
                .append_pair("u", &self.config.music.navidrome.username)
                .append_pair("t", &token)
                .append_pair("s", &salt)
                .append_pair("v", &self.config.music.navidrome.api_version)
                .append_pair("c", "xiaoai-agent")
                .append_pair("f", "json");
            for (key, value) in params {
                pairs.append_pair(key, value);
            }
        }
        let data = self
            .client
            .get(url)
            .timeout(timeout_duration(self.config.music.navidrome.timeout_s))
            .send()
            .await?
            .json::<Value>()
            .await?;
        let response = data
            .get("subsonic-response")
            .context("Invalid Navidrome response")?;
        if response.get("status").and_then(Value::as_str) != Some("ok") {
            anyhow::bail!(
                "{}",
                response
                    .get("error")
                    .and_then(|err| err.get("message"))
                    .and_then(Value::as_str)
                    .unwrap_or("Navidrome request failed")
            );
        }
        Ok(response.clone())
    }

    fn navidrome_stream_url(&self, song_id: &str) -> anyhow::Result<String> {
        let mut url = Url::parse(&self.config.music.navidrome.base_url)?;
        url.set_path("/rest/stream.view");
        let (salt, token) = subsonic_token(&self.config.music.navidrome.password);
        url.query_pairs_mut()
            .append_pair("u", &self.config.music.navidrome.username)
            .append_pair("t", &token)
            .append_pair("s", &salt)
            .append_pair("v", &self.config.music.navidrome.api_version)
            .append_pair("c", "xiaoai-agent")
            .append_pair("f", "json")
            .append_pair("id", song_id);
        Ok(url.to_string())
    }

    async fn ensure_netease_server(&self) -> anyhow::Result<()> {
        if self
            .client
            .get(format!(
                "{}/login/status",
                self.config.music.netease.api_base_url.trim_end_matches('/')
            ))
            .timeout(timeout_duration(3.0))
            .send()
            .await
            .is_ok()
        {
            return Ok(());
        }
        anyhow::bail!(
            "Netease API is not reachable at {}; run the API service externally and set music.netease.api_base_url",
            self.config.music.netease.api_base_url
        );
    }

    async fn read_cookie(&self) -> Option<String> {
        if let Some(cookie) = self.netease_cookie.lock().await.clone() {
            return Some(cookie);
        }
        let path = self.config.music.netease.cookie_file.as_ref()?;
        let text = tokio::fs::read_to_string(path).await.ok()?;
        serde_json::from_str::<Value>(&text)
            .ok()
            .and_then(|value| {
                value
                    .get("cookie")
                    .and_then(Value::as_str)
                    .map(ToString::to_string)
            })
            .or_else(|| Some(text.trim().to_string()))
            .filter(|text| !text.is_empty())
    }

    async fn remember_cookie_from_response(&self, data: &Value) {
        let Some(cookie) = data.get("cookie").and_then(Value::as_str) else {
            return;
        };
        *self.netease_cookie.lock().await = Some(cookie.to_string());
    }

    fn netease_phone(&self) -> String {
        if !self.config.music.netease.phone.trim().is_empty() {
            self.config.music.netease.phone.trim().to_string()
        } else {
            self.config.music.netease.account.trim().to_string()
        }
    }
}

fn split_many(text: &str) -> Vec<String> {
    text.split(['\n', ';', '；'])
        .map(str::trim)
        .filter(|item| !item.is_empty())
        .map(ToString::to_string)
        .collect()
}

fn parse_netease_song(item: &Value) -> Song {
    Song {
        id: value_string(&item["id"]),
        name: value_string(&item["name"]),
        artists: item
            .get("ar")
            .or_else(|| item.get("artists"))
            .and_then(Value::as_array)
            .map(|artists| {
                artists
                    .iter()
                    .filter_map(|artist| artist.get("name").and_then(Value::as_str))
                    .map(ToString::to_string)
                    .collect()
            })
            .unwrap_or_default(),
        album: item
            .get("al")
            .or_else(|| item.get("album"))
            .and_then(|album| album.get("name"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        duration_ms: item
            .get("dt")
            .or_else(|| item.get("duration"))
            .and_then(Value::as_u64),
        fee: item.get("fee").cloned(),
    }
}

fn parse_navidrome_song(item: &Value) -> Song {
    let mut artists = item
        .get("artists")
        .and_then(Value::as_array)
        .map(|artists| {
            artists
                .iter()
                .filter_map(|artist| artist.get("name").and_then(Value::as_str))
                .map(ToString::to_string)
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    if artists.is_empty() {
        if let Some(artist) = item.get("artist").and_then(Value::as_str) {
            artists.push(artist.to_string());
        }
    }
    Song {
        id: value_string(&item["id"]),
        name: item
            .get("title")
            .or_else(|| item.get("name"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        artists,
        album: item
            .get("album")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        duration_ms: item
            .get("duration")
            .and_then(Value::as_u64)
            .map(|seconds| seconds * 1000),
        fee: None,
    }
}

fn spotify_result_is_playing(status: &Value, result: &Value) -> bool {
    if let Some(previous) = result.get("previous_play_request_id") {
        if status.get("play_request_id").unwrap_or(&Value::Null) == previous {
            return false;
        }
    }
    if result["mode"] == "random" {
        return result["accepted_ids"].as_array().is_some_and(|ids| {
            ids.iter()
                .filter_map(Value::as_str)
                .any(|id| spotify_is_playing(status, id))
        });
    }
    spotify_is_playing(status, result["song"]["id"].as_str().unwrap_or(""))
}

fn spotify_is_playing(status: &Value, expected: &str) -> bool {
    !expected.is_empty()
        && status["playing"] == true
        && (status["current"]["id"].as_str() == Some(expected)
            || status["requested_track_id"].as_str() == Some(expected))
}

fn personal_playlist_alias<'a>(config: &'a SpotifyConfig, query: &str) -> Option<&'a str> {
    let query = query
        .trim()
        .strip_prefix("我的")
        .unwrap_or(query.trim())
        .trim();
    config
        .personal_playlist_aliases
        .get(query)
        .map(String::as_str)
}

fn spotify_play_request(config: &SpotifyConfig, query: &str, song_id: &str) -> Value {
    if !song_id.trim().is_empty() {
        return json!({"action":"play","song_id":song_id.trim()});
    }
    let normalized = query.trim().to_ascii_lowercase().replace(' ', "");
    match normalized.as_str() {
        "華語" | "華語歌單" | "華語榜" | "最hit華語榜" | "中文歌單" | "華語歌曲" =>
        {
            json!({"action":"play","song_id":config.mandarin_playlist_uri})
        }
        "英語" | "英語歌單" | "英文歌單" | "英文歌" | "英語歌曲" | "全球前50" | "全球前五十"
        | "全球top50" | "top50-global" | "globaltop50" => {
            json!({"action":"play","song_id":config.global_playlist_uri})
        }
        "隨機" | "隨機播放" | "隨便播" | "隨便播放" | "隨便放" | "幫我播音樂" | "幫我撥音樂"
        | "播音樂" | "撥音樂" | "放音樂" | "放點音樂" | "播放音樂" => {
            json!({"action":"random","count":10})
        }
        _ => json!({"action":"play","query":query.trim()}),
    }
}

fn value_string(value: &Value) -> String {
    value
        .as_str()
        .map(ToString::to_string)
        .unwrap_or_else(|| value.to_string().trim_matches('"').to_string())
}

fn subsonic_token(password: &str) -> (String, String) {
    let mut bytes = [0_u8; 8];
    rand::thread_rng().fill_bytes(&mut bytes);
    let salt = bytes
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>();
    let token = format!("{:x}", md5::compute(format!("{password}{salt}")));
    (salt, token)
}

#[cfg(test)]
mod spotify_tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    async fn fixture() -> (
        MusicService,
        Arc<Mutex<Vec<String>>>,
        tokio::task::JoinHandle<()>,
    ) {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let calls = Arc::new(Mutex::new(Vec::new()));
        let recorded = calls.clone();
        let task = tokio::spawn(async move {
            loop {
                let (mut stream, _) = listener.accept().await.unwrap();
                let mut bytes = Vec::new();
                let mut chunk = [0u8; 1024];
                let request = loop {
                    let n = stream.read(&mut chunk).await.unwrap();
                    assert!(n > 0);
                    bytes.extend_from_slice(&chunk[..n]);
                    if let Some(i) = bytes.windows(4).position(|w| w == b"\r\n\r\n") {
                        let header = String::from_utf8_lossy(&bytes[..i]);
                        let length: usize = header
                            .lines()
                            .find_map(|l| {
                                let (k, v) = l.split_once(':')?;
                                k.eq_ignore_ascii_case("content-length")
                                    .then(|| v.trim().parse().unwrap())
                            })
                            .unwrap();
                        if bytes.len() >= i + 4 + length {
                            break serde_json::from_slice::<Value>(&bytes[i + 4..i + 4 + length])
                                .unwrap();
                        }
                    }
                };
                let action = request["action"].as_str().unwrap();
                recorded.lock().await.push(action.to_string());
                let body = match action {
                    "status" => json!({"playing":true,"paused":false}),
                    "pause" => json!({"paused":true}),
                    _ => json!({"accepted":true}),
                }
                .to_string();
                let reply = format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", body.len(),body);
                stream.write_all(reply.as_bytes()).await.unwrap();
            }
        });
        let mut config = AppConfig::default();
        config.music.enabled = true;
        config.music.provider = "spotify".into();
        config.music.spotify.control_url = format!("http://{address}/control");
        let device = Device::new(config.device.clone());
        (
            MusicService::new(Arc::new(config), device).unwrap(),
            calls,
            task,
        )
    }

    #[test]
    fn named_modes_use_fixed_charts_and_random_uses_no_playlist() {
        let config = SpotifyConfig::default();
        for name in ["華語歌單", "最Hit華語榜", "中文歌單"] {
            assert_eq!(
                spotify_play_request(&config, name, "")["song_id"],
                config.mandarin_playlist_uri
            );
        }
        for name in ["英語歌單", "全球前50", "Top 50 - Global"] {
            assert_eq!(
                spotify_play_request(&config, name, "")["song_id"],
                config.global_playlist_uri
            );
        }
        let random = spotify_play_request(&config, "隨機播放", "");
        assert_eq!(random["action"], "random");
        assert!(random.get("song_id").is_none());
        assert!(random.get("query").is_none());
    }

    #[test]
    fn confirms_spotify_relinked_tracks_without_accepting_unrelated_playback() {
        let original = "spotify:track:original";
        let mut status = json!({"playing":true,"current":{"id":"spotify:track:alternate"},"requested_track_id":original});
        assert!(spotify_is_playing(&status, original));
        assert!(!spotify_is_playing(&status, "spotify:track:unrelated"));
        status["playing"] = json!(false);
        assert!(!spotify_is_playing(&status, original));
        status["playing"] = json!(true);
        status.as_object_mut().unwrap().remove("requested_track_id");
        assert!(!spotify_is_playing(&status, original));
        assert!(spotify_is_playing(&status, "spotify:track:alternate"));
        assert!(!spotify_is_playing(&status, ""));
    }

    #[test]
    fn chart_random_confirmation_requires_a_new_request_and_chart_membership() {
        let result = json!({"mode":"random","accepted_ids":["spotify:track:a","spotify:track:b"],"previous_play_request_id":1});
        let mut status = json!({"playing":true,"play_request_id":1,"requested_track_id":"spotify:track:b","current":{"id":"spotify:track:relinked"}});
        assert!(!spotify_result_is_playing(&status, &result));
        status["play_request_id"] = json!(2);
        assert!(spotify_result_is_playing(&status, &result));
        status["requested_track_id"] = json!("spotify:track:unrelated");
        assert!(!spotify_result_is_playing(&status, &result));
        status["current"]["id"] = json!("spotify:track:a");
        assert!(spotify_result_is_playing(&status, &result));
        status["playing"] = json!(false);
        assert!(!spotify_result_is_playing(&status, &result));
    }

    #[test]
    fn play_music_phrases_use_mixed_chart_random_mode() {
        let cfg = SpotifyConfig::default();
        for phrase in [
            "幫我播音樂",
            "幫我撥音樂",
            "播放音樂",
            "放點音樂",
            "隨機播放",
        ] {
            let result = spotify_play_request(&cfg, phrase, "");
            assert_eq!(result["action"], "random");
            assert!(result.get("song_id").is_none());
        }
        assert_eq!(
            spotify_play_request(&cfg, "周杰倫 晴天", "")["query"],
            "周杰倫 晴天"
        );
    }

    #[test]
    fn personal_aliases_are_exact_and_do_not_capture_song_names() {
        let mut config = SpotifyConfig::default();
        config
            .personal_playlist_aliases
            .insert("日本歌單".into(), "Japanese".into());
        config
            .personal_playlist_aliases
            .insert("動漫歌單".into(), "Anime Music".into());
        assert_eq!(
            personal_playlist_alias(&config, "日本歌單"),
            Some("Japanese")
        );
        assert_eq!(
            personal_playlist_alias(&config, " 我的動漫歌單 "),
            Some("Anime Music")
        );
        assert_eq!(personal_playlist_alias(&config, "日本歌單主題曲"), None);
        assert_eq!(personal_playlist_alias(&config, "動漫"), None);
        assert_eq!(personal_playlist_alias(&config, "華語歌單"), None);
    }

    #[test]
    fn playlist_aliases_do_not_override_specific_songs() {
        let config = SpotifyConfig::default();
        assert_eq!(
            spotify_play_request(&config, "周杰倫 晴天", "")["query"],
            "周杰倫 晴天"
        );
        assert_eq!(
            spotify_play_request(&config, "華語情歌", "")["query"],
            "華語情歌"
        );
        let id = "spotify:track:5pIcwtJYNJx93l420oR2Vm";
        assert_eq!(spotify_play_request(&config, "華語歌單", id)["song_id"], id);
    }

    #[tokio::test]
    async fn wake_pauses_spotify_and_restores_once() {
        let (music, calls, task) = fixture().await;
        assert!(music.interrupt_for_wake().await);
        assert!(music.interrupt_for_wake().await);
        music.restore_after_interruption().await;
        music.restore_after_interruption().await;
        assert_eq!(*calls.lock().await, ["status", "pause", "resume"]);
        task.abort();
    }

    #[tokio::test]
    async fn explicit_pause_cancels_automatic_resume() {
        let (music, calls, task) = fixture().await;
        assert!(music.interrupt_for_wake().await);
        assert_eq!(music.pause().await["paused"], true);
        music.restore_after_interruption().await;
        assert_eq!(*calls.lock().await, ["status", "pause", "pause"]);
        task.abort();
    }
}
