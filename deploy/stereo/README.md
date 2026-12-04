# MiPod 立體聲

固定 pod-1 為音源與右聲道、pod-2 為左聲道接收端，管理使用既有嚴格主機金鑰 SSH。

```
python deploy/stereo/control.py enable
python deploy/stereo/control.py status
python deploy/stereo/control.py reconcile
python deploy/stereo/control.py swap
python deploy/stereo/control.py disable
```

首次啟用前保存在各機 `/data/mipod/stereo/backup` 的 Spotify 腳本、開機 hook 與 ALSA 設定；不備份登入憑證。停用會還原原本播放與開機腳本。第二台若未配對 Spotify，拆隊後需重新配對。`swap` 只交換左右聲道，音源維持第一台。

執行前需要 `.runtime/snapcast-source/bin/{snapclient,snapserver}`。上游 Snapcast v0.34.0，commit `0ac550845781b41c4643895b79c8a08fb948009f`，依上游 GPL 授權；沒有更改上游原始碼。ARM glibc ABI3 stat 相容物件與 Zig 0.13 交叉建置說明見專案進度與 `.runtime/snapcast-toolchain`。正式資產封裝與可重現建置腳本仍待補齊。

音訊使用校內區域網路 TCP 1704，不經 Cloudflare。Spotify 立體聲使用 Snapcast 500 ms 緩衝，主機與右聲道為 pod-1，左聲道為 pod-2。聲學同步誤差尚未量測，狀態保持 null。第二台沒有獨立 Spotify 憑證，拆隊後需要另行配對。

## 目前藍牙模式

藍牙沿用原廠 miplay 組隊，兩機的 `bluetooth-enabled` 均不存在。`enable` 只啟用 Spotify 立體聲，保留既有藍牙模式；`disable` 不解除原廠藍牙組隊。原廠組隊目前仍有雙機不同步與約半秒來源延遲的使用者回報，且重啟持久化未驗證。使用者已要求暫停調校。兩套來源自動互斥尚未驗證，不能宣稱自動切換已完成。

`audio-router.c` 與藍牙路由腳本仍保留作為既有實驗路徑；沒有旗標時不啟動。建置路由器：`.runtime/snapcast-toolchain/cc -O2 -Wall -Wextra -Werror -s deploy/stereo/audio-router.c -o .runtime/stereo-probe/audio-router`。`control.py` 檢查三個部署二進位檔的 SHA-256。

## 網頁管理服務

內部 agent 監聽 18766，不發布 NAS 主機連接埠；Core 經固定內部位址呼叫，兩端以唯讀 token 檔驗證。SSH 金鑰唯讀掛載於 `/keys`，不放入映像。agent 每 30 秒觀測並檢查第一台位址變更；網頁每 15 秒讀取快取狀態，顯示最後觀測時間，連線失敗不宣稱裝置仍在線。

`GET /stereo` 回傳快取狀態；`POST /stereo` 接受 enable、disable、swap、reconcile，操作序列化。`GET /player` 讀取第一台 Spotify 狀態，保留播放器實際回報的 shuffle 與活動狀態；`POST /player` 接受 pause、resume、previous、next，或精確格式 `{ "action": "shuffle", "enabled": true|false }`。內層命令錯誤會回報失敗，不會因 HTTP 回應成功而誤判已受理。這些內部端點均需 token，外部使用者仍須 Core 登入與寫入 CSRF 驗證。

正式發行與回退步驟見 [2026-10-31 發行紀錄](../../docs/mipod-system-release-20261031.md)。


## Spotify 播放進度 release-20261031-07（2026-10-31）

- 正式部署 https://home.example.com；Core `mipod-core:release-20261031-07`，ID `sha256:a4727781efdfd27039ad02fb9afe8f88c59f60310d1d1ea0dbfce7a594a88f91`；agent `mipod-stereo:release-20261031-07`，ID `sha256:e5b3f1baff7476cec8986f7565bb31d04321cafdbf184d4dea52d8830b0b02af`，兩容器 running。
- 播放器顯示實際回報的目前位置、歌曲長度與進度條，每十秒更新，不推算聽感同步。缺資料／斷線清除進度，停用播放控制；無效狀態不當作待機成功。活動狀態只接受 active、inactive、unknown；shuffle 只有收到播放器布林回報才呈現。播放控制後重新讀取，工作階段更換後捨棄舊回應。隨機播放受理後由 Core 最多回讀四次確認，不重送不確定的命令。
- agent 9項測試、Core records／automation／HTTP 23項測試及 JS 語法通過。1440／390 模擬進度、未知進度、斷線停用、恢復與控制後刷新通過。正式兩尺寸登入、唯讀播放器與登出通過，零寫入、無例外／水平溢位；手機截圖已檢視，顯示暫停歌曲及 0:11 / 5:37，並非實際播放中的同步量測。
- 證據 `.runtime/player-release-20261031/`：agent-tests.log、build-tests.log、browser-mock.log、browser-production.log、deploy.log 與截圖。Core 與 agent 容器更新，未重啟 HA 或音響，未修改音響上的播放服務／聲道／緩衝參數；NAS SSH wrapper 與04來源比對一致。
- 備份 `~/services/mipod-core-backups/core-before-20261031-07.sqlite3`（schema1、sessions清除），回退 `~/services/mipod-core/deployment-before-20261031-07.yaml` 覆回 deployment.yaml 再用既有 compose up。資料結構未改，Core06／agent04映像保留。依既有授權未執行 Claude／代理審查及資安掃描。
