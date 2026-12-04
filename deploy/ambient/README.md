# 環境音

在音響上循環播放白噪音（white）、柔和（soft）或低頻（deep）環境音，可設定定時關閉。素材是程式產生的原創噪音，不需要下載。

環境音、Spotify、藍牙和鬧鐘共用同一個喇叭。音響上有一個來源仲裁服務，同一時間只讓一個來源出聲。

## 行為

| 情境 | 結果 |
|---|---|
| Spotify 播放中按下環境音 | Spotify 先暫停，確認停止後才開始環境音（約 4 秒） |
| 環境音播放中開始播 Spotify | 環境音立即停止，改播 Spotify |
| 鬧鐘到點或試響 | 環境音停止，鬧鐘優先。鬧鐘結束後不會自動恢復環境音 |
| 藍牙裝置開始播放 | 環境音自動停止（見下方限制） |
| 定時到期 | 10 秒內淡出後停止，音量恢復成淡出前的值 |
| 仲裁服務異常結束 | 播放器一併結束，procd 自動重啟服務 |

定時可選 1～720 分鐘。網頁提供 30 分鐘、1 小時、2 小時和「不關」。

## 元件

| 檔案 | 執行位置 | 用途 |
|---|---|---|
| `xiaoai-agent/src/bin/mipod-ambient.rs` | 音響 | 仲裁服務 `serve`，以及單次指令 `request JSON`、`status` |
| `source-owner.rs`、`control.rs` | 音響 | 仲裁規則、定時與淡出、Unix socket 協定 |
| `xiaoai-agent/src/bin/mipod-source-output.rs` | 音響 | Spotify 的輸出監管：取得使用權後才開啟 aplay |
| `alarm-gate.rs` | 音響（編入 `mipod-alarm`） | 鬧鐘出聲前先取得使用權 |
| `loop-player.c` | 音響 | 把素材讀進記憶體，以單一 aplay 程序無縫循環 |
| `make-assets.py` | 建置機 | 產生三種素材與 SHA-256 manifest |
| `mipod_core/ambient.py` | Core、stereo agent | 驗證請求與回應格式 |

請求路徑：網頁 → Core `/api/ambient` → stereo agent `/ambient` → SSH → 音響上的 `mipod-ambient request`。

## 安裝

```sh
python3 deploy/ambient/make-assets.py /新的目錄/assets
zig cc -target arm-linux-gnueabihf.2.25 -std=c11 -O2 deploy/ambient/loop-player.c -o loop-player
cd xiaoai-agent && cargo zigbuild --release --target armv7-unknown-linux-gnueabihf.2.25 \
    --bin mipod-ambient --bin mipod-source-output --bin mipod-alarm
```

音響上的配置：

1. 把 `mipod-ambient`、`loop-player`、`assets/` 和 `mipod-ambient-service` 放到 `/data/mipod/ambient/`，並在開機腳本中呼叫 `mipod-ambient-service start`。
2. 把 `mipod-source-output` 放到 `/data/mipod/spotify/`。librespot 需要包含 `deploy/spotify/` 的修補。
3. 讓 Spotify 的 `run.sh` 在 `/data/mipod/ambient/enabled` 存在時，把 `--device` 改成 `/data/mipod/spotify/mipod-source-output`。
4. 換上新版 `mipod-alarm`。
5. 全部就緒後才建立 `/data/mipod/ambient/enabled`。沒有這個標記時，Spotify 和鬧鐘維持原本的直接輸出。

要停用環境音協調，刪除 `enabled` 並重新啟動 Spotify 與鬧鐘服務即可。

## 限制

- 原生韌體的藍牙播放沒有可以攔截的輸出點。藍牙只能靠狀態監看：環境音開始前會中斷藍牙連線，播放中偵測到藍牙開始使用就自行停止。兩者之間可能重疊不到一秒。
- 鬧鐘或 Spotify 搶占後，環境音不會自動恢復。

## 測試

```sh
python3 -m unittest discover -s deploy/ambient -p 'test_*.py'
cd xiaoai-agent && cargo test --bin mipod-ambient --bin mipod-source-output --bin mipod-alarm
```

2026-12-04 在 pod-1 實機驗收（低音量）：開始與停止、1 分鐘定時淡出與音量恢復、Spotify 與環境音互相搶占、鬧鐘試響搶占及結束後釋放、`kill -9` 後自動重啟。藍牙搶占只有單元測試，沒有實機驗證。
