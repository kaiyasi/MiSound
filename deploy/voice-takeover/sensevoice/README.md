# 快速語音辨識

NAS `~/services/mipod-sensevoice`，容器 `mipod-sensevoice`，
綁定 `172.18.0.1:12009`，CPU 上限 4、記憶體上限 2 GiB。
官方 SenseVoice int8 模型與 sherpa-onnx 1.13.8，本地運算，不使用付費語音 API。
權重目錄為 `models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17`，
來自 [官方預訓練模型](https://k2-fsa.github.io/sherpa/onnx/sense-voice/pretrained.html)。

保留原生 mipns 的實體麥克風、AEC 與陣列處理，音訊仍由 speech.usock 經音響送進 HA 驗證入口。
HA 設定的主端點為此服務，例外或故障才轉到原 Whisper 12002；空白結果不觸發重跑。
不以 Whisper 的分數套用到另一模型，不再用 -0.8 門檻把有效語音清成空白。
輸出經 OpenCC 轉臺灣繁體，音訊只在記憶體中處理，日誌只記延遲與字數。

既有合成笑話與玄關燈測試分別約 0.05 / 0.07 秒，無聲回空白；
公開 HA 路徑笑話測得約 1.18 秒。這些是測試音檔，不代表使用者房間環境的辨識率。
回復時將 HA 私有設定的 asr_url 改回 12002，再重新載入組件；原始設定已備份。
