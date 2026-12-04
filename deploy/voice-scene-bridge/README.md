# 原生小愛到 HA 的限定口令轉接

此方案唯讀 `/tmp/mico_aivs_lab/instruction.log`，只接受最終語音辨識事件，
將完整符合設定的口令轉成指定 HA webhook。保留原生麥克風與小愛服務。
不呼叫 LLM、不另外執行語音辨識。

**原生小愛仍會執行同一句話。不可將現有米家裝置控制語句直接加入此轉接。**
建議使用米家不存在的專用場景名稱，例如「執行照明一號」至「執行照明四號」。
實際仍須測試原生小愛是否只回覆找不到場景，確認沒有額外裝置動作。
這種轉接無法消除原生小愛的回覆；若要自然語句與一致回覆，須完整接管語音。

目前只有程式與測試，尚未部署、建立 webhook 或啟用語音控制。

私密 JSON 設定格式：`{"routes":{"執行照明一號":"https://home.example.com/api/webhook/<隨機秘密>"}}`。
設定檔權限應為 600，不可提交版本庫。每個 webhook 僅允許呼叫一個固定 HA 場景，
不可接受任意 service/entity。公開 HTTPS webhook 需 `local_only: false` 並只允許 POST。
不需把 HA 管理員 token 放到音響。

```sh
go test ./...
CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=7 go build -trimpath -o /tmp/mipod-voice-scene-bridge .
```

預設僅試跑：`mipod-voice-scene-bridge -config /data/mipod/voice-scenes.json`。
只有明確加 `-execute` 才會發送場景請求。啟動時忽略既有事件，
同一對話只處理一次；HTTP 失敗也不重送。HTTP 成功僅表示 HA 接收，
燈光是否完成由既有 HA 場景的狀態與錯誤通知判斷。

米家原有點動設定應保留，不能把點動的「關」當成燈的實際關閉。

參考：[HA webhook 觸發條件](https://www.home-assistant.io/docs/automation/trigger/#webhook-trigger)。
