//! Exact commands that do not require a model decision.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum FastCommand {
    StopAlarm,
    Time,
    Date,
    Pause,
    Resume,
    Stop,
    Next,
    Previous,
    Random,
}

pub fn parse(text: &str) -> Option<FastCommand> {
    let normalized: String = text
        .chars()
        .filter(|c| !c.is_whitespace() && !"，。！？,.!?、".contains(*c))
        .map(|c| match c {
            '\u{7231}' => '愛',
            '\u{5b66}' => '學',
            '\u{5e2e}' => '幫',
            '\u{8bf7}' => '請',
            '\u{4e50}' => '樂',
            '\u{5173}' => '關',
            '\u{95ed}' => '閉',
            '\u{95f9}' => '鬧',
            '\u{949f}' => '鐘',
            '\u{6682}' => '暫',
            '\u{7ee7}' => '繼',
            '\u{7eed}' => '續',
            '\u{6362}' => '換',
            '\u{8fc7}' => '過',
            '\u{73b0}' => '現',
            '\u{51e0}' => '幾',
            '\u{70b9}' => '點',
            '\u{968f}' => '隨',
            '\u{673a}' => '機',
            '\u{4ec0}' => '什',
            '\u{4e48}' => '麼',
            '\u{53f7}' => '號',
            _ => c,
        })
        .collect();
    let mut text = normalized.as_str();
    for prefix in ["小愛同學", "小愛", "麻煩你", "麻煩", "請你", "請", "幫我"] {
        if let Some(rest) = text.strip_prefix(prefix) {
            text = rest;
        }
    }
    use FastCommand::*;
    Some(match text {
        "關掉" | "把鬧鐘關掉" | "關鬧鐘" | "關掉鬧鐘" | "關閉鬧鐘" | "停止鬧鐘" | "鬧鐘關掉"
        | "停止本次響鈴" => StopAlarm,
        "現在幾點" | "現在時間" | "幾點了" | "現在幾點了" | "報時" | "告訴我現在幾點" => Time,
        "今天幾號" | "今天日期" | "今天是幾號" | "今天幾月幾號" => Date,
        "暫停" | "暫停音樂" | "暫停播放" | "音樂暫停" | "先暫停" | "先停一下音樂" | "音樂先停一下" => Pause,
        "繼續播放" | "繼續播音樂" | "繼續播放音樂" | "音樂繼續" | "繼續放歌" | "恢復播放" => Resume,
        "停止播放" | "停止音樂" | "停止播放音樂" => Stop,
        "下一首" | "換一首" | "換首歌" | "跳過這首" | "換下一首" | "切下一首" | "下一首歌" => Next,
        "上一首" | "回上一首" | "上一首歌" => Previous,
        "播音樂" | "撥音樂" | "播放音樂" | "放音樂" | "放點音樂" | "隨機播放" | "隨機播音樂" | "來點音樂" | "放首歌" | "放個音樂" | "隨便放點音樂" => {
            Random
        }
        _ => return None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn colloquial_commands_keep_negation_and_chat_out() {
        assert_eq!(parse("小愛，幫我來點音樂。"), Some(FastCommand::Random));
        assert_eq!(parse("音樂先停一下"), Some(FastCommand::Pause));
        assert_eq!(parse("恢復播放"), Some(FastCommand::Resume));
        assert_eq!(parse("換下一首"), Some(FastCommand::Next));
        for text in ["不要來點音樂", "如果換下一首", "為什麼音樂先停一下", "來點音樂是什麼意思"] {
            assert_eq!(parse(text), None, "{text}");
        }
    }
    #[test]
    fn exact_commands_and_asr_variants() {
        assert_eq!(parse("小愛同學，請幫我撥音樂。"), Some(FastCommand::Random));
        assert_eq!(parse("\u{6682}停音\u{4e50}"), Some(FastCommand::Pause));
        assert_eq!(parse("現在幾點？"), Some(FastCommand::Time));
        assert_eq!(parse("小愛同學，關掉。"), Some(FastCommand::StopAlarm));
        for text in [
            "喝水鬧鐘關掉",
            "七點的鬧鐘關掉",
            "不要關掉鬧鐘",
            "不要暫停",
            "如果下一首",
            "暫停是什麼",
            "講個播放音樂的笑話",
            "播放周杰倫",
            "我花了一百元",
        ] {
            assert_eq!(parse(text), None, "{text}");
        }
    }
}
