# MiSound

把小米智能音箱 Pro（OH2P）改造成自己的家用音響中樞：語音直接控制家電、在音響上播放 Spotify、兩台音響組成立體聲，並用一個網頁統一管理。

> [!CAUTION]
> 這個專案需要對音響刷入修改過的韌體。刷機有風險，可能讓音響失去保固或無法開機，請先閱讀 [DISCLAIMER.md](DISCLAIMER.md)。目前只在 OH2P 韌體 `1.62.2` 上測試過。

## 功能

- **語音助理**：喚醒後由音響上的 Rust 代理接手，把語音交給自架的語音辨識（SenseVoice，Whisper 當備援），再交給大型語言模型回答。可以開關燈、播放音樂、查天氣、上網搜尋。
- **Spotify**：音響本身就是 Spotify Connect 裝置。可以從網頁或語音播放歌單，支援隨機播放，也能讓指定歌單裡的歌出現得更頻繁。
- **統一音量**：網頁上只有一條音量滑桿，同時控制音響音量與 Spotify 音量。用音響按鍵、語音或鬧鐘調整後，會自動重新對齊。
- **立體聲**：兩台音響可透過 Snapcast 分成左右聲道。其中一台離線時，狀態頁仍會正確顯示另一台。
- **環境音**：白噪音、柔和、低頻三種，可定時淡出關閉。與 Spotify、鬧鐘自動互相讓位，不會同時出聲。
- **鬧鐘與夜間模式**：可以用指定歌單當鬧鐘，網路斷線時有內建的備援鈴聲。夜間會自動降低音量。
- **脈衝式燈光開關**：燈只認「送一次訊號」的開關，系統會記住推定的燈況。偵測到異常訊號時會暫停控制，需要手動校正後才會恢復。
- **網頁管理介面**：音樂、家電、鬧鐘、帳本、自動化、對話紀錄與系統狀態集中在同一個頁面，支援淺色與深色主題。
- **捷徑友善的 API**：可以設定成不需登入，讓 iOS 捷徑或其他工具直接呼叫。

## 架構

```text
音響（OH2P）                              NAS／家用伺服器（Docker）
├── xiaoai-agent   語音代理（Rust）  ──▶  ├── mipod-core       網頁介面與 API（Python）
├── librespot      Spotify Connect          ├── stereo agent     控制音響、同步音量
├── snapcast       立體聲同步               ├── Home Assistant   + mipod_voice 自訂整合
└── 鬧鐘、燈號、備援鈴聲                    ├── SenseVoice／Whisper 語音辨識
                                           └── SearXNG          網路搜尋
```

程式內部仍沿用舊名 `mipod`，包括 Python 模組 `mipod_core`、Home Assistant 整合 `mipod_voice` 與容器名稱。這是為了讓既有部署可以直接升級，不影響功能。

## 目錄

| 路徑 | 內容 |
|---|---|
| `xiaoai-agent/` | 在音響上執行的語音代理（Rust） |
| `mipod_core/` | 網頁介面與後端 API；`web/v2/` 是目前的介面，`/legacy/` 保留舊介面 |
| `deploy/mipod-core/` | Core 的 Dockerfile、compose 設定與建置腳本 |
| `deploy/voice-takeover/` | Home Assistant 自訂整合 `mipod_voice` 與語音辨識服務 |
| `deploy/stereo/` | 立體聲與音量同步的控制代理 |
| `deploy/spotify/` | librespot 的控制修補與建置說明 |
| `deploy/alarm/`、`deploy/ambient/` | 鬧鐘與環境音（含來源仲裁與定時關閉） |
| `deploy/client-patch/`、`deploy/flash-tool/` | 製作與刷入修改版韌體的工具（來自 Open-XiaoAI） |
| `docs/upstream/` | 上游 xiaoai-agent 的原始說明，含刷機與代理安裝步驟 |

## 快速開始

1. **刷機與安裝語音代理**：依照 [deploy/README.md](deploy/README.md) 與 [docs/upstream/README.zh-CN.md](docs/upstream/README.zh-CN.md) 刷入韌體，再安裝 `xiaoai-agent`。設定檔範本是 [`xiaoai-agent/agent.example.yaml`](xiaoai-agent/agent.example.yaml)。
2. **建置並啟動 Core**：

   ```sh
   sh deploy/mipod-core/stage-build.sh            # 建出 mipod-core:local 映像
   cd deploy/mipod-core && docker compose up -d   # 必填的環境變數見 deploy/mipod-core/README.md
   ```

3. **Home Assistant**：把 `deploy/voice-takeover/custom_components/mipod_voice` 複製到 HA 的 `custom_components/`。設定方式見 [deploy/voice-takeover/README.md](deploy/voice-takeover/README.md)。
4. **Spotify 與立體聲**：分別參考 [deploy/spotify/README.md](deploy/spotify/README.md) 與 [deploy/stereo/README.md](deploy/stereo/README.md)。

### 需要自行設定的環境變數

| 變數 | 用途 |
|---|---|
| `MIPOD_PUBLIC_URL` | 對外網址，例如 `https://home.example.com` |
| `MISOUND_POD1_HOST`、`MISOUND_POD2_HOST` | 兩台音響的 SSH 主機名稱 |
| `MISOUND_POD1_MAC`、`MISOUND_POD2_MAC` | 兩台音響的 Wi-Fi MAC。控制前會先比對，避免改到錯的機器 |
| `MISOUND_HA_HOST` | voice-scene-bridge 允許呼叫的 Home Assistant 主機 |

憑證（Home Assistant token、語言模型 API 金鑰、Spotify 登入資料）一律放在不進版本控制的檔案中，`.gitignore` 已經排除。

> [!WARNING]
> `--auth-mode open` 會關閉網頁登入，任何連得到網址的人都能控制家電與音樂。只在可信任的網路，或前面另有一層存取控制時使用。

## 測試

```sh
# Core（在 repo 根目錄執行）
python -m unittest $(ls mipod_core/test_*.py | sed 's#/#.#; s#\.py$##')

# 語音代理
cd xiaoai-agent && cargo test
```

`deploy/voice-takeover/` 中名稱含 `runtime` 的測試，需要安裝 Home Assistant 與 aiohttp 才能執行。

## 授權

主要採用 **LGPL-3.0**（[LICENSE](LICENSE)，並適用 [COPYING](COPYING) 中的 GPL-3.0 條文）。來自 Open-XiaoAI 的部分維持 **MIT**；網頁字型採用 **SIL OFL 1.1**。各路徑的授權與來源見 [NOTICE.md](NOTICE.md)。

本專案衍生自 [stevenjoezhang/xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent) 與 [idootop/open-xiaoai](https://github.com/idootop/open-xiaoai)，感謝原作者。
