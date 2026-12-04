# MiPod SearXNG

音響專用實例部署在 NAS 的 `~/services/mipod-searxng`，
容器 `mipod-searxng`，綁定 `172.18.0.1:12007`，設定與快取使用獨立目錄。
不改動其他專案既有的 SearXNG。

映像固定為 `searxng/searxng@sha256:79180616c984f39524f6f27f19625a46f82c8ad4aa6a2e553db52b14e1b4a768`。
啟用 Google、Bing、Bing news 與 Wikipedia；實測 Google 回覆存取拒絕，目前使用備援來源。
Brave、Yahoo、Startpage 測試分別遇到限流、協定錯誤及 CAPTCHA，沒有保留為啟用來源。

HA 的 `mipod_voice` 組件提供驗證過的 POST 搜尋入口：
`https://home.example.com/api/mipod_voice/search`。
以限定憑證授權，接受 `query`、`topic`、`time_range`、`max_results`，
最多傳回五筆來源與摘要，不提供任意網址抓取或其他 HA 管理功能。

音響現有 `web_search` 工具採用 JSON 搜尋介面；設定欄位沿用
`agent.web_search.tavily_url`，但此部署指向自架轉接介面，沒有使用 Tavily 服務。
`api_key` 放限定憑證，`timeout_s` 為 18，預設三筆結果。
搜尋回傳來源網址供 LLM 整理，摘要受長度限制。
結果不相關時，模型改用較短關鍵詞重試一次；仍無相關結果時必須說明無法查證。
現場測試發現 Bing 對部分多詞查詢會傳回不相關網站，更新至官方最新版後仍會發生。
一般知識另加入 Wikipedia；新聞使用 Bing news。這是目前上游搜尋品質的限制，
不能保證每一個問題都能查到可靠結果。

SearXNG 本身不收按次 API 費；整理搜尋結果仍使用已選模型的 token 額度。
Google 等上游可能限流、要求 CAPTCHA 或拒絕來源；不可假設 Google 一直可用。

管理：

```sh
ssh -F /dev/null user@nas.example.com \
  'docker compose -f ~/services/mipod-searxng/compose.yaml ps'
```

需要瀏覽器介面時可透過 SSH 本機轉送：

```sh
ssh -F /dev/null -L 12007:172.18.0.1:12007 user@nas.example.com
```

再開啟 `http://localhost:12007`。

模型測試紀錄：`nemotron-3-ultra-free` 與 `nemotron-3.5-lightning-free`
透過官方 OpenCode 容器仍收到 FreeTierError 403。使用者授權沒有可用免費模型時
保留 `deepseek-v4.1-flash` Go；目前沒有將其他收費模型設為自動備援。

部署驗證：27 項 Rust 測試通過；HA 搜尋入口對未授權請求回覆 401、空查詢 400。
一般查詢與新聞查詢均取得實際來源；Wikipedia 回傳清單與資訊框。
音響已載入搜尋設定並重啟，PCM 麥克風註冊正常。
最後以音響上的正式程式呼叫搜尋工具，成功根據維基百科與學校網站回答
音響上的更新前程式與設定保留為 `*.before-searxng`。

官方文件：[安裝](https://docs.searxng.org/admin/installation-docker.html)、
[搜尋 API](https://docs.searxng.org/dev/search_api.html)。
