"""Fetch and assess completed one-minute bars without placing orders."""

import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, time
from decimal import InvalidOperation
import json
import os
from pathlib import Path
import re
import signal
from tempfile import TemporaryDirectory
from threading import Event
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from close_feed import CLOSE_END, CLOSE_PATH, CLOSE_START, normalize_quote
from intraday_watch import MINUTE, TAIPEI, minute_window, evaluate, product_recent
from signal_feed import SIGNALS_PATH

STOP = Event()
CONTEXT_PATH = "/api/v1/intraday-context"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def required(key):
    value = os.environ.get(key, "").strip()
    if not value:
        raise ValueError(f"缺少設定 {key}")
    return value


@contextmanager
def broker_client():
    from fubon_neo.sdk import FubonSDK

    identity = required("FUBON_LOGIN_ID")
    key = required("FUBON_API_KEY")
    password = os.environ.get("FUBON_CERT_PASSWORD") or identity
    secret = Path(os.environ.get("FUBON_CERT_FILE", "/etc/secrets/fubon-cert.b64"))
    binary = base64.b64decode(b"".join(secret.read_bytes().split()), validate=True)
    if not binary:
        raise ValueError("空白憑證")
    with TemporaryDirectory(prefix="pqc-fubon-") as directory:
        certificate = Path(directory) / "login.pfx"
        fd = os.open(certificate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as file:
            file.write(binary)
        sdk = FubonSDK()
        try:
            result = sdk.apikey_login(identity, key, str(certificate), password)
            if not result.is_success:
                raise RuntimeError("富邦登入未成功")
            sdk.init_realtime()
            yield sdk.marketdata.rest_client.stock.intraday
        finally:
            sdk.shutdown()


def read_context(url, token, expected):
    request = Request(url + CONTEXT_PATH, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json",
    })
    with build_opener(NoRedirect).open(request, timeout=8) as response:
        context = json.load(response)
    if context["session"] != expected.date().isoformat():
        raise ValueError("研究資料交易日不符")
    return context


def publish_batch(url, token, batch, path=SIGNALS_PATH):
    request = Request(url + path,
                      data=json.dumps(batch, ensure_ascii=False).encode("utf-8"),
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                      method="POST")
    with build_opener(NoRedirect).open(request, timeout=8) as response:
        if response.status != 204:
            raise RuntimeError("訊號寫入失敗")


def assess_cycle(client, context, expected, symbols):
    reports = []
    for stock in context["watchlist"]:
        code, market = stock["code"], stock["market"]
        if symbols and code not in symbols:
            continue
        try:
            bars, prior_peak = minute_window(client.candles(symbol=code, timeframe="1"), code, expected)
        except Exception as error:
            reports.append({"code": code, "bar": False, "status": "待補資料",
                            "reason": f"富邦行情錯誤（{type(error).__name__}）"})
            continue
        if not bars:
            reports.append({"code": code, "bar": False, "status": "待補資料",
                            "reason": "目標分鐘 K 未取得"})
            continue
        history = context["history"].get(code, [])
        chips = context["chips"].get(market, {})
        previous = context["previous_session"]
        net = None
        if previous and history and history[0][1] == previous and chips.get("date") == previous:
            net = chips.get("net", {}).get(code)
        status, reason, branch = evaluate(
            bars, history, net, product_recent(context["events"], code, expected.date()), prior_peak
        )
        row = {"code": code, "bar": True, "status": status, "reason": reason}
        if branch:
            row["branch"] = branch
        reports.append(row)
    return reports


def publish_closing_quotes(client, url, token, now, quotes):
    context = read_context(url, token, now)
    codes = {stock["code"] for stock in context["watchlist"]}
    for code in sorted(codes - quotes.keys()):
        try:
            quotes[code] = normalize_quote(client.quote(symbol=code), code, now)
        except Exception as error:
            print(f"{code} 收盤行情待補（{type(error).__name__}）。", flush=True)
    if quotes:
        publish_batch(url, token, {
            "captured_at": now.isoformat(), "quotes": quotes,
        }, CLOSE_PATH)
    print(f"富邦收盤價量已發布 {len(quotes)}/{len(codes)} 檔。", flush=True)
    return codes <= quotes.keys()


def regular_session(now, closed_dates):
    return (now.weekday() < 5 and now.date().isoformat() not in closed_dates
            and time(9, 1, 10) <= now.time() < time(13, 31))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Run one minute cycle during the regular session")
    args = parser.parse_args()
    try:
        url = required("PQC_REPORT_URL").rstrip("/")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment):
            raise ValueError("PQC_REPORT_URL 必須是 HTTPS 服務根網址")
        token = required("PQC_CONTEXT_TOKEN")
        selection = os.environ.get("PQC_SYMBOLS", "3529").strip()
        symbols = set() if selection.upper() == "ALL" else {
            part.strip() for part in selection.split(",") if part.strip()
        }
        if any(re.fullmatch(r"[0-9]{4}", symbol) is None for symbol in symbols):
            raise ValueError("PQC_SYMBOLS 必須是四位數股票代號")
        closed = {part.strip() for part in os.environ.get("PQC_CLOSED_DATES", "").split(",") if part.strip()}
    except ValueError as error:
        print(error, flush=True)
        return 2

    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    signal.signal(signal.SIGINT, lambda *_: STOP.set())
    print("富邦盤中唯讀 Worker 已啟動。", flush=True)
    last = None
    close_day = None
    closing_quotes = {}
    close_complete = False
    while not STOP.is_set():
        now = datetime.now(TAIPEI)
        if not regular_session(now, closed):
            if args.once:
                print("目前不在試跑時段。", flush=True)
                return 2
            if now.date() != close_day:
                close_day = now.date()
                closing_quotes.clear()
                close_complete = False
            if (not close_complete and now.weekday() < 5
                    and now.date().isoformat() not in closed
                    and CLOSE_START <= now.time() < CLOSE_END):
                try:
                    with broker_client() as client:
                        close_complete = publish_closing_quotes(client, url, token, now, closing_quotes)
                except Exception as error:
                    print(f"收盤快照暫未發布（{type(error).__name__}）。", flush=True)
                STOP.wait(60)
            else:
                STOP.wait(10)
            continue
        try:
            with broker_client() as client:
                while not STOP.is_set():
                    now = datetime.now(TAIPEI)
                    if not regular_session(now, closed):
                        break
                    expected = now.replace(second=0, microsecond=0) - MINUTE
                    if expected == last or now.second < 10:
                        STOP.wait(1)
                        continue
                    last = expected
                    context = read_context(url, token, expected)
                    reports = assess_cycle(client, context, expected, symbols)
                    valid = sum(item["bar"] for item in reports)
                    batch = {"minute": expected.isoformat(), "valid": valid,
                             "count": len(reports), "signals": reports}
                    print(json.dumps(batch, ensure_ascii=False), flush=True)
                    if reports:
                        try:
                            publish_batch(url, token, batch)
                        except (OSError, RuntimeError) as error:
                            print(f"分鐘訊號暫未發布（{type(error).__name__}）。", flush=True)
                    if args.once:
                        return 0 if valid else 1
                    if not valid:
                        break
        except Exception as error:
            print(f"盤中唯讀流程失敗（{type(error).__name__}）。", flush=True)
            if args.once:
                return 1
        STOP.wait(25)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
