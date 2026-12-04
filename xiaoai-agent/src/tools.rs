use std::sync::Arc;

use anyhow::Context;
use chrono::Datelike;
use chrono_tz::Tz;
use rig_core::completion::ToolDefinition;
use rig_core::tool::Tool;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use tokio::sync::Mutex;

use crate::agent::AgentControl;
use crate::config::{timeout_duration, AppConfig};
use crate::music::MusicService;
pub use crate::native_speaker::NativeSpeaker;
use crate::weather::WeatherService;

#[derive(Debug, thiserror::Error)]
#[error("{0}")]
pub struct ToolCallError(String);

impl From<anyhow::Error> for ToolCallError {
    fn from(value: anyhow::Error) -> Self {
        Self(value.to_string())
    }
}

fn definition(name: &str, description: &str, properties: Value) -> ToolDefinition {
    ToolDefinition {
        name: name.to_string(),
        description: description.to_string(),
        parameters: json!({
            "type": "object",
            "properties": properties,
        }),
    }
}

fn as_json_text(value: Value) -> String {
    serde_json::to_string(&value).unwrap_or_else(|_| "{}".to_string())
}

#[derive(Clone)]
pub struct SetRoomLight {
    config: Arc<AppConfig>,
    control: Arc<Mutex<AgentControl>>,
}
impl SetRoomLight {
    pub fn new(config: Arc<AppConfig>, control: Arc<Mutex<AgentControl>>) -> Self {
        Self { config, control }
    }
}
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SetRoomLightArgs {
    light: String,
    on: bool,
}
impl Tool for SetRoomLight {
    const NAME: &'static str = "set_room_light";
    type Error = ToolCallError;
    type Args = SetRoomLightArgs;
    type Output = String;
    async fn definition(&self, _: String) -> ToolDefinition {
        ToolDefinition {
            name: Self::NAME.into(),
            description: "將大燈或玄關燈設為指定狀態。這是推定狀態；禁止自動重試、禁止直接操作通斷器。目標不明確時先詢問。".into(),
            parameters: json!({"type":"object", "properties": {
                "light": {"type":"string", "enum":["dadeng","xuanguan"], "description":"dadeng 為大燈，xuanguan 為玄關燈"},
                "on": {"type":"boolean", "description":"true 開燈，false 關燈"}
            }, "required":["light","on"], "additionalProperties":false}),
        }
    }
    async fn call(&self, args: Self::Args) -> Result<Self::Output, Self::Error> {
        let request = self.control.lock().await.current_request.clone();
        if crate::home_control::parse_command(&request) != Some((args.light.as_str(), args.on)) {
            return Err(ToolCallError(
                "這次沒有明確的燈光指令，請使用者重說；未執行動作。".into(),
            ));
        }
        if !matches!(args.light.as_str(), "dadeng" | "xuanguan") {
            return Err(ToolCallError("只能控制大燈或玄關燈".into()));
        }
        crate::home_control::control(&self.config.home_control, &args.light, args.on)
            .await
            .map_err(|_| ToolCallError("無法確認燈光控制結果；不可重試，請查看 HA。".into()))
    }
}

#[derive(Clone)]
pub struct GetCurrentTime {
    config: Arc<AppConfig>,
}

impl GetCurrentTime {
    pub fn new(config: Arc<AppConfig>) -> Self {
        Self { config }
    }
}

#[derive(Debug, Deserialize)]
pub struct TimeArgs {
    #[serde(default)]
    timezone: String,
}

impl Tool for GetCurrentTime {
    const NAME: &'static str = "get_current_time";
    type Error = ToolCallError;
    type Args = TimeArgs;
    type Output = String;

    async fn definition(&self, _: String) -> ToolDefinition {
        definition(
            Self::NAME,
            "查询当前时间。timezone 可以传 IANA 时区名，例如 Asia/Shanghai。",
            json!({"timezone": {"type": "string"}}),
        )
    }

    async fn call(&self, args: Self::Args) -> Result<Self::Output, Self::Error> {
        let tz_name = if args.timezone.trim().is_empty() {
            self.config.agent.timezone.clone()
        } else {
            args.timezone
        };
        let tz: Tz = tz_name.parse().unwrap_or(chrono_tz::Asia::Shanghai);
        let now = chrono::Utc::now().with_timezone(&tz);
        Ok(as_json_text(json!({
            "timezone": tz.name(),
            "date": now.format("%Y-%m-%d").to_string(),
            "time": now.format("%H:%M:%S").to_string(),
            "weekday": format!("{:?}", now.weekday()),
            "iso": now.to_rfc3339(),
        })))
    }
}

#[derive(Clone)]
pub struct GetWeather {
    service: WeatherService,
}

impl GetWeather {
    pub fn new(config: Arc<AppConfig>) -> Self {
        Self {
            service: WeatherService::new(config),
        }
    }
}

#[derive(Debug, Deserialize)]
pub struct WeatherArgs {
    #[serde(default)]
    location: Option<String>,
}

impl Tool for GetWeather {
    const NAME: &'static str = "get_weather";
    type Error = ToolCallError;
    type Args = WeatherArgs;
    type Output = String;

    async fn definition(&self, _: String) -> ToolDefinition {
        definition(
            Self::NAME,
            "查询天气预报。location 可传 QWeather location，例如 114.1,30.52；留空按当前 IP 定位。",
            json!({"location": {"type": ["string", "null"]}}),
        )
    }

    async fn call(&self, args: Self::Args) -> Result<Self::Output, Self::Error> {
        Ok(as_json_text(
            self.service
                .get_weather(args.location.as_deref().unwrap_or(""))
                .await,
        ))
    }
}

#[derive(Clone)]
pub struct WebSearch {
    config: Arc<AppConfig>,
    client: reqwest::Client,
}

impl WebSearch {
    pub fn new(config: Arc<AppConfig>) -> Self {
        Self {
            config,
            client: reqwest::Client::new(),
        }
    }
}

#[derive(Debug, Deserialize)]
pub struct WebSearchArgs {
    query: String,
    #[serde(default)]
    topic: String,
    #[serde(default)]
    time_range: String,
    #[serde(default)]
    max_results: Option<usize>,
}

impl Tool for WebSearch {
    const NAME: &'static str = "web_search";
    type Error = ToolCallError;
    type Args = WebSearchArgs;
    type Output = String;

    async fn definition(&self, _: String) -> ToolDefinition {
        definition(
            Self::NAME,
            "搜尋網路資訊。使用者詢問新聞、近期事件、即時資料或要求搜尋時使用。topic 為 general 或 news；time_range 為 day、week、month、year。",
            json!({
                "query": {"type": "string"},
                "topic": {"type": "string", "enum": ["general", "news"]},
                "time_range": {"type": "string", "enum": ["", "day", "week", "month", "year"]},
                "max_results": {"type": ["integer", "null"], "minimum": 1, "maximum": 10}
            }),
        )
    }

    async fn call(&self, args: Self::Args) -> Result<Self::Output, Self::Error> {
        let settings = &self.config.agent.web_search;
        if !settings.enabled {
            return Err(anyhow::anyhow!("agent.web_search.enabled is false").into());
        }
        if settings.api_key.trim().is_empty() {
            return Err(anyhow::anyhow!("agent.web_search.api_key is empty").into());
        }

        let query = args.query.trim();
        if query.is_empty() {
            return Err(anyhow::anyhow!("web search query is empty").into());
        }
        let topic = match args.topic.trim() {
            "news" => "news",
            _ => "general",
        };
        let max_results = args
            .max_results
            .unwrap_or(settings.max_results)
            .clamp(1, 10);
        let mut request = Map::new();
        request.insert("query".to_string(), json!(query));
        request.insert("topic".to_string(), json!(topic));
        request.insert(
            "search_depth".to_string(),
            json!(normalize_search_depth(&settings.search_depth)),
        );
        request.insert("max_results".to_string(), json!(max_results));
        request.insert("include_answer".to_string(), json!(true));
        request.insert("include_raw_content".to_string(), json!(false));
        request.insert("include_images".to_string(), json!(false));
        if matches!(args.time_range.trim(), "day" | "week" | "month" | "year") {
            request.insert(
                "time_range".to_string(),
                json!(args.time_range.trim().to_string()),
            );
        }

        let response = self
            .client
            .post(settings.tavily_url.trim())
            .header(reqwest::header::USER_AGENT, "mipod-voice-agent/0.1")
            .bearer_auth(settings.api_key.trim())
            .json(&request)
            .timeout(timeout_duration(settings.timeout_s))
            .send()
            .await
            .context("web search request failed")?;

        let status = response.status();
        let body = response
            .text()
            .await
            .context("failed to read Tavily search response")?;
        if !status.is_success() {
            return Err(anyhow::anyhow!(
                "web search request failed with status {status}: {}",
                truncate_chars(&body, 300)
            )
            .into());
        }
        let data: Value =
            serde_json::from_str(&body).context("invalid Tavily search response JSON")?;
        Ok(as_json_text(summarize_tavily_response(
            query,
            data,
            max_results,
        )))
    }
}

fn normalize_search_depth(value: &str) -> &'static str {
    match value.trim() {
        "advanced" => "advanced",
        _ => "basic",
    }
}

fn summarize_tavily_response(query: &str, data: Value, max_results: usize) -> Value {
    let results = data
        .get("results")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .take(max_results)
                .map(|item| {
                    json!({
                        "title": item.get("title").and_then(Value::as_str).unwrap_or(""),
                        "url": item.get("url").and_then(Value::as_str).unwrap_or(""),
                        "content": truncate_chars(
                            item.get("content").and_then(Value::as_str).unwrap_or(""),
                            160,
                        ),
                        "score": item.get("score"),
                        "published_date": item.get("published_date"),
                    })
                })
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    json!({
        "query": query,
        "answer": data.get("answer").and_then(Value::as_str).unwrap_or(""),
        "results": results,
    })
}

fn truncate_chars(text: &str, max_chars: usize) -> String {
    let mut output = String::new();
    for ch in text.trim().chars().take(max_chars) {
        output.push(ch);
    }
    if text.trim().chars().count() > max_chars {
        output.push_str("...");
    }
    output
}

#[derive(Clone)]
pub struct EndConversation {
    control: Arc<Mutex<AgentControl>>,
}

impl EndConversation {
    pub fn new(control: Arc<Mutex<AgentControl>>) -> Self {
        Self { control }
    }
}

#[derive(Debug, Deserialize)]
pub struct EndArgs {
    #[serde(default)]
    reason: String,
}

impl Tool for EndConversation {
    const NAME: &'static str = "end_conversation";
    type Error = ToolCallError;
    type Args = EndArgs;
    type Output = String;

    async fn definition(&self, _: String) -> ToolDefinition {
        definition(
            Self::NAME,
            "当用户表示再见、拜拜、不用帮忙了、结束对话、先这样时，结束当前音箱对话 session。",
            json!({"reason": {"type": "string"}}),
        )
    }

    async fn call(&self, args: Self::Args) -> Result<Self::Output, Self::Error> {
        let mut control = self.control.lock().await;
        control.should_end = true;
        control.end_reason = args.reason.clone();
        Ok(as_json_text(json!({
            "should_end": true,
            "reason": if args.reason.is_empty() { "user ended the conversation" } else { &args.reason },
        })))
    }
}

fn music_action_allowed(tool: &str, request: &str) -> bool {
    let normalized: String = request
        .chars()
        .map(|c| match c {
            '\u{4e50}' => '樂',
            '\u{542c}' => '聽',
            '\u{7ee7}' => '繼',
            '\u{7eed}' => '續',
            '\u{590d}' => '復',
            '\u{6362}' => '換',
            '\u{8fc7}' => '過',
            '\u{5173}' => '關',
            '\u{6682}' => '暫',
            '\u{522b}' => '別',
            '\u{4e3a}' => '為',
            '\u{4e48}' => '麼',
            '\u{8bb2}' => '講',
            '\u{8bf4}' => '說',
            '\u{8bdd}' => '話',
            '\u{7ecd}' => '紹',
            _ => c,
        })
        .collect();
    let request = normalized.as_str();
    if matches!(
        tool,
        "search_music_library" | "search_music_by_lyrics" | "search_my_playlists" | "get_music_status"
    ) {
        return true;
    }
    if matches!(tool, "pause_music_playback" | "stop_music_playback")
        && ["不要播了", "不用播了", "別播了", "不要再播"]
            .iter()
            .any(|w| request.contains(w))
    {
        return true;
    }
    let mut intent = request;
    for prefix in ["小愛同學", "小愛", "麻煩你", "麻煩", "請你", "請", "幫我"] {
        if let Some(rest) = intent.trim().strip_prefix(prefix) {
            intent = rest;
        }
    }
    if [
        "不要",
        "不用",
        "別",
        "如果",
        "假如",
        "怎麼",
        "如何",
        "為什麼",
        "講",
        "說",
        "介紹",
        "教我",
    ]
    .iter()
    .any(|w| intent.trim().starts_with(w))
    {
        return false;
    }
    let words: &[&str] = match tool {
        "play_music_query" | "play_random_music" => &[
            "播",
            "撥",
            "放歌",
            "放音樂",
            "聽歌",
            "想聽",
            "來首",
            "來一首",
        ],
        "add_music_to_play_queue" | "add_random_music_to_play_queue" => &["加入", "加到", "排入", "插播", "插撥", "播完", "接著播", "接下來播", "待播"],
        "stop_music_playback" => &["停止", "關掉音樂", "關音樂", "音樂關掉", "停播"],
        "pause_music_playback" => &["暫停", "先停", "停一下"],
        "resume_music_playback" => &["繼續", "恢復播放"],
        "play_next_music" => &["下一首", "換首", "換一首", "跳過"],
        "play_previous_music" => &["上一首"],
        _ => &[],
    };
    words.iter().any(|w| request.contains(w))
}

#[cfg(test)]
mod action_guard_tests {
    use super::music_action_allowed as allowed;
    #[test]
    fn unrelated_or_negated_requests_cannot_mutate_music() {
        for request in [
            "講個笑話",
            "現在幾點",
            "不要播放音樂",
            "如果播放音樂會怎樣",
            "怎麼播放音樂",
        ] {
            assert!(!allowed("play_random_music", request));
        }
        assert!(allowed("play_random_music", "小愛同學幫我撥音樂"));
        assert!(allowed("play_music_query", "我想聽周杰倫的歌"));
        assert!(allowed("add_music_to_play_queue", "這首播完播晴天"));
        assert!(allowed("add_music_to_play_queue", "插撥晴天"));
        assert!(!allowed("add_music_to_play_queue", "不要插播晴天"));
        assert!(allowed("pause_music_playback", "暫停"));
        assert!(allowed("pause_music_playback", "\u{6682}停"));
        assert!(!allowed("play_music_query", "講個播放音樂的笑話"));
        assert!(!allowed("play_next_music", "暫停"));
        assert!(allowed("play_music_query", "播放故事這首歌"));
        assert!(allowed("play_music_query", "播放如果可以"));
        assert!(allowed("pause_music_playback", "不要播了"));
        assert!(allowed("get_music_status", "現在播什麼"));
    }
}

macro_rules! music_tool {
    ($tool:ident, $args:ty, $name:literal, $desc:literal, $schema:expr, $body:expr) => {
        #[derive(Clone)]
        pub struct $tool {
            music: Arc<MusicService>,
            control: Arc<Mutex<AgentControl>>,
        }

        impl $tool {
            pub fn new(music: Arc<MusicService>, control: Arc<Mutex<AgentControl>>) -> Self {
                Self { music, control }
            }
        }

        impl Tool for $tool {
            const NAME: &'static str = $name;
            type Error = ToolCallError;
            type Args = $args;
            type Output = String;

            async fn definition(&self, _: String) -> ToolDefinition {
                definition(Self::NAME, $desc, $schema)
            }

            async fn call(&self, args: Self::Args) -> Result<Self::Output, Self::Error> {
                let request = self.control.lock().await.current_request.clone();
                if !music_action_allowed(Self::NAME, &request) {
                    return Err(ToolCallError(
                        "這次沒有明確要求這項音樂操作，請使用者重說；未執行動作。".into(),
                    ));
                }
                let value = ($body)(self.music.clone(), args).await;
                Ok(as_json_text(value))
            }
        }
    };
}

#[derive(Debug, Deserialize)]
pub struct SearchMusicArgs {
    query: String,
    #[serde(default = "default_limit")]
    limit: usize,
}

fn default_limit() -> usize {
    5
}

music_tool!(
    SearchMusic,
    SearchMusicArgs,
    "search_music_library",
    "搜尋設定中的音樂服務（包含 Spotify），回傳候選歌曲與 id。用於查詢歌曲、歌手或版本。",
    json!({
        "query": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 20}
    }),
    |music: Arc<MusicService>, args: SearchMusicArgs| async move {
        music.search(&args.query, args.limit).await
    }
);

#[derive(Debug, Deserialize)]
pub struct PersonalPlaylistArgs {
    #[serde(default)]
    query: String,
    #[serde(default)]
    owned_only: bool,
}

music_tool!(
    SearchMyPlaylists,
    PersonalPlaylistArgs,
    "search_my_playlists",
    "讀取目前 Spotify 帳號建立或收藏的個人歌單。query 可填歌單名稱片段，留空列出歌單；owned_only=true 只列自己建立的。回傳 name、id、owned、track_count。播放我的歌單時先查詢，只有找到唯一目標或使用者選定後，才把結果 id 傳給 play_music_query 的 song_id。不能拿公開搜尋結果冒充個人歌單。",
    json!({"query":{"type":"string"},"owned_only":{"type":"boolean"}}),
    |music: Arc<MusicService>, args: PersonalPlaylistArgs| async move {
        music.personal_playlists(&args.query, args.owned_only).await
    }
);

#[derive(Debug, Deserialize)]
pub struct EmptyArgs {}

music_tool!(
    RequestMusicLoginCode,
    EmptyArgs,
    "request_music_login_code",
    "向配置的网易云手机号发送短信验证码。用户想登录网易云、授权音乐会员或获取验证码时调用。",
    json!({}),
    |music: Arc<MusicService>, _args: EmptyArgs| async move { music.request_login_code().await }
);

#[derive(Debug, Deserialize)]
pub struct LoginCodeArgs {
    code: String,
}

music_tool!(
    SubmitMusicLoginCode,
    LoginCodeArgs,
    "submit_music_login_code",
    "提交用户报出的网易云短信验证码，完成登录；cookie 只在本次进程内保存，不写磁盘。",
    json!({"code": {"type": "string"}}),
    |music: Arc<MusicService>, args: LoginCodeArgs| async move {
        music.submit_login_code(&args.code).await
    }
);

music_tool!(
    SearchMusicByLyrics,
    SearchMusicArgs,
    "search_music_by_lyrics",
    "依使用者提供的歌詞片段搜尋 Spotify 候選與網路歌詞來源。query 只能填實際聽到的歌詞，不可自行補寫歌詞。結果可能不唯一；比對 sources 與 tracks 的歌名歌手，未明確對應先列最多三個候選請選擇。使用者只問歌名時不可播放；明確要求播放且來源能確認唯一目標後，才把候選 id 交給 play_music_query 或 add_music_to_play_queue。找不到就說明，不可猜歌名。",
    json!({"query":{"type":"string"},"limit":{"type":"integer"}}),
    |music: Arc<MusicService>, args: SearchMusicArgs| async move { music.search_lyrics(&args.query).await }
);

#[derive(Debug, Deserialize)]
pub struct PlayMusicArgs {
    #[serde(default)]
    query: String,
    #[serde(default)]
    song_id: String,
}

music_tool!(
    PlayMusicQuery,
    PlayMusicArgs,
    "play_music_query",
    "使用設定中的音樂服務（包含 Spotify）點歌並開始播放。query 可填歌手與曲名，例如周杰倫 晴天；song_id 可填搜尋結果的 id 或 Spotify URI。",
    json!({
        "query": {"type": "string"},
        "song_id": {"type": "string"}
    }),
    |music: Arc<MusicService>, args: PlayMusicArgs| async move { music.play_query(&args.query, &args.song_id).await }
);

#[derive(Debug, Deserialize)]
pub struct AddMusicArgs {
    #[serde(default)]
    queries: String,
    #[serde(default)]
    song_ids: String,
}

music_tool!(
    AddMusicToQueue,
    AddMusicArgs,
    "add_music_to_play_queue",
    "將指定歌曲插入手動點歌佇列；目前歌曲播完後，依插入順序優先播放，再接回原本的隨機歌曲。queries 與 song_ids 可用換行或分號分隔。",
    json!({
        "queries": {"type": "string"},
        "song_ids": {"type": "string"}
    }),
    |music: Arc<MusicService>, args: AddMusicArgs| async move { music.add_to_queue(&args.queries, &args.song_ids).await }
);

#[derive(Debug, Deserialize)]
pub struct RandomMusicArgs {
    #[serde(default = "default_random_count")]
    count: usize,
}

fn default_random_count() -> usize {
    10
}

music_tool!(
    AddRandomMusicToQueue,
    RandomMusicArgs,
    "add_random_music_to_play_queue",
    "從目前音樂服務隨機選歌加入佇列。Spotify 從華語、全球、日本三份熱門榜各前50首混合抽歌。",
    json!({"count": {"type": "integer", "minimum": 1, "maximum": 100}}),
    |music: Arc<MusicService>, args: RandomMusicArgs| async move { music.add_random(args.count).await }
);

music_tool!(
    PlayRandomMusic,
    RandomMusicArgs,
    "play_random_music",
    "隨機選歌並開始播放，用於隨機播放、隨便播、放點音樂。Spotify 從華語榜、全球前50、日本前50各取前50首，混合隨機並持續循環，直到暫停或停止。「幫我播音樂／幫我撥音樂」也呼叫此工具，不必指定歌曲。",
    json!({"count": {"type": "integer", "minimum": 1, "maximum": 100}}),
    |music: Arc<MusicService>, args: RandomMusicArgs| async move { music.play_random(args.count).await }
);

music_tool!(
    StopMusicPlayback,
    EmptyArgs,
    "stop_music_playback",
    "停止目前音樂播放，支援 Spotify。",
    json!({}),
    |music: Arc<MusicService>, _args: EmptyArgs| async move { music.stop().await }
);

music_tool!(
    PauseMusicPlayback,
    EmptyArgs,
    "pause_music_playback",
    "暫停目前音樂，保留曲目與佇列，支援 Spotify。",
    json!({}),
    |music: Arc<MusicService>, _args: EmptyArgs| async move { music.pause().await }
);

music_tool!(
    ResumeMusicPlayback,
    EmptyArgs,
    "resume_music_playback",
    "繼續播放剛才暫停的音樂，支援 Spotify。",
    json!({}),
    |music: Arc<MusicService>, _args: EmptyArgs| async move { music.resume().await }
);

music_tool!(
    PlayNextMusic,
    EmptyArgs,
    "play_next_music",
    "播放佇列中的下一首歌曲，支援 Spotify。",
    json!({}),
    |music: Arc<MusicService>, _args: EmptyArgs| async move { music.next().await }
);

music_tool!(
    PlayPreviousMusic,
    EmptyArgs,
    "play_previous_music",
    "播放上一首歌曲，支援 Spotify。",
    json!({}),
    |music: Arc<MusicService>, _args: EmptyArgs| async move { music.previous().await }
);

music_tool!(
    GetMusicStatus,
    EmptyArgs,
    "get_music_status",
    "查詢音響目前的音樂狀態（包含已配對的 Spotify），回傳播放、暫停狀態與曲名。",
    json!({}),
    |music: Arc<MusicService>, _args: EmptyArgs| async move { music.status().await }
);

#[allow(dead_code)]
#[derive(Debug, Serialize)]
struct ToolOutput(Value);
