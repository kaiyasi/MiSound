# OH2P Spotify 播放

播放器在音響執行，不依賴手機或筆電持續連線。首次使用 Spotify 瀏覽器裝置配對；儲存的可重用憑證位於 `/data/mipod/spotify/state/credentials.json`，權限 600、目錄 700。登入失效時才重新配對。

## 建置

原始碼固定為 librespot `19959512c212cbc48a3ff64382fe204f52c659a7`。官方 Soloist ARM32 要求 glibc 2.38，無法直接用於這台 glibc 2.25 音響。

在原始碼目錄套用 `librespot-control.patch`，再將本目錄 `mipod_control.rs` 複製到 `src/`。使用既有 Rust 1.96 + Zig 交叉編譯環境：

```sh
cargo zigbuild --locked --release --jobs 4 --no-default-features \
  --features rustls-tls-webpki-roots,with-libmdns \
  --target armv7-unknown-linux-gnueabihf.2.25
```

輸出只依賴相容的 glibc，不需安裝 PulseAudio 或接管麥克風。`run.sh` 透過 subprocess 將 PCM 送給原廠 `aplay -D default`，保留原廠 dmix 與視覺化／回音消除參考路由。音樂下載暫存位於 RAM，停用磁碟音樂快取。

## 服務與控制

將執行檔、`run.sh`、`spotify-service` 安裝到 `/data/mipod/spotify/`，權限 700。

```sh
/data/mipod/spotify/spotify-service start
/data/mipod/spotify/spotify-service stop
```

服務由 procd 管理。既有 `/data/mipod/start-services.sh` 在憑證存在時呼叫服務，無憑證時不會自動反覆要求配對。首次手動啟動會在 `/tmp/mipod-spotify-auth.log` 顯示一次性 Spotify 配對網址；請勿公開日誌。已配對的服務重啟會直接使用既有憑證。

自訂介面只綁定 `127.0.0.1:12010`，不應設定任何 Cloudflare Tunnel 或公網轉發。只接受 `POST /control` 的 JSON；拒絕帶 Origin 標頭的瀏覽器呼叫，限制本文大小與處理時間。沒有傳出或回傳任何 Spotify 登入憑證。

支援 `action`：`search`、`play`、`queue`、`pause`、`resume`、`stop`、`next`、`previous`、`status`、`shuffle`、`random`、`random_queue`、`chart_pool`、`seek`。原生 shuffle 命令使用 `{ "action": "shuffle", "enabled": true|false }`，設定目前 Spotify context 的隨機播放；Core 會以播放器回報確認切換結果。它與 `random`／`random_queue` 的曲庫及佇列策略分開。搜尋／點歌使用 `query` 或 `song_id`（Spotify track／playlist／album／artist URI）。搜尋透過 Spotify 的已登入 context resolver，取前五筆並讀取曲目資訊。播放使用搜尋情境，保留後續曲目供換歌使用。`stop` 目前等同暫停，保留播放位置。隨機模式依使用者最新指定，從華語榜、全球前50、日本前50各取前50首，合併去重，最多150首。啟動時重新讀取榜單，以播放器 shuffle + repeat context 持續循環，不再使用搜尋候選或十首限制。random_queue 只將抽出的指定數量加入目前佇列，不切換播放模式。

Agent 設定：

```yaml
music:
  enabled: true
  provider: spotify
  spotify:
    control_url: http://127.0.0.1:12010/control
    mandarin_playlist_uri: spotify:playlist:37i9dQZF1DWWqC43bGTcPc
    global_playlist_uri: spotify:playlist:37i9dQZEVXbMDoHDwVN2tF
    japanese_chart_uri: spotify:playlist:37i9dQZEVXbKXQ4mDTEBXq
  interruption:
    mode: pause
```

播放工具等待播放器事件確認指定曲目開始播放，逾時回報未確認，不自動重送。喚醒時暫停 Spotify，回答後恢復；使用者明確暫停、停止或另行點歌時取消原本的自動恢復。

## 已完成的裝置實測

- 初次瀏覽器配對成功，播放器重啟後自動登入。
- 搜尋周杰倫〈晴天〉取得曲名、歌手及專輯。
- 實際載入解碼播放〈晴天〉；播放器回報 Playing，aplay 使用原廠播放路由。
- 下一首切換到〈晴天 - Live〉，暫停控制成功。
- 語音端完整驗證結果見 `docs/voice-takeover-progress.md`。

## 三種預設模式

- 「華語歌單／華語榜」固定使用 Spotify [最Hit華語榜](https://open.spotify.com/playlist/37i9dQZF1DWWqC43bGTcPc)。
- 「英語歌單／英文歌／全球前50」依使用者指定固定使用 [Top 50 - Global](https://open.spotify.com/playlist/37i9dQZEVXbMDoHDwVN2tF)，內容可能包含非英語歌曲。
- 「隨機播放／隨便播／放點音樂／幫我播音樂／幫我撥音樂」混合華語榜、全球前50與日本前50各前50首，持續隨機循環，直到暫停或停止。

歌單 URI 由設定提供，語音工具對應語意別名；明確的歌曲 URI 優先，不把一般歌名中包含「華語」的內容誤判成榜單。播放後仍以實際播放器事件確認曲目。

目前實機已確認三份榜單各50首、合計150首，原生隨機與循環開啟；以兩首短歌單加速驗證跨尾端接續成功。38項 Rust 測試通過，包含固定榜單對應、一般曲名不誤判、喚醒打斷與取消自動恢復、播放版本替換與對話上報。

## 個人歌單

`list_playlists` 使用目前已登入 Spotify 帳號的 rootlist，讀取建立與收藏的歌單；
回傳歌單名稱、URI、是否由目前帳號建立、曲目數。支援 `query` 名稱片段搜尋與
`owned_only` 篩選，分頁最多讀取 1200 個資料庫項目，未讀完會標示 `has_more`。
這不是搜尋公開歌單，也不需要重新提供密碼或另開手機。

Agent 工具 `search_my_playlists` 最多回傳二十份符合歌單，保留總符合數。
要求播放個人歌單時先查詢，唯一符合才將該 URI 交給既有播放工具；
多份符合時請使用者選擇，不自行改播固定榜單或隨機音樂。
已實測目前帳號建立及收藏的歌單可讀取，其中一份自建歌單已成功開始播放後暫停。
歌單名稱與 URI 的暫存只保存在忽略版本控制的 `.runtime/voice-private/`，未寫入本文件。

個人歌單可用 `music.spotify.personal_playlist_aliases` 設定中文稱呼到實際歌單名稱的對應。
查詢工具會解析別名並限定目前帳號建立的歌單；直接點歌工具也會先查詢，
只有名稱完全符合且唯一時才播放，不把別名當成公開曲風搜尋。
別名只做完整比對，可帶「我的」前綴，不攔截包含該文字的一般曲名。
中文別名設定保留在音響的私有設定，不更名或修改 Spotify 上的歌單。

播放確認使用播放器事件中的原始請求曲目識別碼與實際播放曲目識別碼。
Spotify 自動替換為同一錄音的可播放版本時，兩個識別碼可能不同；
此時以原始請求識別碼核對，避免已播放卻誤報未開始。
仍須收到 Playing 事件，不接受未播放狀態或無關歌曲。

## 混合熱門榜的連續播放

三份預設來源是最Hit華語榜、Top 50 - Global、Top 50 - Japan；前兩者沿用使用者先前選擇，新增日本榜。這是榜單來源的對應，不另外以語言辨識刪除榜單歌曲；全球榜及日本榜可能包含其他語言。

每份依歌單順序取前50個位置中的歌曲，合併並移除重複 URI。任一來源失敗即回報，避免無聲改用其他歌單。`chart_pool` 可只讀驗證來源、各份數量、去重後數量與 URI；不啟動播放。

隨機播放載入完整曲庫，啟用原生 shuffle、repeat context、關閉 repeat track。開頭曲目明確指定，播放器保留下一首／上一首與暫停／繼續操作。循環由原生 Spotify 播放器執行，不會逐首呼叫語言模型。暫停後原生播放器不會自行恢復，且 Agent 原有的明確暫停取消喚醒後自動恢復保護仍適用。

狀態回傳原生 ShuffleChanged、RepeatChanged 事件，以及 mode、pool_size、chart_sources。播放確認要求新的 play_request_id 且曲目屬於當次榜單曲庫，允許 Spotify 版本替換與跳過無法播放的曲目，不會拿舊播放狀態當作新指令成功。

`seek` 僅可將目前曲目移至有效的毫秒位置，供本機控制與驗證自然播畢後接續下一首。控制入口仍只綁定本機，未公開到 Tunnel。

較舊的程式備份已無損壓縮為 `.gz`，還原前先以 `gzip -dc` 寫出暫存程式再透過啟動器切換。設定檔未納入壓縮，不影響原有歌單別名。


### HA 播放介面（2026-10-19）

`https://home.example.com/mipod-music/music` 提供原生媒體控制卡、目前曲目與歌單按鈕。
`media_player.mipod_spotify` 每 10 秒讀取音響播放狀態；「瀏覽媒體」動態讀取 Spotify 帳號歌單及三份固定榜單。
支援播放、暫停、停止、上一首、下一首與指定 Spotify URI，並顯示歌曲封面與播放進度。逐首曲目列表及音量滑桿尚未提供。

NAS `~/services/mipod-spotify-bridge` 的非管理員容器建立持續 SSH 轉送，
只把音響 `127.0.0.1:12010` 接到容器內迴路連接埠；HA 使用帶有獨立憑證的受限代理，
綁定 `172.18.0.1:12008`，不將原始控制端點公開到網際網路。
SSH 使用既有主機金鑰釘選與專用金鑰。控制代理只允許狀態、歌單、指定 URI 播放、基本播放控制與明確布林值的原生 shuffle 切換，
拒絕不支援的動作與任意網址。橋接自動重新連線，讀取失敗會顯示播放器無法使用，不自動重送播放操作。
`ha-bridge/.dockerignore` 防止憑證及 SSH 金鑰進入建置內容。

HA 控制會等待播放器事件確認播放、暫停或新歌曲，不能只以「已接受」視為成功。
Spotify 工作階段斷線後若處於閒置，播放鍵會重新載入上一首；沒有上一首時使用華語熱門榜。
暫停狀態則沿用原播放佇列繼續。狀態中的舊錯誤不會讓整個實體失聯，仍可重新播放。
回歸驗證：`python3 deploy/voice-takeover/test_music_control.py`。


### 相似歌曲混播與音量修正（2026-10-20）

所有 `play` 歌單入口共用相同處理：載入歌單歌曲，再向 Spotify 自動播放推薦服務取得相關歌曲，排除已在歌單內的曲目後加入混播。推薦最多 50 首，且不超過歌單歌曲數的一半（向上取整），避免兩首歌的小歌單被大量推薦蓋過。完整佇列啟用 shuffle 與循環，第一次播放也隨機選歌；這是自製相似歌曲混播，不是官方 Smart Shuffle 開關。專輯與歌手也預設 shuffle，明確指定單曲維持點選的歌曲。

推薦無法取得時保留歌單隨機播放，狀態另提供推薦失敗原因與數量；不把普通 shuffle 宣稱為推薦混播。三份混合熱門榜也加入其中一份來源的相關推薦，榜單原始範圍仍各取前 50。每次重新選歌單會重新取得推薦，循環時沿用這次建立的佇列，不逐首使用語言模型。

`status` 顯示原生音量、實際音訊輸出的時間、累積位元組與峰值。只有數值，沒有保存音訊；檔案位於 RAM 的 `/tmp/mipod-spotify-audio.json`。HA 發現音訊停止更新會顯示緩衝，操作確認也會檢查新音訊進度；歌曲封面與播放進度由播放器事件提供。這些資料仍不能取代使用者確認喇叭的實際聲音。

舊的 Spotify `Log(60)` 音量曲線在 30% 時約衰減 42 dB，與音響原生音量重疊後造成幾乎無聲。啟動參數改為 `--volume-ctrl linear --initial-volume 30`，保留原生系統音量。實測音訊峰值由約 247 提升至 9831，使用者已確認音量正常。

### 輸出程序生命週期候選修正

subprocess sink 重複 start 保留同一子程序；空白指令拒絕啟動。stop 關閉 stdin 後終止並等待回收，失敗保留 handle 供重試，不讓 stdin 缺失阻止停止。四項測試僅啟動 sleep/true，不開音效卡。此修正尚未部署，也不代表 Spotify／原廠藍牙持續使用權鉤子已完成。

播放器物件釋放時亦終止並等待回收輸出子程序；start 發現舊程序已退出時，先回收再建立新程序。生命週期測試增至六項。


MiPod 來源監管候選的停止流程：只有 subprocess 程式路徑精確等於
`/data/mipod/spotify/mipod-source-output` 時，先關閉 stdin 並送 TERM，
最多等候兩秒讓其停止輸出及交還使用權；逾時才走 kill/wait。
其他 subprocess 維持直接停止。此固定路徑尚未裝入 run.sh，未部署。
正常清理與忽略 TERM 的真程序測試通過；強制終止仍可能留下待復原使用權，
不能代替監管 journal／崩潰復原、鬧鐘委派與原廠藍牙鉤子。

### 2026-11-04：逐次播放的輸出交接候選

播放器新增有界且 Debug 遮蔽的 OutputContext；一般 load 明確帶 None，切換使用權時先停止舊輸出，連同同曲目快速路徑也不能沿用舊輸出。未支援的 Sink 拒絕附帶使用權。subprocess 僅允許固定且無參數的 `/data/mipod/spotify/mipod-source-output` 接收，透過該次 Command 的 `MIPOD_SPOTIFY_OUTPUT_CONTEXT` 環境傳入，不修改程序全域環境、不放命令列；一般輸出明確移除繼承值。此環境只限同 UID 程序交接，並非隔離同 UID 讀取的秘密儲存。

監管程序要求 feature marker，嚴格驗證 1024 bytes 內且來源 Spotify／父來源 Alarm 的 Acquisition。Alarm 在送出前持久保存 load context，控制端驗證後隨 LoadRequest、Spirc、Player 傳入 sink；一般 load 明確清除 context。每次輸出程序啟動產生新的 attempt request_id，再由 journal 保存並用相同識別重試，避免暫停／續播重用已交還的 child 識別。實際輸出子程序不繼承此環境。以上為本機候選；完整 Spirc 生命週期、鬧鐘結束後控制權清理及原廠藍牙鉤子仍待驗收，未修改 run.sh、未安裝 marker、未部署。

鬧鐘結束候選新增 `finish_alarm_output`：Spirc actor 只停止完全相符的原 context，清空後重試不停止一般播放，遇不同 context 拒絕。Alarm 先封鎖 child 核發、觀測停止，再請求清理及交還 parent；actor 回覆只證明 Player stop 已排入，實際輸出停止仍由 child／owner 交還條件確認。尚未完成實機整合驗收。


2026-11-04 補驗：精確 context 清理在 Spotify session 失效後仍可送交 actor；續播須由 actor 確認目前仍為相同 context 且 active，逾兩秒不回覆則回報未確認。六檔持久 patch 已在乾淨 HEAD 套用並逐位元組核對。最新版 librespot ARM EABI5/glibc 最高 2.25 候選已建置，SHA-256 `49ae85d7ead8419820e340338b12b3fae2880a70428a91d19320d508eceddf69`。這些檢查不代表完整實機生命週期驗收；候選未部署，原廠藍牙輸出前鉤子仍未確認。

## 2026-12-04 重建與部署（音量指令、歌單加權）

- 線上原執行檔 SHA-256 `0ffabd7dc243e72eb1c9b9a424ec77aea4b085929bfb980869fb64ab41879bfb` 找不到對應原始碼；已備份為 pod-1 `/data/mipod/spotify/librespot.before-20261204`。本目錄原始碼即先前「未部署候選版」（`mipod_control.rs.candidate-49ae85d7` 為其原樣）。
- 建置除 `librespot-control.patch` 外還需套用 `librespot-cargo.patch`（加入 `serde_json`、`protobuf` 相依；先前 README 漏記）。工具鏈：rustup 1.96.0＋armv7 目標、Zig 0.17.1、cargo-zigbuild 0.24.1，裝在 `~/.local/share/mipod-toolchain`。Zig 版本不同，候選版重建雜湊為 `bfbfa1fa…`，不等於當時的 `49ae85d7…`。
- 新增：`{"action":"volume","volume":0-100}`（Spotify 軟體音量）；`/data/mipod/spotify/boost.json` 依歌單加權（`[{"playlist","boost_playlist","every_min","every_max"}]`，加權時以不重洗的順序載入）。`cargo test --bin librespot mipod_control` 11 項通過。
- 部署執行檔 SHA-256 `21f83a8097a05128313a77773c56dea70961e025fc4f47277dba4e42ac86c7aa`。回退：`spotify-service stop`，將 `librespot.before-20261204` 複製回 `librespot`，再 `start`。
