use std::env;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use anyhow::{bail, Context};
use reqwest::Client;
use tokio::fs::OpenOptions;
use tokio::io::AsyncWriteExt;
use tokio::process::Command;
use tokio::time::timeout;

use crate::config::AzureTtsConfig;

const AUDIO_OUTPUT_FORMAT: &str = "riff-24khz-16bit-mono-pcm";
static TEMP_FILE_SEQUENCE: AtomicU64 = AtomicU64::new(0);

#[derive(Clone)]
pub struct AzureTts {
    config: AzureTtsConfig,
}

impl AzureTts {
    pub fn new(config: AzureTtsConfig) -> Self {
        Self { config }
    }

    pub async fn speak(&self, text: &str) -> anyhow::Result<()> {
        let region = self.config.region.trim();
        if !valid_region(region) {
            bail!("Azure Speech region is empty or invalid");
        }
        let key = env::var(&self.config.key_env)
            .with_context(|| format!("environment variable {} is not set", self.config.key_env))?;
        if key.trim().is_empty() {
            bail!("Azure Speech key environment variable is empty");
        }

        let ssml = make_ssml(&self.config.voice, text);
        let endpoint = format!("https://{region}.tts.speech.microsoft.com/cognitiveservices/v1");
        let client = Client::builder()
            .timeout(Duration::from_secs_f64(self.config.timeout_s.max(0.1)))
            .build()
            .context("failed to create Azure Speech HTTP client")?;
        let response = client
            .post(endpoint)
            .header("Ocp-Apim-Subscription-Key", key)
            .header("Content-Type", "application/ssml+xml")
            .header("X-Microsoft-OutputFormat", AUDIO_OUTPUT_FORMAT)
            .header("User-Agent", "xiaoai-agent")
            .body(ssml)
            .send()
            .await
            .context("Azure Speech request failed")?;
        let status = response.status();
        if !status.is_success() {
            bail!("Azure Speech returned HTTP status {status}");
        }
        let audio = response
            .bytes()
            .await
            .context("failed to read Azure Speech audio response")?;
        if audio.is_empty() {
            bail!("Azure Speech returned an empty audio response");
        }

        let path = write_temp_audio(&audio).await?;
        let playback = timeout(
            Duration::from_secs_f64(self.config.timeout_s.max(0.1)),
            Command::new(&self.config.player_path)
                .arg("-q")
                .arg(&path)
                .kill_on_drop(true)
                .status(),
        )
        .await;
        let remove_result = tokio::fs::remove_file(&path).await;

        let status = match playback {
            Ok(result) => result.context("failed to start Azure TTS audio playback")?,
            Err(_) => bail!("Azure TTS audio playback timed out"),
        };
        if !status.success() {
            bail!("Azure TTS audio player exited with status {status}");
        }
        remove_result.context("failed to remove temporary Azure TTS audio")?;
        Ok(())
    }
}

async fn write_temp_audio(audio: &[u8]) -> anyhow::Result<PathBuf> {
    let directory = env::temp_dir();
    for _ in 0..8 {
        let sequence = TEMP_FILE_SEQUENCE.fetch_add(1, Ordering::Relaxed);
        let path = directory.join(format!(
            "xiaoai-azure-tts-{}-{sequence}.wav",
            std::process::id()
        ));
        let file = match OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&path)
            .await
        {
            Ok(file) => file,
            Err(err) if err.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(err) => return Err(err).context("failed to create temporary Azure TTS audio"),
        };
        let mut file = file;
        file.write_all(audio)
            .await
            .context("failed to save temporary Azure TTS audio")?;
        file.flush()
            .await
            .context("failed to flush temporary Azure TTS audio")?;
        return Ok(path);
    }
    bail!("failed to allocate a unique temporary Azure TTS audio path")
}

fn valid_region(region: &str) -> bool {
    !region.is_empty()
        && region
            .chars()
            .all(|character| character.is_ascii_alphanumeric() || character == '-')
}

fn make_ssml(voice: &str, text: &str) -> String {
    format!(
        "<speak version=\"1.0\" xml:lang=\"zh-TW\"><voice name=\"{}\">{}</voice></speak>",
        escape_xml(voice),
        escape_xml(text)
    )
}

fn escape_xml(value: &str) -> String {
    let mut escaped = String::with_capacity(value.len());
    for character in value.chars() {
        match character {
            '&' => escaped.push_str("&amp;"),
            '<' => escaped.push_str("&lt;"),
            '>' => escaped.push_str("&gt;"),
            '"' => escaped.push_str("&quot;"),
            '\'' => escaped.push_str("&apos;"),
            '\u{9}' | '\u{A}' | '\u{D}' => escaped.push(character),
            character if character >= '\u{20}' => escaped.push(character),
            _ => {}
        }
    }
    escaped
}

#[cfg(test)]
mod tests {
    use super::{escape_xml, make_ssml, valid_region};

    #[test]
    fn escapes_text_and_voice_for_ssml() {
        assert_eq!(
            make_ssml("zh-TW-HsiaoChenNeural", "A & B < C"),
            "<speak version=\"1.0\" xml:lang=\"zh-TW\"><voice name=\"zh-TW-HsiaoChenNeural\">A &amp; B &lt; C</voice></speak>"
        );
        assert_eq!(escape_xml("x\u{1}y"), "xy");
    }

    #[test]
    fn validates_region_as_a_dns_label() {
        assert!(valid_region("eastasia"));
        assert!(valid_region("southeast-asia2"));
        assert!(!valid_region(""));
        assert!(!valid_region("eastasia/path"));
    }
}
