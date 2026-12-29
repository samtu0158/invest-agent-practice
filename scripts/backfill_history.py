"""Backfill daily closes and prior-session institutional flows from TWSE and TPEx."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import InvalidOperation
import json
import sqlite3
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from collect_market_snapshot import collect_chips, load_twse_close
from report import ROOT, quote_for, read_json, write_atomic

CHIP_HISTORY = ROOT / "intraday_chips.json"
TAIPEI = ZoneInfo("Asia/Taipei")
NEEDED = 11
READ_ERRORS = (OSError, KeyError, ValueError, TypeError, AttributeError)


def load_tpex_close(session, codes):
    day = session.strftime("%Y%m%d")
    url = ("https://www.tpex.org.tw/www/zh-tw/afterTrading/otc"
           f"?date={session:%Y/%m/%d}&type=EW&response=json")
    with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=12) as response:
        payload = json.load(response)
    if payload.get("date") != day or payload.get("stat", "").lower() != "ok":
        return {}
    for table in payload.get("tables", []):
        fields = [name.strip() for name in (table.get("fields") or [])]
        required = ("代號", "收盤", "成交股數")
        if not all(field in fields for field in required):
            continue
        code, close, volume = (fields.index(field) for field in required)
        return {
            row[code]: {"Date": day, "Close": row[close], "TradingShares": row[volume]}
            for row in table.get("data", [])
            if len(row) > max(code, close, volume) and row[code] in codes
        }
    return {}


def fetch_day(market, day, codes):
    try:
        rows = load_twse_close(day) if market == "TWSE" else load_tpex_close(day, codes)
    except READ_ERRORS:
        return []
    prices = []
    for code in sorted(codes & rows.keys()):
        try:
            session, price, volume = quote_for(rows[code], market, day)
        except (KeyError, TypeError, ValueError, InvalidOperation):
            continue
        if session == day.isoformat():
            prices.append((code, session, str(price), volume))
    return prices


def backfill(session):
    watchlist = read_json(ROOT / "watchlist.json")
    markets = {}
    for stock in watchlist:
        markets.setdefault(stock["market"], set()).add(stock["code"])
    dates = [
        session - timedelta(days=offset) for offset in range(1, 31)
        if (session - timedelta(days=offset)).weekday() < 5
    ]
    coverage = {stock["code"]: 0 for stock in watchlist}
    recent = {}
    records = []
    with ThreadPoolExecutor(max_workers=2) as executor:
        for day in dates:
            jobs = {market: executor.submit(fetch_day, market, day, codes)
                    for market, codes in markets.items() if any(coverage[code] < NEEDED for code in codes)}
            for market, job in jobs.items():
                for row in job.result():
                    recent.setdefault(market, day)
                    if coverage[row[0]] < NEEDED:
                        records.append(row)
                        coverage[row[0]] += 1
            if all(count >= NEEDED for count in coverage.values()):
                break
        jobs = {market: executor.submit(collect_chips, market, day) for market, day in recent.items()}
        chips = {market: data for market, job in jobs.items() if (data := job.result())}

    if records:
        with sqlite3.connect(ROOT / "watch.sqlite3", timeout=15) as db:
            db.execute("CREATE TABLE IF NOT EXISTS quote (code TEXT, day TEXT, close TEXT, volume INTEGER, PRIMARY KEY (code, day))")
            db.executemany("INSERT OR IGNORE INTO quote VALUES (?, ?, ?, ?)", records)
    if chips:
        try:
            saved = read_json(CHIP_HISTORY)
        except FileNotFoundError:
            saved = {}
        for market, data in chips.items():
            if data["date"] >= saved.get(market, {}).get("date", ""):
                saved[market] = data
        write_atomic(CHIP_HISTORY, json.dumps(saved, ensure_ascii=False) + "\n")

    complete = bool(coverage) and all(count >= NEEDED for count in coverage.values()) and markets.keys() <= chips.keys()
    print("歷史日線回補：" + "、".join(f"{code} {count}/{NEEDED}" for code, count in coverage.items()), flush=True)
    print("法人籌碼：" + ("、".join(f"{market} {data['date']}" for market, data in chips.items()) or "待補"), flush=True)
    return complete


if __name__ == "__main__":
    raise SystemExit(0 if backfill(datetime.now(TAIPEI).date()) else 1)
