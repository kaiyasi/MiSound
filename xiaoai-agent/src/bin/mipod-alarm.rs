//! Local alarm owner. Microphones remain owned by the native speech frontend.
#[path = "../../../deploy/ambient/alarm-gate.rs"]
mod ambient_gate;
use anyhow::{bail, ensure, Context, Result};
#[cfg(test)]
use chrono::Timelike;
use chrono::{Datelike, NaiveDate, TimeZone, Utc};
use chrono_tz::Asia::Taipei;
use rand::Rng;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    process::Command,
    sync::{watch, Mutex, Semaphore},
};
const MUSIC: &str = "http://127.0.0.1:12010/control";
const SESSION: &str = "/tmp/mipod-alarm-session";
const CLOCK: &str = "/tmp/mipod-alarm-clock-ready";
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Schedule {
    id: String,
    name: String,
    hour: u32,
    minute: u32,
    weekdays: Vec<u32>,
    date: Option<String>,
    enabled: bool,
    music_mode: String,
    music_query: String,
    playlist_uri: String,
    start_volume: u32,
    max_volume: u32,
    fade_seconds: u64,
    skip_dates: Vec<String>,
    not_before: i64,
}
impl Default for Schedule {
    fn default() -> Self {
        Self {
            id: String::new(),
            name: "固定鬧鐘".into(),
            hour: 7,
            minute: 0,
            weekdays: vec![1, 2, 3, 4, 5, 6, 7],
            date: None,
            enabled: true,
            music_mode: "auto".into(),
            music_query: "gentle instrumental music".into(),
            playlist_uri: String::new(),
            start_volume: 15,
            max_volume: 70,
            fade_seconds: 180,
            skip_dates: vec![],
            not_before: 0,
        }
    }
}
impl Schedule {
    fn validate(&mut self) -> Result<()> {
        ensure!(self.hour < 24 && self.minute < 60, "請輸入有效的時分");
        ensure!(
            !self.name.trim().is_empty() && self.name.chars().count() <= 40,
            "名稱需為 1 至 40 字"
        );
        ensure!(
            self.start_volume >= 1 && self.max_volume <= 85 && self.start_volume <= self.max_volume,
            "音量範圍為 1 至 85，起始音量不得高於上限"
        );
        ensure!(
            (30..=900).contains(&self.fade_seconds),
            "漸升時間需為 30 至 900 秒"
        );
        self.weekdays.sort_unstable();
        self.weekdays.dedup();
        ensure!(
            self.weekdays.iter().all(|d| (1..=7).contains(d)),
            "星期需為 1 至 7"
        );
        if let Some(d) = &self.date {
            NaiveDate::parse_from_str(d, "%Y-%m-%d").context("單次日期格式錯誤")?;
        } else {
            ensure!(!self.weekdays.is_empty(), "請至少選擇一天");
        }
        ensure!(
            ["auto", "playlist"].contains(&self.music_mode.as_str()),
            "不支援的音樂模式"
        );
        ensure!(self.music_query.chars().count() <= 120, "音樂偏好過長");
        if self.music_mode == "playlist" {
            ensure!(
                valid_playlist(&self.playlist_uri),
                "請選擇有效的 Spotify 歌單"
            );
        }
        self.skip_dates
            .retain(|d| NaiveDate::parse_from_str(d, "%Y-%m-%d").is_ok());
        self.skip_dates.truncate(60);
        Ok(())
    }
    fn at_date(&self, date: NaiveDate) -> bool {
        self.enabled
            && !self.skip_dates.contains(&date.to_string())
            && match &self.date {
                Some(d) => d == &date.to_string(),
                None => self.weekdays.contains(&date.weekday().number_from_monday()),
            }
    }
    fn next(&self, now: i64) -> Option<i64> {
        let today = Utc
            .timestamp_opt(now, 0)
            .single()?
            .with_timezone(&Taipei)
            .date_naive();
        (0..370).find_map(|n| {
            let date = today + chrono::Duration::days(n);
            if !self.at_date(date) {
                return None;
            }
            let d = Taipei
                .with_ymd_and_hms(
                    date.year(),
                    date.month(),
                    date.day(),
                    self.hour,
                    self.minute,
                    0,
                )
                .single()?;
            (d.timestamp() > now).then_some(d.timestamp())
        })
    }
}
fn valid_playlist(s: &str) -> bool {
    s.strip_prefix("spotify:playlist:")
        .is_some_and(|id| id.len() == 22 && id.bytes().all(|c| c.is_ascii_alphanumeric()))
}
fn identifier() -> String {
    format!("{:032x}", rand::thread_rng().gen::<u128>())
}
fn volume_at(s: &Schedule, elapsed: u64) -> u32 {
    s.start_volume
        + ((s.max_volume - s.start_volume) as u64 * elapsed.min(s.fade_seconds) / s.fade_seconds)
            as u32
}
#[derive(Clone, Debug, Serialize, Deserialize)]
struct Active {
    id: String,
    occurrences: Vec<String>,
    schedule_ids: Vec<String>,
    profile: Schedule,
    started_at: i64,
    snooze_until: Option<i64>,
    preview_until: Option<i64>,
    #[serde(default = "default_preview_seconds")]
    preview_seconds: i64,
    original_volume: Option<u32>,
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct PendingAmbient {
    acquisition: ambient_gate::Acquisition,
    reservation: Option<ambient_gate::Reservation>,
    #[serde(default,skip_serializing_if="Option::is_none")]
    spotify_context: Option<ambient_gate::Acquisition>,
    original_volume: Option<u32>,
}
#[derive(Clone, Default, Serialize, Deserialize)]
#[serde(default)]
struct Saved {
    schedules: Vec<Schedule>,
    active: Option<Active>,
    handled: Vec<String>,
    last_ack: i64,
    pending_restore_volume: Option<u32>,
    history: Vec<Value>,
    ambient_pending: Option<PendingAmbient>,
}
struct Engine {
    saved: Saved,
    path: PathBuf,
    generation: u64,
    phase: String,
    volume: Option<u32>,
    error: Option<String>,
    clock_ready: bool,
    prepared: HashMap<String, Vec<String>>,
}
impl Engine {
    fn load(path: PathBuf) -> Result<Self> {
        let saved:Saved = if path.exists() {
            serde_json::from_slice(&std::fs::read(&path)?)
                .context("鬧鐘狀態損壞，未以空白設定覆蓋")?
        } else {
            Saved::default()
        };
        if let Some(pending)=&saved.ambient_pending {
            ensure!(pending.acquisition.valid_for(ambient_gate::Source::Alarm) && pending.reservation.as_ref().is_none_or(|r|r.valid_for(ambient_gate::Source::Alarm))
                && pending.spotify_context.as_ref().is_none_or(|context|pending.reservation.as_ref().is_some_and(|parent|context.delegated_from(parent)))
                && pending.original_volume.is_none_or(|v|v<=100),"無效的來源使用權復原紀錄");
        }
        Ok(Self {
            saved,
            path,
            generation: 1,
            phase: "idle".into(),
            volume: None,
            error: None,
            clock_ready: Path::new(CLOCK).exists(),
            prepared: HashMap::new(),
        })
    }
    fn save(&mut self) -> Result<()> {
        self.saved.handled = self
            .saved
            .handled
            .iter()
            .rev()
            .take(512)
            .cloned()
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
            .collect();
        if self.saved.history.len() > 100 {
            self.saved.history.drain(..self.saved.history.len() - 100);
        }
        if let Some(p) = self.path.parent() {
            std::fs::create_dir_all(p)?;
        }
        let tmp = self.path.with_extension("tmp");
        std::fs::write(&tmp, serde_json::to_vec(&self.saved)?)?;
        std::fs::OpenOptions::new()
            .read(true)
            .open(&tmp)?
            .sync_all()?;
        std::fs::rename(tmp, &self.path)?;
        if let Some(parent)=self.path.parent(){std::fs::File::open(parent)?.sync_all()?;}
        Ok(())
    }
    /// Persist the load context before sending it to the Spotify control server.
    /// A supervisor derives its own per-output attempt and journals that attempt.
    fn music_request(&mut self, alarm_id:&str, mut request:Value)->Result<Value> {
        ensure!(self.saved.active.as_ref().is_some_and(|a|a.id==alarm_id && a.snooze_until.is_none()),"鬧鐘已停止");
        request["alarm_session_id"]=json!(alarm_id);
        if let Some(pending)=self.saved.ambient_pending.as_mut() {
            let parent=pending.reservation.as_ref().context("來源使用權尚未核發")?;
            if pending.spotify_context.is_none() {
                pending.spotify_context=Some(parent.spotify_acquisition().map_err(anyhow::Error::msg)?);
            }
            let context=pending.spotify_context.as_ref().unwrap();
            ensure!(context.delegated_from(parent),"Spotify 使用權不屬於目前鬧鐘");
            request["output_acquisition"]=serde_json::to_value(context)?;
            self.save()?;
        }
        Ok(request)
    }
    fn persist_ambient_release(&mut self,reservation:&ambient_gate::Reservation)->Result<()> {
        let pending=self.saved.ambient_pending.as_mut().context("缺少來源使用權復原紀錄")?;
        pending.reservation=Some(reservation.clone());
        self.save()
    }
    fn clear_ambient_release(&mut self)->Result<()> {
        let pending=self.saved.ambient_pending.take().context("缺少來源使用權復原紀錄")?;
        if let Err(error)=self.save(){
            self.saved.ambient_pending=Some(pending);
            return Err(error);
        }
        Ok(())
    }
    fn mark(&mut self, event: &str, detail: &str) {
        self.saved
            .history
            .push(json!({"at":Utc::now().timestamp(),"event":event,"detail":detail}));
    }
    fn changed(&mut self) -> Result<()> {
        self.generation = self.generation.wrapping_add(1);
        let marker = self
            .saved
            .active
            .as_ref()
            .filter(|a| a.snooze_until.is_none())
            .map(|a| a.id.as_str())
            .unwrap_or("");
        std::fs::write(SESSION, marker)?;
        self.save()
    }
    fn snapshot(&self) -> Value {
        let now = Utc::now().timestamp();
        let schedules: Vec<Value> = self
            .saved
            .schedules
            .iter()
            .map(|s| {
                let mut v = serde_json::to_value(s).unwrap();
                v["next_at"] = json!(s.next(now));
                v
            })
            .collect();
        json!({"ok":true,"clock_ready":self.clock_ready,"system_time":now,"schedules":schedules,"active":self.saved.active,"phase":self.phase,"current_volume":self.volume,"restore_pending":self.saved.pending_restore_volume,"error":self.error,"history":self.saved.history.iter().rev().take(20).collect::<Vec<_>>(),"next_at":self.saved.schedules.iter().filter_map(|s|s.next(now)).min()})
    }
    fn due(&mut self, now: i64) -> Result<bool> {
        if !self.clock_ready {
            return Ok(false);
        }
        if let Some(a) = &mut self.saved.active {
            if a.preview_until.is_some_and(|t| now >= t) {
                self.finish(now, "試響結束")?;
                return Ok(true);
            }
            if a.snooze_until.is_some_and(|t| now >= t) {
                a.snooze_until = None;
                a.started_at = now;
                self.changed()?;
                return Ok(true);
            }
        }
        let date = Utc
            .timestamp_opt(now, 0)
            .single()
            .unwrap()
            .with_timezone(&Taipei)
            .date_naive();
        let mut hits = Vec::new();
        for s in &self.saved.schedules {
            if !s.at_date(date) {
                continue;
            }
            let at = Taipei
                .with_ymd_and_hms(date.year(), date.month(), date.day(), s.hour, s.minute, 0)
                .single()
                .unwrap()
                .timestamp();
            let key = format!("{}:{}:{:02}{:02}", s.id, date, s.hour, s.minute);
            if at >= s.not_before
                && now >= at
                && now - at <= 600
                && !self.saved.handled.contains(&key)
            {
                hits.push((s.clone(), key));
            }
        }
        if hits.is_empty() {
            return Ok(false);
        }
        let was_idle = self.saved.active.is_none()
            || self
                .saved
                .active
                .as_ref()
                .is_some_and(|a| a.snooze_until.is_some());
        for (s, key) in hits {
            self.saved.handled.push(key.clone());
            if let Some(a) = &mut self.saved.active {
                if a.snooze_until.is_some() {
                    a.snooze_until = None;
                    a.started_at = now;
                }
                if !a.schedule_ids.contains(&s.id) {
                    a.schedule_ids.push(s.id.clone());
                    a.occurrences.push(key);
                }
            } else {
                self.saved.active = Some(Active {
                    id: identifier(),
                    occurrences: vec![key],
                    schedule_ids: vec![s.id.clone()],
                    profile: s,
                    started_at: now,
                    snooze_until: None,
                    preview_until: None,
                    preview_seconds: 10,
                    original_volume: None,
                });
            }
        }
        self.mark("ringing", "固定鬧鐘到點");
        if was_idle {
            self.changed()?;
        } else {
            self.save()?;
        }
        Ok(was_idle)
    }
    fn finish(&mut self, now: i64, detail: &str) -> Result<()> {
        if let Some(active) = self.saved.active.take() {
            self.saved.pending_restore_volume = active.original_volume.or(self.saved.pending_restore_volume);
            self.saved.last_ack = now;
            self.phase = "stopping".into();
            self.mark("acknowledged", detail);
            self.changed()?;
        }
        Ok(())
    }
    fn resolve(&self, p: &Value) -> Result<usize> {
        let id = p["id"].as_str();
        let hour = p["hour"].as_u64();
        let minute = p["minute"].as_u64().unwrap_or(0);
        let name = p["name"].as_str();
        let matches: Vec<_> = self
            .saved
            .schedules
            .iter()
            .enumerate()
            .filter(|(_, s)| {
                if let Some(id) = id {
                    s.id == id
                } else {
                    (hour.is_some() || name.is_some())
                        && hour.is_none_or(|h| s.hour as u64 == h && s.minute as u64 == minute)
                        && name.is_none_or(|n| s.name == n)
                }
            })
            .map(|(i, _)| i)
            .collect();
        ensure!(
            matches.len() == 1,
            if matches.is_empty() {
                "找不到指定鬧鐘，請確認名稱與時段"
            } else {
                "同時有多筆鬧鐘，請加上名稱或在 HA 選擇"
            }
        );
        Ok(matches[0])
    }
    fn command(&mut self, p: &Value) -> Result<(Value, bool)> {
        let now = Utc::now().timestamp();
        let action = p["action"].as_str().unwrap_or("");
        let generation = self.generation;
        match action {
            "list" => {}
            "upsert" => {
                let mut s: Schedule =
                    serde_json::from_value(p["schedule"].clone()).context("鬧鐘欄位格式錯誤")?;
                s.validate()?;
                if s.id.is_empty() {
                    if let Some(existing) = self.saved.schedules.iter().find(|x| {
                        x.name == s.name
                            && x.hour == s.hour
                            && x.minute == s.minute
                            && x.weekdays == s.weekdays
                            && x.date == s.date
                    }) {
                        return Ok((
                            json!({"ok":true,"id":existing.id,"text":"相同時段與名稱的鬧鐘已存在，沒有重複新增。"}),
                            false,
                        ));
                    }
                    ensure!(self.saved.schedules.len() < 32, "最多可設定 32 筆鬧鐘");
                    s.id = identifier();
                }
                ensure!(
                    s.id.len() <= 64
                        && s.id
                            .bytes()
                            .all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_'),
                    "無效的鬧鐘 ID"
                );
                let id = s.id.clone();
                if let Some(date) = &s.date {
                    let date = NaiveDate::parse_from_str(date, "%Y-%m-%d")?;
                    let at = Taipei
                        .with_ymd_and_hms(
                            date.year(),
                            date.month(),
                            date.day(),
                            s.hour,
                            s.minute,
                            0,
                        )
                        .single()
                        .context("日期無效")?
                        .timestamp();
                    ensure!(at > now, "指定的單次鬧鐘時間已過，請選擇未來時間");
                }
                s.not_before = self
                    .saved
                    .schedules
                    .iter()
                    .find(|x| x.id == id)
                    .filter(|old| {
                        old.hour == s.hour
                            && old.minute == s.minute
                            && old.weekdays == s.weekdays
                            && old.date == s.date
                    })
                    .map(|old| old.not_before)
                    .unwrap_or(now);
                if let Some(old) = self.saved.schedules.iter_mut().find(|x| x.id == id) {
                    *old = s;
                } else {
                    self.saved.schedules.push(s);
                }
                let disabled = self
                    .saved
                    .schedules
                    .iter()
                    .find(|x| x.id == id)
                    .is_some_and(|s| !s.enabled);
                if disabled {
                    if let Some(a) = &mut self.saved.active {
                        if a.schedule_ids.contains(&id) {
                            a.schedule_ids.retain(|x| x != &id);
                            if a.schedule_ids.is_empty() {
                                self.finish(now, "停用指定鬧鐘並停止本次響鈴")?;
                            }
                        }
                    }
                }
                self.prepared.remove(&id);
                self.mark("saved", "儲存鬧鐘排程");
                self.save()?;
                return Ok((
                    json!({"ok":true,"id":id,"stopped":self.saved.active.is_none()&&self.generation!=generation,"text":"鬧鐘已儲存，可以在小愛鬧鐘頁面查看。"}),
                    self.generation != generation,
                ));
            }
            "ack" | "close" => {
                let targeted = p["id"].as_str().is_some_and(|s| !s.is_empty())
                    || p["hour"].is_u64()
                    || p["name"].as_str().is_some_and(|s| !s.is_empty());
                if action == "close" && targeted {
                    let i = self.resolve(p)?;
                    let id = self.saved.schedules[i].id.clone();
                    return self.command(&json!({"action":"disable","id":id}));
                }
                if self.saved.active.is_some() {
                    self.finish(now, "停止本次響鈴，保留固定排程")?;
                } else {
                    return Ok((
                        json!({"ok":true,"text":"目前沒有正在響的鬧鐘，固定排程保持不變。若要停用排程，請指定時間或名稱。"}),
                        false,
                    ));
                }
            }
            "enable" | "disable" | "delete" | "skip" => {
                let i = self.resolve(p)?;
                let id = self.saved.schedules[i].id.clone();
                match action {
                    "enable" => self.saved.schedules[i].enabled = true,
                    "disable" => self.saved.schedules[i].enabled = false,
                    "delete" => {
                        self.saved.schedules.remove(i);
                    }
                    _ => {
                        let date = p["date"].as_str().map(str::to_string).unwrap_or_else(|| {
                            Utc::now().with_timezone(&Taipei).date_naive().to_string()
                        });
                        NaiveDate::parse_from_str(&date, "%Y-%m-%d").context("日期格式錯誤")?;
                        if !self.saved.schedules[i].skip_dates.contains(&date) {
                            self.saved.schedules[i].skip_dates.push(date);
                        }
                    }
                }
                let today = Utc::now().with_timezone(&Taipei).date_naive().to_string();
                let affects_today =
                    action != "skip" || p["date"].as_str().is_none_or(|d| d == today);
                if action != "enable" && affects_today {
                    if let Some(a) = &mut self.saved.active {
                        if a.schedule_ids.contains(&id) {
                            a.schedule_ids.retain(|x| x != &id);
                            if a.schedule_ids.is_empty() {
                                self.finish(now, "停止指定鬧鐘")?;
                            }
                        }
                    }
                }
                self.mark(action, "變更指定鬧鐘");
                self.save()?;
            }
            "snooze" => {
                let seconds = p["seconds"].as_i64().unwrap_or(300);
                ensure!((60..=1800).contains(&seconds), "稍後提醒需為 1 至 30 分鐘");
                let a = self.saved.active.as_mut().context("目前沒有正在響的鬧鐘")?;
                a.snooze_until = Some(now + seconds);
                self.phase = "snoozed".into();
                self.changed()?;
            }
            "test" => {
                ensure!(
                    self.saved.active.is_none(),
                    "目前鬧鐘正在響，請先停止本次響鈴"
                );
                let mut s: Schedule = if p["schedule"].is_object() {
                    serde_json::from_value(p["schedule"].clone())?
                } else {
                    Schedule::default()
                };
                s.validate()?;
                s.max_volume = s.start_volume.min(30);
                s.start_volume = s.max_volume;
                s.fade_seconds = 30;
                self.saved.active = Some(Active {
                    id: identifier(),
                    occurrences: vec![],
                    schedule_ids: vec![],
                    profile: s,
                    started_at: now,
                    snooze_until: None,
                    preview_until: Some(now + 45),
                    preview_seconds: p["seconds"].as_i64().unwrap_or(10).clamp(5,60),
                    original_volume: None,
                });
                self.mark("test", "短暫試響，不建立排程");
                self.changed()?;
            }
            _ => bail!("不支援的鬧鐘操作"),
        }
        let text = match action {
            "ack" | "close" => "好，這次鬧鐘停止了，之後的固定鬧鐘照常。",
            "snooze" => "好，稍後會再叫你。",
            "enable" => "已啟用指定鬧鐘。",
            "disable" => "已停用指定固定鬧鐘。",
            "delete" => "已刪除指定鬧鐘。",
            "skip" => "已跳過指定日期，其他日期照常。",
            "test" => "開始短暫試響，十秒後自動停止。",
            _ => "",
        };
        let mut v = self.snapshot();
        v["text"] = json!(text);
        v["stopped"] = json!(self.saved.active.is_none() && self.generation != generation);
        Ok((v, self.generation != generation))
    }
}
async fn ubus(service: &str, method: &str, data: Value) -> Result<Value> {
    let out = tokio::time::timeout(
        Duration::from_secs(10),
        Command::new("ubus")
            .args(["-t", "8", "call", service, method, &data.to_string()])
            .kill_on_drop(true)
            .output(),
    )
    .await??;
    ensure!(out.status.success(), "原生服務失敗");
    let mut d: Value = serde_json::from_slice(&out.stdout)?;
    ensure!(d["code"].as_i64().unwrap_or(0) == 0, "原生服務回報失敗");
    if let Some(s) = d["info"].as_str() {
        d["info"] = serde_json::from_str(s).unwrap_or(Value::Null);
    }
    Ok(d)
}
async fn spotify(c: &reqwest::Client, p: Value) -> Result<Value> {
    let d: Value = c
        .post(MUSIC)
        .json(&p)
        .timeout(Duration::from_secs(20))
        .send()
        .await?
        .error_for_status()?
        .json()
        .await?;
    ensure!(
        d.get("error").is_none_or(Value::is_null),
        "Spotify 操作失敗"
    );
    Ok(d)
}
async fn fallback(start: bool) -> Result<()> {
    let out = Command::new("/data/mipod/alarm/mipod-alarm-fallback")
        .arg(if start { "start" } else { "stop" })
        .kill_on_drop(true)
        .output()
        .await?;
    ensure!(out.status.success(), "備援音效無法啟動");
    Ok(())
}
async fn set_volume(v: u32) -> Result<()> {
    ubus(
        "mediaplayer",
        "player_set_volume",
        json!({"volume":v,"tts_silence":true}),
    )
    .await?;
    Ok(())
}
async fn native_volume() -> Result<u32> {
    let data = ubus("mediaplayer", "player_get_play_status", json!({})).await?;
    data["info"]["volume"].as_u64().filter(|v| *v <= 100).map(|v|v as u32)
        .context("無法讀取原生音量百分比")
}
async fn restore_volume(volume: u32) -> Result<()> {
    for _ in 0..3 {
        let result = tokio::time::timeout(Duration::from_secs(4), async {
            set_volume(volume).await?;
            ensure!(native_volume().await? == volume, "音量還原尚未確認");
            Ok::<_, anyhow::Error>(())
        }).await;
        if matches!(result, Ok(Ok(()))) { return Ok(()); }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    bail!("尚未確認還原至原本音量 {}%，將繼續重試", volume)
}
async fn finish_restore(engine: &Arc<Mutex<Engine>>, original: Option<u32>) {
    let Some(volume) = original else { return; };
    let result = restore_volume(volume).await;
    let mut e = engine.lock().await;
    match result {
        Ok(()) => {
            if e.saved.pending_restore_volume == Some(volume) {
                e.saved.pending_restore_volume = None;
                e.error = None;
                let _ = e.save();
            }
        }
        Err(err) => {
            if e.saved.pending_restore_volume != Some(volume) {
                e.saved.pending_restore_volume = Some(volume);
                let _ = e.save();
            }
            e.phase = "restoring_volume".into();
            e.error = Some(err.to_string());
        }
    }
}
async fn stop_audio(c: &reqwest::Client, original: Option<u32>, engine: &Arc<Mutex<Engine>>) {
    let _ = tokio::time::timeout(Duration::from_secs(2), fallback(false)).await;
    let _ = tokio::time::timeout(Duration::from_secs(2), spotify(c,json!({"action":"pause"}))).await;
    finish_restore(engine, original).await;
}
const AMBIENT_SOCKET: &str = "/tmp/mipod-ambient/control.sock";
fn fallback_is_stopped(value: &Value) -> bool {
    let Some(services)=value.as_object() else {return false;};
    if services.is_empty(){return true;}
    if services.len()!=1{return false;}
    let Some(instances)=value["mipod-alarm-fallback"]["instances"].as_object() else {return false;};
    instances.values().all(|instance|instance["running"].as_bool()==Some(false))
}
async fn finish_alarm_output(c:&reqwest::Client,original:Option<u32>,engine:&Arc<Mutex<Engine>>,reservation:Option<ambient_gate::Reservation>) {
    let Some(reservation)=reservation else {stop_audio(c,original,engine).await;return;};
    // Keep the reservation through cancellation, snooze and failed shutdown.
    // Never infer silence from successful delivery of a pause/stop request.
    loop {
        // Seal new child grants before requesting pause. A child whose reply
        // was lost can recover its ticket, fail check, stop and release it.
        // Release below still requires confirmed stopped outputs and refuses
        // while a delegated child remains held.
        let _=reservation.close_spotify_delegation(Path::new(AMBIENT_SOCKET)).await;
        stop_audio(c,original,engine).await;
        let fallback_stopped=ubus("service","list",json!({"name":"mipod-alarm-fallback"})).await
            .is_ok_and(|value|fallback_is_stopped(&value));
        let spotify_stopped=spotify(c,json!({"action":"playback_state"})).await
            .is_ok_and(|value|value["activity"]=="inactive");
        if fallback_stopped && spotify_stopped {
            let context={engine.lock().await.saved.ambient_pending.as_ref().and_then(|pending|pending.spotify_context.clone())};
            if let Some(context)=context {
                // The session file may already be gone on cancellation/restart.
                // Cleanup is bound to the persisted exact context instead, and
                // cannot stop a replacement alarm's playback.
                let cleared=spotify(c,json!({"action":"finish_alarm_output","alarm_session_id":"cleanup","output_acquisition":context})).await
                    .is_ok_and(|value|value["accepted"]==true);
                if !cleared {tokio::time::sleep(Duration::from_secs(2)).await;continue;}
            }
            // Persist the ticket before release. If release succeeds and the
            // process dies before clearing the journal, restart can repeat it.
            let durable={
                let mut e=engine.lock().await;
                e.persist_ambient_release(&reservation).is_ok()
            };
            if !durable {tokio::time::sleep(Duration::from_secs(2)).await;continue;}
            if reservation.release(Path::new(AMBIENT_SOCKET)).await.is_ok(){
                let mut e=engine.lock().await;
                if e.clear_ambient_release().is_ok(){return;}
            }
        }
        {
            let mut e=engine.lock().await;
            e.phase="waiting_output_stop".into();
            e.error=Some("等待音訊停止及來源使用權交還確認".into());
        }
        tokio::time::sleep(Duration::from_secs(2)).await;
    }
}
async fn search_candidates(c: &reqwest::Client, p: &Schedule) -> Result<Vec<String>> {
    let result=spotify(c,json!({"action":"search","query":if p.music_query.trim().is_empty(){"gentle instrumental music"}else{&p.music_query}})).await?;
    let items = result.as_array().context("Spotify 沒有傳回候選歌曲")?;
    let ids: Vec<_> = items
        .iter()
        .filter_map(|v| v["id"].as_str().map(str::to_string))
        .collect();
    ensure!(!ids.is_empty(), "Spotify 找不到符合偏好的音樂");
    Ok(ids)
}
async fn prepare_music(engine: Arc<Mutex<Engine>>) {
    let client = reqwest::Client::new();
    let mut timer = tokio::time::interval(Duration::from_secs(30));
    loop {
        timer.tick().await;
        let now = Utc::now().timestamp();
        let pending = {
            let e = engine.lock().await;
            if !e.clock_ready {
                Vec::new()
            } else {
                e.saved
                    .schedules
                    .iter()
                    .filter(|s| {
                        s.music_mode == "auto"
                            && !e.prepared.contains_key(&s.id)
                            && s.next(now).is_some_and(|t| t - now <= 300)
                    })
                    .cloned()
                    .collect::<Vec<_>>()
            }
        };
        for s in pending {
            if let Ok(ids) = search_candidates(&client, &s).await {
                let mut e = engine.lock().await;
                if e.saved
                    .schedules
                    .iter()
                    .any(|current| current.id == s.id && current.music_query == s.music_query)
                {
                    e.prepared.insert(s.id.clone(), ids);
                }
            }
        }
    }
}

async fn start_music(c: &reqwest::Client, a: &Active, engine: &Arc<Mutex<Engine>>) -> Result<()> {
    let p = &a.profile;
    let uri = if p.music_mode == "playlist" {
        p.playlist_uri.clone()
    } else {
        let cached = engine.lock().await.prepared.get(&p.id).cloned();
        let items = if let Some(items) = cached {
            items
        } else {
            search_candidates(c, p).await?
        };
        ensure!(!items.is_empty(), "Spotify 找不到符合偏好的音樂");
        let index = rand::thread_rng().gen_range(0..items.len());
        items[index].clone()
    };
    let request=engine.lock().await.music_request(&a.id,json!({"action":"play","song_id":uri}))?;
    spotify(c,request).await?;
    for _ in 0..20 {
        tokio::time::sleep(Duration::from_millis(500)).await;
        ensure!(
            std::fs::read_to_string(SESSION).unwrap_or_default() == a.id,
            "鬧鐘已停止"
        );
        let d = spotify(c, json!({"action":"status"})).await?;
        if d["playing"] == true
            && d["audio_output"]["age_ms"]
                .as_u64()
                .is_some_and(|x| x < 3000)
            && d["audio_output"]["peak"].as_u64().is_some_and(|x| x > 4)
        {
            return Ok(());
        }
    }
    bail!("Spotify 尚未輸出音樂")
}
async fn audio_worker(engine: Arc<Mutex<Engine>>, mut changes: watch::Receiver<u64>) {
    let client = reqwest::Client::new();
    'owner: loop {
        let pending=engine.lock().await.saved.ambient_pending.clone();
        if let Some(pending)=pending {
            {
                let mut e=engine.lock().await;
                if let Err(error)=e.save(){
                    e.phase="waiting_ambient_stop".into();e.error=Some(error.to_string());
                    drop(e);tokio::time::sleep(Duration::from_secs(2)).await;continue;
                }
            }
            let reservation=match pending.reservation {
                Some(reservation)=>reservation,
                None=>match pending.acquisition.acquire(Path::new(AMBIENT_SOCKET)).await {
                    Ok(reservation)=>{
                        let mut e=engine.lock().await;
                        if let Some(saved)=e.saved.ambient_pending.as_mut(){saved.reservation=Some(reservation.clone());}
                        // On persistence failure, retain the grant and clean up;
                        // a restart can still recover it using the saved request.
                        let _=e.save();
                        reservation
                    },
                    Err(error)=>{
                        let mut e=engine.lock().await;e.phase="waiting_ambient_stop".into();e.error=Some(error);
                        drop(e);tokio::time::sleep(Duration::from_secs(2)).await;continue;
                    }
                },
            };
            finish_alarm_output(&client,pending.original_volume,&engine,Some(reservation)).await;
            continue;
        }
        if !engine.lock().await.clock_ready {
            engine.lock().await.phase = "waiting_clock".into();
            if changes.changed().await.is_err() {
                return;
            }
            continue;
        }
        let active = engine.lock().await.saved.active.clone();
        if let Some(mut active) = active {
            if active.snooze_until.is_some() {
                stop_audio(&client, active.original_volume, &engine).await;
            } else {
                let acquisition=match ambient_gate::Acquisition::new(Path::new("/data/mipod/ambient/enabled")) {
                    Ok(value)=>value,
                    Err(error)=>{
                        let mut e=engine.lock().await;
                        e.phase="waiting_ambient_stop".into();e.error=Some(error);
                        drop(e);tokio::time::sleep(Duration::from_secs(2)).await;continue;
                    }
                };
                if let Some(request)=&acquisition {
                    let mut e=engine.lock().await;
                    e.saved.ambient_pending=Some(PendingAmbient{acquisition:request.clone(),reservation:None,spotify_context:None,original_volume:active.original_volume});
                    if let Err(error)=e.save(){
                        e.phase="waiting_ambient_stop".into();e.error=Some(error.to_string());
                        // No request was sent. Keep the record for recovery, but
                        // never ring until the grant has been recovered and closed.
                        drop(e);tokio::time::sleep(Duration::from_secs(2)).await;continue;
                    }
                }
                // Retain the same request through unknown results and cancellation.
                // Recover any grant before deciding whether to ring or clean up.
                let reservation=if let Some(acquisition)=acquisition {
                    loop {
                        match acquisition.acquire(Path::new(AMBIENT_SOCKET)).await {
                            Ok(reservation)=>break Some(reservation),
                            Err(error)=>{
                                let mut e=engine.lock().await;
                                e.phase="waiting_ambient_stop".into();e.error=Some(error);
                                drop(e);tokio::time::sleep(Duration::from_secs(2)).await;
                            }
                        }
                    }
                } else {None};
                if let Some(reservation)=&reservation {
                    let mut e=engine.lock().await;
                    if let Some(pending)=e.saved.ambient_pending.as_mut(){pending.reservation=Some(reservation.clone());}
                    if let Err(error)=e.save(){
                        e.phase="waiting_ambient_stop".into();e.error=Some(error.to_string());
                        drop(e);
                        finish_alarm_output(&client,active.original_volume,&engine,Some(reservation.clone())).await;
                        continue;
                    }
                }
                if engine.lock().await.saved.active.as_ref().is_none_or(|a|a.id!=active.id || a.snooze_until.is_some()) {
                    finish_alarm_output(&client,active.original_volume,&engine,reservation).await;
                    continue;
                }
                if active.original_volume.is_none() {
                    let mut v = None;
                    for _ in 0..3 {
                        if let Ok(value) = native_volume().await { v=Some(value); break; }
                        tokio::time::sleep(Duration::from_millis(150)).await;
                    }
                    active.original_volume = v;
                    let mut e = engine.lock().await;
                    if let Some(pending)=e.saved.ambient_pending.as_mut(){pending.original_volume=v;}
                    if let Some(a) = &mut e.saved.active {
                        if a.id == active.id {
                            a.original_volume = v;
                            let _ = e.save();
                        }
                    }
                }
                engine.lock().await.phase = "preparing".into();
                let ramp_enabled = active.original_volume.is_some();
                if ramp_enabled { let _ = set_volume(active.profile.start_volume).await; }
                // Begin a quiet local chime immediately; Spotify can still be buffering.
                let _ = fallback(true).await;
                let mut fallback_on = false;
                let load = start_music(&client, &active, &engine);
                tokio::pin!(load);
                let loaded = tokio::select! {r=&mut load=>r,_=changes.changed()=>{finish_alarm_output(&client,active.original_volume,&engine,reservation).await;continue;}};
                if loaded.is_err() {
                    fallback_on = true;
                } else {
                    let _ = fallback(false).await;
                }
                {
                    let mut e = engine.lock().await;
                    e.phase = if fallback_on { "fallback" } else { "ringing" }.into();
                    e.error = loaded.err().map(|e| e.to_string());
                    if let Some(a) = &mut e.saved.active {
                        if a.id == active.id && a.preview_until.is_some() {
                            a.preview_until = Some(Utc::now().timestamp() + a.preview_seconds);
                            let _ = e.save();
                        }
                    }
                }
                let clock = std::time::Instant::now();
                let mut paused_since: Option<std::time::Instant> = None;
                let mut last_reminder = std::time::Instant::now();
                let mut last_volume = ramp_enabled.then_some(active.profile.start_volume);
                let mut interval = tokio::time::interval(Duration::from_secs(5));
                loop {
                    tokio::select! {_ = changes.changed()=>break,_=interval.tick()=>{
                     if let Some(reservation)=&reservation {
                         if let Err(error)=reservation.check(Path::new(AMBIENT_SOCKET)).await {
                             engine.lock().await.error=Some(error);
                             break;
                         }
                     }
                     if !engine.lock().await.saved.active.as_ref().is_some_and(|a|a.id==active.id&&a.snooze_until.is_none()){break;}
                     if ramp_enabled {let volume=volume_at(&active.profile,clock.elapsed().as_secs());if last_volume!=Some(volume) && set_volume(volume).await.is_ok(){last_volume=Some(volume);}engine.lock().await.volume=last_volume;}
                     if !fallback_on{let status=spotify(&client,json!({"action":"status"})).await;
                      match status{Ok(d)=>{if d["paused"]==true{let since=paused_since.get_or_insert_with(std::time::Instant::now);if since.elapsed().as_secs()>60{let request={engine.lock().await.music_request(&active.id,json!({"action":"resume"}))};if let Ok(request)=request{let _=spotify(&client,request).await;}paused_since=None;}}else{paused_since=None;if d["playing"]!=true{let r=tokio::select!{r=start_music(&client,&active,&engine)=>r,_=changes.changed()=>{break;}};if r.is_err(){let _=fallback(true).await;fallback_on=true;engine.lock().await.phase="fallback".into();}}else if d["audio_output"]["age_ms"].as_u64().is_some_and(|age|age>10000){let _=spotify(&client,json!({"action":"pause"})).await;let _=fallback(true).await;fallback_on=true;engine.lock().await.phase="fallback".into();}}},Err(_)=>{let _=fallback(true).await;fallback_on=true;engine.lock().await.phase="fallback".into();}}
                     }
                     if last_reminder.elapsed().as_secs()>=180{let _=Command::new("/data/mipod/alarm/reminder.sh").kill_on_drop(true).output().await;last_reminder=std::time::Instant::now();}
                    }}
                }
                finish_alarm_output(&client, active.original_volume, &engine,reservation).await;
                continue 'owner;
            }
        } else {
            let pending = engine.lock().await.saved.pending_restore_volume;
            finish_restore(&engine, pending).await;
            let mut e = engine.lock().await;
            if e.saved.pending_restore_volume.is_none() { e.phase = "idle".into(); }
            e.volume = None;
        }
        let pending = engine.lock().await.saved.pending_restore_volume.is_some();
        tokio::select! {
            changed=changes.changed()=>{if changed.is_err(){return;}},
            _=tokio::time::sleep(Duration::from_secs(5)), if pending=>{},
        }
    }
}

fn default_preview_seconds() -> i64 { 10 }
fn physical_play_press(bytes: &[u8], word_size: usize) -> bool {
    let offset=word_size*2;
    if bytes.len()<offset+8 { return false; }
    let kind=u16::from_ne_bytes([bytes[offset],bytes[offset+1]]);
    let code=u16::from_ne_bytes([bytes[offset+2],bytes[offset+3]]);
    let value=i32::from_ne_bytes(bytes[offset+4..offset+8].try_into().unwrap());
    kind==1 && matches!(code,102|114|164) && value==1
}
async fn physical_buttons(engine: Arc<Mutex<Engine>>, tx: watch::Sender<u64>) {
    let (events,mut keys)=tokio::sync::mpsc::unbounded_channel();
    std::thread::spawn(move || {
        use std::io::Read;
        loop {
            let found=std::fs::read_dir("/sys/class/input").ok().and_then(|items|items.flatten().find_map(|item|{
                let name=item.file_name();let name=name.to_str()?;
                if !name.starts_with("event"){return None;}
                let device=std::fs::read_to_string(item.path().join("device/name")).ok()?;
                (device.trim()=="gpio_keypad").then(||format!("/dev/input/{name}"))
            }));
            if let Some(path)=found {
                if let Ok(mut file)=std::fs::File::open(path) {
                    let mut event=vec![0u8;std::mem::size_of::<usize>()*2+8];
                    while file.read_exact(&mut event).is_ok() {
                        if physical_play_press(&event,std::mem::size_of::<usize>()) && events.send(()).is_err(){return;}
                    }
                }
            }
            std::thread::sleep(Duration::from_secs(3));
        }
    });
    while keys.recv().await.is_some() {
        let mut e=engine.lock().await;
        if e.saved.active.is_some() {
            match e.finish(Utc::now().timestamp(),"實體播放／暫停鍵停止本次響鈴，保留排程") {
                Ok(())=>{tx.send_replace(e.generation);},
                Err(err)=>e.error=Some(err.to_string()),
            }
        }
    }
}
fn valid_clock(text: &str) -> bool {
    let b=text.as_bytes();
    b.len()==5 && b[2]==b':' && [b[0],b[1],b[3],b[4]].iter().all(u8::is_ascii_digit)
        && text[..2].parse::<u32>().is_ok_and(|h|h<24)
        && text[3..].parse::<u32>().is_ok_and(|m|m<60)
}
fn validate_nightmode(v: &Value) -> Result<()> {
    for key in ["enabled","dim_light","lower_volume"] {ensure!(v[key].is_boolean(), "睡眠開關格式不正確");}
    let start=v["start"].as_str().context("缺少開始時間")?;
    let stop=v["stop"].as_str().context("缺少結束時間")?;
    ensure!(valid_clock(start) && valid_clock(stop) && start!=stop, "請指定不同且有效的起訖時間");
    Ok(())
}
#[cfg(test)]
mod nightmode_tests {
    use super::*;
    #[test]
    fn validates_cross_midnight_schedule_without_commands() {
        let mut v=json!({"enabled":true,"dim_light":true,"lower_volume":true,"start":"23:00","stop":"08:25"});
        assert!(validate_nightmode(&v).is_ok());
        for bad in ["24:00","12:60","x;id","０２:00", "08:25"] {v["start"]=json!(bad);assert!(validate_nightmode(&v).is_err());}
        v["start"]=json!("02:00");v["enabled"]=json!("true");assert!(validate_nightmode(&v).is_err());
    }
}
async fn handle(
    mut stream: TcpStream,
    engine: Arc<Mutex<Engine>>,
    notify: watch::Sender<u64>,
) -> Result<()> {
    let mut buf = Vec::new();
    let mut block = [0u8; 2048];
    let end = loop {
        let n = stream.read(&mut block).await?;
        ensure!(n > 0, "empty request");
        buf.extend_from_slice(&block[..n]);
        ensure!(buf.len() <= 32768, "request too large");
        if let Some(i) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break i + 4;
        }
    };
    let head = std::str::from_utf8(&buf[..end])?;
    ensure!(
        head.starts_with("POST /alarms HTTP/1.1\r\n")
            && !head
                .lines()
                .any(|l| l.to_ascii_lowercase().starts_with("origin:")),
        "invalid request"
    );
    let len = head
        .lines()
        .find_map(|l| {
            let (k, v) = l.split_once(':')?;
            k.eq_ignore_ascii_case("content-length")
                .then(|| v.trim().parse::<usize>().ok())
                .flatten()
        })
        .context("content length required")?;
    ensure!(len > 0 && len <= 16384, "request too large");
    while buf.len() < end + len {
        let n = stream.read(&mut block).await?;
        ensure!(n > 0, "incomplete request");
        buf.extend_from_slice(&block[..n]);
    }
    let payload: Value = serde_json::from_slice(&buf[end..end + len])?;
    if let Some(now) = payload["clock_now"]
        .as_i64()
        .filter(|n| *n >= 1767225600 && *n <= i32::MAX as i64)
    {
        if (Utc::now().timestamp() - now).abs() > 3 {
            let _ = Command::new("date")
                .args(["-u", "-s", &format!("@{now}")])
                .output()
                .await?;
        }
        let mut e = engine.lock().await;
        let was_ready = e.clock_ready;
        e.clock_ready = true;
        let _ = std::fs::write(CLOCK, b"1");
        if !was_ready {
            e.generation = e.generation.wrapping_add(1);
            notify.send_replace(e.generation);
        }
    }
    let speaker_action=payload["action"].as_str().unwrap_or("");
    let special: Option<Value> = if matches!(speaker_action, "nightmode_status" | "nightmode_set" | "speak") {
        let result: Result<Value> = async {
            if speaker_action == "speak" {
                static SPEAKING: Semaphore = Semaphore::const_new(1);
                ensure!(engine.lock().await.saved.active.is_none(), "鬧鐘響鈴時無法插入朗讀");
                let text=payload["text"].as_str().filter(|s|!s.trim().is_empty() && s.chars().count()<=800).context("朗讀文字需為 1 至 800 字")?;
                let _speech_permit = SPEAKING.try_acquire().context("音響正在朗讀，請稍後再試")?;
                let output=tokio::time::timeout(Duration::from_secs(80),Command::new("/data/open-xiaoai/web-speak.sh").arg(text).kill_on_drop(true).output()).await;
                ensure!(output.context("朗讀逾時，請確認音響狀態")??.status.success(), "朗讀未完成，請確認音響服務");
                return Ok(json!({"ok":true,"spoken":true}));
            }
            if speaker_action == "nightmode_set" {
                validate_nightmode(&payload)?;
                ubus("nightmode","set",json!({"total":if payload["enabled"]==true{"night"}else{"normal"},"light":if payload["dim_light"]==true{"night"}else{"normal"},"volume":if payload["lower_volume"]==true{"night"}else{"normal"},"start":payload["start"],"stop":payload["stop"]})).await?;
            }
            let status=ubus("nightmode","status",json!({})).await?;
            let current=ubus("nightmode","current",json!({})).await?;
            let info=&status["info"];
            ensure!(info.is_object(), "無法讀取原生睡眠設定");
            Ok(json!({"ok":true,"enabled":info["total"]=="night","dim_light":info["light"]=="night","lower_volume":info["volume"]=="night","start":info["start"],"stop":info["stop"],"current":current,"sleep_mode":info["sleep_mode"],"timezone":"Asia/Taipei"}))
        }.await;
        Some(match result {Ok(v)=>v,Err(e)=>json!({"ok":false,"error":e.to_string()})})
    } else {None};

    let speaker=if speaker_action=="speaker_status"||speaker_action=="speaker_volume" {
        let result:Result<Value>=async {
            if speaker_action=="speaker_volume" {
                ensure!(engine.lock().await.saved.active.is_none(),"鬧鐘響鈴期間請先停止本次響鈴再設定音量");
                let volume=payload["volume"].as_u64().filter(|v|*v<=100).context("音量需為 0 至 100%")?;
                restore_volume(volume as u32).await?;
            }
            let percent=native_volume().await?;
            let guard=std::fs::read_to_string("/tmp/mipod-wifi-guard.status").unwrap_or_default();
            let fields:serde_json::Map<String,Value>=guard.lines().filter_map(|line|line.split_once('=').map(|(k,v)|(k.to_string(),json!(v)))).collect();
            Ok(json!({"ok":true,"native_volume_percent":percent,"unit":"percent","wifi_guard":fields,"alarm_active":engine.lock().await.saved.active.is_some()}))
        }.await;
        Some(match result{Ok(v)=>v,Err(e)=>json!({"ok":false,"error":e.to_string()})})
    }else{None};
    let result = if let Some(special)=special { special } else if let Some(speaker)=speaker { speaker } else {
        let mut e = engine.lock().await;
        match e.command(&payload) {
            Ok((v, changed)) => {
                if changed {
                    notify.send_replace(e.generation);
                }
                v
            }
            Err(err) => json!({"ok":false,"error":err.to_string(),"text":err.to_string()}),
        }
    };
    let body = serde_json::to_vec(&result)?;
    stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nCache-Control: no-store\r\nConnection: close\r\nContent-Length: {}\r\n\r\n",body.len()).as_bytes()).await?;
    stream.write_all(&body).await?;
    Ok(())
}
#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let path = std::env::args()
        .nth(1)
        .map(PathBuf::from)
        .unwrap_or_else(|| "/data/mipod/alarm/state.json".into());
    let mut state = Engine::load(path)?;
    if let Some(a) = &mut state.saved.active {
        a.started_at = Utc::now().timestamp();
    }
    let marker = state
        .saved
        .active
        .as_ref()
        .filter(|a| a.snooze_until.is_none())
        .map(|a| a.id.as_str())
        .unwrap_or("");
    std::fs::write(SESSION, marker)?;
    let engine = Arc::new(Mutex::new(state));
    let (tx, rx) = watch::channel(1u64);
    tokio::spawn(audio_worker(engine.clone(), rx));
    tokio::spawn(prepare_music(engine.clone()));
    tokio::spawn(physical_buttons(engine.clone(),tx.clone()));
    let schedule_engine = engine.clone();
    let schedule_tx = tx.clone();
    tokio::spawn(async move {
        let mut timer = tokio::time::interval(Duration::from_secs(1));
        loop {
            timer.tick().await;
            let mut e = schedule_engine.lock().await;
            match e.due(Utc::now().timestamp()) {
                Ok(true) => {
                    schedule_tx.send_replace(e.generation);
                }
                Err(err) => {
                    e.error = Some(err.to_string());
                }
                _ => {}
            }
        }
    });
    let listener = TcpListener::bind("127.0.0.1:12012").await?;
    let sem = Arc::new(Semaphore::new(8));
    while let Ok((stream, _)) = listener.accept().await {
        let Ok(permit) = sem.clone().try_acquire_owned() else {
            continue;
        };
        let e = engine.clone();
        let tx = tx.clone();
        tokio::spawn(async move {
            let _permit = permit;
            let _ = tokio::time::timeout(Duration::from_secs(95), handle(stream, e, tx)).await;
        });
    }
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn alarm_output_context_is_durable_parent_bound_and_not_sent_on_failed_save() {
        let mut e=engine();
        e.saved.active=Some(Active{id:"test".into(),occurrences:vec![],schedule_ids:vec![],profile:Schedule::default(),started_at:0,snooze_until:None,preview_until:None,preview_seconds:10,original_volume:None});
        let parent=json!({"instance":"a".repeat(32),"ticket":7});
        e.saved.ambient_pending=Some(PendingAmbient{
            acquisition:serde_json::from_value(json!({"request_id":"b".repeat(32)})).unwrap(),
            reservation:Some(serde_json::from_value(parent.clone()).unwrap()),spotify_context:None,original_volume:None});
        let play=e.music_request("test",json!({"action":"play","song_id":"spotify:track:test"})).unwrap();
        assert_eq!(play["output_acquisition"]["parent"],parent);
        let mut restored=Engine::load(e.path.clone()).unwrap();
        let resume=restored.music_request("test",json!({"action":"resume"})).unwrap();
        assert_eq!(resume["output_acquisition"],play["output_acquisition"]);
        assert!(restored.music_request("other",json!({"action":"play"})).is_err());
        let before=std::fs::read(&e.path).unwrap();
        std::fs::create_dir(e.path.with_extension("tmp")).unwrap();
        assert!(e.music_request("test",json!({"action":"play"})).is_err());
        assert_eq!(std::fs::read(&e.path).unwrap(),before);
        std::fs::remove_dir(e.path.with_extension("tmp")).unwrap();
        let mut wrong:Value=serde_json::from_slice(&before).unwrap();
        wrong["ambient_pending"]["spotify_context"]["parent"]["ticket"]=json!(8);
        std::fs::write(&e.path,serde_json::to_vec(&wrong).unwrap()).unwrap();
        assert!(Engine::load(e.path.clone()).is_err());
        std::fs::remove_file(e.path).unwrap();
    }

    #[test]
    fn pending_acquisition_survives_restart_without_active_alarm() {
        let mut e=engine();
        let request=json!({"request_id":"0123456789abcdef0123456789abcdef"});
        e.saved.ambient_pending=Some(PendingAmbient{
            acquisition:serde_json::from_value(request.clone()).unwrap(),reservation:None,spotify_context:None,original_volume:Some(42),
        });
        e.save().unwrap();
        let mut loaded=Engine::load(e.path.clone()).unwrap();
        assert!(loaded.saved.active.is_none());
        assert_eq!(serde_json::to_value(&loaded.saved.ambient_pending.as_ref().unwrap().acquisition).unwrap(),request);
        loaded.saved.ambient_pending.as_mut().unwrap().reservation=Some(serde_json::from_value(json!({"instance":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","ticket":7})).unwrap());
        loaded.save().unwrap();
        let restored=Engine::load(e.path.clone()).unwrap();
        assert_eq!(serde_json::to_value(&restored.saved.ambient_pending.as_ref().unwrap().reservation).unwrap()["ticket"],7);
        // A valid capability for another source must never be recovered by
        // the alarm worker, even when every identifier is well-formed.
        for field in ["acquisition", "reservation"] {
            let mut wrong_source=serde_json::to_value(&restored.saved).unwrap();
            wrong_source["ambient_pending"][field]["source"]=json!("spotify");
            std::fs::write(&e.path,serde_json::to_vec(&wrong_source).unwrap()).unwrap();
            assert!(Engine::load(e.path.clone()).is_err(),"accepted {field} for Spotify");
        }
        let mut invalid=serde_json::to_value(&restored.saved).unwrap();
        invalid["ambient_pending"]["acquisition"]["request_id"]=json!("invalid");
        std::fs::write(&e.path,serde_json::to_vec(&invalid).unwrap()).unwrap();
        assert!(Engine::load(e.path.clone()).is_err());
        std::fs::remove_file(e.path).unwrap();
    }

    #[test]
    fn ambient_release_journal_survives_write_failure_and_retry() {
        let mut e=engine();
        let reservation:ambient_gate::Reservation=serde_json::from_value(json!({"instance":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","ticket":7})).unwrap();
        assert!(e.persist_ambient_release(&reservation).is_err());
        e.saved.ambient_pending=Some(PendingAmbient{
            acquisition:serde_json::from_value(json!({"request_id":"0123456789abcdef0123456789abcdef"})).unwrap(),
            reservation:None,spotify_context:None,original_volume:Some(42),
        });
        e.save().unwrap();
        let before=std::fs::read(&e.path).unwrap();
        // A directory in place of the temporary file injects an actual I/O
        // failure without root-dependent permission tests or global hooks.
        let tmp=e.path.with_extension("tmp");
        std::fs::create_dir(&tmp).unwrap();
        assert!(e.persist_ambient_release(&reservation).is_err());
        assert_eq!(std::fs::read(&e.path).unwrap(),before);
        assert!(e.saved.ambient_pending.as_ref().unwrap().reservation.is_some());
        std::fs::remove_dir(&tmp).unwrap();
        e.persist_ambient_release(&reservation).unwrap();
        let durable=std::fs::read(&e.path).unwrap();
        std::fs::create_dir(&tmp).unwrap();
        assert!(e.clear_ambient_release().is_err());
        assert_eq!(std::fs::read(&e.path).unwrap(),durable);
        assert!(e.saved.ambient_pending.is_some());
        let restarted=Engine::load(e.path.clone()).unwrap();
        assert!(restarted.saved.ambient_pending.unwrap().reservation.is_some());
        std::fs::remove_dir(&tmp).unwrap();
        e.clear_ambient_release().unwrap();
        assert!(Engine::load(e.path.clone()).unwrap().saved.ambient_pending.is_none());
        assert!(e.clear_ambient_release().is_err());
        std::fs::remove_file(e.path).unwrap();
    }

    fn engine() -> Engine {
        let path = std::env::temp_dir().join(format!("mipod-alarm-test-{}.json", identifier()));
        let mut e = Engine::load(path).unwrap();
        e.clock_ready = true;
        e
    }
    #[test]
    fn fallback_stop_requires_explicit_known_process_state() {
        for stopped in [json!({}),json!({"mipod-alarm-fallback":{"instances":{}}}),json!({"mipod-alarm-fallback":{"instances":{"instance1":{"running":false}}}})] {
            assert!(fallback_is_stopped(&stopped));
        }
        for unknown in [Value::Null,json!([]),json!({"error":"offline"}),json!({"mipod-alarm-fallback":{}}),json!({"mipod-alarm-fallback":{"instances":{"instance1":{}}}}),json!({"mipod-alarm-fallback":{"instances":{"instance1":{"running":0}}}}),json!({"mipod-alarm-fallback":{"instances":{"instance1":{"running":false},"instance2":{"running":true}}}})] {
            assert!(!fallback_is_stopped(&unknown));
        }
    }
    #[test]
    fn volume_is_bounded() {
        let s = Schedule::default();
        assert_eq!(volume_at(&s, 0), 15);
        assert_eq!(volume_at(&s, 90), 42);
        assert_eq!(volume_at(&s, 180), 70);
        assert_eq!(volume_at(&s, 9999), 70);
    }
    #[test]
    fn next_respects_weekdays_and_skip() {
        let mut s = Schedule::default();
        s.weekdays = vec![1];
        let now = Taipei
            .with_ymd_and_hms(2026, 10, 19, 6, 0, 0)
            .unwrap()
            .timestamp();
        let target = s.next(now).unwrap();
        assert_eq!(
            Utc.timestamp_opt(target, 0)
                .unwrap()
                .with_timezone(&Taipei)
                .hour(),
            7
        );
        s.skip_dates = vec!["2026-10-19".into()];
        assert_eq!(s.next(now), Some(target + 7 * 86400));
    }
    #[test]
    fn ringing_close_keeps_schedule() {
        let mut e = engine();
        let mut s = Schedule::default();
        s.id = "example".into();
        e.saved.schedules.push(s.clone());
        e.saved.active = Some(Active {
            id: "test".into(),
            occurrences: vec![],
            schedule_ids: vec![s.id.clone()],
            profile: s,
            started_at: 0,
            snooze_until: None,
            preview_until: None,
            preview_seconds: 10,
            original_volume: Some(48),
        });
        let (v, changed) = e.command(&json!({"action":"close"})).unwrap();
        assert_eq!(v["ok"], true);
        assert!(changed && e.saved.active.is_none() && e.saved.schedules[0].enabled);
        assert_eq!(Engine::load(e.path.clone()).unwrap().saved.pending_restore_volume,Some(48));
        let _ = std::fs::remove_file(e.path);
    }
    #[test]
    fn no_context_needs_target_and_specific_close_disables() {
        let mut e = engine();
        e.saved.schedules.push(Schedule::default());
        let (v, _) = e.command(&json!({"action":"close"})).unwrap();
        assert_eq!(v["ok"], true);
        assert!(e.saved.schedules[0].enabled);
        e.command(&json!({"action":"close","hour":7,"minute":0}))
            .unwrap();
        assert!(!e.saved.schedules[0].enabled);
        let _ = std::fs::remove_file(e.path);
    }
    #[test]
    fn targeted_close_disables_even_when_ringing() {
        let mut e = engine();
        let mut s = Schedule::default();
        s.id = "example".into();
        s.name = "喝水鬧鐘".into();
        e.saved.schedules.push(s.clone());
        e.saved.active = Some(Active {
            id: "test".into(),
            occurrences: vec![],
            schedule_ids: vec![s.id.clone()],
            profile: s,
            started_at: 0,
            snooze_until: None,
            preview_until: None,
            preview_seconds: 10,
                    original_volume: None,
        });
        let (v, _) = e
            .command(&json!({"action":"close","name":"喝水鬧鐘"}))
            .unwrap();
        assert_eq!(v["ok"], true);
        assert!(!e.saved.schedules[0].enabled);
        assert!(e.saved.active.is_none());
        let _ = std::fs::remove_file(e.path);
    }
    #[test]
    fn skip_tomorrow_does_not_stop_todays_ringing() {
        let mut e = engine();
        let mut s = Schedule::default();
        s.id = "example".into();
        e.saved.schedules.push(s.clone());
        e.saved.active = Some(Active {
            id: "test".into(),
            occurrences: vec![],
            schedule_ids: vec![s.id.clone()],
            profile: s,
            started_at: 0,
            snooze_until: None,
            preview_until: None,
            preview_seconds: 10,
                    original_volume: None,
        });
        let tomorrow = (Utc::now().with_timezone(&Taipei).date_naive() + chrono::Duration::days(1))
            .to_string();
        e.command(&json!({"action":"skip","id":"example","date":tomorrow}))
            .unwrap();
        assert!(e.saved.active.is_some());
        assert!(e.saved.schedules[0].enabled);
        let _ = std::fs::remove_file(e.path);
    }
    #[test]
    fn ambiguous_names_are_not_disabled() {
        let mut e = engine();
        let mut a = Schedule::default();
        a.id = "a".into();
        let mut b = a.clone();
        b.id = "b".into();
        b.hour = 8;
        e.saved.schedules = vec![a, b];
        assert!(e
            .command(&json!({"action":"close","name":"固定鬧鐘"}))
            .is_err());
        assert!(e.saved.schedules.iter().all(|s| s.enabled));
    }
    #[test]
    fn newly_created_schedule_does_not_catch_up_an_earlier_time() {
        let mut e = engine();
        let now = Utc::now().with_timezone(&Taipei);
        let mut s = Schedule::default();
        s.id = "new".into();
        s.hour = now.hour();
        s.minute = now.minute();
        s.not_before = now.timestamp() + 1;
        e.saved.schedules.push(s);
        assert!(!e.due(now.timestamp()).unwrap());
    }
    #[test]
    fn due_is_idempotent() {
        let mut e = engine();
        let now = Utc::now().with_timezone(&Taipei);
        let mut s = Schedule::default();
        s.id = "example".into();
        s.hour = now.hour();
        s.minute = now.minute();
        e.saved.schedules.push(s);
        let at = now.timestamp();
        assert!(e.due(at).unwrap());
        assert!(!e.due(at + 1).unwrap());
        assert_eq!(e.saved.active.as_ref().unwrap().occurrences.len(), 1);
        e.finish(at + 1, "test").unwrap();
        assert!(!e.due(at + 2).unwrap());
        let _ = std::fs::remove_file(e.path);
    }
}

#[cfg(test)]
mod physical_tests {
    use super::*;
    #[test]
    fn physical_press_accepts_observed_button_ignores_other_keys_repeat_release_and_sync() {
        for word in [4,8] {
            let mut event=vec![0u8;word*2+8];let offset=word*2;
            event[offset..offset+2].copy_from_slice(&1u16.to_ne_bytes());
            event[offset+2..offset+4].copy_from_slice(&102u16.to_ne_bytes());
            event[offset+4..offset+8].copy_from_slice(&1i32.to_ne_bytes());
            assert!(physical_play_press(&event,word));
            for code in [114u16,164] {event[offset+2..offset+4].copy_from_slice(&code.to_ne_bytes());assert!(physical_play_press(&event,word));}
            for code in [115u16,139] {event[offset+2..offset+4].copy_from_slice(&code.to_ne_bytes());assert!(!physical_play_press(&event,word));}
            event[offset+2..offset+4].copy_from_slice(&102u16.to_ne_bytes());
            for value in [0i32,2] {event[offset+4..offset+8].copy_from_slice(&value.to_ne_bytes());assert!(!physical_play_press(&event,word));}
        }
    }
}

#[cfg(test)]
mod speech_lock_tests {
    use super::*;
    #[tokio::test]
    async fn cancelled_speech_releases_exclusive_slot() {
        let slot=Arc::new(Semaphore::new(1));
        let (started,ready)=tokio::sync::oneshot::channel();
        let child=slot.clone();
        let job=tokio::spawn(async move {
            let _permit=child.try_acquire().unwrap();
            let _=started.send(());
            std::future::pending::<()>().await;
        });
        ready.await.unwrap();
        assert!(slot.try_acquire().is_err());
        job.abort();let _=job.await;
        assert!(slot.try_acquire().is_ok());
    }
}
