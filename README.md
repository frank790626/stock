# 美股趨勢線監控網站（`frank790626/stock`）

依 [趨勢線提示詞-最新版.txt](docs/趨勢線提示詞-最新版.txt) 建置的私人美股趨勢線監控與自動更新系統。

## 架構說明

- **`index.html`**：前端監控網頁（深色交易終端風格、手機橫向捲動固定代號欄、個股 2 個月日K＋5/10/20/60MA＋成交量＋MACD 圖表、返回列表還原捲動位置）。
  - 改為直接讀取 `./config/stocks.json` 與 `./data/snapshot.json`，徹底避開瀏覽器對 Yahoo Finance 的 CORS 限制，支援 iOS Safari / Chrome / Edge。
- **`config/stocks.json`**：主要持股（24 檔）、觀察清單（125 檔）、分類順序與 Yahoo 指數／期貨代號對照表（單一設定來源）。
- **`data/snapshot.json`**：由 GitHub Actions 定期從 Yahoo Finance 抓取的 6 個月日K快照與盤中／收盤狀態標記。
- **`scripts/trendline.py`**：與 `index.html` 100% 一致的趨勢線、均線、MACD 計算與同日 K 棒去重邏輯。
- **`scripts/update_data.py`**：Yahoo Finance 抓取腳本（帶瀏覽器 `User-Agent`、雙主機 `query1/query2` 重試、美股假日自動略過、夏令 EDT／冬令 EST 自動校準與事件推播）。
- **`scripts/verify_logic.py`**：驗證 `COHR`、`GOOG`、`BE`、`MP` 四個基準範例、K 棒去重、假日排程與 Python／JS 全 149 檔數字一致。
- **`.github/workflows/update-stocks.yml`**：GitHub Actions 自動更新排程：
  - 美股交易日盤前 15 分（09:15 ET）、開盤後 3 分（09:33 ET）、開盤後 15 分（09:45 ET）、開盤後 1 小時（10:30 ET）
  - 台北時間週二至週六 08:05（美股收盤後重抓重算）
  - 美股休市日自動略過不通知；亦支援於 GitHub Actions 頁面手動觸發（`workflow_dispatch`）。

## 啟用事件推播（選配）

無重要事件或預警時完全保持安靜；若希望在偵測到事件時自動收到通知，可於 GitHub Repository **Settings → Secrets and variables → Actions** 新增以下任一組 Secret：

| 通知管道 | Repository Secrets |
| --- | --- |
| Telegram | `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID` |
| Discord | `DISCORD_WEBHOOK_URL` |
| LINE Messaging API | `LINE_CHANNEL_ACCESS_TOKEN`、`LINE_USER_ID` |
| 自訂 Webhook | `NOTIFY_WEBHOOK_URL` |

另可在 **Variables** 設定 `SITE_URL`（例如你的網頁網址），推播訊息底部會附上連結。

## 本機執行與驗證

```bash
# 驗證四個基準範例與 Python / JS 全 149 檔計算一致
python3 scripts/verify_logic.py

# 手動更新最新 Yahoo Finance 日K資料
python3 scripts/update_data.py --fetch --slot manual

# 本機預覽網頁
python3 -m http.server 8000
# 瀏覽器開啟 http://localhost:8000
```

> 本專案僅為技術指標與趨勢線規則判讀工具，非投資建議，不自動下單。