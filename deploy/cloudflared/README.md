# 音響的 Cloudflare SSH 入口


在此專案目錄執行：

```sh
./deploy/cloudflared/ssh-speaker.sh
```

或附加遠端指令：

```sh
./deploy/cloudflared/ssh-speaker.sh 'id'
```

本機專用私鑰、經 USB 核對的主機公鑰與官方電腦端 cloudflared 放在被 Git 忽略的 `deploy/client-patch/assets/`。勿提交或分享私鑰。舊版 Dropbear 需要僅限此連線的 `ssh-rsa` 相容設定；腳本未改動全域 SSH 設定。

音響上的 `/data/mipod/start-services.sh` 註冊 `mipod-ssh`、`mipod-portal`、`mipod-cloudflared`，由原廠 procd 管理，自動重啟間隔 5 秒。SSH 僅監聽 loopback 22，停用密碼登入。Tunnel token 為音響上權限 0600 的獨立檔案，不在命令列中。金鑰檔案以執行期 bind mount 提供給唯讀根檔案系統中的 Dropbear。


校園認證失效時，先前實測對外 Cloudflare 會被入口網站攔截；因此既有 Tunnel 也可能中斷，不能保證單靠同一條 Tunnel 遠端重新認證。

官方說明：https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/use-cases/ssh/ssh-cloudflared-authentication/

重置後恢復紀錄：資料區管理設定會被恢復原廠清除，但本次 USB ADB 韌體修改保留，可在不重刷的情況下恢復。重新產生的 SSH 主機公鑰已透過 USB 核對並更新本機記錄。Tunnel 啟動目前明確使用 `--edge-ip-version 4`；本次熱點環境中，從 IPv6 連線等待改為 IPv4 後恢復四條健康連線。一般層級日誌留在音響 `/tmp/mipod-cloudflared.log`，重開即清除；不開啟 debug 記錄。

## 雙機 SSH 入口（2026-10-31）

第一台：`./deploy/cloudflared/ssh-speaker-1.sh`，對應 `pod-1.example.com`。
第二台：`./deploy/cloudflared/ssh-speaker-2.sh`，對應 `pod-2.example.com`。
兩台使用各自經 USB 核對的主機公鑰，嚴格驗證；不需要接 USB 即可 SSH。校網認證有效且 Tunnel 正常時適用。
