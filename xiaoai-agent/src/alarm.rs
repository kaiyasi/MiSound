//! Alarm voice intents use the same local owner as HA. Bare stop never disables a schedule.
use crate::{agent::AgentControl, music::MusicService, tools::ToolCallError};
use anyhow::{ensure, Context};
use rig_core::{completion::ToolDefinition, tool::Tool};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{sync::Arc, time::Duration};
use tokio::sync::Mutex;

pub async fn request(body: Value) -> anyhow::Result<Value> {
    let result: Value = reqwest::Client::builder()
        .timeout(Duration::from_secs(8))
        .build()?
        .post("http://127.0.0.1:12012/alarms")
        .json(&body)
        .send()
        .await?
        .error_for_status()?
        .json()
        .await?;
    Ok(result)
}
pub async fn stop_current(music: &MusicService) -> String {
    match request(json!({"action":"close"})).await {
        Ok(result) => {
            if result["stopped"] == true {
                let _ = music.pause().await;
            }
            result["text"]
                .as_str()
                .unwrap_or("無法確認鬧鐘狀態。")
                .into()
        }
        Err(_) => "鬧鐘服務目前無法連線，尚未確認停止。".into(),
    }
}
#[derive(Clone)]
pub struct MusicAlarm {
    control: Arc<Mutex<AgentControl>>,
    music: Arc<MusicService>,
}
impl MusicAlarm {
    pub fn new(control: Arc<Mutex<AgentControl>>, music: Arc<MusicService>) -> Self {
        Self { control, music }
    }
}
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Args {
    action: String,
    id: Option<String>,
    name: Option<String>,
    hour: Option<u32>,
    minute: Option<u32>,
    weekdays: Option<Vec<u32>>,
    date: Option<String>,
    enabled: Option<bool>,
    music_mode: Option<String>,
    music_query: Option<String>,
    playlist_uri: Option<String>,
    start_volume: Option<u32>,
    max_volume: Option<u32>,
    fade_seconds: Option<u64>,
    seconds: Option<u32>,
}
fn chinese_number(value: &str) -> Option<u32> {
    if let Ok(n) = value.parse::<u32>() {
        return Some(n);
    }
    fn digit(c: char) -> Option<u32> {
        "零一二三四五六七八九"
            .chars()
            .position(|n| n == c)
            .map(|n| n as u32)
            .or_else(|| (c == '兩' || c == '〇').then_some(if c == '兩' { 2 } else { 0 }))
    }
    if value == "十" {
        return Some(10);
    }
    if let Some((a, b)) = value.split_once('十') {
        return Some(
            if a.is_empty() {
                1
            } else {
                digit(a.chars().next()?)?
            } * 10
                + if b.is_empty() {
                    0
                } else {
                    digit(b.chars().next()?)?
                },
        );
    }
    (value.chars().count() == 1)
        .then(|| digit(value.chars().next().unwrap()))
        .flatten()
}
fn mentions_time(text: &str, hour: u32, minute: u32) -> bool {
    let chars: Vec<char> = text.chars().collect();
    for i in 0..chars.len() {
        if !['點', '時', ':', '：'].contains(&chars[i]) {
            continue;
        }
        let mut start = i;
        while start > 0
            && (chars[start - 1].is_ascii_digit()
                || "零〇一二兩三四五六七八九十".contains(chars[start - 1]))
        {
            start -= 1;
        }
        let Some(mut h) = chinese_number(&chars[start..i].iter().collect::<String>()) else {
            continue;
        };
        let prefix: String = chars[start.saturating_sub(4)..start].iter().collect();
        if ["下午", "晚上", "晚間", "傍晚"]
            .iter()
            .any(|v| prefix.contains(v))
            && h < 12
        {
            h += 12;
        }
        if ["凌晨", "午夜"].iter().any(|v| prefix.contains(v)) && h == 12 {
            h = 0;
        }
        let rest: String = chars[i + 1..].iter().take(6).collect();
        let m = if rest.starts_with('半') {
            30
        } else {
            let number: String = rest
                .chars()
                .take_while(|c| c.is_ascii_digit() || "零〇一二兩三四五六七八九十".contains(*c))
                .collect();
            if number.is_empty() {
                0
            } else {
                chinese_number(&number).unwrap_or(99)
            }
        };
        if h == hour && m == minute {
            return true;
        }
    }
    false
}
fn mentions_name(text: &str, name: &str) -> bool {
    if name.chars().count() < 2 {
        return false;
    }
    if text.contains(name) {
        return true;
    }
    let alias = name.replace("鬧鐘", "").replace("提醒", "");
    alias.chars().count() >= 2 && text.contains(&alias)
}
fn mutating_allowed(action: &str, text: &str) -> bool {
    if action == "list" {
        return true;
    }
    if [
        "如果",
        "假如",
        "怎麼",
        "如何",
        "是否",
        "不要取消",
        "不要關",
        "不要停",
        "不要刪",
    ]
    .iter()
    .any(|w| text.contains(w))
    {
        return false;
    }
    match action {
        "upsert" => {
            ["設定", "新增", "修改", "改成", "改為", "提醒我", "叫我"]
                .iter()
                .any(|w| text.contains(w))
                && !text.contains("不要設定")
                && !text.contains("不用設定")
        }
        "close" => ["關掉", "關閉", "停止"].iter().any(|w| text.contains(w)),
        "disable" => ["停用", "取消"].iter().any(|w| text.contains(w)),
        "enable" => ["啟用", "打開", "開啟"].iter().any(|w| text.contains(w)),
        "delete" => text.contains("刪除") || text.contains("移除"),
        "skip" => ["跳過", "不用提醒", "不用響", "不用叫"]
            .iter()
            .any(|w| text.contains(w)),
        "snooze" => ["稍後", "再提醒", "延後", "再五分鐘", "再5分鐘"]
            .iter()
            .any(|w| text.contains(w)),
        _ => false,
    }
}
impl Tool for MusicAlarm {
    const NAME: &'static str = "music_alarm";
    type Error = ToolCallError;
    type Args = Args;
    type Output = String;
    async fn definition(&self, _: String) -> ToolDefinition {
        ToolDefinition{name:Self::NAME.into(),description:"管理音響本機的 Spotify 音樂鬧鐘，與 HA 小愛鬧鐘共用資料。多時段需分筆 upsert。只有說關掉且未指定時段或名稱時，close 不帶目標，只停止本次響鈴；指定時段、名稱或 id 的 close 則停用該固定排程，即使正在響也一樣。disable 是明確停用，delete 只用於明確刪除，skip 只跳過指定日期。先 list 取得唯一 id；不得猜 id 或從歷史重做操作。upsert hour 使用24小時；weekdays 1=週一至7=週日，未指定則每天；date 指單次 YYYY-MM-DD。音樂預設自動依偏好搜尋，可選 playlist；音量預設15至70、180秒漸升。時間或目標不明確先詢問。僅工具成功後宣稱已設定。".into(),parameters:json!({"type":"object","properties":{"action":{"type":"string","enum":["list","upsert","close","enable","disable","delete","skip","snooze"]},"id":{"type":"string"},"name":{"type":"string"},"hour":{"type":"integer","minimum":0,"maximum":23},"minute":{"type":"integer","minimum":0,"maximum":59},"weekdays":{"type":"array","items":{"type":"integer","minimum":1,"maximum":7}},"date":{"type":"string"},"enabled":{"type":"boolean"},"music_mode":{"type":"string","enum":["auto","playlist"]},"music_query":{"type":"string"},"playlist_uri":{"type":"string"},"start_volume":{"type":"integer","minimum":1,"maximum":85},"max_volume":{"type":"integer","minimum":1,"maximum":85},"fade_seconds":{"type":"integer","minimum":30,"maximum":900},"seconds":{"type":"integer","minimum":60,"maximum":1800}},"required":["action"],"additionalProperties":false})}
    }
    async fn call(&self, args: Args) -> Result<String, Self::Error> {
        self.execute(args).await.map_err(Into::into)
    }
}
impl MusicAlarm {
    async fn execute(&self, args: Args) -> anyhow::Result<String> {
        let text = self.control.lock().await.current_request.clone();
        ensure!(
            mutating_allowed(&args.action, &text),
            "目前沒有明確要求這項鬧鐘操作，不可執行或重試。"
        );
        if args.action == "close"
            && crate::fast_command::parse(&text)
                == Some(crate::fast_command::FastCommand::StopAlarm)
        {
            let result = request(json!({"action":"close"})).await?;
            if result["stopped"] == true {
                let _ = self.music.pause().await;
            }
            return Ok(result.to_string());
        }
        let mut payload = json!({"action":args.action});
        if args.action == "list" {
            let mut result = request(payload).await?;
            result.as_object_mut().map(|o| o.remove("history"));
            return Ok(result.to_string());
        }
        if args.action == "upsert" {
            ensure!(
                text.contains("鬧鐘") || text.contains("提醒") || text.contains("叫我"),
                "請明確說明要設定鬧鐘。"
            );
            let mut schedule = if let Some(id) = &args.id {
                let list = request(json!({"action":"list"})).await?;
                list["schedules"]
                    .as_array()
                    .and_then(|s| s.iter().find(|s| s["id"].as_str() == Some(id)))
                    .cloned()
                    .context("找不到要修改的鬧鐘，請先查詢")?
            } else {
                json!({"id":"","name":"固定鬧鐘","weekdays":[1,2,3,4,5,6,7],"enabled":true,"music_mode":"auto","music_query":"gentle instrumental music","playlist_uri":"","start_volume":15,"max_volume":70,"fade_seconds":180,"skip_dates":[]})
            };
            schedule.as_object_mut().map(|o| o.remove("next_at"));
            if let Some(hour) = args.hour {
                ensure!(
                    mentions_time(&text, hour, args.minute.unwrap_or(0)),
                    "辨識內容與指定時間不一致，請重說時間。"
                );
                schedule["hour"] = json!(hour);
                schedule["minute"] = json!(args.minute.unwrap_or(0));
            } else {
                ensure!(args.id.is_some(), "請指定鬧鐘時間。");
            }
            macro_rules! put {
                ($field:ident) => {
                    if let Some(v) = args.$field {
                        schedule[stringify!($field)] = json!(v);
                    }
                };
            }
            put!(name);
            put!(weekdays);
            put!(date);
            put!(enabled);
            put!(music_mode);
            put!(music_query);
            put!(playlist_uri);
            put!(start_volume);
            put!(max_volume);
            put!(fade_seconds);
            payload["schedule"] = schedule;
        } else {
            if let Some(seconds) = args.seconds {
                payload["seconds"] = json!(seconds);
            }
            if let Some(date) = args.date {
                payload["date"] = json!(date);
            }
            let has_target = args.id.is_some() || args.hour.is_some() || args.name.is_some();
            if has_target {
                let mut matched = false;
                if let Some(id) = args.id {
                    let list = request(json!({"action":"list"})).await?;
                    let s = list["schedules"]
                        .as_array()
                        .and_then(|a| a.iter().find(|s| s["id"].as_str() == Some(&id)))
                        .context("找不到指定鬧鐘")?;
                    matched = mentions_name(&text, s["name"].as_str().unwrap_or(""))
                        || mentions_time(
                            &text,
                            s["hour"].as_u64().unwrap_or(99) as u32,
                            s["minute"].as_u64().unwrap_or(99) as u32,
                        );
                    payload["id"] = json!(id);
                } else {
                    if let Some(hour) = args.hour {
                        matched |= mentions_time(&text, hour, args.minute.unwrap_or(0));
                        payload["hour"] = json!(hour);
                        payload["minute"] = json!(args.minute.unwrap_or(0));
                    }
                    if let Some(name) = args.name {
                        matched |= mentions_name(&text, &name);
                        payload["name"] = json!(name);
                    }
                }
                ensure!(matched, "目前說的時間或名稱與目標不一致，請重新指定鬧鐘。");
            } else {
                ensure!(
                    ["close", "snooze"].contains(&args.action.as_str()),
                    "請指定鬧鐘時間或名稱。"
                );
            }
        }
        let result = request(payload).await?;
        if result["stopped"] == true {
            let _ = self.music.pause().await;
        }
        Ok(result.to_string())
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn alarm_targets_are_grounded_in_current_time() {
        assert!(mentions_time("早上七點的鬧鐘關掉", 7, 0));
        assert!(mentions_time("下午七點半鬧鐘關掉", 19, 30));
        assert!(!mentions_time("十七點的鬧鐘關掉", 7, 0));
        assert!(!mentions_time("下午七點半", 7, 30));
        assert!(mentions_time("07:30", 7, 30));
        assert!(!mentions_time("七點半", 7, 0));
    }
    #[test]
    fn quoted_or_negated_actions_do_not_execute() {
        assert!(mutating_allowed("close", "喝水鬧鐘關掉"));
        assert!(!mutating_allowed("close", "不要關掉鬧鐘"));
        assert!(!mutating_allowed("close", "如果說關掉鬧鐘"));
        assert!(!mutating_allowed("upsert", "講個鬧鐘笑話"));
        assert!(mutating_allowed("skip", "明天七點不用提醒"));
    }
}
