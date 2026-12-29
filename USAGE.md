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
