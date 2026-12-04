# 授權與來源

MiSound 是開源專案，各部分的授權如下：

| 路徑 | 授權 | 來源 |
|---|---|---|
| `xiaoai-agent/`、`xiaoai_asr_probe/` | LGPL-3.0（見 `LICENSE`，並適用 `COPYING` 中的 GPL-3.0 條文） | 衍生自 [stevenjoezhang/xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent)，MiSound 對語音擷取、家電控制、音樂與 Spotify 工具做了修改 |
| `upstream-open-xiaoai/`、`deploy/client-patch/`、`deploy/flash-tool/` | MIT（見 `upstream-open-xiaoai/LICENSE`） | [Open-XiaoAI](https://github.com/idootop/open-xiaoai)，Copyright (c) 2024 Del Wang |
| `mipod_core/`、`deploy/` 其餘部分、`docs/` | LGPL-3.0 | MiSound 原創 |
| `mipod_core/web/v2/fonts/` | SIL Open Font License 1.1（見該目錄 `OFL.txt`） | 自 Google Fonts 自架：Noto Sans TC、Noto Serif TC、Cormorant、DM Sans、JetBrains Mono，著作權屬各字型作者 |

`deploy/spotify/` 只提供給 [librespot](https://github.com/librespot-org/librespot)（MIT）的修補檔與新增的原始碼檔案，不包含 librespot 原始碼或建置好的執行檔。

`deploy/stereo/` 會在音響上執行 [Snapcast](https://github.com/badaix/snapcast)（GPL-3.0）。本 repo 不附 Snapcast 執行檔，需要自行建置。

「小愛」「Xiaomi」「Spotify」「Home Assistant」是各自權利人的商標。本專案與這些公司沒有關係，也沒有獲得它們的背書。使用風險請見 `DISCLAIMER.md`。
