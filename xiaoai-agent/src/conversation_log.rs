//! Durable bounded text delivery to the configured history owner.
use crate::config::AppConfig;
use crate::conversation_outbox::Outbox;
use chrono::{SecondsFormat, Utc};
use rand::RngCore;
use serde::Serialize;
use std::time::Duration;
use std::{path::Path, sync::Arc};
use tokio::sync::mpsc;

#[derive(Clone)]
pub struct ConversationLogger {
    sender: Option<mpsc::Sender<Event>>,
    outbox: Option<Arc<Outbox>>,
}

#[derive(Clone, Serialize)]
struct Event {
    id: String,
    heard: String,
    reply: String,
    status: String,
    error: String,
    client_time: String,
    source: &'static str,
}

impl ConversationLogger {
    pub fn new(config: &AppConfig) -> Self {
        if !config.conversation_log.enabled {
            return Self {
                sender: None,
                outbox: None,
            };
        }
        let endpoint = config.conversation_log.url.clone();
        let token = conversation_token(config).to_owned();
        if endpoint.is_empty() || token.is_empty() {
            tracing::warn!("conversation logging disabled: missing endpoint or credential");
            return Self {
                sender: None,
                outbox: None,
            };
        }
        let directory = if config.conversation_log.outbox_dir.is_empty() {
            "/data/mipod/agent/conversation-outbox"
        } else {
            &config.conversation_log.outbox_dir
        };
        let outbox = match Outbox::open(Path::new(directory)) {
            Ok(outbox) => Arc::new(outbox),
            Err(_) => {
                tracing::warn!("conversation logging disabled: private outbox unavailable");
                return Self {
                    sender: None,
                    outbox: None,
                };
            }
        };
        let (sender, mut receiver) = mpsc::channel::<Event>(32);
        let pending = outbox.clone();
        tokio::spawn(async move {
            let client = reqwest::Client::new();
            loop {
                let rows = match pending.pending() {
                    Ok(rows) => rows,
                    Err(_) => {
                        tracing::warn!("conversation outbox read failed");
                        Vec::new()
                    }
                };
                let mut failed = false;
                for (id, body) in rows {
                    let result = client
                        .post(&endpoint)
                        .header("User-Agent", "mipod-voice-agent/0.1")
                        .header("Content-Type", "application/json")
                        .bearer_auth(&token)
                        .timeout(Duration::from_secs(3))
                        .body(body.clone())
                        .send()
                        .await;
                    if matches!(result, Ok(ref response) if response.status().is_success()) {
                        if pending.acknowledge(&id, &body).is_err() {
                            tracing::warn!("conversation outbox acknowledgment failed");
                        }
                    } else {
                        tracing::warn!("conversation delivery deferred");
                        failed = true;
                        break;
                    }
                }
                if failed {
                    tokio::time::sleep(Duration::from_secs(10)).await;
                    continue;
                }
                tokio::select! {
                    event = receiver.recv() => { if event.is_none() { break; } }
                    _ = tokio::time::sleep(Duration::from_secs(10)) => {}
                }
            }
        });
        Self {
            sender: Some(sender),
            outbox: Some(outbox),
        }
    }

    pub fn turn(&self, turn_id: u64) -> TurnLog {
        TurnLog {
            sender: self.sender.clone(),
            outbox: self.outbox.clone(),
            closed: false,
            event: Event {
                id: format!("{:016x}-{turn_id}", rand::thread_rng().next_u64()),
                heard: String::new(),
                reply: String::new(),
                status: "processing".into(),
                error: String::new(),
                client_time: String::new(),
                source: "voice",
            },
        }
    }
}

fn conversation_token(config: &AppConfig) -> &str {
    if config.conversation_log.token.is_empty() && config.conversation_log.token_env.is_empty() {
        &config.home_control.token
    } else {
        &config.conversation_log.token
    }
}

pub struct TurnLog {
    sender: Option<mpsc::Sender<Event>>,
    outbox: Option<Arc<Outbox>>,
    event: Event,
    closed: bool,
}

impl TurnLog {
    fn send(&mut self, status: &str) {
        self.event.status = status.into();
        self.event.client_time = Utc::now().to_rfc3339_opts(SecondsFormat::Millis, true);
        if let Some(outbox) = &self.outbox {
            let persisted = serde_json::to_vec(&self.event)
                .ok()
                .and_then(|body| outbox.put(&self.event.id, &body).ok())
                .is_some();
            if !persisted {
                tracing::warn!("conversation outbox persistence failed");
                return;
            }
        }
        if let Some(sender) = &self.sender {
            if sender.try_send(self.event.clone()).is_err() {
                tracing::warn!("conversation delivery notification delayed");
            }
        }
    }
    pub fn heard(&mut self, text: &str) {
        self.event.heard = text.chars().take(1000).collect();
        self.send("processing");
    }
    pub fn reply(&mut self, text: &str) {
        self.event.reply = text.chars().take(3000).collect();
        self.send("speaking");
    }
    pub fn complete(&mut self) {
        self.closed = true;
        self.send("complete");
    }
    pub fn fail(&mut self, reply: &str, reason: &str) {
        self.event.reply = reply.chars().take(3000).collect();
        self.event.error = reason.chars().take(200).collect();
        self.closed = true;
        self.send("error");
    }
}

impl Drop for TurnLog {
    fn drop(&mut self) {
        if !self.closed && (!self.event.heard.is_empty() || !self.event.reply.is_empty()) {
            self.event.error = "對話被打斷或處理未完成".into();
            self.send("interrupted");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn failed_delivery_survives_until_retry_is_acknowledged() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}/conversation", listener.local_addr().unwrap());
        let server = tokio::spawn(async move {
            let mut received = Vec::new();
            for attempt in 0..2 {
                let (mut stream, _) = listener.accept().await.unwrap();
                let mut bytes = Vec::new();
                loop {
                    let mut buf = [0u8; 1024];
                    let count = stream.read(&mut buf).await.unwrap();
                    assert!(count > 0);
                    bytes.extend_from_slice(&buf[..count]);
                    if let Some(index) = bytes.windows(4).position(|w| w == b"\r\n\r\n") {
                        let headers = String::from_utf8_lossy(&bytes[..index]);
                        let length: usize = headers
                            .lines()
                            .find_map(|line| {
                                line.to_ascii_lowercase()
                                    .strip_prefix("content-length:")
                                    .map(|v| v.trim().parse().unwrap())
                            })
                            .unwrap();
                        if bytes.len() >= index + 4 + length {
                            break;
                        }
                    }
                }
                let boundary = bytes.windows(4).position(|w| w == b"\r\n\r\n").unwrap() + 4;
                let body: serde_json::Value = serde_json::from_slice(&bytes[boundary..]).unwrap();
                assert_eq!(body["status"], "complete");
                received.push(body);
                let status = if attempt == 0 {
                    "503 Service Unavailable"
                } else {
                    "200 OK"
                };
                stream
                    .write_all(
                        format!(
                            "HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                        )
                        .as_bytes(),
                    )
                    .await
                    .unwrap();
            }
            assert_eq!(received[0], received[1]);
        });
        // Observe failure through the persisted row; HTTP delivery never removes it early.
        let directory =
            std::env::temp_dir().join(format!("mipod-log-{:016x}", rand::random::<u64>()));
        let mut config = AppConfig::default();
        config.conversation_log.enabled = true;
        config.conversation_log.url = endpoint;
        config.conversation_log.token = "test-only".into();
        config.conversation_log.outbox_dir = directory.to_str().unwrap().into();
        let logger = ConversationLogger::new(&config);
        let mut turn = logger.turn(7);
        turn.heard("測試");
        turn.complete();
        assert_eq!(logger.outbox.as_ref().unwrap().pending().unwrap().len(), 1);
        tokio::time::timeout(Duration::from_secs(15), async {
            server.await.unwrap();
            loop {
                if logger
                    .outbox
                    .as_ref()
                    .unwrap()
                    .pending()
                    .unwrap()
                    .is_empty()
                {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        drop(turn);
        drop(logger);
        std::fs::remove_dir_all(directory).unwrap();
    }
    #[test]
    fn dedicated_credential_never_falls_back_when_env_is_missing() {
        let mut config = AppConfig::default();
        config.home_control.token = "ha".into();
        assert_eq!(conversation_token(&config), "ha");
        config.conversation_log.token_env = "MIPOD_CONVERSATION_TOKEN".into();
        assert_eq!(conversation_token(&config), "");
        config.conversation_log.token = "core".into();
        assert_eq!(conversation_token(&config), "core");
    }
    #[tokio::test]
    async fn one_turn_events_preserve_order() {
        let (tx, mut rx) = mpsc::channel(8);
        let logger = ConversationLogger {
            sender: Some(tx),
            outbox: None,
        };
        let mut turn = logger.turn(1);
        turn.heard("幫我播音樂");
        turn.reply("開始播放");
        turn.complete();
        drop(turn);
        let first = rx.try_recv().unwrap();
        let second = rx.try_recv().unwrap();
        let last = rx.try_recv().unwrap();
        assert_eq!(
            (
                first.status.as_str(),
                second.status.as_str(),
                last.status.as_str()
            ),
            ("processing", "speaking", "complete")
        );
        assert_eq!(first.id, last.id);
        assert_eq!(last.heard, "幫我播音樂");
        assert_eq!(last.reply, "開始播放");
        assert!(rx.try_recv().is_err());
    }
    #[tokio::test]
    async fn cancelled_turn_is_marked_but_idle_capture_is_not_logged() {
        let (tx, mut rx) = mpsc::channel(8);
        let logger = ConversationLogger {
            sender: Some(tx),
            outbox: None,
        };
        drop(logger.turn(1));
        assert!(rx.try_recv().is_err());
        let mut turn = logger.turn(2);
        turn.heard("你好");
        drop(turn);
        assert_eq!(rx.try_recv().unwrap().status, "processing");
        assert_eq!(rx.try_recv().unwrap().status, "interrupted");
    }
    #[tokio::test]
    async fn logs_are_bounded_and_failed_turn_does_not_emit_interruption() {
        let (tx, mut rx) = mpsc::channel(8);
        let logger = ConversationLogger {
            sender: Some(tx),
            outbox: None,
        };
        let mut turn = logger.turn(1);
        turn.heard(&"愛".repeat(1100));
        turn.fail("請重試", "辨識失敗");
        drop(turn);
        assert_eq!(rx.try_recv().unwrap().heard.chars().count(), 1000);
        assert_eq!(rx.try_recv().unwrap().status, "error");
        assert!(rx.try_recv().is_err());
    }
}
