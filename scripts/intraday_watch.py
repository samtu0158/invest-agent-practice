"""Run a bounded, read-only minute-bar trial using local Fubon credentials."""

import argparse
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import sqlite3
import sys
from time import sleep
from zoneinfo import ZoneInfo

from report import ROOT, SNAPSHOT_PATH, read_json

TAIPEI = ZoneInfo("Asia/Taipei")
MINUTE = timedelta(minutes=1)


def minute_window(payload, symbol, expected):
    if payload.get("symbol") != symbol or payload.get("date") != expected.date().isoformat():
        return [], None

    bars = {}
    for item in payload["data"]:
        stamp = datetime.fromisoformat(item["date"])
        if stamp.tzinfo is None:
            continue
        stamp = stamp.astimezone(TAIPEI)
        if stamp.date() != expected.date() or not time(9) <= stamp.time() < time(13, 30) or stamp > expected:
            continue
        close = Decimal(str(item["close"]))
        volume = int(item["volume"])
        if close.is_finite() and close > 0 and volume >= 0:
            bars[stamp] = (close, volume)

    stamps = [expected - MINUTE * offset for offset in range(6)]
    if expected not in bars:
        return [], None
    recent = [bars[stamp] for stamp in stamps if stamp in bars]
    # A threshold hit must precede the two completed declines.
    prior_peak = max((bar[0] for stamp, bar in bars.items()
                      if stamp <= expected - 2 * MINUTE), default=None)
    return recent, prior_peak


def evaluate(bars, history, net, product_recent, prior_peak=None):
    if len(bars) < 6 or len(history) < 11 or net is None:
        missing = []
        if len(bars) < 6:
            missing.append(f"連續分鐘 K {len(bars)}/6")
        if len(history) < 11:
            missing.append(f"歷史收盤 {len(history)}/11")
        if net is None:
            missing.append("上一行情日法人籌碼")
        return "待補資料", "、".join(missing), None

    closes = [Decimal(row[0]) for row in history]
    ma5, ma10 = sum(closes[:5]) / 5, sum(closes[:10]) / 10
    average_volume = Decimal(sum(bar[1] for bar in bars[1:])) / 5
    price, volume = bars[0]
    previous = bars[1][0]
    if net < 0:
        facts = f"分 K 收盤 {price} 元｜MA10 {ma10:.2f} 元｜上一交易日法人賣超 {-net:,} 股"
        if price < ma10 and volume > average_volume:
            return ("出場觀察（若持有）", f"{facts}｜分鐘成交量 {volume:,} 張"
                    f"／前 5 根均量 {average_volume:,.1f} 張", "ma10_breakdown")
        threshold = ma10 * Decimal("1.05")
        if prior_peak is not None and prior_peak >= threshold and bars[2][0] > previous > price:
            peak_bias = (prior_peak / ma10 - 1) * 100
            current_bias = (price / ma10 - 1) * 100
            reason = (f"{facts}｜先前最高正乖離 {peak_bias:+.2f}%｜目前乖離 {current_bias:+.2f}%"
                      f"｜連兩根分 K 收低 {bars[2][0]} → {previous} → {price} 元")
            return "出場觀察（若持有）", reason, "positive_bias"
        if max(price, previous, prior_peak or price) >= threshold:
            return "續看", "曾達正乖離 5% 且上一交易日法人賣超，待連兩根分 K 收低", None
    if (product_recent and ma5 > sum(closes[1:6]) / 5 and ma10 > sum(closes[1:11]) / 10
            and ma10 <= price <= ma10 * Decimal("1.02") and price <= previous
            and volume < average_volume and net >= 0):
        return "進場候選", "近期產品公告、日均線上揚、分鐘回檔量縮，待確認止跌", None
    return "續看", "試行進出場條件未同時成立", None


def product_recent(events, code, session):
    since = (session - timedelta(days=14)).isoformat()
    today = session.isoformat()
    return any(item["code"] == code and item.get("event_type") == "product_launch"
               and item.get("source_grade") == "primary" and since <= item["published"] <= today
               for item in events)


def run_cycle(client, selected, events, db, chips, expected):
    today = expected.date().isoformat()
    valid = 0
    print(f"盤中唯讀試跑｜目標 1 分 K {expected:%Y-%m-%d %H:%M}（台北）", flush=True)
    for stock in selected:
        code, market = stock["code"], stock["market"]
        label = f"{code} {stock['name']}"
        try:
            bars, prior_peak = minute_window(client.candles(symbol=code, timeframe="1"), code, expected)
        except (ValueError, TypeError, KeyError, AttributeError, InvalidOperation):
            bars = []
        except Exception as error:
            print(f"{label}｜待補資料｜行情 API 失敗（{type(error).__name__}）", flush=True)
            continue
        if not bars:
            print(f"{label}｜待補資料｜最新已完成的 1 分 K 尚未取得", flush=True)
            continue
        valid += 1
        history = db.execute(
            "SELECT close, day FROM quote WHERE code=? AND day<? ORDER BY day DESC LIMIT 11",
            (code, today),
        ).fetchall()
        market_chips = chips.get(market, {})
        net = None
        if history and market_chips.get("date") == history[0][1]:
            net = market_chips.get("net", {}).get(code)
        launch = product_recent(events, code, expected.date())
        status, reason, _ = evaluate(bars, history, net, launch, prior_peak)
        print(f"{label}｜{bars[0][0]}｜{status}｜{reason}", flush=True)
    print(f"已取得目標分鐘 K：{valid}/{len(selected)} 檔", flush=True)
    return valid


def main():
    from fubon_login_check import FubonSDK, read_keychain_login

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int, choices=range(1, 6), default=2)
    args = parser.parse_args()

    now = datetime.now(TAIPEI)
    if now.weekday() >= 5 or not time(9, 1) <= now.time() < time(13, 30):
        print("目前不在盤中試跑時段。", file=sys.stderr)
        return 2

    try:
        sdk = FubonSDK()
    except Exception as error:
        reason = "DNS 解析失敗" if "failed to lookup address information" in str(error) else type(error).__name__
        print(f"富邦 SDK 初始化失敗（{reason}）。", file=sys.stderr)
        return 1

    try:
        login_id, key, certificate, password = read_keychain_login()
        result = sdk.apikey_login(login_id, key, str(certificate), password or login_id)
        if not result.is_success:
            print("富邦唯讀試跑登入未成功。", file=sys.stderr)
            return 1
        sdk.init_realtime()
        client = sdk.marketdata.rest_client.stock.intraday
    except Exception as error:
        print(f"富邦行情連線失敗（{type(error).__name__}）。", file=sys.stderr)
        return 1

    watchlist = read_json(ROOT / "watchlist.json")
    events = read_json(ROOT / "events.json")
    chips = read_json(SNAPSHOT_PATH).get("chips", {}) if SNAPSHOT_PATH.exists() else {}
    valid = 0
    with sqlite3.connect((ROOT / "watch.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
        for index in range(args.cycles):
            now = datetime.now(TAIPEI)
            if now.time() >= time(13, 30):
                break
            if index:
                due = now.replace(second=5, microsecond=0) + MINUTE
                if due.time() >= time(13, 30):
                    break
                sleep(max(0, (due - now).total_seconds()))
            expected = datetime.now(TAIPEI).replace(second=0, microsecond=0) - MINUTE
            valid += run_cycle(client, watchlist, events, db, chips, expected)
    return 0 if valid else 1


if __name__ == "__main__":
    sys.exit(main())
