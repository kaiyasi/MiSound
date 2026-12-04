# 離線環境音候選

這個目錄提供原創本機素材與連續循環輸出工具，尚未接入正式音響的來源控制。

```sh
python3 deploy/ambient/make-assets.py /全新目錄/assets
cc -std=c11 -Wall -Wextra -Werror -O2 deploy/ambient/loop-player.c -o loop-player
python3 -m unittest discover -s deploy/ambient -p 'test_*.py'
```

素材為白噪音（white）、柔和噪音（soft）、低頻噪音（deep），各八秒、24 kHz、
單聲道 S16_LE WAV，三份總計約 1.1 MiB。沒有第三方錄音或執行期下載。
生成器輸出 SHA-256 manifest，拒絕覆蓋既有目錄；濾波採週期邊界，避免尾首拼接
造成額外跳變。標準化目標 RMS 為 0.1、峰值上限 0.5；實際聽感仍須驗收。

`loop-player ASSET.wav` 僅接受上述固定格式、一般檔案且不接受符號連結，
先將有界 PCM 讀入記憶體，再用同一個 aplay 程序持續輸出原始 PCM。
不在每圈重新開啟音效卡，不把 WAV 標頭寫入音訊，不寫入執行日誌或狀態。
SIGTERM／SIGINT 結束子程序並等待回收；超過約一秒強制結束。
Linux parent-death signal 避免主管程序意外消失後留下播放程序。
這些機制不代表已驗證韌體音效卡、DSP 或雙機播放。

不可直接在正式音響執行，必須先接上來源協調：

- 由唯一協調者取得輸出權，查核鬧鐘及 Spotify／藍牙狀態；未知狀態拒絕開始。
- 使用者要求切換後，停止原來源並確認，再啟動環境音；不得自行恢復舊歌曲。
- 鬧鐘、其他來源或停止命令必須先收回環境音輸出權，不能只靠 ALSA 開啟失敗仲裁。
- 音量沿用原生設備服務，另行驗證讀回、失敗結果與鬧鐘優先權。
- 接入本機控制、Core 介面及開機管理入口後，在斷網情境驗收循環／停止／音量。

測試使用模擬 aplay 管線驗證跨兩次循環的精確 PCM、停止與無效素材拒絕，
沒有開啟實際音效卡，也沒有播放歌曲、改音量或操作麥克風。

來源協調候選在 `source-owner.rs`，音響端前景控制程式為
`xiaoai-agent/src/bin/mipod-ambient.rs`。支援 `status` 與
`play white|soft|deep [0..100]`；啟動前取得固定程序鎖、查核三種來源，停止原來源後
再次確認；音量設定須讀回相符。停止失敗保留播放器控制權，拒絕另開輸出。
Ctrl-C／SIGTERM 停止循環；控制程序消失也會沿程序鏈停止輸出。

Spotify 候選新增 loopback `playback_state`，不依賴登入或遠端連線，
載入／播放視為 active、暫停／停止為 inactive、載入失敗或事件通道失效為 unknown。
登入中斷保留原播放判斷，不推論已停止。舊版播放器不支援此操作時，環境音拒絕開始。
一般 Spotify `status` 與控制命令仍保留原有登入條件。

此控制程式提供本機 Unix socket 服務及 procd 啟動候選，Core API 與介面已有未部署候選；
Spotify、原廠藍牙與鬧鐘開始輸出前的撤銷鉤子仍未接入。定期觀測只能事後停止，且同步查詢可能等待數秒，
不保證 200 毫秒內停止或全域互斥，因此仍不可在正式音響開始播放。

### 本機控制服務候選

`mipod-ambient serve` 保持單一 Owner 與輸出鎖；控制 socket 放在驗證為目前
使用者擁有、0700 的 `/tmp/mipod-ambient/control.sock`，socket 為0600，
只接受同一 UID 的連線。程序鎖取得後才移除該使用者擁有的舊 socket；
其他檔案或符號連結會拒絕。服務啟動不會播放或自動恢復先前素材。

`mipod-ambient request JSON` 可傳送一行 JSON，最多4096 bytes：

```json
{"action":"status"}
{"action":"start","asset":"soft"}
{"action":"stop"}
{"action":"preempt"}
{"action":"volume","instance":"狀態回傳的識別碼","generation":1,"volume":20}
```

每次服務啟動產生新的 instance；音量需與目前播放 generation 相符。
請求逐一執行，僅回傳確認結果；未知欄位、過大／不完整或慢速讀取不執行。
客戶端不重送命令；逾時後必須重新查核。`preempt` 僅代表當下環境音停止已確認，
不是其他來源取得持續輸出權，不能單獨用它宣稱完成全域互斥。

`mipod-ambient-service` 是尚未安裝的 procd 候選；沒有在正式音響啟用，
也沒有把本機 socket 暴露到區域網路或網際網路。

鬧鐘端候選 `alarm-gate.rs` 已接到 `mipod-alarm` 的響鈴工作程序：
`/data/mipod/ambient/enabled` 不存在時維持既有行為；存在時以私有
`reserve` 取得 alarm 使用權，回覆必須確認停止、有效 instance 與 ticket。
保留使用權直到停止／貪睡／取消清理完成；一般環境音 stop 不會清除它。
播放期間檢查原 instance/ticket，服務更換或無法確認即進入停止流程。
清理後讀取 Spotify 本機 activity 與 procd 備援服務狀態；未知或仍在執行時
維持使用權並顯示 `waiting_output_stop`，不開始下一次輸出。
release 僅接受原來源／instance／ticket，最近一次已交還的相同 ticket 可重複確認，
不能以舊 ticket 交還較新的使用權。reserve/check/release 都不對 Core 公開。

備援 `fallback.sh` 的正常 TERM／INT 現在強制終止並等待子程序回收後才退出；
本機模擬測試包含忽略 TERM 的輸出程序，未開啟音效卡。此修正尚未部署。
另新增原生 `deploy/alarm/fallback-player.c` 候選，沿用循環主管程序，
保留原本四秒提示音與一秒靜音，以核心 parent-death SIGKILL 結束輸出子程序。
procd 候選僅在 feature marker 存在時選用它；未啟用時維持原腳本。
模擬測試涵蓋完整 PCM 週期、TERM 回收及主管 SIGKILL 後輸出停止；
ARM 候選已編譯，但尚未部署或完成實機驗收，不能宣稱完整輸出互斥完成。

私有 reserve 已支援可選的32位小寫十六進位 `request_id`：相同來源與識別
可取回仍持有的 ticket，不會再次停止輸出或增加 generation；其他識別仍拒絕。
最近一次已交還的識別拒絕重新取得，這不是跨重啟或無限歷史的去重。
已用真 Unix socket 模擬服務處理後回覆對端消失，再取得同一 ticket。
鬧鐘客戶端已在單次取得流程保留同一識別，失敗後持續重試；
取消或貪睡後仍先取回可能存在的使用權，再確認輸出停止並交還。
啟用標記只在取得流程開始時判斷，移除標記不會跳過尚未確認的結果。
鬧鐘候選已在既有狀態檔保存 acquisition、ticket 與原音量；請求送出前與交還前
都必須完成檔案及父目錄 fsync。重新啟動時，即使 active 已清除，也先復原並
關閉未交還的輸出；交還確認且清除紀錄保存成功後才處理下一次響鈴。
目前測試證明紀錄可重載，並以實際檔案寫入故障驗證：交還前保存失敗會保留
原磁碟紀錄與記憶體 ticket；交還後清除失敗會還原記憶體紀錄，重載仍可復原，
移除故障後可重試清除。缺少 pending 時拒絕交還。尚未驗收完整程序崩潰時序。輸出停止後，若原使用權
交還失敗，會另讀 status；只有新有效 instance 且 asset=null 才可清除舊紀錄，
不對新服務送出交還命令。同 instance、未知狀態或斷線均保留待復原紀錄。
此判定依賴服務全生命週期的獨佔鎖；新服務識別代表舊記憶體使用權已消失。

服務不可用或 reserve 回覆遺失時保持拒絕開始；目前沒有逾時自動解除使用權，
取得回覆遺失可用持久識別重試，舊 ticket 可在確認服務更換後清理；完整崩潰與
磁碟失敗驗收、Spotify／藍牙來源鉤子仍待補齊。不能直接安裝 feature marker。
此機制尚未部署或實機驗收。

feature marker 必須等所有來源鉤子與服務共同驗收後才安裝；目前沒有建立 marker。
不能只更新服務或 marker 就啟用正式環境音。原廠藍牙與 Spotify 輸出前的仲裁
仍待接入，鬧鐘原有 Spotify 與本機提示音銜接亦不因此變成全域單一輸出。


### Core 控制候選

Core `/api/ambient` GET 讀取狀態，POST 只允許開始固定素材、停止與音量；
沿用登入及 CSRF，內部 `preempt` 不對網頁開放。agent 使用固定第一台 SSH
入口與固定執行檔，不允許傳入網址、路徑或任意命令。傳輸失敗不重送。

播放頁提供三種素材選擇、明確開始／停止、音量套用及重新讀取。
初次讀取失敗或控制結果未知時停用操作，須手動重新讀取；音量命令綁定
目前 instance／generation，0% 亦可明確套用。登出清除控制狀態並捨棄舊回應。
介面不自動播放、不自動恢復上一個來源；目前仍為未部署候選，不能用模擬
介面測試取代來源互斥與實際斷網驗收。

### 音樂來源使用權檢查

Spotify／Bluetooth 的 reserve 在停止環境音前後都檢查其他音源及鬧鐘；狀態未知或衝突不核發。後續 check 同樣重新檢查，但失敗仍保留 ticket，輸出端確認停止後才 release；release 不受觀測失敗阻擋。Alarm 沿用獨立的取得後停止與確認流程。來源輸出鉤子尚未完整接入，這些檢查不能單獨證明嚴格互斥。


### Spotify 輸出監管候選

`mipod-source-output` 以固定 Spotify 使用權啟動固定的 aplay 輸出，持續檢查；
失去使用權或收到停止訊號時先終止並 wait 回收輸出，再交還使用權。
取得回覆遺失時保留同一 request_id 重試，取消亦先查明取得結果才清理。
輸出設定 parent-death signal，主管被 SIGKILL 時直接輸出子程序亦停止；
這不代表使用權已交還，也不代表原主管仍能回收孤立子程序。
在輸出前檢查等待期間收到停止要求，不啟動輸出。

共用使用權紀錄保留舊鬧鐘 JSON 格式；Spotify 額外保存來源。
鬧鐘復原只接受 Alarm、Spotify 監管只接受 Spotify，避免不同來源紀錄混用。

目前未安裝、未接入正式 run.sh，也未建立 marker。尚需完整崩潰時序驗收、
鬧鐘持有使用權時的 Spotify 委派，
以及原廠藍牙輸出鉤子。這些完成前不能啟用整體來源仲裁。

librespot 已有固定監管路徑的 TERM／兩秒清理等待候選；尚未接入 run.sh。
逾時強制停止不能證明使用權已交還，持久 journal／崩潰復原仍必須完成。


監管程式已接入 `/tmp/mipod-source-output` 私有紀錄：目錄0700、檔案0600、
獨佔鎖、拒絕符號連結、限制紀錄長度與來源。送出 reserve 前保存 request_id；
取得後保存 ticket；正式子程序先停在 SIGSTOP 閘門，保存程序身分與
「輸出可能存在」並重新檢查使用權後，才以 SIGCONT 允許固定 aplay 輸出；
wait 確認停止後保存停止狀態，
然後交還 ticket 並清除紀錄。檔案與父目錄同步，寫入失敗拒絕繼續。
重啟會先接續舊 request／ticket，完成清理才接受新的取得流程。

重啟以 boot_id、PID 與 start_ticks 核對舊輸出；同一程序仍活著就保留使用權，
確認退出或身分已更換後才清理。缺少身分的舊紀錄仍拒絕自動交還，
不能把鎖可取得推定為舊輸出已停止。啟動閘門與持久紀錄順序已有無聲程序測試，
已補監管程序在輸出活躍時遭 SIGKILL 的整合案例：父亡訊號停止舊輸出，
重啟依持久身分確認停止、交還舊 ticket，才取得新 ticket。
取得回覆、紀錄寫入及 release 等其他崩潰時序仍待驗收。
此紀錄只跨程序重啟，位於RAM、不跨整機重開機，未作正式部署或實機驗收。

### 鬧鐘委派 Spotify 候選

私有 `delegate_spotify` 命令綁定服務 instance、Alarm parent ticket 與固定 request_id，
核發不同的 Spotify child ticket。同 request_id 重試取回同一 child；其他請求拒絕。
child 使用既有 check/release，但容許原鬧鐘保持 active；藍牙 active 或任何觀測
unknown 仍拒絕 check。child 未交還時拒絕 release parent，child 停止確認後
交還不受觀測失聯阻擋。普通 reserve 不會自動取得鬧鐘的委派。

共用 Acquisition 可保存 Alarm parent 與 Spotify request_id；送出前須持久保存，
回覆遺失維持相同識別，服務 instance 更換拒絕當成原委派。舊 Alarm JSON 不變。
目前只完成服務契約與客戶端候選；鬧鐘播放流程、librespot 啟動之間的私有
能力交接與清理尚未接入，也未部署。不能據此宣稱 Spotify 鬧鐘整合已完成。

取消委派使用 `close_delegation`，只接受原 instance/Alarm ticket，重試不重新開放。
封鎖後不核發新 child，既有 child 的 check 拒絕；已核發但回覆遺失的相同
request_id 仍可取回原 ticket 做停止與交還，避免永久遺失的 child 阻擋 parent。
parent 在 child 交還前持續拒絕 release，下一份 Alarm grant 才重設封鎖狀態。
鬧鐘 finish_alarm_output 已在每次停止輸出前呼叫封鎖，再沿用停止確認與持久
交還；私有交接已接入候選程式，尚未完成整體驗收，未啟用正式功能。

取消委派候選：`cancel_spotify_acquisition` 綁定原服務 instance、Alarm parent ticket 與 request_id，於同一序列命令封鎖 parent 後回傳既有 child ticket 或明確 null。回覆遺失可重試；失聯、缺少結果或 instance 改變不當作未核發。Spotify 監管在取消及舊 pending 復原時使用此結果，只有明確未核發才清除 journal，已核發則先交還；尚未接入正式鬧鐘交接或部署。

委派取消復原：原 parent 已退役且 generation 證明不會再核發時可回傳未核發，不能影響新 parent。舊 instance 拒絕取消時，客戶端須另讀成功且格式有效的 status 證實 instance 已更換，才退休尚未輸出的舊 acquisition；同 instance、失聯或無效 status 均繼續保留紀錄。既有 output_may_exist 仍先驗證原輸出停止。

### 2026-11-04：逐次播放的輸出交接候選

播放器新增有界且 Debug 遮蔽的 OutputContext；一般 load 明確帶 None，切換使用權時先停止舊輸出，連同同曲目快速路徑也不能沿用舊輸出。未支援的 Sink 拒絕附帶使用權。subprocess 僅允許固定且無參數的 `/data/mipod/spotify/mipod-source-output` 接收，透過該次 Command 的 `MIPOD_SPOTIFY_OUTPUT_CONTEXT` 環境傳入，不修改程序全域環境、不放命令列；一般輸出明確移除繼承值。此環境只限同 UID 程序交接，並非隔離同 UID 讀取的秘密儲存。

監管程序要求 feature marker，嚴格驗證 1024 bytes 內且來源 Spotify／父來源 Alarm 的 Acquisition。Alarm 在送出前持久保存 load context，控制端驗證後隨 LoadRequest、Spirc、Player 傳入 sink；一般 load 明確清除 context。每次輸出程序啟動產生新的 attempt request_id，再由 journal 保存並用相同識別重試，避免暫停／續播重用已交還的 child 識別。實際輸出子程序不繼承此環境。以上為本機候選；完整 Spirc 生命週期、鬧鐘結束後控制權清理及原廠藍牙鉤子仍待驗收，未修改 run.sh、未安裝 marker、未部署。

鬧鐘結束候選新增 `finish_alarm_output`：Spirc actor 只停止完全相符的原 context，清空後重試不停止一般播放，遇不同 context 拒絕。Alarm 先封鎖 child 核發、觀測停止，再請求清理及交還 parent；actor 回覆只證明 Player stop 已排入，實際輸出停止仍由 child／owner 交還條件確認。尚未完成實機整合驗收。
