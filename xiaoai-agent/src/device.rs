use std::process::Stdio;
use std::time::Duration;
use tokio::sync::watch;

use tokio::time::sleep;
use tracing::{debug, warn};

use crate::azure_tts::AzureTts;
use crate::config::DeviceConfig;
use crate::shell::run_shell;

#[derive(Clone)]
pub struct Device {
    config: DeviceConfig,
    leds: watch::Sender<LedState>,
}

impl Device {
    pub fn new(config: DeviceConfig) -> Self {
        let (leds, receiver) = watch::channel(LedState::default());
        if config.led_enabled {
            tokio::spawn(led_worker(receiver));
        }
        Self { config, leds }
    }

    pub async fn speak(&self, text: &str) -> anyhow::Result<()> {
        if text.trim().is_empty() {
            return Ok(());
        }
        if self.config.azure_tts.enabled {
            let azure = AzureTts::new(self.config.azure_tts.clone());
            match azure.speak(text).await {
                Ok(()) => return Ok(()),
                Err(err) if self.config.azure_tts.fallback_to_native => {
                    warn!("Azure TTS failed; falling back to native Xiaomi TTS: {err:#}");
                }
                Err(err) => return Err(err),
            }
        }
        self.speak_native(text).await
    }

    pub async fn play_url(&self, url: &str) -> anyhow::Result<()> {
        self.run_template(&self.config.play_url_command, &[("url", url)])
            .await
    }

    pub async fn stop_audio(&self) -> anyhow::Result<()> {
        self.run_script(&self.config.stop_audio_command).await
    }

    pub async fn restore_native_assistant(&self) -> anyhow::Result<()> {
        anyhow::ensure!(
            !self.config.native_fallback_command.trim().is_empty(),
            "native fallback command is not configured"
        );
        self.run_script(&self.config.native_fallback_command).await
    }

    pub async fn pause_audio(&self) -> anyhow::Result<()> {
        self.run_script(&self.config.pause_audio_command).await
    }

    pub async fn resume_audio(&self) -> anyhow::Result<()> {
        self.run_script(&self.config.resume_audio_command).await
    }

    pub async fn duck_audio(&self) -> anyhow::Result<()> {
        self.run_script(&self.config.duck_audio_command).await
    }

    pub async fn unduck_audio(&self) -> anyhow::Result<()> {
        self.run_script(&self.config.unduck_audio_command).await
    }

    pub async fn abort_current_output(&self) {
        if let Err(err) = self.run_script(&self.config.abort_command).await {
            warn!("failed to abort current device output: {err:?}");
        }
    }

    // A single worker serializes LED writes; device effects never block speech.
    pub async fn show_led(&self, id: u8) {
        if !self.config.led_enabled || id == 0 {
            return;
        }
        let pulse = if self.config.led_animations && id == self.config.led_thinking {
            1
        } else if self.config.led_animations && id == self.config.led_listening {
            2
        } else {
            0
        };
        self.leds.send_replace(LedState { id, pulse });
    }

    pub async fn show_error_led(&self) {
        if !self.config.led_enabled {
            return;
        }
        self.leds.send_replace(LedState {
            id: self.config.led_thinking,
            pulse: if self.config.led_animations { 3 } else { 0 },
        });
    }

    pub async fn shut_led(&self, id: u8) {
        self.leds.send_if_modified(|state| {
            if state.id == id {
                *state = LedState::default();
                true
            } else {
                false
            }
        });
    }

    pub async fn blink_ready(&self, id: u8, duration: Duration) {
        self.show_led(id).await;
        sleep(duration).await;
        self.shut_led(id).await;
    }

    async fn run_template(&self, template: &str, values: &[(&str, &str)]) -> anyhow::Result<()> {
        let mut script = template.to_string();
        for (key, value) in values {
            let quoted = shell_words::quote(value);
            script = script.replace(&format!("{{{key}}}"), quoted.as_ref());
        }
        self.run_script(&script).await
    }

    async fn speak_native(&self, text: &str) -> anyhow::Result<()> {
        self.run_template(&self.config.tts_command, &[("text", text)])
            .await
    }

    async fn run_script(&self, script: &str) -> anyhow::Result<()> {
        let result = run_shell(script)
            .await
            .map_err(|err| anyhow::anyhow!("{err}"))?;
        if result.exit_code != 0 {
            anyhow::bail!(
                "command failed exit={} stderr={}",
                result.exit_code,
                result.stderr.trim()
            );
        }
        debug!(
            "device command ok: {}",
            script.lines().next().unwrap_or(script)
        );
        Ok(())
    }
}

impl std::fmt::Debug for Device {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Device").finish_non_exhaustive()
    }
}

#[derive(Clone, Copy, Default, PartialEq, Eq)]
struct LedState {
    id: u8,
    pulse: u8,
}

async fn raw_led(id: u8, visible: bool) {
    if id == 0 {
        return;
    }
    if visible
        && tokio::fs::read_to_string("/tmp/silent.flag")
            .await
            .is_ok_and(|s| s.trim() == "1")
    {
        return;
    }
    let result = tokio::time::timeout(
        Duration::from_secs(2),
        tokio::process::Command::new("ubus")
            .args([
                "-t",
                "1",
                "call",
                "led",
                if visible { "show" } else { "shut" },
                &format!("{{\"L\":{id}}}"),
            ])
            .kill_on_drop(true)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status(),
    )
    .await;
    if !matches!(result, Ok(Ok(status)) if status.success()) {
        warn!(id, "LED effect command failed");
    }
}

async fn led_worker(receiver: watch::Receiver<LedState>) {
    led_worker_with(receiver, raw_led).await;
}

async fn led_worker_with<F, R>(mut receiver: watch::Receiver<LedState>, write: F)
where
    F: Fn(u8, bool) -> R,
    R: std::future::Future<Output = ()>,
{
    let mut current = LedState::default();
    let mut visible = false;
    let mut flashes = 0;
    loop {
        let next = *receiver.borrow_and_update();
        if next != current {
            write(current.id, false).await;
            current = next;
            visible = current.id != 0;
            flashes = 0;
            write(current.id, visible).await;
        }
        let millis = match current.pulse {
            1 => {
                if visible {
                    900
                } else {
                    160
                }
            }
            2 => {
                if visible {
                    1800
                } else {
                    120
                }
            }
            3 if flashes < 6 => 180,
            _ => 86_400_000,
        };
        tokio::select! {
            changed = receiver.changed() => {
                if changed.is_err() { write(current.id, false).await; return; }
            }
            _ = sleep(Duration::from_millis(millis)), if current.id != 0 => {
                visible = !visible;
                flashes += 1;
                write(current.id, visible).await;
            }
        }
    }
}

#[cfg(test)]
mod led_tests {
    use super::*;
    #[tokio::test]
    async fn transitions_clear_old_effect_and_shutdown_clears_last_effect() {
        let (sender, receiver) = watch::channel(LedState::default());
        let (events, mut observed) = tokio::sync::mpsc::unbounded_channel();
        let task = tokio::spawn(led_worker_with(receiver, move |id, visible| {
            if id != 0 {
                let _ = events.send((id, visible));
            }
            std::future::ready(())
        }));
        sender.send_replace(LedState { id: 2, pulse: 1 });
        assert_eq!(
            tokio::time::timeout(Duration::from_secs(1), observed.recv())
                .await
                .unwrap(),
            Some((2, true))
        );
        sender.send_replace(LedState { id: 5, pulse: 0 });
        assert_eq!(observed.recv().await, Some((2, false)));
        assert_eq!(observed.recv().await, Some((5, true)));
        drop(sender);
        assert_eq!(observed.recv().await, Some((5, false)));
        task.await.unwrap();
    }
}
