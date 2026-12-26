# Video to Subtitle｜本地語音轉字幕工具

把錄好的課程變成可校對的字幕，再整理成可搜尋的網頁教材。以 OpenAI Whisper 的 faster-whisper／mlx-whisper 實作在本機處理影音，適合教師準備數位教材，不必上傳影片到雲端。

🌐 [官方網站](https://kaoshou.github.io/Video-to-Subtitle/) ｜ 📖 [完整使用手冊（繁體中文）](docs/USER_GUIDE.zh-TW.md) ｜ [版本更新內容](https://github.com/kaoshou/Video-to-Subtitle/releases/latest)

## 下載與快速上手

| Windows 免安裝版 | Windows 安裝版 | macOS |
| --- | --- | --- |
| [下載 ZIP](https://github.com/kaoshou/Video-to-Subtitle/releases/latest) | [下載安裝程式](https://github.com/kaoshou/Video-to-Subtitle/releases/latest) | [下載 DMG](https://github.com/kaoshou/Video-to-Subtitle/releases/latest) |

Windows 安裝版將執行環境在安裝時一次展開，通常比每次需要解壓的免安裝版啟動快；兩者的字幕計算方式相同。正式發行版不需另裝 Python 或 FFmpeg；首次使用某個模型仍需下載。

免安裝版下載後先解壓 ZIP，再執行內部的 `VideoToSubtitle.exe`。檔名會標示版本、平台與架構，Windows 安裝程式只提供一份。上方連結皆前往最新正式 Release；[官網下載按鈕](https://kaoshou.github.io/Video-to-Subtitle/)會自動對應最新成品。

## v2.12.3｜保護原始字幕與 Moodle 觀看紀錄

本版改善斷線後的進度恢復，避免新版教材覆蓋舊嘗試。EverCam 更新同名字幕前會備份不同內容的原檔，字幕編輯器也會保留 WebVTT 的位置設定與註解。

在 **網頁播放器 → 批次匯出教材** 加入影片或資料夾，選「兩者都要」，每支影片就會產生一個可分享的 HTML 資料夾和一個可上傳 Moodle 的 SCORM 1.2 ZIP。可沿用同名多語字幕，EverCam 課程也會保留章節。

![SCORM 播放器顯示觀看軌跡、補看按鈕及學習紀錄](docs/images/player-scorm.png)

- **觀看軌跡**　深綠色顯示已看過的片段。學生跳過部分內容時，可按「補看」從第一段漏看的地方開始播放。
- **學習紀錄**　展開「紀錄」可查看本次與累積閱讀時數、觀看比例和同步狀態。預設不設完成門檻。重播只累計時間。
- **進度保存**　播放時定期回報 Moodle。斷線後會嘗試暫存進度，恢復連線後自動重送。
- **選用計分**　勾選「將觀看比例回報為 Moodle 成績」後，看過 85% 的影片就回報 85 分。
- **AI 工具連接**　可請 AI 校對、翻譯後透過 MCP 直接打包 SCORM 教材。
- **Apple Silicon**　MLX 會顯示辨識進度，開啟精準時間軸時可重用音訊特徵。可在進階設定啟用分段批次。

[批次匯出教學](docs/USER_GUIDE.zh-TW.md#批次匯出教材) ｜ [學生操作說明](docs/USER_GUIDE.zh-TW.md#找出漏看的片段) ｜ [本次更新說明](docs/releases/v2.12.3.md)

### 雙語字幕與手機閱讀

一般 MP4 和 EverCam 網頁播放器都能同時顯示兩種語言。以中英教材為例，將 `media.mp4`、`media.zh-TW.srt` 與 `media.en.srt` 放在同一個資料夾，建立網頁後，在 **CC** 選正體中文，再將 **副字幕** 設為英文。

- **手機直向**時，雙語字幕自動移到影片下方，讓學生看清投影片與程式碼。也可在 **CC → 字幕外觀 → 顯示方式** 選「影片內」或「影片下方」。
- **逐字稿**預設跟隨播放，搜尋時暫停跟隨。一般 MP4 開啟即顯示逐字稿，EverCam 保留章節索引。

<img src="docs/images/player-mobile.png" width="640" alt="手機直向播放示範。左側為一般 MP4 的雙語字幕與逐字稿，右側為 EverCam 的雙語字幕與章節索引">

[雙語字幕操作教學](docs/USER_GUIDE.zh-TW.md#雙語字幕與顯示方式)

## 透過 MCP 讓 AI 協助製作多語教材

**啟用選用的 MCP「AI 工具連接」，用對話完成「本機轉字幕 → AI 翻譯 → 多語網頁播放器」。** 不必逐份複製字幕、整理時間軸，再手動加入各語言。原本的桌面操作仍可獨立使用，MCP 預設關閉。

```text
你的影片 → 本機 Whisper 轉錄 → AI 分批翻譯 → 人工核對 → 多語網頁教材
             可指定模型          保留時間軸         搜尋／逐字稿／章節
```

1. 開啟主畫面的「AI 工具連接」，啟用後選擇要使用的 AI 工具。
2. 偵測並設定工具；Claude Desktop 可匯出 MCPB，其他工具也可用手動設定。重新啟動 AI 工具並確認 MCP 已連接。
3. 在 AI 對話指定影片路徑與需求；可先問「有哪些模型已下載？」再選擇。

> 請用 large-v3-turbo 把這個資料夾的 MP4 轉成繁體中文字幕，校正後翻成英文與越南文，保留時間軸。每支影片各匯出 HTML 和 SCORM 1.2，不設完成門檻，並列出成果位置。

| AI 協作能力 | 實際用途 |
| --- | --- |
| 多種客戶端 | Codex、Claude Code／Desktop、Gemini CLI、Antigravity、Cursor、VS Code／Copilot、OpenCode；另可手動設定其他 MCP 工具。 |
| 模型透明 | 查詢下載狀態、指定模型、預覽執行計畫；首次預設 `large-v3-turbo`，不默默改用 tiny。 |
| 多語教材 | 分批翻譯、專有名詞對照、接續缺少批次；辨識 MP4／EverCam／OpenCam，保留章節與既有語系。 |
| 品質與進度 | 顯示檔名、階段及實際進度；提供待校對提示，完成後回報模型、語言與結果位置。 |

![AI 工具連接：啟用與設定工具](screenshot_mcp_connect.png)

![AI 工作狀態：多語 SCORM 教材完成摘要](screenshot_mcp_jobs.png)

本機轉錄不會把影片送到雲端；**AI 客戶端可能將字幕文字送到雲端服務**，費用與額度依該服務而定。一般模式不需先設定允許資料夾；需要限制範圍時可選用資料夾限制。保留路徑與安全寫入檢查，不清空模型、不覆寫原始素材。

[AI 工具連接完整教學](https://kaoshou.github.io/Video-to-Subtitle/mcp/) ｜ [原始碼內的 MCP 手冊](docs/MCP.zh-TW.md)

### 不使用 AI 連接，也能照常轉字幕

1. 加入或拖入影片／音訊，選擇已下載的模型。
2. 選運算單元與 SRT；中文課程可勾選「強制繁體中文」。
3. 按「開始產生字幕」，完成後進入「字幕校對」。
4. 核對字幕後儲存，供教學平台使用，或透過「網頁播放器」製作教材。

![v2.12.1 主操作介面](screenshot_main.png)

桌面程式截圖均擷取自 **v2.12.1**，採用 Linux 虛擬顯示環境與示範教材。Windows、macOS 的字型與視窗外觀可能略有差異。

## 字幕生成效率

CPU／CUDA 預設啟用「批次加速（試用）」：先以 VAD 找出同一支影片的語音片段，再將多段音訊一起送入辨識。批次大小預設「自動（建議）」，載入模型後依當時可用 RAM／VRAM、模型、精度與實體核心保守估算；可手動改為 2／4／8／16／32，或關閉；不是同時處理多部影片。既有數字設定會保留，記憶體不足時仍可縮小批次或回退。

- 音訊解碼結果會重複利用，減少重試時的重複處理。
- 記憶體不足時縮小批次，必要時回到一般轉錄；品質或時間軸檢查異常也會回退重做。
- 成功後才發布字幕，保留既有輸出；日誌顯示目前階段、階段耗時及總耗時。
- Apple Silicon 的 MLX 在精準時間軸模式下可重用同一段音訊的辨識特徵。預設使用原生辨識。在「進階設定」開啟 VAD 和「批次加速（試用）」並選「自動」，連續講課優先保留上下文，長停頓多的教材則可略過靜音並分段辨識。

![批次加速處理流程](docs/images/batch-flow.svg)

[批次大小與效能調整](docs/USER_GUIDE.zh-TW.md#批次加速試用) ｜ [效能更新說明](docs/releases/v2.9.0.md)

## 校對更有方向，也保留你的修改

編輯器以 `!` 標記建議檢查的字幕，提供待校對數量、原因提示及篩選：

| 提醒 | 如何運作 |
| --- | --- |
| 辨識信心偏低 | 模型提供的平均對數機率低於 -1.0 時提醒；這不是「正確率百分比」。 |
| 疑似重複內容 | 模型壓縮比大於 2.4，或相鄰字幕文字相同時提醒，協助尋找重複辨識。 |
| 時間軸問題 | 檢查非法時間、結束早於開始，以及相鄰字幕重疊。 |

提醒不會自動刪除或改寫字幕；未被標記也不保證正確。模型信心資訊只保留於本次操作，重新開啟既有 SRT／VTT 時仍能檢查文字重複與時間軸，但不會憑空產生信心分數。

![字幕校對器與影音同步預覽](screenshot_editor.png)

支援同步預覽、搜尋、分割／合併、獨立儲存及 Ctrl+S／macOS ⌘S。未儲存時顯示狀態，關閉前可儲存、捨棄或返回編輯。[校對操作與判定細節](docs/USER_GUIDE.zh-TW.md#待校對提醒)

## 從字幕到數位教材

| 使用情境 | 提供的功能 |
| --- | --- |
| 一般影片／音訊 | SRT、VTT、TXT、TSV、JSON；多檔案依序轉錄；前導提示、專有名詞及繁體中文後處理。 |
| 一般 MP4＋字幕 | 自動配對同檔名及語系字幕，另存含影片與 `index.html` 的網頁資料夾；右側直接顯示可搜尋的逐字稿。 |
| EverCam 課程 | 保留原首頁備份，轉換為支援章節、多語字幕與逐字稿搜尋的播放器。 |
| 批次匯出教材 | 開啟「網頁播放器」→「批次匯出教材」，可為每支 MP4 或 EverCam 課程建立 HTML 網頁、SCORM 1.2 ZIP 或同時匯出兩者。[操作步驟](docs/USER_GUIDE.zh-TW.md#批次匯出教材) |
| Moodle 教材包 | 支援播放計時、續播與完成門檻。可選擇[依觀看比例回報成績](docs/USER_GUIDE.zh-TW.md#將觀看比例回報為成績)，預設關閉。也可透過 [MCP](docs/MCP.zh-TW.md#用-ai-匯出-moodle-教材) 將已校對和翻譯的字幕直接打包為多語 SCORM 教材。 |
| OpenCam 網頁 | 備份後置入字幕資料，保留原播放器、章節及其他語系字幕。 |
| 網頁閱讀與輔助操作 | 逐字稿搜尋、點擊跳轉、跟隨播放、字級／對比設定、鍵盤導覽與 HTML／TXT 閱讀版下載。 |

播放器使用已提供的字幕軌。需要其他語言時，可透過 MCP 串接 AI 翻譯，再加入播放器。自動字幕、AI 翻譯及閱讀版仍須人工核對內容。[網頁播放器與完整手冊](docs/USER_GUIDE.zh-TW.md)

## 模型與設定

可選的「AI 工具連接」透過 MCP 讓 AI 客戶端進行本機轉錄、分批翻譯字幕並建立多語播放器，預設關閉。可自動辨識 OpenCam／EverCam，保留章節並輸出對應播放器；一般 MP4 則輸出逐字稿播放器，結果均另建資料夾。首次啟用後可直接指定影音或字幕路徑，不必先設定資料夾；需要限制範圍時，可在「進階管理」開啟資料夾限制。本工具不收取 API key；字幕可能由 AI 客戶端送往雲端，帳號費用與額度依服務而定。[啟用與操作說明](docs/MCP.zh-TW.md)

可在 AI 對話查詢已下載模型並選擇，完成後會回報實際使用模型。首次使用預設 `large-v3-turbo`，既有模型選擇保留。[第三方元件與授權聲明](THIRD_PARTY_NOTICES.md)

Windows 可選 CPU 或相容 NVIDIA CUDA；Apple Silicon Mac 可選 MLX，亦可使用 CPU。模型涵蓋 `tiny`、`base`、`small`、`medium`、`large-v3`、`large-v3-turbo`，速度與品質依內容及設備而異。

![進階轉換設定與批次大小](screenshot_advanced.png)

[各選項的預設值、輸入範例與作用](docs/USER_GUIDE.zh-TW.md#完整轉錄設定) ｜ [模型選擇指南](docs/USER_GUIDE.zh-TW.md#模型選擇指南)

![模型快取與儲存管理](screenshot_models.png)

模型可預先下載並自訂儲存位置；更新程式不主動清除模型。轉錄、校對與網頁匯出可離線執行；下載模型與檢查版本需要網路，影音不會因此上傳。[安裝及模型管理](docs/USER_GUIDE.zh-TW.md#下載與系統需求)

## 開發與協助

從原始碼執行、環境與打包步驟見[開發者說明](docs/USER_GUIDE.zh-TW.md#從原始碼執行)。回報問題請提供作業系統、程式版本、運算單元、模型及完整錯誤日誌，勿附私人教材或個資。

[GitHub Issues](https://github.com/kaoshou/Video-to-Subtitle/issues) ｜ [歷史版本](https://github.com/kaoshou/Video-to-Subtitle/releases)

本工具僅供學習與個人使用，使用者應自行確認辨識結果及素材使用權利，不提供任何擔保。

© 2026 崑山科技大學 鄭郁翰（Yu-Han Cheng） · kaoshou@gmail.com
