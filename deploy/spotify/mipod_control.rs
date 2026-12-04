//! Loopback-only control for this household speaker. Never forwards credentials.
use librespot::metadata::{Metadata, track::Track};
use librespot::protocol::{
    autoplay_context_request::AutoplayContextRequest, playlist4_external::SelectedListContent,
};
use librespot::{
    connect::{LoadContextOptions, LoadRequest, LoadRequestOptions, Options, PlayingTrack, Spirc},
    core::{Session, SpotifyUri},
    playback::player::{Player, PlayerEvent, QueueTrack},
};
use protobuf::Message;
use futures_util::{stream, StreamExt};
use serde_json::{Value, json};
use std::{collections::HashSet, io::Read, sync::Arc, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    sync::{RwLock, Semaphore},
};

type Connection = Arc<RwLock<Option<(Arc<Spirc>, Session)>>>;

fn local_activity_event(event: &PlayerEvent) -> Option<&'static str> {
    match event {
        PlayerEvent::Playing { .. } | PlayerEvent::Loading { .. } => Some("active"),
        PlayerEvent::Paused { .. } | PlayerEvent::Stopped { .. } => Some("inactive"),
        PlayerEvent::Unavailable { .. } => Some("unknown"),
        _ => None,
    }
}

// Local player handle: pause must stop audio even when Spotify Connect has
// lost its session state (SESSION_DELETED) while the player keeps playing.
static LOCAL_PLAYER: std::sync::OnceLock<Arc<Player>> = std::sync::OnceLock::new();

pub async fn start(player: Arc<Player>) -> Connection {
    let _ = LOCAL_PLAYER.set(player.clone());
    let connection: Connection = Arc::new(RwLock::new(None));
    let status = Arc::new(RwLock::new(
        json!({"playing":false,"paused":false,"local_activity":"inactive","current":null,"shuffle":null,"repeat":false,"repeat_track":false,"native_queue":null}),
    ));
    let mut events = player.get_player_event_channel();
    let state = status.clone();
    tokio::spawn(async move {
        while let Some(event) = events.recv().await {
            let mut s = state.write().await;
            // Independent of account/session availability: loading reserves the
            // output too. A lost session does not prove playback has stopped.
            if let Some(activity) = local_activity_event(&event) {
                s["local_activity"] = json!(activity);
            }
            match event {
                PlayerEvent::Playing {
                    position_ms,
                    track_id,
                    play_request_id,
                } => {
                    s["play_request_id"] = json!(play_request_id);
                    s["requested_track_id"] = json!(track_id.to_uri());
                    s["playing"] = json!(true);
                    s["paused"] = json!(false);
                    s["position_ms"] = json!(position_ms);
                    s["position_at_ms"] = json!(unix_ms());
                    s["error"] = Value::Null;
                }
                PlayerEvent::Paused { position_ms, .. } => {
                    s["playing"] = json!(false);
                    s["paused"] = json!(true);
                    s["position_ms"] = json!(position_ms);
                    s["position_at_ms"] = json!(unix_ms());
                }
                PlayerEvent::SessionConnected { .. } | PlayerEvent::SessionDisconnected { .. } => {
                    s["native_queue"] = Value::Null;
                    s["shuffle"] = Value::Null;
                    // Display state resets; local_activity does not, because a
                    // reconnect neither opens nor closes the speaker output.
                    s["playing"] = json!(false);
                    s["paused"] = json!(false);
                }
                PlayerEvent::Stopped { .. } => {
                    s["playing"] = json!(false);
                    s["paused"] = json!(false);
                }
                PlayerEvent::Loading { .. } => {
                    s["playing"] = json!(false);
                    s["error"] = Value::Null;
                }
                PlayerEvent::Unavailable { .. } => {
                    s["playing"] = json!(false);
                    s["error"] = json!("Spotify track unavailable");
                }
                PlayerEvent::VolumeChanged { volume } => {
                    s["volume"] = json!(volume);
                }
                PlayerEvent::ShuffleChanged { shuffle } => {
                    s["shuffle"] = json!(shuffle);
                }
                PlayerEvent::RepeatChanged { context, track } => {
                    s["repeat"] = json!(context);
                    s["repeat_track"] = json!(track);
                }
                PlayerEvent::TrackChanged { audio_item } => {
                    if let Some(queue) = s["queued_tracks"].as_array_mut() {
                        if let Some(index) = queue.iter().position(|item| item["id"].as_str() == Some(audio_item.uri.as_str())) {
                            queue.remove(index);
                        }
                    }
                    s["current"] = json!({"id":audio_item.uri,"name":audio_item.name,"duration_ms":audio_item.duration_ms,"image_url":audio_item.covers.first().map(|c|&c.url)});
                }
                PlayerEvent::SetQueue { context_uri, current_track, next_tracks, prev_tracks } => {
                    s["native_queue"] = queue_snapshot(context_uri, current_track, next_tracks, prev_tracks);
                }
                _ => {}
            }
        }
        state.write().await["local_activity"] = json!("unknown");
    });
    let conn = connection.clone();
    tokio::spawn(async move {
        let listener = match TcpListener::bind("127.0.0.1:12010").await {
            Ok(l) => l,
            Err(e) => {
                log::error!("MiPod control bind failed: {e}");
                return;
            }
        };
        let permits = Arc::new(Semaphore::new(8));
        while let Ok((stream, _)) = listener.accept().await {
            let Ok(permit) = permits.clone().try_acquire_owned() else {
                continue;
            };
            let conn = conn.clone();
            let status = status.clone();
            tokio::spawn(async move {
                let _permit = permit;
                let _ = tokio::time::timeout(Duration::from_secs(20), handle(stream, conn, status))
                    .await;
            });
        }
    });
    connection
}

// Connect supplies a loaded window; future context pages may not be loaded yet.
// Preserve position, duplicate URIs and provider instead of deduplicating tracks.
fn queue_snapshot(context_uri: String, current: Option<QueueTrack>, next: Vec<QueueTrack>, previous: Vec<QueueTrack>) -> Value {
    fn item(track: QueueTrack) -> Value {
        json!({"id":track.uri,"provider":track.provider})
    }
    json!({
        "source":"spotify_connect",
        "scope":"loaded_window",
        "observed_at_ms":unix_ms(),
        "context_uri":context_uri,
        "current":current.map(item),
        "next":next.into_iter().map(item).collect::<Vec<_>>(),
        "previous":previous.into_iter().map(item).collect::<Vec<_>>()
    })
}

async fn handle(
    mut stream: TcpStream,
    conn: Connection,
    status: Arc<RwLock<Value>>,
) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    let mut buf = Vec::new();
    let mut chunk = [0u8; 1024];
    let end = loop {
        let n = stream.read(&mut chunk).await?;
        if n == 0 {
            return Ok(());
        }
        buf.extend_from_slice(&chunk[..n]);
        if buf.len() > 8192 {
            return Ok(());
        }
        if let Some(i) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break i + 4;
        }
    };
    let header = std::str::from_utf8(&buf[..end])?;
    if !header.starts_with("POST /control HTTP/1.1\r\n")
        || header
            .lines()
            .any(|l| l.to_ascii_lowercase().starts_with("origin:"))
    {
        return Ok(());
    }
    let len = header
        .lines()
        .find_map(|l| {
            let (k, v) = l.split_once(':')?;
            k.eq_ignore_ascii_case("content-length")
                .then(|| v.trim().parse::<usize>().ok())
                .flatten()
        })
        .unwrap_or(0);
    if len == 0 || len > 65536 {
        return Ok(());
    }
    while buf.len() < end + len {
        let n = stream.read(&mut chunk).await?;
        if n == 0 {
            return Ok(());
        }
        buf.extend_from_slice(&chunk[..n]);
        if buf.len() > 73728 {
            return Ok(());
        }
    }
    let data: Value = serde_json::from_slice(&buf[end..end + len])?;
    let result = match command(data, conn, status).await {
        Ok(v) => v,
        Err(e) => json!({"error":e}),
    };
    let body = serde_json::to_vec(&result)?;
    let head = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nCache-Control: no-store\r\nConnection: close\r\nContent-Length: {}\r\n\r\n",
        body.len()
    );
    stream.write_all(head.as_bytes()).await?;
    stream.write_all(&body).await?;
    Ok(())
}

async fn command(
    data: Value,
    conn: Connection,
    status: Arc<RwLock<Value>>,
) -> Result<Value, String> {
    let action = data["action"].as_str().unwrap_or("");
    let _ = output_context(&data)?;
    if action == "playback_state" {
        // Local source arbitration must work before login and while offline.
        // Keep regular status/control authentication/session semantics intact.
        let state = status.read().await;
        return Ok(json!({"activity":state["local_activity"]}));
    }
    let (spirc, session) = conn.read().await.clone().ok_or("Spotify 尚未登入")?;
    // Local cleanup must remain available after Spotify login expires. It
    // only addresses an exact persisted context and never starts playback.
    if action == "finish_alarm_output" {
        let context = output_context(&data)?.ok_or("missing alarm output acquisition")?;
        tokio::time::timeout(std::time::Duration::from_secs(2), spirc.stop_with_output_context(context))
            .await.map_err(|_| "playback owner timed out")?.map_err(|error|error.to_string())?;
        return Ok(json!({"accepted":true}));
    }
    if session.is_invalid() {
        return Err("Spotify 連線中斷，請稍後再試".into());
    }
    if action == "queue_read" {
        let queue = status.read().await["native_queue"].clone();
        let mut ids = HashSet::new();
        if let Some(next) = queue["next"].as_array() {
            for row in next.iter().chain(std::iter::once(&queue["current"])) {
                if let Some(id) = row["id"].as_str().filter(|id| id.starts_with("spotify:track:")) {
                    ids.insert(id.to_string());
                }
            }
        }
        let mut pending = stream::iter(ids.into_iter().map(|uri| {
            let session = session.clone();
            async move {
                let id = SpotifyUri::from_uri(&uri).ok()?;
                let track = Track::get(&session, &id).await.ok()?;
                Some(json!({"id":uri,"name":track.name,"artists":track.artists.iter().map(|a| &a.name).collect::<Vec<_>>() }))
            }
        })).buffer_unordered(8);
        let deadline = tokio::time::Instant::now() + Duration::from_secs(4);
        let mut tracks = Vec::new();
        while let Ok(Some(row)) = tokio::time::timeout_at(deadline, pending.next()).await {
            if let Some(row) = row { tracks.push(row); }
        }
        return Ok(json!({"queue":queue,"tracks":tracks}));
    }
    if action == "queue_edit" {
        let expected = &data["expected"];
        fn parse_track(value: &Value) -> Result<QueueTrack, String> {
            let uri = value["id"].as_str().ok_or("invalid queue track")?;
            let provider = value["provider"].as_str().ok_or("invalid queue provider")?;
            if uri.len() > 7214 || provider.len() > 100 { return Err("invalid queue track".into()); }
            Ok(QueueTrack { uri: uri.into(), provider: provider.into() })
        }
        let context = expected["context_uri"].as_str().filter(|s| s.len() <= 2048).ok_or("invalid queue context")?;
        let current = if expected["current"].is_null() { None } else { Some(parse_track(&expected["current"])? ) };
        let next = expected["next"].as_array().filter(|a| a.len() <= 1000).ok_or("invalid expected queue")?;
        let next = next.iter().map(parse_track).collect::<Result<Vec<_>,_>>()?;
        let order = data["order"].as_array().filter(|a| a.len() <= 1000).ok_or("invalid queue order")?;
        let order = order.iter().map(|i| i.as_u64().and_then(|n| usize::try_from(n).ok()).ok_or("invalid queue index".to_string())).collect::<Result<Vec<_>,_>>()?;
        spirc.edit_queue(context.into(), current, next, order).await.map_err(|e| e.to_string())?;
        return Ok(json!({"applied":true}));
    }
    if action == "status" {
        let mut result = status.read().await.clone();
        if let Ok(bytes) = std::fs::read("/tmp/mipod-spotify-audio.json") {
            if let Ok(mut audio) = serde_json::from_slice::<Value>(&bytes) {
                let now = std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap_or_default()
                    .as_millis() as u64;
                audio["age_ms"] = json!(now.saturating_sub(audio["at_ms"].as_u64().unwrap_or(0)));
                result["audio_output"] = audio;
            }
        }
        if result["playing"].as_bool().unwrap_or(false) {
            let base = result["position_ms"].as_u64().unwrap_or(0);
            let delta =
                unix_ms().saturating_sub(result["position_at_ms"].as_u64().unwrap_or(unix_ms()));
            let duration = result["current"]["duration_ms"]
                .as_u64()
                .unwrap_or(u64::MAX);
            result["position_ms"] = json!((base + delta).min(duration));
        }
        return Ok(result);
    }
    let maperr = |e: librespot::core::Error| e.to_string();
    match action {
        "shuffle" => {
            let object = data.as_object().ok_or("invalid shuffle request")?;
            if object.len() != 2 {
                return Err("invalid shuffle request".into());
            }
            let enabled = data.get("enabled").and_then(Value::as_bool).ok_or("invalid shuffle value")?;
            spirc.shuffle(enabled).map_err(maperr)?;
            Ok(json!({"accepted":true}))
        }
        "volume" => {
            let object = data.as_object().ok_or("invalid volume request")?;
            if object.len() != 2 {
                return Err("invalid volume request".into());
            }
            let percent = data
                .get("volume")
                .and_then(Value::as_u64)
                .filter(|v| *v <= 100)
                .ok_or("invalid volume value")?;
            // librespot volume is 0..=65535; keep the conversion exact at both ends.
            let raw = ((percent * 65535 + 50) / 100) as u16;
            spirc.set_volume(raw).map_err(maperr)?;
            Ok(json!({"accepted":true,"volume":percent}))
        }
        "recommendations" => {
            let uri = data["song_id"].as_str().ok_or("請提供歌單 URI")?;
            let tracks = similar_tracks(&session, uri, Vec::new()).await?;
            Ok(json!({"track_ids":tracks,"count":tracks.len()}))
        }
        "list_playlists" => {
            let query = data["query"].as_str().unwrap_or("").trim().to_lowercase();
            if query.len() > 300 {
                return Err("歌單名稱過長".into());
            }
            let owned_only = data["owned_only"].as_bool().unwrap_or(false);
            let mut playlists = Vec::new();
            let mut has_more = false;
            let mut total = 0;
            for page in 0..10 {
                let bytes = session
                    .spclient()
                    .get_rootlist(page * 120, Some(120))
                    .await
                    .map_err(maperr)?;
                let root =
                    SelectedListContent::parse_from_bytes(&bytes).map_err(|e| e.to_string())?;
                total = root.length.unwrap_or(0);
                let Some(contents) = root.contents.as_ref() else {
                    break;
                };
                for (i, item) in contents.items.iter().enumerate() {
                    let uri = item.uri();
                    let Ok(parsed) = SpotifyUri::from_uri(uri) else {
                        continue;
                    };
                    if !matches!(parsed, SpotifyUri::Playlist { .. }) {
                        continue;
                    }
                    let meta = contents.meta_items.get(i);
                    let owner = meta.and_then(|m| m.owner_username.as_deref()).unwrap_or("");
                    let owned = owner == session.username();
                    if owned_only && !owned {
                        continue;
                    }
                    let name = meta
                        .and_then(|m| m.attributes.as_ref())
                        .and_then(|a| a.name.as_deref())
                        .unwrap_or("");
                    if name.is_empty() {
                        continue;
                    }
                    if !query.is_empty() && !name.to_lowercase().contains(&query) {
                        continue;
                    }
                    playlists.push(json!({"name":name,"id":uri,"owned":owned,"track_count":meta.and_then(|m|m.length)}));
                }
                has_more = (page + 1) * 120 < total.max(0) as usize;
                if !has_more {
                    break;
                }
            }
            Ok(json!({"playlists":playlists,"library_entries":total,"has_more":has_more}))
        }
        "play" | "search" | "queue" => {
            let query = data["query"].as_str().unwrap_or("").trim();
            let id = data["song_id"].as_str().unwrap_or("").trim();
            let uri = if !id.is_empty() {
                let parsed = SpotifyUri::from_uri(id).map_err(maperr)?;
                if !matches!(
                    parsed,
                    SpotifyUri::Track { .. }
                        | SpotifyUri::Playlist { .. }
                        | SpotifyUri::Album { .. }
                        | SpotifyUri::Artist { .. }
                ) {
                    return Err("僅支援 Spotify 歌曲、歌單、專輯或歌手 URI".into());
                }
                id.to_string()
            } else {
                if query.is_empty() || query.len() > 600 {
                    return Err("請提供歌曲或歌手名稱".into());
                }
                let encoded: String =
                    url::form_urlencoded::byte_serialize(query.as_bytes()).collect();
                format!("spotify:search:{encoded}")
            };
            if action == "play" && uri.starts_with("spotify:playlist:") {
                let SpotifyUri::Playlist { id, .. } = SpotifyUri::from_uri(&uri).map_err(maperr)?
                else {
                    unreachable!()
                };
                let _ = id;
                let seeds = playlist_track_uris(&session, &uri).await?;
                if seeds.is_empty() {
                    return Err("歌單內沒有可播放的歌曲".into());
                }
                let mut pool = seeds.clone();
                shuffle_tracks(&mut pool)?;
                let recommendations =
                    similar_tracks(&session, &uri, pool.iter().take(5).cloned().collect()).await;
                let (extra, recommendation_error) = match recommendations {
                    Ok(extra) => (extra, None),
                    Err(error) => (Vec::new(), Some(error)),
                };
                let recommendation_count = append_recommendations(&mut pool, extra);
                shuffle_tracks(&mut pool)?;
                // Optional per-playlist weighting (see BOOST_CONFIG); keeps the
                // interleaved order, so the load must not reshuffle it.
                let boosted = apply_boost(&session, &uri, &mut pool).await.unwrap_or(false);
                let first_uri = pool[0].clone();
                let track =
                    Track::get(&session, &SpotifyUri::from_uri(&first_uri).map_err(maperr)?)
                        .await
                        .map_err(maperr)?;
                let selected = json!({"id":first_uri,"name":track.name,"artists":track.artists.iter().map(|a|&a.name).collect::<Vec<_>>()});
                let previous_play_request_id = status.read().await["play_request_id"].clone();
                check_alarm_session(&data)?;
                spirc.activate().map_err(maperr)?;
                spirc.clear_queue().map_err(maperr)?;
                spirc
                    .load(bind_output_context(LoadRequest::from_tracks(
                        pool.clone(),
                        if boosted { ordered_loop_options(first_uri) } else { chart_loop_options(first_uri) },
                    ), &data)?)
                    .map_err(maperr)?;
                if check_alarm_session(&data).is_err() {
                    spirc.pause().map_err(maperr)?;
                    return Err("鬧鐘已停止".into());
                }
                let mode = if recommendation_count > 0 {
                    "similar_mix"
                } else {
                    "playlist_shuffle"
                };
                {
                    let mut s = status.write().await;
                    s["queued_tracks"]=json!([]);
                    s["mode"] = json!(mode);
                    s["source_context"] = json!(uri);
                    s["pool_size"] = json!(pool.len());
                    s["chart_sources"] = Value::Null;
                    s["recommendation_count"] = json!(recommendation_count);
                    s["recommendation_error"] = json!(recommendation_error);
                    s["boosted"] = json!(boosted);
                }
                return Ok(
                    json!({"accepted":true,"song":selected,"context_uri":uri,"mode":mode,
                    "accepted_ids":pool,"previous_play_request_id":previous_play_request_id,
                    "recommendation_count":recommendation_count,"recommendation_error":recommendation_error}),
                );
            }
            let context = session.spclient().get_context(&uri).await.map_err(maperr)?;
            let mut tracks:Vec<Value>=context.pages.iter().flat_map(|p|p.tracks.iter()).filter_map(|t|{
                let uri=t.uri.as_ref()?;if !uri.starts_with("spotify:track:"){return None;}
                Some(json!({"id":uri,"name":t.metadata.get("title").or_else(||t.metadata.get("name")).unwrap_or(uri),"metadata":t.metadata}))
            }).take(5).collect();
            if tracks.is_empty() {
                return Err("Spotify 找不到可播放的歌曲".into());
            }
            for item in &mut tracks {
                let id = SpotifyUri::from_uri(item["id"].as_str().ok_or("missing track")?)
                    .map_err(maperr)?;
                if let Ok(track) = Track::get(&session, &id).await {
                    item["name"] = json!(track.name);
                    item["artists"] =
                        json!(track.artists.iter().map(|a| &a.name).collect::<Vec<_>>());
                    item["album"] = json!(track.album.name);
                    item["duration_ms"] = json!(track.duration);
                    item.as_object_mut().unwrap().remove("metadata");
                }
            }
            if action == "search" {
                return Ok(json!(tracks));
            }
            let selected = tracks[0].clone();
            let track = selected["id"].as_str().ok_or("missing track URI")?;
            check_alarm_session(&data)?;
            spirc.activate().map_err(maperr)?;
            if action == "queue" {
                spirc
                    .add_to_queue(SpotifyUri::from_uri(track).map_err(maperr)?)
                    .map_err(maperr)?;
                let mut s=status.write().await;
                if !s["queued_tracks"].is_array(){s["queued_tracks"]=json!([]);}
                if let Some(queue)=s["queued_tracks"].as_array_mut(){queue.push(selected.clone());}
                return Ok(json!({"queued":true,"song":selected}));
            }
            // A requested track is a queue item over a paused, repeating chart context.
            // This keeps the request first, then returns to random charts without repeating it.
            if requested_track_uses_random(&data, &uri) {
                let (mut pool, sources) = chart_pool(&session, &data).await?;
                pool.retain(|id| id != track);
                if pool.is_empty() { return Err("隨機續播曲庫目前無法取得".into()); }
                shuffle_tracks(&mut pool)?;
                let recommendations = tokio::time::timeout(Duration::from_secs(3),similar_tracks(&session,track,vec![track.to_string()])).await;
                let recommendation_count = match recommendations {Ok(Ok(extra))=>append_recommendations(&mut pool,extra.into_iter().filter(|id|id!=track).collect()),_=>0};
                let mut options=chart_loop_options(pool[0].clone()); options.start_playing=false;
                let pool_size=pool.len();
                check_alarm_session(&data)?;
                spirc.clear_queue().map_err(maperr)?;
                spirc.load(bind_output_context(LoadRequest::from_tracks(pool,options), &data)?).map_err(maperr)?;
                spirc.add_to_queue(SpotifyUri::from_uri(track).map_err(maperr)?).map_err(maperr)?;
                spirc.next().map_err(maperr)?;
                spirc.play().map_err(maperr)?;
                { let mut s=status.write().await;
                  s["mode"]=json!("requested_then_random");s["pool_size"]=json!(pool_size);
                  s["chart_sources"]=json!(sources);s["recommendation_count"]=json!(recommendation_count);
                  s["recommendation_error"]=Value::Null;s["queued_tracks"]=json!([]);
                }
                return Ok(json!({"accepted":true,"song":selected,"context_uri":track,"accepted_ids":[track],"mode":"requested_then_random","continuous":true,"sources":sources}));
            }
            {
                let mut s = status.write().await;
                s["queued_tracks"]=json!([]);
                s["mode"] = json!("standard");
                s["recommendation_count"] = json!(0);
                s["recommendation_error"] = Value::Null;
                s["source_context"] = json!(uri);
                s["chart_sources"] = Value::Null;
                s["pool_size"] = Value::Null;
            }
            let uri_for_reply = uri.clone();
            check_alarm_session(&data)?;
            spirc.clear_queue().map_err(maperr)?;
            spirc
                .load(bind_output_context(LoadRequest::from_context_uri(
                    uri,
                    LoadRequestOptions {
                        start_playing: true,
                        context_options: Some(LoadContextOptions::Options(Options {
                            shuffle: uri_for_reply.starts_with("spotify:album:")
                                || uri_for_reply.starts_with("spotify:artist:"),
                            ..Default::default()
                        })),
                        ..Default::default()
                    },
                ), &data)?)
                .map_err(maperr)?;
            if check_alarm_session(&data).is_err() {
                spirc.pause().map_err(maperr)?;
                return Err("鬧鐘已停止".into());
            }
            Ok(json!({"accepted":true,"song":selected,"context_uri":uri_for_reply}))
        }
        "chart_pool" | "random" | "random_queue" => {
            let (mut pool, sources) = chart_pool(&session, &data).await?;
            let pool_size = pool.len();
            if action == "chart_pool" {
                return Ok(json!({"sources":sources,"pool_size":pool_size,"track_ids":pool}));
            }
            let source_index = random_index(sources.len())?;
            let source_uri = sources[source_index]["id"]
                .as_str()
                .ok_or("missing chart source")?;
            let recommendations = similar_tracks(&session, source_uri, Vec::new()).await;
            let recommendation_count = match recommendations {
                Ok(extra) => append_recommendations(&mut pool, extra),
                Err(_) => 0,
            };
            for i in (1..pool.len()).rev() {
                let j = random_index(i + 1)?;
                pool.swap(i, j);
            }
            if action == "random_queue" {
                pool.truncate(data["count"].as_u64().unwrap_or(10).clamp(1, 30) as usize);
            }
            let first = SpotifyUri::from_uri(&pool[0]).map_err(maperr)?;
            let track = Track::get(&session, &first).await.map_err(maperr)?;
            let selected = json!({"id":pool[0],"name":track.name,"artists":track.artists.iter().map(|a| &a.name).collect::<Vec<_>>()});
            spirc.activate().map_err(maperr)?;
            if action == "random_queue" {
                for uri in &pool {
                    spirc
                        .add_to_queue(SpotifyUri::from_uri(uri).map_err(maperr)?)
                        .map_err(maperr)?;
                }
                return Ok(
                    json!({"queued":true,"count":pool.len(),"song":selected,"sources":sources}),
                );
            }
            let previous_play_request_id = status.read().await["play_request_id"].clone();
            let accepted_ids = pool.clone();
            let queue_size = pool.len();
            let first_uri = pool[0].clone();
            spirc.clear_queue().map_err(maperr)?;
            spirc
                .load(bind_output_context(LoadRequest::from_tracks(
                    pool,
                    chart_loop_options(first_uri),
                ), &data)?)
                .map_err(maperr)?;
            // shuffle/repeat changes are reported by the native Player events.
            {
                let mut s = status.write().await;
                s["queued_tracks"]=json!([]);
                s["mode"] = json!(if recommendation_count > 0 {
                    "chart_similar_mix"
                } else {
                    "chart_random"
                });
                s["recommendation_count"] = json!(recommendation_count);
                s["recommendation_error"] = if recommendation_count > 0 {
                    Value::Null
                } else {
                    json!("Spotify 暫未提供額外推薦歌曲")
                };
                s["chart_sources"] = json!(sources);
                s["pool_size"] = json!(queue_size);
            }
            Ok(
                json!({"accepted":true,"song":selected,"queue_size":queue_size,"mode":"random","continuous":true,"sources":sources,"accepted_ids":accepted_ids,"previous_play_request_id":previous_play_request_id,"recommendation_count":recommendation_count}),
            )
        }
        "seek" => {
            let position = data["position_ms"]
                .as_u64()
                .filter(|p| *p <= u32::MAX as u64)
                .ok_or("invalid seek position")?;
            let duration = status.read().await["current"]["duration_ms"]
                .as_u64()
                .unwrap_or(0);
            if duration == 0 || position >= duration {
                return Err("seek exceeds current track".into());
            }
            spirc.set_position_ms(position as u32).map_err(maperr)?;
            Ok(json!({"accepted":true}))
        }
        "pause" | "stop" => {
            let remote = spirc.pause().map_err(maperr);
            if let Some(player) = LOCAL_PLAYER.get() { player.pause(); }
            remote?;
            Ok(json!({"paused":true}))
        }
        "resume" => {
            check_alarm_session(&data)?;
            match output_context(&data)? {
                Some(context) => tokio::time::timeout(std::time::Duration::from_secs(2), spirc.play_with_output_context(context))
                    .await.map_err(|_| "playback owner timed out")?.map_err(maperr)?,
                None => spirc.play().map_err(maperr)?,
            }
            Ok(json!({"accepted":true}))
        }
        "next" => {
            spirc.next().map_err(maperr)?;
            spirc.play().map_err(maperr)?;
            Ok(json!({"accepted":true}))
        }
        "previous" => {
            spirc.prev().map_err(maperr)?;
            spirc.play().map_err(maperr)?;
            Ok(json!({"accepted":true}))
        }
        _ => Err("不支援的音樂操作".into()),
    }
}

fn requested_track_uses_random(data: &Value, uri: &str) -> bool {
    data.get("alarm_session_id").is_none()
        && data["auto_random"] != false
        && (uri.starts_with("spotify:track:") || uri.starts_with("spotify:search:"))
}

fn check_alarm_session(data: &Value) -> Result<(), String> {
    check_alarm_session_at(data, std::path::Path::new("/tmp/mipod-alarm-session"))
}

fn output_context(data: &Value) -> Result<Option<librespot::playback::audio_backend::OutputContext>, String> {
    let Some(value) = data.get("output_acquisition") else {
        if data.get("alarm_session_id").is_some() && std::path::Path::new("/data/mipod/ambient/enabled").exists() {
            return Err("missing alarm output acquisition".into());
        }
        return Ok(None);
    };
    if data.get("alarm_session_id").and_then(Value::as_str).is_none() {
        return Err("output acquisition requires alarm session".into());
    }
    let valid_id = |v: &Value| v.as_str().is_some_and(|id| id.len()==32 && id.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)));
    let parent = &value["parent"];
    if value.as_object().is_none_or(|v| v.len()!=3)
        || !valid_id(&value["request_id"]) || value["source"]!="spotify"
        || parent.as_object().is_none_or(|v| !(v.len()==2 || (v.len()==3 && v.get("source")==Some(&json!("alarm")))))
        || !valid_id(&parent["instance"]) || parent["ticket"].as_u64().is_none_or(|ticket|ticket==0)
        || parent.as_object().unwrap().keys().any(|key| !["instance","ticket","source"].contains(&key.as_str())) {
        return Err("invalid alarm output acquisition".into());
    }
    let encoded = serde_json::to_string(value).map_err(|_| "invalid alarm output acquisition")?;
    librespot::playback::audio_backend::OutputContext::new(encoded).map(Some).map_err(|_| "invalid alarm output acquisition".into())
}

fn bind_output_context(request: LoadRequest, data: &Value) -> Result<LoadRequest, String> {
    Ok(match output_context(data)? {
        Some(context) => request.with_output_context(context),
        None => request,
    })
}

fn check_alarm_session_at(data: &Value, path: &std::path::Path) -> Result<(), String> {
    if let Some(id) = data.get("alarm_session_id") {
        let id = id
            .as_str()
            .filter(|id| {
                id.len() <= 64
                    && !id.is_empty()
                    && id
                        .bytes()
                        .all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_')
            })
            .ok_or("invalid alarm session")?;
        if std::fs::read_to_string(path).unwrap_or_default() != id {
            return Err("鬧鐘已停止，取消延遲的播放要求".into());
        }
    }
    Ok(())
}

fn unix_ms() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

// Keep the requested playlist dominant, especially when it has only a few songs.
fn append_recommendations(pool: &mut Vec<String>, extra: Vec<String>) -> usize {
    let limit = pool.len().div_ceil(2).min(50);
    let before = pool.len();
    let mut seen: HashSet<String> = pool.iter().cloned().collect();
    pool.extend(
        extra
            .into_iter()
            .filter(|id| seen.insert(id.clone()))
            .take(limit),
    );
    pool.len() - before
}

fn shuffle_tracks(tracks: &mut [String]) -> Result<(), String> {
    for i in (1..tracks.len()).rev() {
        let j = random_index(i + 1)?;
        tracks.swap(i, j);
    }
    Ok(())
}

async fn similar_tracks(
    session: &Session,
    uri: &str,
    recent: Vec<String>,
) -> Result<Vec<String>, String> {
    if !matches!(
        SpotifyUri::from_uri(uri),
        Ok(SpotifyUri::Playlist { .. }) | Ok(SpotifyUri::Track { .. })
    ) {
        return Err("推薦來源必須是 Spotify 歌單或歌曲".into());
    }
    let request = AutoplayContextRequest {
        context_uri: Some(uri.to_string()),
        recent_track_uri: recent,
        ..Default::default()
    };
    let context = tokio::time::timeout(
        Duration::from_secs(5),
        session.spclient().get_autoplay_context(&request),
    )
    .await
    .map_err(|_| "Spotify 推薦請求逾時".to_string())?
    .map_err(|e| e.to_string())?;
    let mut tracks = Vec::new();
    let mut seen = HashSet::new();
    for page in context.pages {
        for track in page.tracks {
            if let Some(uri) = track.uri {
                if uri.starts_with("spotify:track:") && seen.insert(uri.clone()) {
                    tracks.push(uri);
                }
            }
        }
        if tracks.is_empty() {
            if let Some(url) = page.page_url {
                let bytes = tokio::time::timeout(
                    Duration::from_secs(3),
                    session.spclient().get_next_page(&url),
                )
                .await
                .map_err(|_| "Spotify 推薦頁面逾時".to_string())?
                .map_err(|e| e.to_string())?;
                let value: Value = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
                if let Some(items) = value["tracks"].as_array() {
                    for track in items {
                        if let Some(uri) = track["uri"].as_str() {
                            if uri.starts_with("spotify:track:") && seen.insert(uri.to_string()) {
                                tracks.push(uri.to_string());
                            }
                        }
                    }
                }
            }
        }
        if tracks.len() >= 50 {
            break;
        }
    }
    tracks.truncate(50);
    if tracks.is_empty() {
        return Err("Spotify 沒有傳回推薦歌曲".into());
    }
    Ok(tracks)
}

fn random_index(length: usize) -> Result<usize, String> {
    let mut bytes = [0u8; 8];
    std::fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut bytes))
        .map_err(|e| e.to_string())?;
    Ok((u64::from_ne_bytes(bytes) % length as u64) as usize)
}

const DEFAULT_CHARTS: [&str; 3] = [
    "spotify:playlist:37i9dQZF1DWWqC43bGTcPc",
    "spotify:playlist:37i9dQZEVXbMDoHDwVN2tF",
    "spotify:playlist:37i9dQZEVXbKXQ4mDTEBXq",
];

fn top_fifty_tracks(root: &SelectedListContent) -> Vec<String> {
    root.contents
        .as_ref()
        .into_iter()
        .flat_map(|c| c.items.iter())
        .take(50)
        .filter_map(|item| match SpotifyUri::from_uri(item.uri()) {
            Ok(SpotifyUri::Track { .. }) => Some(item.uri().to_string()),
            _ => None,
        })
        .collect()
}

async fn chart_pool(session: &Session, data: &Value) -> Result<(Vec<String>, Vec<Value>), String> {
    let uris: Vec<String> = match data.get("chart_uris") {
        None => DEFAULT_CHARTS.iter().map(|s| s.to_string()).collect(),
        Some(Value::Array(items)) if items.len() == 3 => items
            .iter()
            .map(|s| {
                s.as_str()
                    .map(str::to_string)
                    .ok_or("invalid chart URI".to_string())
            })
            .collect::<Result<_, _>>()?,
        _ => return Err("請提供三份榜單".into()),
    };
    let mut pool = Vec::new();
    let mut seen = HashSet::new();
    let mut sources = Vec::new();
    for uri in uris {
        let SpotifyUri::Playlist { id, .. } =
            SpotifyUri::from_uri(&uri).map_err(|e| e.to_string())?
        else {
            return Err("榜單必須是 Spotify 歌單".into());
        };
        let bytes = session
            .spclient()
            .get_playlist(&id)
            .await
            .map_err(|e| e.to_string())?;
        let root = SelectedListContent::parse_from_bytes(&bytes).map_err(|e| e.to_string())?;
        let tracks = top_fifty_tracks(&root);
        if tracks.is_empty() {
            return Err("其中一份榜單無法取得前 50 首；不會改用其他曲庫".into());
        }
        let name = root
            .attributes
            .as_ref()
            .and_then(|a| a.name.as_deref())
            .unwrap_or("");
        sources.push(json!({"name":name,"id":uri,"count":tracks.len()}));
        for track in tracks {
            if seen.insert(track.clone()) {
                pool.push(track);
            }
        }
    }
    Ok((pool, sources))
}

const BOOST_CONFIG: &str = "/data/mipod/spotify/boost.json";

async fn playlist_track_uris(session: &Session, uri: &str) -> Result<Vec<String>, String> {
    let SpotifyUri::Playlist { id, .. } = SpotifyUri::from_uri(uri).map_err(|e| e.to_string())? else {
        return Err("not a playlist".into());
    };
    let bytes = session.spclient().get_playlist(&id).await.map_err(|e| e.to_string())?;
    let root = SelectedListContent::parse_from_bytes(&bytes).map_err(|e| e.to_string())?;
    Ok(root
        .contents
        .as_ref()
        .into_iter()
        .flat_map(|c| c.items.iter())
        .filter_map(|item| match SpotifyUri::from_uri(item.uri()) {
            Ok(SpotifyUri::Track { .. }) => Some(item.uri().to_string()),
            _ => None,
        })
        .take(1200)
        .collect())
}

/// boost.json: [{"playlist": URI, "boost_playlist": URI, "every_min": 5, "every_max": 8}]
/// Tracks of `playlist` that also appear in `boost_playlist` are spread so one
/// lands every `every_min..=every_max` songs, cycling them when they run out.
async fn apply_boost(session: &Session, uri: &str, pool: &mut Vec<String>) -> Result<bool, String> {
    let Ok(bytes) = std::fs::read(BOOST_CONFIG) else { return Ok(false) };
    let config: Value = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
    let Some(rule) = config
        .as_array()
        .and_then(|rules| rules.iter().find(|r| r["playlist"].as_str() == Some(uri)))
    else {
        return Ok(false);
    };
    let boost = rule["boost_playlist"].as_str().ok_or("invalid boost playlist")?;
    let low = rule["every_min"].as_u64().unwrap_or(5).clamp(2, 50) as usize;
    let high = (rule["every_max"].as_u64().unwrap_or(8) as usize).clamp(low, 50);
    let marked: HashSet<String> = playlist_track_uris(session, boost).await?.into_iter().collect();
    let (mut boosted, others): (Vec<String>, Vec<String>) =
        pool.iter().cloned().partition(|t| marked.contains(t));
    if boosted.is_empty() || others.is_empty() {
        return Ok(false);
    }
    Ok(match interleave(others, &mut boosted, low, high, random_index) {
        Ok(order) => {
            *pool = order;
            true
        }
        Err(_) => false,
    })
}

fn interleave(
    others: Vec<String>,
    boosted: &mut Vec<String>,
    low: usize,
    high: usize,
    mut pick: impl FnMut(usize) -> Result<usize, String>,
) -> Result<Vec<String>, String> {
    let mut order = Vec::with_capacity(others.len() + others.len() / (low - 1) + boosted.len());
    let mut rest = others.into_iter().peekable();
    let mut cursor = boosted.len(); // forces a fresh shuffle before first use
    let mut cycles = 0;
    loop {
        let gap = low - 1 + pick(high - low + 1)?;
        for _ in 0..gap {
            match rest.next() {
                Some(track) => order.push(track),
                None => break,
            }
        }
        if rest.peek().is_none() {
            break;
        }
        if cursor == boosted.len() {
            for i in (1..boosted.len()).rev() {
                let j = pick(i + 1)?;
                boosted.swap(i, j);
            }
            cursor = 0;
            cycles += 1;
        }
        order.push(boosted[cursor].clone());
        cursor += 1;
        if order.len() >= 1500 {
            break;
        }
    }
    // Few non-boosted songs: still play every boosted one at least once.
    match cycles {
        0 => order.extend(boosted.iter().cloned()),
        1 => order.extend(boosted[cursor..].iter().cloned()),
        _ => {}
    }
    Ok(order)
}

fn ordered_loop_options(first: String) -> LoadRequestOptions {
    LoadRequestOptions {
        start_playing: true,
        playing_track: Some(PlayingTrack::Uri(first)),
        context_options: Some(LoadContextOptions::Options(Options {
            shuffle: false,
            repeat: true,
            repeat_track: false,
        })),
        ..Default::default()
    }
}

fn chart_loop_options(first: String) -> LoadRequestOptions {
    LoadRequestOptions {
        start_playing: true,
        playing_track: Some(PlayingTrack::Uri(first)),
        context_options: Some(LoadContextOptions::Options(Options {
            shuffle: true,
            repeat: true,
            repeat_track: false,
        })),
        ..Default::default()
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn interleave_spaces_boosted_tracks_and_keeps_every_other_track() {
        let others: Vec<String> = (0..200).map(|i| format!("o{i}")).collect();
        let mut boosted: Vec<String> = (0..7).map(|i| format!("g{i}")).collect();
        let mut seed = 7u64;
        let pick = |n: usize| {
            seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            Ok(((seed >> 33) % n as u64) as usize)
        };
        let order = super::interleave(others.clone(), &mut boosted, 5, 8, pick).unwrap();
        let kept: Vec<&String> = order.iter().filter(|t| t.starts_with('o')).collect();
        assert_eq!(kept.len(), 200);
        assert!(kept.iter().zip(&others).all(|(a, b)| *a == b));
        let positions: Vec<usize> = order.iter().enumerate().filter(|(_, t)| t.starts_with('g')).map(|(i, _)| i).collect();
        assert!(positions.len() >= 200 / 7);
        assert!((4..=7).contains(&positions[0]));
        for w in positions.windows(2) {
            assert!((5..=8).contains(&(w[1] - w[0])), "gap {}", w[1] - w[0]);
        }
    }

    #[test]
    fn interleave_with_few_others_still_plays_each_boosted_track() {
        let mut boosted: Vec<String> = (0..6).map(|i| format!("g{i}")).collect();
        let order = super::interleave(vec!["o0".into(), "o1".into(), "o2".into()], &mut boosted, 5, 8, |_| Ok(0)).unwrap();
        for g in 0..6 {
            assert!(order.contains(&format!("g{g}")));
        }
        assert_eq!(order.iter().filter(|t| t.starts_with('o')).count(), 3);
    }

    use super::*;
    #[test]
    fn output_handoff_requires_alarm_and_exact_valid_parent() {
        let value = json!({"request_id":"a".repeat(32),"source":"spotify", "parent":{"instance":"b".repeat(32),"ticket":7}});
        let data = json!({"alarm_session_id":"alarm-1","output_acquisition":value});
        assert!(output_context(&data).unwrap().is_some());
        assert!(!format!("{:?}", output_context(&data).unwrap()).contains(&"b".repeat(32)));
        assert!(output_context(&json!({})).unwrap().is_none());
        for mutation in 0..8 {
            let mut invalid = data.clone();
            match mutation {
                0 => {invalid.as_object_mut().unwrap().remove("alarm_session_id");},
                1 => invalid["output_acquisition"]["source"] = json!("alarm"),
                2 => invalid["output_acquisition"]["request_id"] = json!("bad"),
                3 => invalid["output_acquisition"]["parent"]["source"] = json!("spotify"),
                4 => invalid["output_acquisition"]["parent"]["extra"] = json!(true),
                5 => invalid["output_acquisition"]["extra"] = json!(true),
                6 => invalid["output_acquisition"]["parent"]["ticket"] = json!(-1),
                _ => invalid["output_acquisition"]["parent"]["ticket"] = json!(0),
            }
            assert!(output_context(&invalid).is_err());
        }
    }

    #[test]
    fn alarm_track_never_enters_random_continuation() {
        for uri in ["spotify:track:requested", "spotify:search:requested"] {
            assert!(requested_track_uses_random(&json!({}), uri));
            assert!(!requested_track_uses_random(&json!({"auto_random":false}), uri));
            for id in [json!("alarm-1"), Value::Null, json!(false)] {
                assert!(!requested_track_uses_random(&json!({"alarm_session_id":id}), uri));
            }
        }
        assert!(!requested_track_uses_random(&json!({}), "spotify:playlist:requested"));
    }
    #[test]
    fn cancelled_or_replaced_alarm_cannot_submit_delayed_playback() {
        let directory = std::env::temp_dir().join(format!("mipod-session-test-{}-{}", std::process::id(), unix_ms()));
        std::fs::create_dir(&directory).unwrap();
        let path = directory.join("session");
        let request = json!({"alarm_session_id":"alarm-1"});
        assert!(check_alarm_session_at(&request, &path).is_err());
        std::fs::write(&path, "alarm-1").unwrap();
        assert!(check_alarm_session_at(&request, &path).is_ok());
        std::fs::write(&path, "alarm-2").unwrap();
        assert!(check_alarm_session_at(&request, &path).is_err());
        std::fs::remove_file(&path).unwrap();
        assert!(check_alarm_session_at(&request, &path).is_err());
        assert!(check_alarm_session_at(&json!({}), &path).is_ok());
        for id in [json!(""), json!("../alarm"), json!(false), Value::Null] {
            assert!(check_alarm_session_at(&json!({"alarm_session_id":id}), &path).is_err());
        }
        std::fs::remove_dir(directory).unwrap();
    }
    #[test]
    fn local_activity_reserves_loading_and_never_clears_on_session_loss() {
        let track_id = SpotifyUri::from_uri("spotify:track:0000000000000000000000").unwrap();
        assert_eq!(local_activity_event(&PlayerEvent::Loading { play_request_id:1, track_id:track_id.clone(), position_ms:0 }), Some("active"));
        assert_eq!(local_activity_event(&PlayerEvent::Playing { play_request_id:1, track_id:track_id.clone(), position_ms:0 }), Some("active"));
        assert_eq!(local_activity_event(&PlayerEvent::SessionDisconnected { connection_id:String::new(), user_name:String::new() }), None);
        assert_eq!(local_activity_event(&PlayerEvent::Unavailable { play_request_id:1, track_id:track_id.clone() }), Some("unknown"));
        assert_eq!(local_activity_event(&PlayerEvent::Paused { play_request_id:1, track_id:track_id.clone(), position_ms:0 }), Some("inactive"));
        assert_eq!(local_activity_event(&PlayerEvent::Stopped { play_request_id:1, track_id }), Some("inactive"));
    }
    #[tokio::test]
    async fn local_playback_observation_does_not_require_login_or_infer_idle() {
        let conn: Connection = Arc::new(RwLock::new(None));
        let state = Arc::new(RwLock::new(json!({"local_activity":"inactive"})));
        for activity in ["inactive", "active", "unknown"] {
            state.write().await["local_activity"] = json!(activity);
            let reply = command(json!({"action":"playback_state"}),conn.clone(),state.clone()).await.unwrap();
            assert_eq!(reply, json!({"activity":activity}));
        }
        state.write().await.as_object_mut().unwrap().remove("local_activity");
        assert!(command(json!({"action":"playback_state"}),conn.clone(),state.clone()).await.unwrap()["activity"].is_null());
        assert!(command(json!({"action":"status"}),conn.clone(),state.clone()).await.is_err());
        assert!(command(json!({"action":"pause"}),conn,state).await.is_err());
    }
    #[test]
    fn native_queue_preserves_order_duplicates_and_provider() {
        let queued = || QueueTrack { uri: "spotify:track:duplicate".into(), provider: "queue".into() };
        let context = QueueTrack { uri: "spotify:track:context".into(), provider: "context".into() };
        let value = queue_snapshot("spotify:playlist:source".into(), Some(queued()), vec![queued(), context, queued()], vec![queued()]);
        assert_eq!(value["next"].as_array().unwrap().len(), 3);
        assert_eq!(value["next"][0], value["next"][2]);
        assert_eq!(value["next"][1]["provider"], "context");
        assert_eq!(value["previous"].as_array().unwrap().len(), 1);
        assert_eq!(value["scope"], "loaded_window");
        assert!(value["observed_at_ms"].as_u64().unwrap() > 0);
    }
    #[test]
    fn observed_empty_queue_is_distinct_from_unobserved() {
        let value = queue_snapshot(String::new(), None, vec![], vec![]);
        assert!(value.is_object());
        assert!(value["current"].is_null());
        assert_eq!(value["next"], json!([]));
    }
    #[test]
    fn recommendations_do_not_overwhelm_small_playlists_or_duplicate_tracks() {
        let mut pool = vec!["a".to_string(), "b".to_string()];
        assert_eq!(
            append_recommendations(
                &mut pool,
                vec!["a".into(), "c".into(), "c".into(), "d".into()]
            ),
            1
        );
        assert_eq!(pool, vec!["a", "b", "c"]);
    }
    #[test]
    fn recommendations_are_bounded_and_original_tracks_are_retained() {
        let mut pool: Vec<String> = (0..200).map(|i| i.to_string()).collect();
        let before = pool.clone();
        assert_eq!(
            append_recommendations(&mut pool, (200..300).map(|i| i.to_string()).collect()),
            50
        );
        assert_eq!(&pool[..200], before.as_slice());
    }
}
