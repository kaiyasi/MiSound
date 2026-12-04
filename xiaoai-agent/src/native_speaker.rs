//! Use native services without taking microphone ownership or invoking cloud device control.
use crate::{agent::AgentControl, config::AppConfig, tools::ToolCallError};
use anyhow::{ensure, Context};
use chrono::{Datelike, TimeZone};
use rig_core::{completion::ToolDefinition, tool::Tool};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{sync::Arc, time::Duration};
use tokio::sync::Mutex;

pub async fn call(service: &str, method: &str, data: Value) -> anyhow::Result<Value> {
    let output = tokio::time::timeout(
        Duration::from_secs(10),
        tokio::process::Command::new("ubus")
            .args(["-t", "8", "call", service, method, &data.to_string()])
            .kill_on_drop(true)
            .output(),
    )
    .await??;
    ensure!(output.status.success(), "原生服務無法使用");
    let mut result: Value = serde_json::from_slice(&output.stdout)?;
    ensure!(
        result["code"].as_i64().unwrap_or(0) == 0,
        "原生服務回報失敗"
    );
    if let Some(info) = result["info"].as_str() {
        result["info"] = serde_json::from_str(info).unwrap_or_else(|_| json!(info));
    }
    Ok(result)
}

#[derive(Debug,PartialEq)]
enum Shortcut {Volume,Set(u32),Adjust(i32),Bluetooth,DisconnectBluetooth}
fn short_number(s:&str)->Option<u32>{
    if let Ok(n)=s.parse::<u32>() {return (n<=100).then_some(n);}
    if s=="一百"{return Some(100);}
    let digit=|s:&str|["零","一","二","三","四","五","六","七","八","九"].iter().position(|d|*d==s).map(|n|n as u32);
    if let Some((a,b))=s.split_once('十'){return Some(if a.is_empty(){10}else{digit(a)?*10}+if b.is_empty(){0}else{digit(b)?});}digit(s)
}
fn shortcut(text:&str)->Option<Shortcut>{
    let normalized:String=text.chars().filter(|c|!c.is_whitespace()&&!"，。！？,!?".contains(*c)).collect();
    let mut text=normalized.as_str();for prefix in ["小愛同學","小愛","麻煩你","麻煩","請你","請","幫我"]{if let Some(rest)=text.strip_prefix(prefix){text=rest;}}
    match text {
        "現在音量多少"|"目前音量多少"|"音量多少"|"音量多大"|"目前音量"=>return Some(Shortcut::Volume),
        "大聲一點"|"聲音大一點"|"音量大一點"|"音量調大"=>return Some(Shortcut::Adjust(5)),
        "小聲一點"|"聲音小一點"|"音量小一點"|"音量調小"=>return Some(Shortcut::Adjust(-5)),
        "藍牙狀態"|"藍芽狀態"=>return Some(Shortcut::Bluetooth),
        "中斷藍牙"|"中斷藍芽"|"斷開藍牙"|"斷開藍芽"=>return Some(Shortcut::DisconnectBluetooth),_=>{}
    }
    let value=["音量設為","音量調到","音量調成","音量設成"].iter().find_map(|p|text.strip_prefix(p))?;
    let value=value.strip_prefix("百分之").unwrap_or(value).trim_end_matches('%');
    Some(Shortcut::Set(short_number(value)?))
}
pub async fn fast_command(text:&str)->Option<String>{
    let command=shortcut(text)?;
    let result:anyhow::Result<String>=async {
        match command {
            Shortcut::Bluetooth=>{let data=call("mibt","status",json!({})).await?;let connected:Vec<&str>=data["info"]["devices_list"].as_array().into_iter().flatten().filter(|d|d["connect"]==true||d["connect"]=="true").filter_map(|d|d["name"].as_str()).collect();return Ok(if connected.is_empty(){"藍牙目前沒有連接裝置。".into()}else{format!("藍牙目前連接{}。",connected.join("、"))});},
            Shortcut::DisconnectBluetooth=>{call("mibt","disconnect",json!({})).await?;return Ok("已送出中斷藍牙連線指令。".into());},
            Shortcut::Set(volume)=>{call("mediaplayer","player_set_volume",json!({"volume":volume,"tts_silence":true})).await?;},
            Shortcut::Adjust(delta)=>{call("mediaplayer","player_modify_volume",json!({"isVolumeUp":i32::from(delta>0),"value":delta.abs(),"tts_silence":true})).await?;},
            Shortcut::Volume=>{}
        }
        let data=call("mediaplayer","player_get_play_status",json!({})).await?;
        let volume=data["info"]["volume"].as_u64().filter(|v|*v<=100).context("無法讀取音量")?;
        Ok(format!("目前音量是 {}%。",volume))
    }.await;
    Some(result.unwrap_or_else(|_|"無法確認音響操作結果，請稍後再試。".into()))
}

fn find_id(value: &Value) -> Option<String> {
    if let Some(id) = value.get("id").and_then(Value::as_str) {
        return Some(id.to_string());
    }
    match value {
        Value::Object(values) => values.values().find_map(find_id),
        Value::Array(values) => values.iter().find_map(find_id),
        _ => None,
    }
}

pub fn alarm_timestamp(
    now: chrono::DateTime<chrono_tz::Tz>,
    hour: u32,
    minute: u32,
    day_offset: u32,
) -> anyhow::Result<i64> {
    ensure!(
        hour < 24 && minute < 60 && day_offset <= 7,
        "請提供有效的時間"
    );
    let date = now.date_naive() + chrono::Duration::days(day_offset.into());
    let mut target = now
        .timezone()
        .with_ymd_and_hms(date.year(), date.month(), date.day(), hour, minute, 0)
        .single()
        .context("時間無法確認")?;
    if target <= now {
        ensure!(day_offset == 0, "指定時間已經過了");
        target += chrono::Duration::days(1);
    }
    ensure!(
        target.timestamp() <= i32::MAX.into(),
        "原生鬧鐘時間超出範圍"
    );
    Ok(target.timestamp())
}

#[derive(Clone)]
pub struct NativeSpeaker {
    config: Arc<AppConfig>,
    control: Arc<Mutex<AgentControl>>,
}
impl NativeSpeaker {
    pub fn new(config: Arc<AppConfig>, control: Arc<Mutex<AgentControl>>) -> Self {
        Self { config, control }
    }
}
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct NativeArgs {
    action: String,
    hour: Option<u32>,
    minute: Option<u32>,
    day_offset: Option<u32>,
    daily: Option<bool>,
    seconds: Option<u32>,
    volume: Option<u32>,
    delta: Option<i32>,
    id: Option<String>,
    label: Option<String>,
}

fn permitted(action: &str, text: &str) -> bool {
    if matches!(action, "list_alarms" | "list_timers" | "get_volume" | "bluetooth_status") {
        return true;
    }
    if ["不要", "不用", "如果", "假如", "怎麼", "如何", "是否"]
        .iter()
        .any(|w| text.contains(w))
    {
        return false;
    }
    match action {
        "set_alarm" | "delete_alarm" => {
            text.contains("鬧鐘")
                || text.contains("\u{95f9}\u{949f}")
                || (action == "set_alarm" && text.contains("叫我") && text.contains("起床"))
        }
        "set_timer" | "cancel_timer" => ["倒數", "計時", "提醒", "\u{5012}\u{6570}", "\u{8ba1}時"]
            .iter()
            .any(|w| text.contains(w)),
        "disconnect_bluetooth" => ["藍牙","藍芽"].iter().any(|w|text.contains(w))&&["中斷","斷開","取消連線"].iter().any(|w|text.contains(w)),
        "set_volume" | "adjust_volume" => ["音量", "聲音", "\u{58f0}音"]
            .iter()
            .any(|w| text.contains(w)),
        _ => false,
    }
}
impl Tool for NativeSpeaker {
    const NAME: &'static str = "native_speaker";
    type Error = ToolCallError;
    type Args = NativeArgs;
    type Output = String;
    async fn definition(&self, _: String) -> ToolDefinition {
        ToolDefinition{name:Self::NAME.into(),description:"音響原生倒數計時、音量、藍牙狀態與中斷藍牙連線，也可唯讀查詢既有原生鬧鐘。固定音樂鬧鐘請用 music_alarm，不要在這裡建立或刪除。set_timer 使用 seconds。list_alarms/list_timers/get_volume 是唯讀。delete_alarm 必須先查詢取得完整 id，且使用者明確要求取消該筆。設定成功後依 timestamp 回報，不可自行重試建立。".into(),
        parameters:json!({"type":"object","properties":{"action":{"type":"string","enum":["list_alarms","set_timer","cancel_timer","list_timers","get_volume","set_volume","adjust_volume","bluetooth_status","disconnect_bluetooth"]},"hour":{"type":"integer","minimum":0,"maximum":23},"minute":{"type":"integer","minimum":0,"maximum":59},"day_offset":{"type":"integer","minimum":0,"maximum":7},"daily":{"type":"boolean"},"seconds":{"type":"integer","minimum":1,"maximum":86400},"volume":{"type":"integer","minimum":0,"maximum":100},"delta":{"type":"integer","minimum":-20,"maximum":20},"id":{"type":"string"},"label":{"type":"string"}},"required":["action"],"additionalProperties":false})}
    }
    async fn call(&self, args: NativeArgs) -> Result<String, Self::Error> {
        if ["set_alarm", "delete_alarm"].contains(&args.action.as_str()) {
            return Err(
                anyhow::anyhow!("固定鬧鐘請改用 music_alarm 工具，避免建立重複鬧鐘。").into(),
            );
        }
        let text = self.control.lock().await.current_request.clone();
        if !permitted(&args.action, &text) {
            return Err(
                anyhow::anyhow!("這次沒有明確要求該操作，請確認需求。請勿執行或重試。").into(),
            );
        }
        let result: anyhow::Result<Value> = async {
        Ok(match args.action.as_str() {
            "list_alarms" => call("alarm", "alarm_query", json!({"type":"ALARM"})).await?,
            "list_timers" => {
                let mut data=call("alarm","alarm_query",json!({"type":"ALARM"})).await?;
                if let Some(items)=data["info"]["alarm"].as_array_mut() {items.retain(|a|a["event"].as_str().unwrap_or("").starts_with("倒數計時："));}
                data
            },
            "bluetooth_status" => call("mibt","status",json!({})).await?,
            "disconnect_bluetooth" => call("mibt","disconnect",json!({})).await?,
            "get_volume" => {
                let data=call("mediaplayer","player_get_play_status",json!({})).await?;
                let volume=data["info"]["volume"].as_u64().filter(|v|*v<=100).context("無法讀取原生音量百分比，未以內部刻度換算")?;
                json!({"native_volume_percent":volume,"unit":"percent","text":format!("目前音量是 {}%。",volume)})
            },
            "set_volume" => {
                let volume=args.volume.context("請指定音量")?;
                ensure!(volume<=100,"音量須為 0 到 100");
                call("mediaplayer","player_set_volume",json!({"volume":volume,"tts_silence":true})).await?;
                json!({"ok":true,"native_volume_percent":volume})
            },
            "adjust_volume" => {
                let delta=args.delta.context("請指定音量增減")?;
                ensure!(delta!=0&&(-20..=20).contains(&delta),"一次最多調整 20");
                call("mediaplayer","player_modify_volume",json!({"isVolumeUp":i32::from(delta>0),"value":delta.abs(),"tts_silence":true})).await?
            },
            "delete_alarm"|"cancel_timer" => {
                ensure!(
                    ["刪除", "取消", "移除", "\u{5220}除"]
                        .iter()
                        .any(|s| text.contains(s)) || (args.action=="cancel_timer" && ["停止","關掉","關閉"].iter().any(|s|text.contains(s))),
                    "沒有要求刪除鬧鐘或取消計時"
                );
                let id = args.id.context("請先查詢要刪除的鬧鐘")?;
                let alarms = call("alarm", "alarm_query", json!({"type":"ALARM"})).await?;
                ensure!(
                    alarms["info"]["alarm"]
                        .as_array()
                        .is_some_and(|items| items.iter().any(|a| a["id"] == id && (args.action!="cancel_timer" || a["event"].as_str().is_some_and(|v|v.starts_with("倒數計時："))))),
                    "找不到該鬧鐘，未刪除"
                );
                call("alarm", "alarm_delete", json!({"type":"ALARM","id":id})).await?
            }
            "set_alarm" | "set_timer" => {
                let tz = self
                    .config
                    .agent
                    .timezone
                    .parse::<chrono_tz::Tz>()
                    .unwrap_or(chrono_tz::Asia::Taipei);
                let now = chrono::Utc::now().with_timezone(&tz);
                let timer = args.action == "set_timer";
                let timestamp = if timer {
                    let seconds = args.seconds.context("請提供倒數秒數")?;
                    ensure!((1..=86400).contains(&seconds), "計時範圍為 1 秒至 24 小時");
                    now.timestamp() + i64::from(seconds)
                } else {
                    alarm_timestamp(
                        now,
                        args.hour.context("請提供小時")?,
                        args.minute.unwrap_or(0),
                        args.day_offset.unwrap_or(0),
                    )?
                };
                // This firmware rejects TIMER. Use its native one-shot alarm scheduler.
                let kind = "ALARM";
                let label: String = args
                    .label
                    .unwrap_or_else(|| {
                        if timer {
                            "倒數計時".into()
                        } else {
                            "小愛鬧鐘".into()
                        }
                    })
                    .chars()
                    .take(80)
                    .collect();
                let label=if timer {format!("倒數計時：{label}")} else {label};
                let alarm_volume=call("alarm","alarm_get_volume",json!({})).await.ok()
                    .and_then(|v|v["info"]["volume"].as_u64()).unwrap_or(30);
                let circle = if !timer && args.daily.unwrap_or(false) {
                    127
                } else {
                    0
                };
                let created=call("alarm","alarm_create",json!({"type":kind,"timestamp":timestamp,"circle":circle,"volume":alarm_volume,"event":label,"display_txt":label})).await?;
                let id =
                    find_id(&created).context("建立結果無法確認，請查詢現有鬧鐘；不可重試建立")?;
                let check=call("alarm","alarm_query",json!({"type":"ALARM"})).await?;
                ensure!(check["info"]["alarm"].as_array().is_some_and(|items|items.iter().any(|a|a["id"]==id)),"建立結果無法確認，請查詢；不可自動重試建立");
                json!({"ok":true,"id":id,"timestamp":timestamp,"local_time":tz.timestamp_opt(timestamp,0).single().map(|t|t.format("%Y-%m-%d %H:%M:%S").to_string()),"daily":circle==127,"kind":kind})
            }
            _ => return Err(anyhow::anyhow!("不支援的原生操作").into()),
        })
        }.await;
        Ok(result?.to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn alarm_time_rolls_forward_and_keeps_explicit_tomorrow() {
        let now = chrono_tz::Asia::Taipei
            .with_ymd_and_hms(2026, 10, 19, 21, 0, 0)
            .unwrap();
        assert_eq!(
            alarm_timestamp(now, 8, 30, 0).unwrap(),
            alarm_timestamp(now, 8, 30, 1).unwrap()
        );
        assert!(alarm_timestamp(now, 24, 0, 0).is_err());
        assert!(alarm_timestamp(now, 8, 61, 0).is_err());
    }
    #[test]
    fn only_current_native_requests_can_actuate() {
        assert!(permitted("set_alarm", "設定八點半鬧鐘"));
        assert!(!permitted("set_alarm", "講個笑話"));
        assert!(!permitted("set_alarm", "不要設定鬧鐘"));
        assert!(permitted("list_alarms", "有哪些鬧鐘"));
    }
}

#[cfg(test)]mod shortcut_tests{
 use super::*;
 #[test]fn exact_native_shortcuts(){assert_eq!(shortcut("小愛同學，幫我音量調到百分之五十。"),Some(Shortcut::Set(50)));assert_eq!(shortcut("小聲一點"),Some(Shortcut::Adjust(-5)));assert_eq!(shortcut("中斷藍芽"),Some(Shortcut::DisconnectBluetooth));for s in ["不要小聲一點","如果音量調到50","音量調到101","音量調到50和60","講個大聲一點的笑話"]{assert_eq!(shortcut(s),None,"{s}");}}
}
