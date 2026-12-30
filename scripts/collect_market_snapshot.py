"""Fetch the public TWSE and TPEx quote feeds for the daily report."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
import subprocess
import sys
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from report import (
    PROJECT_ROOT, RENDER_SNAPSHOT_PATH, REPORT_STATUS_PATH, SNAPSHOT_PATH, SOURCES, TWSE_MI_INDEX,
    load_market, read_json, write_atomic,
)


def load_twse_close(session):
    day = session.strftime("%Y%m%d")
    url = f"{TWSE_MI_INDEX}?date={day}&type=ALLBUT0999&response=json"
    with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=15) as response:
        payload = json.load(response)
    if payload.get("stat") != "OK" or payload.get("date") != day:
        raise ValueError("MI_INDEX did not return the requested trading date")

    required = ("證券代號", "收盤價", "成交股數")
    for table in payload.get("tables", []):
        fields = table.get("fields", [])
        if not all(field in fields for field in required):
            continue
        code, close, volume = (fields.index(field) for field in required)
        rows = {
            str(row[code]).strip(): {
                "Date": day, "ClosingPrice": row[close], "TradeVolume": row[volume],
            }
            for row in table["data"] if len(row) > max(code, close, volume)
        }
        if rows:
            return rows
    raise ValueError("MI_INDEX did not return a stock quote table")


def collect_market(market, session):
    if market == "TWSE":
        try:
            return load_twse_close(session), "", "MI_INDEX"
        except (OSError, ValueError, TypeError, AttributeError, KeyError) as error:
            print(f"TWSE：當日 MI_INDEX 取價失敗（{type(error).__name__}），改查 STOCK_DAY_ALL",
                  file=sys.stderr)
    rows, error = load_market(market, None)
    source = "STOCK_DAY_ALL" if market == "TWSE" else "TPEx"
    return rows, error, source


def request_chips(url, market):
    request = Request(url, headers={"Accept": "application/json"})
    for attempt, delay in enumerate((2, 5, 0), start=1):
        try:
            with urlopen(request, timeout=15) as response:
                return json.load(response)
        except HTTPError as error:
            if not delay or error.code not in (408, 429, 500, 502, 503, 504):
                raise
        except (TimeoutError, ConnectionError, URLError):
            if not delay:
                raise
        print(f"{market}：法人籌碼第 {attempt} 次請求失敗，{delay} 秒後重試", flush=True)
        sleep(delay)


def collect_chips(market, session):
    day = session.strftime("%Y%m%d")
    if market == "TWSE":
        url = f"https://www.twse.com.tw/rwd/zh/fund/T86?date={day}&selectType=ALLBUT0999&response=json"
        code_field, net_field = "證券代號", "三大法人買賣超股數"
    else:
        url = ("https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade"
               f"?date={session:%Y/%m/%d}&type=Daily&response=json")
        code_field, net_field = "代號", "三大法人買賣超股數合計"
    try:
        payload = request_chips(url, market)
        if payload.get("date") != day or payload.get("stat", "").lower() != "ok":
            return {}
        for table in payload.get("tables", [payload]):
            fields = table.get("fields") or []
            if code_field not in fields or net_field not in fields:
                continue
            code_index, net_index = fields.index(code_field), fields.index(net_field)
            shares = {}
            for row in table["data"]:
                if len(row) > max(code_index, net_index):
                    value = str(row[net_index]).replace(",", "").strip()
                    if value.lstrip("+-").isascii() and value.lstrip("+-").isdecimal():
                        shares[str(row[code_index]).strip()] = int(value)
            if shares:
                return {"date": session.isoformat(), "net": shares}
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as error:
        print(f"{market}：法人籌碼取用失敗（{type(error).__name__}）", file=sys.stderr)
    return {}


def collect_render_endpoint(option):
    command = [sys.executable, "-B", str(PROJECT_ROOT / "scripts/read_render_signals.py")]
    if option:
        command.append(option)
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=28, check=False)
        if result.returncode:
            detail = result.stderr.strip()
            if detail.startswith(("Render 訊號讀取失敗（", "無法讀取本機盤中訊號唯讀 Token")):
                return None, detail
            return None, f"Render 讀取失敗（結束碼 {result.returncode}）"
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError("Invalid Render response")
        return payload, ""
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None, "Render 讀取失敗、逾時或格式無法辨識"


def save_render_snapshot(jobs, tz):
    snapshot = {"captured_at": datetime.now(tz).isoformat(), "errors": {}}
    for key, job in jobs.items():
        payload, error = job.result()
        if error:
            snapshot["errors"][key] = error
        else:
            snapshot[key] = payload
    write_atomic(RENDER_SNAPSHOT_PATH, json.dumps(snapshot, ensure_ascii=False) + "\n")
    print(f"Render 快照：取得 {len(jobs) - len(snapshot['errors'])}/{len(jobs)} 個端點", flush=True)


def main():
    markets = {}
    sources = {}
    tz = ZoneInfo("Asia/Taipei")
    now = datetime.now(tz)
    session = now.date()
    local = sys.platform == "darwin" and not os.environ.get("PQC_DATA_DIR")
    evening = local and 18 * 60 + 20 <= now.hour * 60 + now.minute <= 21 * 60 + 15
    if evening:
        try:
            prior = read_json(REPORT_STATUS_PATH)
        except (OSError, ValueError):
            prior = {}
        if prior.get("date") == session.isoformat() and prior.get("status") == "published":
            print("今日正式日報已發布。", flush=True)
            return 0
    with ThreadPoolExecutor(max_workers=7) as executor:
        render_jobs = {}
        if local:
            render_jobs = {
                key: executor.submit(collect_render_endpoint, option)
                for key, option in (
                    ("latest", "--latest"), ("signals", None), ("closing_quotes", "--closing-quotes")
                )
            }
        chip_jobs = {market: executor.submit(collect_chips, market, session) for market in SOURCES}
        results = executor.map(lambda market: collect_market(market, session), SOURCES)
        for market, (rows, error, source) in zip(SOURCES, results):
            if rows:
                markets[market] = rows
                sources[market] = source
                print(f"{market}（{source}）：已取得 {len(rows)} 筆行情")
            else:
                print(f"{market}：{error or '未取得行情'}", file=sys.stderr)

        chips = {market: job.result() for market, job in chip_jobs.items()}
        for market, result in chips.items():
            if result:
                print(f"{market}：已取得 {len(result['net'])} 筆同日法人籌碼")
            else:
                print(f"{market}：尚無同日法人籌碼", file=sys.stderr)

    if render_jobs:
        try:
            save_render_snapshot(render_jobs, tz)
        except OSError as error:
            print(f"Render 快照寫入失敗（{type(error).__name__}）", file=sys.stderr)

    snapshot = {
        "captured_at": datetime.now(tz).isoformat(),
        "markets": markets,
        "sources": sources,
        "chips": chips,
    }
    if markets or evening:
        write_atomic(SNAPSHOT_PATH, json.dumps(snapshot, ensure_ascii=False) + "\n")
    if evening:
        result = subprocess.run(
            [sys.executable, "-B", str(PROJECT_ROOT / "scripts/report.py")],
            cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL, timeout=60, check=False,
        )
        return result.returncode
    if not markets:
        return 1
    return 0 if len(markets) == len(SOURCES) else 2


if __name__ == "__main__":
    sys.exit(main())
