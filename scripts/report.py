"""Build a PQC watchlist report using public exchange quotes and verified events."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import sqlite3
import ssl
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, proxy_bypass, urlopen
from zoneinfo import ZoneInfo

from close_feed import SNAPSHOT_ERRORS, checked_snapshot
from report_html import render_html
from swing_watch import swing_lines

RESEARCH_FILES = ("watchlist.json", "candidates.json", "events.json")
RESEARCH_HEADING = "## 本次新增事件"

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ROOT = Path(os.environ.get("PQC_DATA_DIR", PROJECT_ROOT))
SNAPSHOT_PATH = ROOT / "market_snapshot.json"
REPORT_STATUS_PATH = ROOT / "daily_report_status.json"
RENDER_SNAPSHOT_PATH = ROOT / "render_snapshot.json"
TWSE_MI_INDEX = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
SOURCES = {
    "TWSE": ("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
             "Code", "ClosingPrice", "TradeVolume"),
    "TPEx": ("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
             "SecuritiesCompanyCode", "Close", "TradingShares"),
}


def load_market(market, input_dir):
    url, code_key, _, _ = SOURCES[market]
    try:
        if input_dir:
            rows = json.loads((input_dir / f"{market}.json").read_text())
        else:
            with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=15) as response:
                rows = json.load(response)
        return {str(row[code_key]).strip(): row for row in rows}, ""
    except HTTPError as error:
        return {}, f"資料取得失敗（HTTP {error.code}）"
    except URLError as error:
        reason = network_failure(error.reason)
        if isinstance(error.reason, socket.gaierror):
            reason += f"；{probe_market_proxy(url, code_key)}"
        return {}, f"資料取得失敗（{reason}）"
    except (TimeoutError, ConnectionError, ssl.SSLError) as error:
        return {}, f"資料取得失敗（{network_failure(error)}）"
    except (OSError, ValueError, TypeError, KeyError) as error:
        return {}, f"資料取得失敗（{type(error).__name__}）"


def probe_market_proxy(url, code_key):
    proxy = (os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
             or os.environ.get("all_proxy") or os.environ.get("ALL_PROXY"))
    if not proxy or proxy_bypass(urlsplit(url).hostname):
        return "HTTPS 代理探測未執行：此端點未使用 HTTPS 代理"
    try:
        result = subprocess.run(
            ["curl", "--silent", "--show-error", "--fail", "--connect-timeout", "5",
             "--max-time", "10", url],
            capture_output=True, timeout=12,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "HTTPS 代理探測無法執行或逾時"
    if result.returncode:
        return f"HTTPS 代理探測失敗（curl 結束碼 {result.returncode}）"
    try:
        rows = json.loads(result.stdout)
    except (ValueError, UnicodeError):
        return "HTTPS 代理已收到回應，但 JSON 無法解析"
    if not isinstance(rows, list) or not any(isinstance(row, dict) and code_key in row for row in rows):
        return "HTTPS 代理已收到 JSON，但缺少行情欄位"
    return f"HTTPS 代理可取得行情 JSON（{len(rows)} 筆）"


def network_failure(reason):
    if isinstance(reason, socket.gaierror):
        return "DNS 解析失敗"
    if isinstance(reason, ssl.SSLError):
        return "TLS 連線失敗"
    if isinstance(reason, TimeoutError):
        return "連線逾時"
    if isinstance(reason, ConnectionError):
        return f"連線失敗：{type(reason).__name__}"
    if isinstance(reason, OSError) and str(reason).startswith("Tunnel connection failed"):
        return "代理 CONNECT 失敗"
    return f"網路錯誤：{type(reason).__name__}"


def quote_for(row, market, today):
    _, _, close_key, volume_key = SOURCES[market]
    raw_date = str(row["Date"]).strip().replace("/", "").replace("-", "")
    year = int(raw_date[:-4]) + (1911 if len(raw_date) <= 7 else 0)
    session = date(year, int(raw_date[-4:-2]), int(raw_date[-2:]))
    close = Decimal(str(row[close_key]).replace(",", "").strip())
    volume = int(str(row[volume_key]).replace(",", "").strip())
    if session > today or not close.is_finite() or close <= 0 or volume < 0:
        raise ValueError("Invalid quote")
    return session.isoformat(), close, volume


STOCK_FIELDS = ("code", "name", "market", "watch", "stage", "baseline", "source")
ADMISSION_EVIDENCE = {"product", "named_partnership", "adoption", "shipment",
                      "paid_project", "revenue"}


def validate_stocks(stocks):
    codes = set()
    for stock in stocks:
        if not all(isinstance(stock.get(key), str) and stock[key].strip()
                   for key in STOCK_FIELDS):
            raise ValueError("Missing stock field")
        code = stock["code"]
        source = urlsplit(stock["source"])
        if (not code.isascii() or not code.isdecimal() or len(code) != 4
                or code in codes or stock["market"] not in SOURCES
                or source.scheme != "https" or not source.hostname):
            raise ValueError(f"Invalid or duplicate stock: {code}")
        codes.add(code)
    return codes


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_atomic(path, content):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8")
    temporary.replace(path)


def load_snapshot(now):
    try:
        snapshot = read_json(SNAPSHOT_PATH)
        captured = datetime.fromisoformat(snapshot["captured_at"]).astimezone(now.tzinfo)
        if captured.date() != now.date() or captured > now:
            return {}, {}, {}
        markets = {market: rows for market, rows in snapshot["markets"].items()
                   if market in SOURCES and isinstance(rows, dict) and rows}
        sources = {}
        if "TWSE" in markets and snapshot.get("sources", {}).get("TWSE") == "MI_INDEX":
            sources["TWSE"] = f"{TWSE_MI_INDEX}?date={captured:%Y%m%d}&type=ALLBUT0999&response=json"
        return markets, sources, snapshot.get("chips", {})
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}, {}, {}


def update_watchlist(watchlist, candidates, markets, today):
    codes = validate_stocks(watchlist)
    validate_stocks(candidates)
    pending = []
    for candidate in candidates:
        code = candidate["code"]
        if code in codes:
            continue
        if (not isinstance(candidate.get("review_note"), str)
                or not candidate["review_note"].strip()
                or candidate.get("source_grade") not in ("primary", "secondary")):
            raise ValueError(f"Invalid candidate review: {code}")
        evidence_date = date.fromisoformat(candidate["evidence_date"])
        if evidence_date > today:
            raise ValueError(f"Future evidence date: {code}")
        if (candidate["source_grade"] != "primary"
                or candidate.get("evidence_type") not in ADMISSION_EVIDENCE):
            pending.append((candidate, "待確認具體一手證據"))
            continue
        rows, failure = markets[candidate["market"]]
        if code not in rows:
            pending.append((candidate, failure or "交易所行情未能核對此代號與市場"))
            continue
        stock = {key: candidate[key] for key in STOCK_FIELDS}
        stock.update(added_on=today.isoformat(), evidence_date=evidence_date.isoformat(),
                     admission_reason=candidate["review_note"])
        watchlist.append(stock)
    return pending


def render(args, watchlist, events, markets, db, now, pending, snapshot_markets, snapshot_sources, chips, broker_snapshot=None, broker_status="", structured=None):
    today = now.date().isoformat()
    broker_quotes = broker_snapshot["quotes"] if broker_snapshot else {}
    lines = ["# 台股 PQC 觀察報告", "",
             f"產出時間 {now:%Y-%m-%d %H:%M}（台北）",
             f"行情模式 **{'離線輸入' if args.input_dir else '富邦收盤快照與交易所公開資料' if broker_quotes else '交易所公開資料'}**", "",
             "| 代號／公司 | 最新行情日 | 收盤 | 成交股數 | 觸發條件 | 來源 |",
             "|---|---|---:|---:|---|---|"]
    current_codes = set()
    quotes = {}
    for stock in watchlist:
        code, market = stock["code"], stock["market"]
        url = snapshot_sources.get(market, SOURCES[market][0])
        rows, failure = markets[market]
        source_name = f"{market} MI_INDEX" if market in snapshot_sources else market
        source = f"[{source_name}]({url})"
        if market in snapshot_markets:
            source += "（本機快照）"
        prefix = f"| {code} {stock['name']} |"
        try:
            session, close, volume = quote_for(rows[code], market, now.date())
        except (KeyError, ValueError, TypeError, InvalidOperation):
            session = None
        broker = broker_quotes.get(code)
        if session != today and broker:
            session, close, volume = today, Decimal(broker["close"]), broker["volume"]
            source = f"富邦 Neo（一般交易，{broker_snapshot['captured_at'][11:16]} 快照）"
        quotes[code] = {
            "quote_date": session,
            "close": str(close) if session else None,
            "volume_shares": volume if session else None,
            "source": source,
            "price_volume_triggers": [],
            "quote_gap": None if session == today else "前一行情日資料" if session else failure or "缺少有效行情",
        }
        if session is None:
            lines.append(f"{prefix} — | — | — | {failure or '缺少有效行情'} | {source} |")
            continue
        db.execute("INSERT OR REPLACE INTO quote VALUES (?, ?, ?, ?)",
                   (code, session, str(close), volume))
        history = db.execute(
            "SELECT close, volume FROM quote WHERE code = ? AND day < ? ORDER BY day DESC LIMIT 5",
            (code, session)).fetchall()
        signals = []
        if session < today:
            signals.append("前一行情日資料")
        else:
            current_codes.add(code)
            if history:
                previous = Decimal(history[0][0])
                change = (close / previous - 1) * 100
                if abs(change) >= 3:
                    signals.append(f"較上筆收盤 {change:+.2f}%")
            if len(history) == 5:
                average = Decimal(sum(row[1] for row in history)) / 5
                if average and volume >= average * Decimal("1.5"):
                    signals.append(f"成交量為前五筆平均 {volume / average:.2f} 倍")
            if len(history) < 5:
                signals.append(f"歷史樣本 {len(history)}/5")
        quotes[code]["price_volume_triggers"] = signals
        lines.append(f"{prefix} {session} | {close} | {volume:,} | {'；'.join(signals) or '未觸發'} | {source} |")

    lines.extend(["", "價量規則採已儲存快照。缺跑會造成交易日間隔，收盤比較未做除權息調整。",
                  ""])
    if broker_status:
        lines.extend([broker_status, ""])
    for market in sorted({stock["market"] for stock in watchlist}):
        chip_day = chips.get(market, {}).get("date")
        label = chip_day if chip_day == today else f"當日法人待更新（快照資料日 {chip_day or '無'}）"
        lines.append(f"- {market} 三大法人｜{label}")
    lines.append("")
    lines.extend(swing_lines(watchlist, events, db, today, chips, current_codes, quotes))
    lines.extend(research_lines(args, watchlist, events, db, today, pending))
    if structured is not None:
        structured.update(
            generated_at=now.isoformat(),
            trade_date=max((item["quote_date"] for item in quotes.values() if item["quote_date"]), default=None),
            report_date=today,
            current_quotes=len(current_codes),
            stocks=list(quotes.values()),
        )
    return "\n".join(lines) + "\n"


def research_lines(args, watchlist, events, db, today, pending):
    lines = [RESEARCH_HEADING, ""]
    new_events = []
    for event in sorted(events, key=lambda item: (item["published"], item["id"])):
        if event["published"] <= today:
            inserted = db.execute("INSERT OR IGNORE INTO event_seen VALUES (?)", (event["id"],))
            if inserted.rowcount:
                new_events.append(event)
    if not args.reviewed:
        lines.append("本次未標記完成公開來源查證。")
    if new_events:
        for item in new_events:
            lines.append(f"- {item['published']}｜{item['code']}｜{item['stage']}｜{item['summary']} [來源]({item['source']})")
    elif args.reviewed:
        lines.append("查證後沒有新增入庫事件。")
    lines.extend(["", "## 本次新納入觀察股", ""])
    added = []
    for stock in watchlist:
        if "added_on" in stock:
            inserted = db.execute("INSERT OR IGNORE INTO watchlist_seen VALUES (?)", (stock["code"],))
            if inserted.rowcount:
                added.append(stock)
    for stock in added:
        lines.append(f"- {stock['code']} {stock['name']}｜納入理由 {stock['admission_reason']}"
                     f"｜證據日 {stock['evidence_date']}｜下一步 {stock['watch']} [來源]({stock['source']})")
    if not added:
        lines.append("本次無新納入公司。")
    lines.extend(["", "## 待查證候選公司", ""])
    for stock, reason in pending:
        lines.append(f"- {stock['code']} {stock['name']}｜{reason}｜{stock['review_note']}"
                     f" [來源]({stock['source']})")
    if not pending:
        lines.append("目前無待查證候選。")
    lines.extend(["", "## 觀察基準與下一個里程碑", ""])
    for stock in watchlist:
        known = [item for item in events if item["code"] == stock["code"] and item["published"] <= today]
        latest = max(known, key=lambda item: item["published"], default=None)
        lines.append(f"- **{stock['code']} {stock['name']}**｜追蹤 {stock['watch']}。"
                     f"{stock['stage']}｜{stock['baseline']} [基準來源]({stock['source']})")
        if latest:
            lines.append(f"  - 最新入庫事件 {latest['published']}｜{latest['stage']}｜{latest['summary']} [來源]({latest['source']})")
    return lines


def daily_data_gaps(watchlist, markets, chips, today, broker_quotes=None):
    missing_quotes, missing_chips = [], []
    for stock in watchlist:
        code, market = stock["code"], stock["market"]
        try:
            current_quote = quote_for(markets[market][0][code], market, today)[0] == today.isoformat()
        except (KeyError, TypeError, ValueError, InvalidOperation):
            current_quote = False
        if not current_quote and code not in (broker_quotes or {}):
            missing_quotes.append(code)
        flow = chips.get(market, {})
        if flow.get("date") != today.isoformat() or type(flow.get("net", {}).get(code)) is not int:
            missing_chips.append(f"{market} {code}")
    gaps = []
    if missing_quotes:
        gaps.append("缺當日價量：" + "、".join(missing_quotes))
    if missing_chips:
        gaps.append("缺當日法人：" + "、".join(missing_chips))
    return gaps


def record_report_status(now, gaps):
    status = {
        "date": now.date().isoformat(),
        "checked_at": now.isoformat(),
        "status": "published" if not gaps else
                  "incomplete" if (now.hour, now.minute) >= (21, 15) else "pending",
        "gaps": gaps,
    }
    write_atomic(REPORT_STATUS_PATH, json.dumps(status, ensure_ascii=False) + "\n")


def validate_render_report(payload, now, codes, version):
    today = now.date().isoformat()
    if payload["trade_date"] != today or payload["report_date"] != today or payload["stale"] is not False:
        raise ValueError("Render 尚無當日日報")
    generated = datetime.fromisoformat(payload["generated_at"])
    if generated.tzinfo is None or generated.astimezone(now.tzinfo).date() != now.date() or generated > now:
        raise ValueError("Render 日報產出時間不符")
    if payload["research_current"] is not True or payload["research_version"] != version:
        raise ValueError("Render 與本機研究版本不同")
    stocks = payload["stocks"]
    current = {row["code"]: row for row in stocks if row["quote_date"] == today}
    covered = len(codes & current.keys())
    if covered != len(codes) or len(stocks) != len(codes) or payload["current_quotes"] != len(codes):
        raise ValueError(f"Render 當日行情覆蓋 {covered}/{len(codes)} 檔")
    missing_chips = [row["code"] for row in current.values()
                     if row.get("institutional_date") != today
                     or type(row.get("institutional_net_shares")) is not int]
    if missing_chips:
        raise ValueError("Render 缺當日法人：" + "、".join(missing_chips))
    for row in current.values():
        close = Decimal(row["close"])
        volume = row["volume_shares"]
        if not close.is_finite() or close <= 0 or type(volume) is not int or volume < 0:
            raise ValueError("Render 當日價量欄位無效")
    market_report, heading, _ = payload["markdown"].partition("\n" + RESEARCH_HEADING + "\n")
    if not heading or not market_report.startswith("# 台股 PQC 觀察報告\n"):
        raise ValueError("Render 日報格式不符")
    return market_report, current


def load_render_snapshot(now):
    try:
        snapshot = read_json(RENDER_SNAPSHOT_PATH)
        captured = datetime.fromisoformat(snapshot["captured_at"])
        if captured.tzinfo is None or captured > now or captured.astimezone(now.tzinfo).date() != now.date():
            return {"errors": {"latest": "本機 Render 快照不是今天擷取"}}
        if not isinstance(snapshot.get("errors"), dict):
            raise ValueError("invalid snapshot errors")
        return snapshot
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return {"errors": {"latest": "本機 Render 快照尚未取得或無法解析"}}


def load_render_report(now, watchlist, version, snapshot):
    if "latest" not in snapshot:
        return None, snapshot["errors"].get("latest", "本機快照沒有 Render 日報")
    try:
        payload = snapshot["latest"]
        return validate_render_report(payload, now, {stock["code"] for stock in watchlist}, version), ""
    except ValueError as error:
        if type(error) is ValueError and str(error).startswith("Render "):
            return None, str(error)
        return None, "Render 日報格式無法辨識"
    except (TypeError, KeyError, AttributeError, InvalidOperation):
        return None, "Render 日報格式無法辨識"


def render_signal_check(snapshot, now):
    heading = "\n## Render 盤中訊號\n\n"
    if "signals" not in snapshot:
        return heading + snapshot["errors"].get("signals", "本機快照沒有 Render 盤中訊號。") + "\n"
    try:
        batch = snapshot["signals"]
        minute = datetime.fromisoformat(batch["minute"])
        stale = batch["stale"] or (now - minute).total_seconds() > 180
        freshness = "最後一筆歷史訊號" if stale else "即時訊號"
        rows = [f"- {item['code']}｜{item['status']}｜{item['reason']}"
                for item in batch["signals"]]
        return (heading + f"讀取成功｜{batch['minute']}｜{batch['valid']}/{batch['count']} 檔"
                f"｜{freshness}｜本機快照\n\n" + "\n".join(rows) + "\n")
    except (ValueError, KeyError, TypeError):
        return heading + "無法解析本機盤中訊號快照。\n"


def load_closing_quotes(now, render_snapshot):
    try:
        if os.environ.get("PQC_DATA_DIR"):
            payload = read_json(ROOT / "fubon_closing_quotes.json")
        elif sys.platform == "darwin":
            payload = render_snapshot["closing_quotes"]
        else:
            return None, ""
        snapshot = checked_snapshot(payload, now)
    except SNAPSHOT_ERRORS:
        return None, "富邦收盤快照尚未取得或無法解析。"
    return snapshot, f"富邦收盤快照提供 {len(snapshot['quotes'])} 檔當日一般交易價量。交易所當日資料可用時優先採用。"


def validate_events(events, codes):
    ids = set()
    for event in events:
        parsed = urlsplit(event["source"])
        if (date.fromisoformat(event["published"]).isoformat() != event["published"]
                or event["code"] not in codes or parsed.scheme != "https" or not parsed.hostname
                or not all(event[key].strip() for key in ("id", "stage", "summary"))
                or event["id"] in ids):
            raise ValueError(f"Invalid or duplicate event: {event.get('id')}")
        ids.add(event["id"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, help="Offline directory containing TWSE.json and TPEx.json")
    parser.add_argument("--report", type=Path, default=ROOT / "latest.md")
    parser.add_argument("--json-report", type=Path, help="Publish a structured report alongside Markdown")
    parser.add_argument("--state", type=Path, help="SQLite state file")
    parser.add_argument("--reviewed", action="store_true", help="Public evidence review was performed")
    args = parser.parse_args()
    state = args.state or ROOT / ("offline.sqlite3" if args.input_dir else "watch.sqlite3")
    now = datetime.now(ZoneInfo("Asia/Taipei"))
    require_complete = not args.input_dir and (sys.platform == "darwin" or args.json_report is not None)
    use_render = (sys.platform == "darwin" and not args.input_dir and not args.json_report
                  and not os.environ.get("PQC_DATA_DIR"))
    research = {
        name: (ROOT / name).read_text(encoding="utf-8")
        if (ROOT / name).is_file() or name != "candidates.json" else "[]"
        for name in RESEARCH_FILES
    }
    watchlist, candidates, events = (json.loads(research[name]) for name in RESEARCH_FILES)
    version = sha256(json.dumps(research, sort_keys=True).encode()).hexdigest()
    render_snapshot = load_render_snapshot(now) if use_render else {}
    cloud_report, fallback = (
        load_render_report(now, watchlist, version, render_snapshot) if use_render else (None, "")
    )
    watched_codes = {stock["code"] for stock in watchlist}
    if cloud_report and any(
        candidate["code"] not in watched_codes
        and candidate.get("source_grade") == "primary"
        and candidate.get("evidence_type") in ADMISSION_EVIDENCE
        for candidate in candidates
    ):
        cloud_report, fallback = None, "本次有候選公司待核對市場及納入條件"
    snapshots, snapshot_sources, chips = ({}, {}, {}) if args.input_dir else load_snapshot(now)
    markets = {market: (rows, "") for market, rows in snapshots.items()}
    if not cloud_report and not use_render:
        missing_markets = [market for market in SOURCES if market not in markets]
        with ThreadPoolExecutor(max_workers=2) as executor:
            markets.update(zip(missing_markets, executor.map(
                lambda market: load_market(market, args.input_dir), missing_markets
            )))
    for market in SOURCES:
        markets.setdefault(market, ({}, "交易所行情未能核對此代號與市場"))
    broker_snapshot, broker_status = (
        (None, "") if args.input_dir or cloud_report else load_closing_quotes(now, render_snapshot)
    )
    local_check = render_signal_check(render_snapshot, now) if use_render else ""
    with sqlite3.connect(state) as db:
        db.execute("CREATE TABLE IF NOT EXISTS quote (code TEXT, day TEXT, close TEXT, volume INTEGER, PRIMARY KEY (code, day))")
        db.execute("CREATE TABLE IF NOT EXISTS event_seen (id TEXT PRIMARY KEY)")
        db.execute("CREATE TABLE IF NOT EXISTS watchlist_seen (code TEXT PRIMARY KEY)")
        db.execute("BEGIN IMMEDIATE")
        watchlist_path = ROOT / "watchlist.json"
        original_count = len(watchlist)
        pending = update_watchlist(watchlist, candidates, markets, now.date())
        try:
            validate_events(events, {item["code"] for item in watchlist})
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            parser.error(str(error))
        if len(watchlist) != original_count and not args.input_dir:
            write_atomic(watchlist_path, json.dumps(watchlist, ensure_ascii=False, indent=2) + "\n")
        if require_complete and not cloud_report:
            gaps = daily_data_gaps(watchlist, markets, chips, now.date(),
                                   broker_snapshot["quotes"] if broker_snapshot else None)
            if gaps:
                if fallback:
                    gaps.insert(0, fallback)
                record_report_status(now, gaps)
                print("正式日報未發布｜" + "；".join(gaps))
                return 3
        structured = {} if args.json_report else None
        if cloud_report:
            market_report, quotes = cloud_report
            today = now.date().isoformat()
            db.executemany("INSERT OR REPLACE INTO quote VALUES (?, ?, ?, ?)", (
                (code, today, str(Decimal(row["close"])), row["volume_shares"])
                for code, row in quotes.items()
            ))
            research_report = "\n".join(research_lines(args, watchlist, events, db, today, pending))
            report = market_report.rstrip() + "\n\n" + research_report + "\n"
            source_note = "日報來源 **Render 日報 JSON**｜研究查證以本機本次結果為準"
        else:
            report = render(args, watchlist, events, markets, db, now, pending, snapshots, snapshot_sources, chips,
                            broker_snapshot, broker_status, structured)
            source_note = f"日報來源 **本機備援**｜{fallback}" if fallback else ""
        if source_note:
            title, newline, body = report.partition("\n")
            report = title + newline + "\n" + source_note + "\n" + body
        report += local_check
        html = render_html(report)
        html_path = args.report.with_suffix(".html")
        if html_path != args.report:
            write_atomic(html_path, html)
        write_atomic(args.report, report)
    if args.json_report:
        structured["markdown"] = report
        marker = ROOT / "research_version.txt"
        structured["research_version"] = marker.read_text().strip() if marker.is_file() else None
        write_atomic(args.json_report, json.dumps(structured, ensure_ascii=False, allow_nan=False) + "\n")
    if require_complete:
        record_report_status(now, [])
    print(args.report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
