# 語音接管：燈光控制與 OpenCode 聊天

喚醒詞與麥克風陣列處理由原生 `mipns` 保留，喚醒後 PCM 交給自訂 Agent：

1. 音響透過 HTTPS 將音訊送到 `home.example.com/api/mipod_voice/v1/audio/transcriptions`。
2. HA 的限定憑證介面轉送到 NAS 的 `mipod-asr` 容器，以 CPU 執行 Whisper small int8。
3. 明確的開／關大燈、玄關燈指令直接呼叫 HA；其他語句交給 OpenCode Go DeepSeek V4.1 Flash。
4. LLM 的 `set_room_light` 工具也只能控制這兩盞燈，沿用 HA 的推定狀態與不明狀態保護。
5. 朗讀使用原生 TTS；有 Azure 資源金鑰後才啟用臺灣語音。

限定憑證不能呼叫任意 HA 服務。金鑰只放在權限 600 的私密檔案，
本機 `.runtime/voice-private` 與編譯產物 `.runtime/voice-build` 均忽略版本控制。
NAS 設定位於 `~/services/mipod-voice`。

`install-speaker.py` 僅安裝並驗證設定；不會啟動接管。
真正切換必須透過 `/data/open-xiaoai/start-agent.sh start`，遵守專案 AGENTS.md 的
PCM、socket bind mount、原生 TTS 與麥克風所有權要求。
狀態：`/data/open-xiaoai/start-agent.sh status`。
還原：移除 `/data/open-xiaoai/enabled` 後執行 `start-agent.sh stop`。

錯誤或逾時不重送控制。HTTP 介面會等待 HA 腳本結束並檢查推定狀態，
但設備沒有燈具實際亮滅感測器，仍不能把推定狀態當成物理確認。
手動按開關或用米家直接控制後，可能需要在 HA 校正。

OpenCode 額度耗盡時沿用原有還原原生小愛的設定；還原後自訂 HA 語音控制暫停。
NAS 或校園網路中斷時，辨識與 HA 控制無法使用；SSH 通道可用時仍能手動還原。

相容性：faster-whisper 1.2.1 與 PyAV 19 的 `av.open(metadata_errors=...)`
不相容，容器限制使用 PyAV 15–16。

## HA 對話紀錄

啟用 `conversation_log.enabled` 並設定 `conversation_log.url` 為既有 HA 網域的
`/api/mipod_voice/conversation`。上報沿用 `home_control.token`／`token_env` 的限制權限憑證，
不需要 HA 管理員憑證。麥克風仍由原廠 mipns 唯一持有，沒有新增錄音來源。

音響在 ASR 完成、回覆就緒與朗讀完成時，以同一個隨機 turn ID 更新文字紀錄。
模型、辨識或朗讀錯誤與被新喚醒打斷的對話也會標示狀態。背景佇列最多 32 個事件，
HTTP 逾時三秒；上報失敗只寫警告，不阻塞語音回應。`--text` 測試模式不冒充實際麥克風對話。

HA 元件保存最近 100 筆文字於 `.storage/mipod_voice_conversations`，五秒合併寫入 NAS。
不保存音訊。`sensor.mipod_voice_conversations` 提供畫面資料，應加入 recorder 排除名單，
避免每次更新重複把完整文字歷史寫進 SQL。GET／DELETE 歷史入口需要正式 HA 登入；
音響限制權限憑證只能上報，不能讀取或清除歷史。

`setup-conversation-dashboard.py` 在 HA 容器內透過現有登入建立側邊欄頁面：
`https://home.example.com/mipod-conversations/history`。頁面顯示最新 50 筆的辨識文字、回覆、時間與狀態，
並有需要確認的清除按鈕。服務 `mipod_voice.clear_conversations` 可清除紀錄。

只會保存啟用後的新對話，先前沒有保存的回覆無法補回。
自動測試資料會明確標為 test，驗證後僅刪除該筆測試資料，不清除真實對話。


### 語音可靠度修正（2026-10-19）

ASR 不再使用開關燈範例或燈具 hotwords，避免把安靜或不完整的音訊補成設備指令。
固定 temperature=0，並檢查每段 avg_logprob、no_speech_prob 與 compression_ratio；
任一段可疑就拒絕整句，避免移除否定詞後留下可執行指令。這些分數不是校準過的正確率。
`MIPOD_ASR_MODEL` 可選擇模型，預設 small；較大模型應先獨立測試延遲與辨識品質。

燈光改成兩階段確認：先說「開大燈」，助理覆誦後，60 秒內說「確認開大燈」。
必須確認同一盞燈及同一個開關狀態；其他輸入會取消待確認操作，結束對話也會清除。
只有明確燈光指令能建立待確認操作。LLM 不可從其他聊天內容產生燈光操作。
音樂工具也會依目前這次請求限制操作種類，不使用歷史聊天作為新的操作授權；
未包含操作詞、包含否定或假設時請重說，不執行。此規則較保守，可能要求改用明確說法。

`python3 deploy/voice-takeover/test_asr_policy.py` 測試完整語句拒絕與否定詞保留。
記帳尚未實作；新增時必須設計覆誦金額、收支、項目及確認寫入，不能只加一段提示就自動記帳。


2026-10-19 辨識更新：NAS 正式 ASR 已改用 large-v3-turbo（CPU int8、4 執行緒、容器記憶體上限 6 GiB），
設定保存在 `~/services/mipod-voice/compose.yaml`，原設定為 `compose.yaml.before-accuracy`。
既有合成笑話音檔及燈光音檔測試：small 將玄關燈辨識錯字；large-v3-turbo 辨識正確，
正式服務測得兩段分別約 7.7 / 8.4 秒，無聲音訊回傳空字串。這是固定測試音檔，不代表實際環境正確率。
較大模型不會增加 OpenCode token；待實際語音測試確認環境表現。
音響已加入兩階段燈光確認，請在同一輪對話中直接回答確認句；重新喚醒或對話逾時會清除待確認操作。
舊音響程式備份可能以 `.gz` 無損保存，還原前須先解壓縮到暫存程式再透過啟動器切換。


2026-10-19 速度與燈效更新：ASR 保留 large-v3-turbo、beam_size=5 與原可靠度檢查，
以 `MIPOD_ASR_THREADS=8` 和容器 CPU 上限 8 加速；正式端點兩段既有音檔約 6.2 / 6.3 秒，
之前約 7.7 / 8.4 秒。較小 beam 或 chunk_length 沒有改善，未採用。
常用時間、日期、暫停、繼續、停止、上一首、下一首及混合榜單隨機播放改成完整句型精確比對，
直接呼叫原本服務，不需要 LLM；模糊、否定、假設或指定曲名仍不走快速路徑。
`device.led_animations=true` 啟用等候慢閃、處理節奏閃、錯誤三次短閃，
收音與朗讀保留原生效果。LED 使用單一背景工作序列切換，關閉上一個效果再開新效果，
不在語音流程等待外部 LED 指令；尊重原生靜默旗標，結束時關閉效果。
新增 ASR 耗時紀錄，方便區分辨識、模型與朗讀延遲。


2026-10-19 依使用者要求，`home_control.require_confirmation=false`（預設值）取消燈光複誦。
明確開關燈指令直接走既有 HA 狀態控制；否定、假設、不明確目標仍不執行，實體通斷器保留防重複脈衝機制。
需要時可將 `require_confirmation` 設為 true 恢復同一輪對話內的目標與狀態確認。
HA 新增 `media_player.mipod_spotify` 與「小愛音樂」頁面，沿用音響已配對帳號，不需重新登入 Spotify。


### 2026-10-19 可用性修復

正式辨識改用 `sensevoice/` 服務，Whisper 僅供服務故障備援；不再用過嚴的獨立 logprob 門檻清空語音。
新增 `native_speaker` 工具，支援原生基本鬧鐘（單次／每天）、查詢／刪除、倒數建立／取消及音量設定／調整。
本韌體不支援 TIMER 類型，倒數以 ALARM 一次性排程實作，標記名稱以便精確取消。
設定沿用原生鬧鐘音量；建立後查詢 ID 確認，不自動重試以免建立重複項目。
這不是「每三分鐘再響、逐漸增大音量」的進階起床流程；該需求尚未實作。
音量透過原生 0..100 設定，getter 的 0..255 刻度不可線性當成設定百分比。

語音對話保留最近 10 組於程序記憶體，每次喚醒不再清空，重啟後清除。
創作使用較高 temperature 並避免重複近期內容，一般知識不強迫搜尋。
常見燈名別名與明確兩燈同時控制可直接處理，仍拒絕否定或假設句。
背景雜訊不再無限延長收音逾時，收音中斷會回報並留下 HA 紀錄。
CLI 的 `--text` 可重複提供，讓同一測試程序驗證多輪對話；不接管麥克風、不朗讀、不寫入語音歷史。

驗證：45 項 Rust 測試、ASR 拒絕規則回歸測試；實機文字測試完成一般知識、兩個不同笑話、
原生鬧鐘查詢與實際呼叫 SearXNG 回傳學校官網。原生一年後專用測試鬧鐘已刪除；沒有實際開關燈。
