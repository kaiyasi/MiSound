# MiPod Core 後端操作說明

目前正式網站為 `https://home.example.com`，NAS 已部署 `mipod-core:release-20261031-02` 與內部 `mipod-stereo:release-20261031-02`。提供自有登入、設備紀錄、兩台音響實際狀態、Spotify 基本控制，以及 Spotify 立體聲啟用／停用／交換聲道。正式部署與驗收證據見 [2026-10-31 發行紀錄](../../docs/mipod-system-release-20261031.md)。

本文件下方的 Compose 是基礎設定；正式環境另有 NAS 的 `deployment.yaml`，加入 NPM 網路與內部 agent。設備紀錄與實際音響狀態分別保存；新增紀錄不會自動探索或配對硬體。排程、燈光及對話尚未移轉到 Core，既有 HA 保留。2026-11-24 免登入變更的 Codex Security 差異掃描啟動失敗，資安審查狀態為 pending，不代表通過。

## 必要條件與部署設定

- 需有 Docker Compose、單一持久化資料卷，以及可信任的主機管理者。管理 Docker 的人可控制容器與資料，視為可信任管理者。
- 對外只支援同機可信任反向代理或 SSH 隧道。Core 在容器內監聽 `0.0.0.0:18765`，Compose 僅發布主機的 `127.0.0.1:18765`；不得改用 host network 或公開發布 IPv6 埠。
- 每次部署只設定一個允許的 Host 與 Origin。Compose 需要下列非秘密設定；不要把管理者密碼放進環境變數。

本機 HTTP／SSH 隧道使用 `local` 模式，Origin 必須是 loopback HTTP：

```sh
export MIPOD_CORE_MODE=local
export MIPOD_CORE_ALLOWED_HOST=localhost:18765
export MIPOD_CORE_ALLOWED_ORIGIN=http://localhost:18765
```

同機反向代理使用 `tls` 模式，TLS 必須在可信任代理終止，外部 Origin 必須是 HTTPS：

```sh
export MIPOD_CORE_MODE=tls
export MIPOD_CORE_ALLOWED_HOST=mipod.example.invalid
export MIPOD_CORE_ALLOWED_ORIGIN=https://mipod.example.invalid
```

Host 必須與瀏覽器及代理送到 Core 的 Host 完全相符；不符會回應 403。local／tls 模式與 Origin 不相容時應拒絕啟動。Core 不使用用戶端提供的 `Forwarded` 或 `X-Forwarded-*` 標頭判斷安全模式或來源。外部連線不得使用 HTTP。

Compose 以 `deploy/mipod-core/Dockerfile` 為 Dockerfile，服務名稱為 `core`，資料庫路徑為 `/var/lib/mipod-core/core.sqlite3`。Dockerfile 的伺服器進入點是 `python -B -m mipod_core.http_server`；Compose 傳入資料庫、bind 位址、埠、允許的 Host、Origin、`local`／`tls` 模式與認證模式參數。`MIPOD_CORE_*` 環境變數只供 Compose 插值，不是密碼輸入管道。

`MIPOD_CORE_AUTH_MODE` 可設為 `password` 或 `open`，未設定時使用 `password`。`open` 會停用登入、工作階段與 CSRF 驗證，任何能連到 Core 且 Host 符合設定的用戶端都可呼叫所有管理與設備控制 API；網址只方便找到服務，不會限制誰能操作。Apple 捷徑或其他小工具可在此模式直接呼叫 API。正式環境只有在接受這個存取範圍時才設定 `open`。

若要在本機預覽使用免登入模式，可設：

```sh
export MIPOD_CORE_AUTH_MODE=open
```

### 建置映像與選用版本

從儲存庫根目錄執行 staged build：

```sh
sh deploy/mipod-core/stage-build.sh
```

腳本會建立暫存建置目錄，依明確 allowlist 複製 `Dockerfile`、`mipod_core/login-requirements.txt`、`mipod_core/*.py`、指定的網頁檔案、兩張指定 PNG 插畫與主題樣式，再執行 `docker build -t mipod-core:local`；Docker 收到的是這個暫存目錄，不是儲存庫根目錄。腳本結束時會移除暫存目錄。建置只產生本機映像，不會啟動或部署服務。

`compose.yaml` 使用 `image: mipod-core:local`，沒有 Compose build 設定。建置完成後，以映像啟動：

```sh
docker compose -f deploy/mipod-core/compose.yaml up -d --no-build
```

`mipod-core:local` 是可變標籤；每次執行 staged build 都會更新它。要保留可回退的版本，將建置結果加上唯一版本標籤，並以 Compose image override 部署該標籤。以下版本字串僅為格式範例；每次發行須選新值，不要重用或覆寫已部署版本標籤：

```sh
docker tag mipod-core:local mipod-core:release-2026-10-30-01
sudo install -d -m 0755 /etc/mipod-core
sudo tee /etc/mipod-core/image-release-2026-10-30-01.yaml >/dev/null <<'YAML'
services:
  core:
    image: mipod-core:release-2026-10-30-01
YAML
sudo chmod 0644 /etc/mipod-core/image-release-2026-10-30-01.yaml
docker compose \
  -f deploy/mipod-core/compose.yaml \
  -f /etc/mipod-core/image-release-2026-10-30-01.yaml \
  up -d --no-build
```

升級前記錄目前執行映像的 image ID，並建立及確認資料卷外備份。新版本通過核准驗收後才執行 rollout；回退時使用升級前保留的 image override 與版本標籤，並依「停機還原」先還原升級前資料庫備份。Docker 標籤本身可被改寫，版本標籤須由操作人員依不可覆寫政策管理；這些步驟尚未在部署主機驗證。

## 後端介面

- 公開 `GET /healthz` 僅回傳 `{"status":"ok"}`，不代表資料庫以外的服務、Home Assistant 或設備可用。
- `password` 模式使用 `POST /api/login`，管理 API 需要有效工作階段與 CSRF 驗證；`open` 模式不要求登入、Cookie、CSRF 或 Origin，`GET /api/session` 會標記目前為匿名使用。兩種模式都只接受設定中的 Host。
- 設備修改與刪除在兩種模式都要帶 GET 回應提供的 ETag 作為 `If-Match`；缺少前置條件回 428，版本衝突回 409。
- 設備紀錄只代表管理資料。第一階段狀態固定為 `unconfigured`，觀測欄位為 null；建立紀錄不會配對、控制、探索或檢查實際設備。

## 管理 CLI 與密碼輸入

以下命令使用目前 Compose 服務和資料庫路徑。須先有經核准建置的映像且 `core` 服務正在執行；這些範例不表示服務已可部署。

### 初始化管理者

```sh
docker compose -f deploy/mipod-core/compose.yaml exec core \
  python -B -m mipod_core.admin_cli init-admin \
  --database /var/lib/mipod-core/core.sqlite3
```

預設互動 TTY 會隱藏輸入並要求確認；密碼至少 12 個字元，沒有預設密碼。已初始化時 CLI 拒絕再次初始化。若使用 stdin，CLI 讀取一行密碼；請由受保護的輸入來源提供。密碼不得放在命令列參數、shell 命令文字或環境變數中，也不要輸出或記錄密碼。

### 復原管理者密碼

僅由受信任的主機管理者在本機執行。復原會設定新密碼並撤銷所有工作階段；沒有網路復原路由。

```sh
docker compose -f deploy/mipod-core/compose.yaml exec core \
  python -B -m mipod_core.admin_cli recover-admin \
  --database /var/lib/mipod-core/core.sqlite3
```

密碼以 TTY 隱藏輸入並確認，或由 stdin 提供一行；遵守與初始化相同的密碼保護規則。

### 線上備份

預設 Compose 只掛載 Core 資料卷。要把備份寫到資料卷外，先將受保護的主機儲存掛載在專用位置，再建立備份目錄並確認該目錄實際位於預期掛載上、且不在 `mipod_core_data` 資料卷內。若掛載資訊與預期不符，停止操作，不要使用該目錄。目錄需由容器 UID/GID `10001:10001` 寫入；以下以 `/srv/mipod-core-backups` 為例：

```sh
export MIPOD_CORE_BACKUP_DIR=/srv/mipod-core-backups
sudo install -d -o 10001 -g 10001 -m 0700 "$MIPOD_CORE_BACKUP_DIR"
findmnt --target "$MIPOD_CORE_BACKUP_DIR" --output TARGET,SOURCE,FSTYPE,OPTIONS
sudo tee /etc/mipod-core/backup-volume.yaml >/dev/null <<'YAML'
services:
  core:
    volumes:
      - type: bind
        source: ${MIPOD_CORE_BACKUP_DIR:?Set MIPOD_CORE_BACKUP_DIR to the protected host path}
        target: /protected-backups
        read_only: false
        bind:
          create_host_path: false
YAML
sudo chmod 0644 /etc/mipod-core/backup-volume.yaml
```

先確認 `findmnt` 的 `TARGET`、`SOURCE`、檔案系統類型及掛載選項符合預期的受保護儲存；不要只因路徑存在就當作外部備份已設定。使用前必須以包含 `backup-volume.yaml` 的 Compose 檔案清單建立或重建 `core` 容器，讓 bind mount 實際套用：

```sh
docker compose \
  -f deploy/mipod-core/compose.yaml \
  -f /etc/mipod-core/backup-volume.yaml \
  up -d --no-build
```

若使用版本化映像，也要在這次建立或重建時一併指定相同的 image override。只在後續 `exec` 命令加入 `-f /etc/mipod-core/backup-volume.yaml` 不會替既有容器新增掛載。建立或重建完成後，以包含備份掛載 override 的 Compose 檔案清單執行備份或還原；若使用版本化映像，每條 Compose 命令也須包含相同的 image override。以下命令未使用版本化 image override：

```sh
docker compose \
  -f deploy/mipod-core/compose.yaml \
  -f /etc/mipod-core/backup-volume.yaml \
  exec core \
  python -B -m mipod_core.admin_cli backup \
  --database /var/lib/mipod-core/core.sqlite3 \
  --destination "/protected-backups/core-$(date -u +%Y%m%dT%H%M%SZ).sqlite3"
```

備份使用 SQLite online backup API，可在 Core 執行時建立一致性快照；備份會清除工作階段資料、驗證完整性，並以檔案權限 `0600` 發布。目的目錄必須事先存在、由操作人員專用且受保護；程式會將該目錄權限設為 `0700`。目的檔必須是新路徑，既有檔案不會被覆寫。操作人員負責保存備份並管理保留期限；不要將備份放進線上資料卷來冒充資料卷外備份。

### 停機還原

還原要求 Core 停止，操作期間來源與目標目錄皆由操作人員獨占控制。來源備份必須是獨立、已關閉的檔案；目標是現有資料庫檔。預設 Compose 沒有來源備份掛載，須先依「線上備份」設定受保護掛載，並使用已核准的映像。

```sh
docker compose \
  -f deploy/mipod-core/compose.yaml \
  -f /etc/mipod-core/backup-volume.yaml \
  stop core
docker compose \
  -f deploy/mipod-core/compose.yaml \
  -f /etc/mipod-core/backup-volume.yaml \
  run --rm --no-deps \
  --entrypoint python core -B -m mipod_core.admin_cli restore \
  --database /var/lib/mipod-core/core.sqlite3 \
  --source /protected-backups/core-backup.sqlite3 \
  --core-stopped --exclusive-directory-control
docker compose \
  -f deploy/mipod-core/compose.yaml \
  -f /etc/mipod-core/backup-volume.yaml \
  start core
```

CLI 會檢查 SQLite 完整性與目前支援的 schema 版本、清除還原資料中的工作階段，並先寫入暫存檔再原子替換目標。目標若有 SQLite `-wal`、`-shm` 或 `-journal` sidecar，還原會中止；不可手動刪除 sidecar 來繞過檢查。替換前失敗會保留原資料庫。若命令回報目錄同步失敗，替換已完成，但斷電後的持久性未能確認，不能假設舊資料仍在。

## 升級與回退

- 升級前先建立並確認資料卷外的備份；備份失敗就中止升級。記錄目前映像識別與部署設定，並保留升級前備份。
- Schema 遷移失敗時應拒絕啟動；較舊程式遇到較新 schema 也應拒絕啟動。不支援資料庫降版。
- 回退需先停止 Core，再依「停機還原」將升級前備份還原，最後才以先前版本啟動。不能只把程式版本切回舊版並沿用較新資料庫。
- Compose 使用 image tag，不會自行建置映像。正式升級或回退前，須完成核准的作業驗收、版本標籤保存與資料卷外備份；資安審查與掃描依本文件開頭所述延後，未完成本身不單獨阻擋部署。相關流程尚未在部署主機驗證，不得視為已可上線。

## 保護措施與待辦

Compose 目前設定容器以 UID/GID `10001` 執行、唯讀根檔案系統、移除所有 Linux capabilities、`no-new-privileges`、僅提供必要的 `/tmp` tmpfs、程序數限制，以及有限大小的 JSON 檔案日誌輪替。Core 不需要 Docker socket 或 Home Assistant 設定存取。

安全契約包含：管理者密碼至少 12 個字元，以獨立隨機 salt 和 Argon2id 儲存（至少 64 MiB、3 次迭代、平行度 1）；工作階段使用不可預測 token，資料庫僅存 token 雜湊，最長 12 小時，登出、密碼復原與還原會撤銷工作階段。Cookie 使用 `HttpOnly`、`SameSite=Strict`；tls 模式設 `Secure`。登入錯誤訊息一致，不永久鎖定帳號。登入採 Core 記憶體中的全域固定 60 秒窗口，每窗口 30 次嘗試後回 429 與 `Retry-After`；重啟可重設計數，不能視為分散式攻擊防護。

Core HTTP handler 不記錄請求路徑、內容、查詢字串、Cookie、session 或 CSRF token；部署代理也須避免記錄這些資料。私人回應須採 `no-store`、CSP、`frame-ancestors` 及 `nosniff`。驗證錯誤以不回顯原始輸入的 JSON 回應；請求主體上限 16 KiB，設備紀錄上限 500 筆。

部署前狀態與作業條件：

- 依使用者指示，本次原生資安審查，以及適用的依賴與秘密掃描不執行，狀態記為 **skipped/pending**；不得宣稱檢查已通過。使用者已接受檢查未完成時的部署風險；這些檢查未完成不單獨阻擋部署。
- 在目標主機先後記錄 `ss` 埠清單、HA 相關設定雜湊、排程／自動化及容器清單，確認既有服務不受影響；另於隔離環境驗證部署與停止 Core 的回退流程。
- 驗證 TLS 代理、Host／Origin 設定、秘密不落入 Core／代理日誌、受保護的資料卷外備份及停機還原。
