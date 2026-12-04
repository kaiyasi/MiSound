use crate::config::HomeControlConfig;
use serde::Deserialize;
use std::time::Duration;

// Only complete, unambiguous commands are accepted. Never infer a toggle.
pub fn parse_command(text: &str) -> Option<(&'static str, bool)> {
    let mut text: String = text
        .chars()
        .filter(|c| !c.is_whitespace() && !"，。！？,.!?、".contains(*c))
        .map(|c| match c {
            '\u{5f00}' => '開',
            '\u{5173}' => '關',
            '\u{706f}' => '燈',
            '\u{95ed}' => '閉',
            '\u{5e2e}' => '幫',
            '\u{7231}' => '愛',
            '\u{5b66}' => '學',
            '\u{542f}' => '啟',
            '\u{5367}' => '臥',
            '\u{95f4}' => '間',
            _ => c,
        })
        .collect();
    for (alias, name) in [
        ("臥室的大燈", "大燈"),
        ("臥室大燈", "大燈"),
        ("臥室打燈", "大燈"),
        ("旋關燈", "玄關燈"),
        ("神關燈", "玄關燈"),
        ("房間的大燈", "大燈"),
        ("房間大燈", "大燈"),
        ("主燈", "大燈"),
    ] {
        text = text.replace(alias, name);
    }
    for prefix in ["小愛同學", "小愛", "請你", "請", "幫我", "麻煩你", "麻煩"] {
        if let Some(rest) = text.strip_prefix(prefix) {
            text = rest.to_string();
        }
    }
    for suffix in ["謝謝", "好嗎", "可以嗎", "一下", "吧"] {
        if let Some(rest) = text.strip_suffix(suffix) {
            text = rest.to_string();
        }
    }
    for (name, slug) in [("大燈", "dadeng"), ("玄關燈", "xuanguan")] {
        for (verb, on) in [
            ("開", true),
            ("開啟", true),
            ("打開", true),
            ("關", false),
            ("關閉", false),
            ("關掉", false),
        ] {
            if text == format!("{verb}{name}")
                || text == format!("把{name}{verb}")
                || text == format!("{name}{verb}")
                || text == format!("把{name}{verb}起來")
                || text == format!("{verb}一下{name}")
            {
                return Some((slug, on));
            }
        }
    }
    None
}

pub fn parse_commands(text: &str) -> Vec<(&'static str, bool)> {
    if let Some(command) = parse_command(text) {
        return vec![command];
    }
    let text = text.replace("神關燈", "玄關燈").replace("旋關燈", "玄關燈");
    for pair in [
        "大燈跟玄關燈",
        "大燈和玄關燈",
        "大燈與玄關燈",
        "大燈、玄關燈",
        "玄關燈跟大燈",
        "玄關燈和大燈",
        "兩盞燈",
        "兩個燈",
        "所有燈",
    ] {
        if text.contains(pair) {
            let collapsed = text.replace(pair, "大燈");
            if let Some(("dadeng", on)) = parse_command(&collapsed) {
                return vec![("dadeng", on), ("xuanguan", on)];
            }
        }
    }
    Vec::new()
}

// Confirmation must name the same target and desired state; a bare yes is insufficient.
pub fn parse_confirmation(text: &str) -> Option<(&'static str, bool)> {
    let normalized: String = text
        .chars()
        .filter(|c| !c.is_whitespace() && !"，。！？,.!?、".contains(*c))
        .map(|c| match c {
            '\u{7231}' => '愛',
            '\u{5b66}' => '學',
            '\u{786e}' => '確',
            '\u{8ba4}' => '認',
            _ => c,
        })
        .collect();
    let text = normalized
        .strip_prefix("小愛同學")
        .or_else(|| normalized.strip_prefix("小愛"))
        .unwrap_or(&normalized);
    parse_command(text.strip_prefix("確認")?)
}

#[derive(Deserialize)]
struct Reply {
    ok: bool,
    text: String,
}

pub async fn control(config: &HomeControlConfig, slug: &str, on: bool) -> anyhow::Result<String> {
    anyhow::ensure!(
        config.enabled && !config.token.is_empty(),
        "home control is not configured"
    );
    let client = reqwest::Client::builder()
        .user_agent("mipod-voice-agent/0.1")
        .timeout(Duration::from_secs(45))
        .redirect(reqwest::redirect::Policy::none())
        .build()?;
    // No retries: a timeout can occur after a physical pulse has already started.
    let response = client
        .post(&config.url)
        .bearer_auth(&config.token)
        .json(&serde_json::json!({"light": slug, "on": on}))
        .send()
        .await?;
    let status = response.status();
    if !status.is_success() && status.as_u16() != 409 {
        anyhow::bail!("home control failed with HTTP {}", status.as_u16());
    }
    let reply: Reply = response.json().await?;
    if !reply.ok && reply.text.trim().is_empty() {
        return Ok("無法確認燈光狀態，請查看 HA。".into());
    }
    Ok(reply.text)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn confirmation_requires_explicit_target_and_state() {
        assert_eq!(parse_confirmation("確認開大燈"), Some(("dadeng", true)));
        assert_eq!(
            parse_confirmation("小愛同學，確認關玄關燈。"),
            Some(("xuanguan", false))
        );
        for text in [
            "好",
            "確認",
            "開大燈",
            "不要確認開大燈",
            "確認不要開大燈",
            "講個笑話",
        ] {
            assert_eq!(parse_confirmation(text), None);
        }
    }
    #[test]
    fn familiar_aliases_and_explicit_two_light_commands() {
        assert_eq!(parse_command("打開臥室大燈"), Some(("dadeng", true)));
        assert_eq!(parse_command("打開臥室打燈"), Some(("dadeng", true)));
        assert_eq!(
            parse_commands("把大燈跟玄關燈關掉"),
            vec![("dadeng", false), ("xuanguan", false)]
        );
        assert!(parse_commands("不要把大燈跟玄關燈關掉").is_empty());
        assert!(parse_commands("如果把兩盞燈打開呢").is_empty());
    }
    #[test]
    fn exact_light_commands_only() {
        assert_eq!(parse_command("請幫我開大燈。"), Some(("dadeng", true)));
        assert_eq!(parse_command("小愛，開大燈"), Some(("dadeng", true)));
        assert_eq!(parse_command("把玄關燈關閉"), Some(("xuanguan", false)));
        assert_eq!(
            parse_command("\u{5173}\u{95ed}\u{7384}\u{5173}\u{706f}"),
            Some(("xuanguan", false))
        );
        for text in [
            "不要開大燈",
            "開大燈再關大燈",
            "大燈是開的嗎",
            "關玄關",
            "開燈",
            "如果天黑就開大燈",
        ] {
            assert_eq!(parse_command(text), None, "{text}");
        }
    }
}

#[cfg(test)]
mod natural_command_tests {
    use super::parse_command;
    #[test]
    fn natural_forms_are_explicit_and_keep_negation() {
        assert_eq!(parse_command("幫我把大燈打開好嗎"), Some(("dadeng", true)));
        assert_eq!(parse_command("請開一下玄關燈"), Some(("xuanguan", true)));
        assert_eq!(parse_command("把大燈關起來"), Some(("dadeng", false)));
        for text in ["不要把大燈打開", "如果把大燈打開", "你會把大燈打開嗎", "講個開一下大燈的笑話"] {
            assert_eq!(parse_command(text), None, "{text}");
        }
    }
}
