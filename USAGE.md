# 台股 PQC 觀察 Agent v2

需要 Python 3.9 以上及台北時區資料，無額外套件。解壓後切到 pqc-watch 目錄。

```sh
python3 scripts/report.py
```

報告寫到 latest.md，並同步產出可用瀏覽器開啟的 latest.html。行情直接讀取證交所與櫃買中心公開來源，首次執行開始累積本機 SQLite 快照。可在 Codex 開啟這個目錄並指定依 SKILL.md 查證及更新事件。events.json 是可檢視的事件紀錄，watchlist.json 是觀察名單與基準來源。重跑會把已列過的事件保留在公司最新進度，新增事件區僅列首次入庫的內容。

若收盤價相對上一筆快照變動至少 3%，或成交股數達前五筆均量的 1.5 倍，報告會標記。資料日期早於報告日期時保留收盤資料並標示日期，當次不觸發價量訊號。這些是研究篩選規則。

離線測試可用 --input-dir 指定含 TWSE.json、TPEx.json 的目錄，格式與公開行情端點一致。離線執行預設使用獨立狀態檔。--state 可指定資料庫，--report 可指定報告位置。

## 現有 Codex Automation

在既有任務中替換提示詞，沿用原排程。

> 在 /Users/samtu/Documents/ChatGPT/AI Agent 投資系統/pqc-watch-v2 依 SKILL.md 查證現有觀察名單，並依其中的週一流程掃描名單外公司。維護候選和事件紀錄，執行 scripts/report.py，讀取 latest.md，以繁體中文摘要新納入公司、待查證候選、重要事件、來源及資料缺漏。

## 候選欄位

每個代號保留一筆候選。候選資料沿用 watchlist.json 的 code、name、market、watch、stage、baseline 和 source，再加以下欄位。

| 欄位 | 值 |
|---|---|
| evidence_date | 原始證據發布日，格式 YYYY-MM-DD |
| source_grade | primary 為已核對的公司公告、法說、產品文件或當事方官方公告，secondary 為其他來源 |
| evidence_type | product、named_partnership、adoption、shipment、paid_project、revenue、mention 或 planned |
| review_note | 納入理由或仍待補齊的證據 |

研究流程負責查證來源與填寫分類。程式核對代號是否存在於指定市場的行情資料，並依證據分類決定是否納入。行情缺漏時保留候選，待下次執行核對。正式納入會寫入 watchlist.json，並記錄日期、原因與證據日。離線執行可預覽納入結果，使用獨立資料庫且不寫入正式名單。

短線波段觀察依已查證的官方產品公布、儲存的日收盤／成交量及同日三大法人淨買賣股數列出條件。當日行情或籌碼尚未公布時會標示待補資料。

## Render 盤後日報

Render Blueprint 放在此目錄根層。部署到專用 Git repo，讓 Render 在 repo 根層讀取 render.yaml。Blueprint 會建立獨立的 Starter Web Service 與 1 GB 持久磁碟。使用現有 Render 工作區時，先確認這兩個資源的增量費用。

台北時間平日 18:15 起擷取，資料不足時每 15 分鐘重試，最晚至 21:00。當日無有效行情時保留既有日報。當日有部分行情但籌碼或另一市場仍缺漏時，20:45 起可產出明確標示缺漏的日報。這個排程針對盤後資料，獨立於本機 14:00 Automation。

日報路徑為 /latest.html。瀏覽器登入帳號為 pqc，密碼在 Render 服務的環境設定中。/healthz 只提供健康狀態。行情、籌碼與 SQLite 狀態寫入 /var/data，首次部署時將 repo 內的觀察名單與研究資料複製到磁碟。後續可更新磁碟中的研究資料，重新部署不會覆寫它們。Codex 的新聞查證與本機研究資料目前未同步到 Render。

要在一次性工作階段測試抓取與產報，可執行：

```sh
python scripts/render_service.py --once
```

## Render 盤中唯讀 Worker

Blueprint 另有獨立的 Starter Background Worker，預設只測力旺（3529）。合併或同步 Blueprint 會新增計費服務。確認費用前，請保留在獨立分支。

- 在 Worker 的 Environment 輸入唯讀行情專用的 `FUBON_LOGIN_ID`、`FUBON_API_KEY`，以及需要時的 `FUBON_CERT_PASSWORD`。
- 把 .pfx 的 Base64 內容貼到 Worker 的 Secret Files，檔名為 `fubon-cert.b64`。程式以權限 0600 暫存解碼後的檔案，結束連線時清理。富邦金鑰的 IP 白名單應涵蓋核准的 Worker 對外 IP。
- Blueprint 的環境群組只共享日報資料 API 的專用 Token。富邦資料只放 Worker。Worker 使用 HTTPS 讀取日線、上一行情日法人籌碼、觀察名單和事件。
- 平日 09:01 起對已收完的 1 分 K 評估，包含 13:29 的 K 棒。若需要跳過休市日，設定 `PQC_CLOSED_DATES` 為以逗號分隔的 YYYY-MM-DD；即使沒有設定，也只會對當日且相符的 K 棒判斷。
- 先從 Worker Logs 驗證相鄰分鐘的 `valid` 都為 1。正式放大時，將 `PQC_SYMBOLS` 設為 ALL 以讀取整份名單，或設定逗號分隔的代號。日線不足或法人資料日期不符時顯示「待補資料」；每分鐘結果目前只寫到 Render Logs。

日報服務啟動時從 TWSE／TPEx 回補前 11 個有效行情日與最近行情日的法人籌碼，存入 /var/data。回補可重跑，已儲存日線不會覆寫。盤中 Worker 在資料未到齊時繼續標示待補資料。

## Codex 讀取盤中訊號

盤中 Worker 將每輪判斷發布到日報服務的 /api/v1/intraday-signals。日報服務只保留最新一輪，從持久磁碟提供 JSON，並以 stale 標記是否已超過三分鐘。資料包含分鐘、行情覆蓋率、代號、判斷與原因。Worker 使用既有工作資料 Token 寫入。唯讀 Token 無法寫入或讀取研究資料接口。

在 Render 日報服務的 Environment 查看 Blueprint 產生的 PQC_SIGNALS_READ_TOKEN。在 Mac「鑰匙圈存取」的登入鑰匙圈新增密碼項目，名稱與帳號都用 pqc-render-signals-read，密碼為該 Token。完成後執行 python3 scripts/read_render_signals.py。可讓 Codex Automation 執行同一指令並摘要其 JSON；只有 stale 為 false 時才視為正在更新。請先在該 Automation 實測 HTTPS 網路權限及鑰匙圈存取。富邦憑證仍由盤中 Worker 管理。

法人資料的暫時網路錯誤和指定 HTTP 錯誤會針對失敗市場重試，間隔 2 秒及 5 秒。日期不符或當日尚無資料依既有盤後排程再查。


## LINE 盤中私訊

在日報 Web Service `pqc-watch-report` 的 Environment 設定 `PQC_LINE_CHANNEL_ACCESS_TOKEN` 和 `PQC_LINE_USER_ID`。收件人僅接受 LINE 個人 userId（U 開頭），使用同一個 Messaging API channel 所認得的 userId。憑證不放 GitHub，不共用到富邦 Worker。未設定完整時，現有訊號 API 照常運作。

LINE 通知只在資料未過期且有效的「進場候選」或「出場觀察」新出現時排入。相同狀態不重送，缺資料不清除前次有效狀態。SQLite 把訊號狀態及待送佇列保存在日報服務既有的持久磁碟。重試沿用同一 LINE Retry Key，過期或被新狀態取代的待送通知會移除。

完成設定並部署後，要驗證收件時，請在日報服務的 Render Shell 執行：

```sh
python scripts/line_notify.py --test
```

這會實際傳送一則有「PQC 測試」標記的私訊。Render Logs 的「已受理」僅代表 LINE API 接受，實際收到以 LINE 聊天室為準。先驗收送達與去重，再調整 14:00 日報摘要規則。

## 14:00 日報的富邦收盤快照

Render Worker 自台北時間 13:32 起擷取整份觀察名單的一般交易收盤價量。
此流程涵蓋所有觀察股，盤中訊號清單仍由 `PQC_SYMBOLS` 控制。
缺漏會重試至 14:15。Worker 使用既有 `PQC_CONTEXT_TOKEN` 寫入
`/api/v1/closing-quotes`，Web Service 儲存於持久磁碟。
Mac 日報透過既有唯讀 Token 讀取，亦可手動執行
`python3 scripts/read_render_signals.py --closing-quotes` 驗證。
程式依股票代號與交易日核對資料，富邦一般交易量換算為股，交易所當日資料到齊後優先採用。
TWSE／TPEx 仍提供法人資料，未取得當日籌碼時保留待補標記。

## Codex 與 Render 的研究交接

Codex 查證後將 `watchlist.json`、`candidates.json`、`events.json` 的更新一起提交到部署分支。
合併到 `main` 並部署後，Render 啟動時先驗證三份檔案，再將內容版本不同的研究檔複製到持久磁碟。
`research_version.txt` 記錄匯入版本，行情資料庫與通知紀錄沿用原檔。
部署同一版研究資料時，保留 Render 已產生的檔案狀態。

Render 取得收盤快照後提供初版日報，晚間依交易所價量及法人資料更新。
Mac 可執行 `python3 scripts/read_render_signals.py --latest` 呼叫
`GET /api/v1/latest`，沿用鑰匙圈項目 `pqc-render-signals-read`。
回傳 JSON 包含報告日期、最新行情日、研究版本、各檔價量和籌碼、進出場觀察、理由、缺漏與 Markdown。
`stale` 代表行情日與查詢日不同，`research_current` 代表報告採用目前匯入的研究版本。
端點在首份 JSON 日報完成前回傳 HTTP 503。
