"""Run the after-hours snapshot and publish an authenticated report on Render."""

import argparse
import base64
from datetime import datetime
from decimal import InvalidOperation
from hashlib import sha256
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from zoneinfo import ZoneInfo

from close_feed import CLOSE_PATH, SNAPSHOT_ERRORS, checked_snapshot
from backfill_history import CHIP_HISTORY
from line_notify import create_tables, delivery_loop, settings as line_settings
from signal_feed import MAX_BODY, SIGNALS_PATH, checked_batch, read_batch, record_batch
from report import (
    PROJECT_ROOT, ROOT, SNAPSHOT_PATH, SOURCES, quote_for, read_json,
    validate_events, validate_stocks, write_atomic,
)

TAIPEI = ZoneInfo("Asia/Taipei")
SCRIPTS = PROJECT_ROOT / "scripts"
MARKER = ROOT / "render_completed.txt"
REPORT = ROOT / "latest.html"
JSON_REPORT = ROOT / "latest.json"
LATEST_PATH = "/api/v1/latest"
RESEARCH_VERSION = ROOT / "research_version.txt"
RESEARCH_FILES = ("watchlist.json", "candidates.json", "events.json")
CLOSE_FILE = ROOT / "fubon_closing_quotes.json"
CLOSE_LOCK = threading.Lock()
SIGNAL_DB = ROOT / "intraday_signals.sqlite3"


def initialize_data():
    ROOT.mkdir(parents=True, exist_ok=True)
    if ROOT.resolve() == PROJECT_ROOT.resolve():
        return
    payloads = {name: (PROJECT_ROOT / name).read_text(encoding="utf-8") for name in RESEARCH_FILES}
    version = sha256(json.dumps(payloads, sort_keys=True).encode()).hexdigest()
    if (RESEARCH_VERSION.is_file() and RESEARCH_VERSION.read_text().strip() == version
            and all((ROOT / name).is_file() for name in RESEARCH_FILES)):
        return
    codes = validate_stocks(json.loads(payloads["watchlist.json"]))
    validate_stocks(json.loads(payloads["candidates.json"]))
    validate_events(json.loads(payloads["events.json"]), codes)
    for name, content in payloads.items():
        write_atomic(ROOT / name, content)
    write_atomic(RESEARCH_VERSION, version + "\n")
    print(f"已匯入 GitHub 研究資料 {version[:12]}，共 {len(codes)} 檔。", flush=True)


def run_script(filename, *arguments, timeout=90):
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / filename), *arguments],
        stdin=subprocess.DEVNULL, cwd=PROJECT_ROOT, timeout=timeout, check=False,
    ).returncode


def refresh(now, allow_partial=False):
    result = run_script("collect_market_snapshot.py")
    if result not in (0, 2):
        return False

    snapshot = read_json(SNAPSHOT_PATH)
    session = now.date()
    captured = datetime.fromisoformat(snapshot["captured_at"]).astimezone(TAIPEI)
    if captured.date() != session:
        return False

    watchlist = read_json(ROOT / "watchlist.json")
    markets = {stock["market"] for stock in watchlist}
    current_codes = set()
    for stock in watchlist:
        market = stock["market"]
        row = snapshot["markets"].get(market, {}).get(stock["code"])
        if row is None:
            continue
        try:
            date_value, _, _ = quote_for(row, market, session)
        except (KeyError, TypeError, ValueError, InvalidOperation):
            continue
        if date_value == session.isoformat():
            current_codes.add(stock["code"])

    chip_markets = {
        market for market in SOURCES
        if snapshot.get("chips", {}).get(market, {}).get("date") == session.isoformat()
    }
    complete = len(current_codes) == len(watchlist) and markets <= chip_markets
    if not current_codes or (not complete and not allow_partial):
        print("當日行情或法人籌碼尚未到齊，暫不發布。", flush=True)
        return False

    if run_script("report.py", "--json-report", str(JSON_REPORT)) != 0:
        return False
    if complete or now.hour * 60 + now.minute >= 20 * 60 + 45:
        write_atomic(MARKER, session.isoformat() + "\n")
    return True


def backfill_on_start():
    marker = ROOT / "history_backfilled.txt"
    today = datetime.now(TAIPEI).date().isoformat()
    try:
        if marker.exists() and marker.read_text().strip() == today:
            return
        if run_script("backfill_history.py", timeout=360) == 0:
            write_atomic(marker, today + "\n")
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"歷史回補無法完成（{type(error).__name__}）", file=sys.stderr, flush=True)


def schedule():
    next_attempt = 0.0
    midday_published = None
    midday_codes = set()
    while True:
        now = datetime.now(TAIPEI)
        minute = now.hour * 60 + now.minute
        if now.weekday() < 5 and 13 * 60 + 33 <= minute < 14 * 60 + 15:
            try:
                quotes = checked_snapshot(read_json(CLOSE_FILE), now)["quotes"]
                codes = {stock["code"] for stock in read_json(ROOT / "watchlist.json")}
                available = codes & quotes.keys()
                improved = midday_published != now.date() or available > midday_codes
                if improved and available and (codes <= available or minute >= 13 * 60 + 58):
                    if run_script("report.py", "--json-report", str(JSON_REPORT)) == 0:
                        midday_published = now.date()
                        midday_codes = available
            except (*SNAPSHOT_ERRORS, subprocess.TimeoutExpired):
                pass
        if now.weekday() < 5 and 18 * 60 + 15 <= minute <= 21 * 60 and time.monotonic() >= next_attempt:
            next_attempt = time.monotonic() + 15 * 60
            try:
                completed = MARKER.read_text().strip() if MARKER.exists() else ""
                if completed != now.date().isoformat():
                    refresh(now, allow_partial=minute >= 20 * 60 + 45)
            except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
                print(f"盤後排程失敗（{type(error).__name__}）", file=sys.stderr, flush=True)
        time.sleep(30)


def intraday_context(session):
    watchlist = read_json(ROOT / "watchlist.json")
    events = read_json(ROOT / "events.json")
    chips = read_json(CHIP_HISTORY) if CHIP_HISTORY.is_file() else {}
    live_chips = read_json(SNAPSHOT_PATH).get("chips", {}) if SNAPSHOT_PATH.is_file() else {}
    for market, data in live_chips.items():
        if data and data["date"] >= chips.get(market, {}).get("date", ""):
            chips[market] = data
    session = session.isoformat()
    history = {}
    state = ROOT / "watch.sqlite3"
    if state.is_file():
        with sqlite3.connect(state.as_uri() + "?mode=ro", uri=True) as db:
            for stock in watchlist:
                code = stock["code"]
                rows = db.execute(
                    "SELECT close, day FROM quote WHERE code=? AND day<? ORDER BY day DESC LIMIT 11",
                    (code, session),
                ).fetchall()
                history[code] = rows
    previous_session = max((rows[0][1] for rows in history.values() if rows), default=None)
    return {
        "session": session,
        "watchlist": watchlist,
        "events": events,
        "history": history,
        "chips": chips,
        "previous_session": previous_session,
    }


class ReportHandler(BaseHTTPRequestHandler):
    timeout = 10

    def respond(self, status, body, content_type="text/plain; charset=utf-8", authenticate=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if authenticate:
            self.send_header("WWW-Authenticate", 'Basic realm="PQC Watch"')
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def has_token(self, expected):
        supplied = self.headers.get("Authorization", "").encode("utf-8")
        return bool(expected and secrets.compare_digest(supplied, expected))

    def do_POST(self):
        if self.path not in (SIGNALS_PATH, CLOSE_PATH):
            self.respond(HTTPStatus.NOT_FOUND, b"Not found\n")
            return
        if not self.has_token(self.server.worker_authorization):
            self.respond(HTTPStatus.UNAUTHORIZED, b"Authentication required\n")
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                raise ValueError("invalid body length")
            data = json.loads(self.rfile.read(size))
            now = datetime.now(TAIPEI)
            if self.path == CLOSE_PATH:
                snapshot = checked_snapshot(data, now)
                with CLOSE_LOCK:
                    try:
                        previous = checked_snapshot(read_json(CLOSE_FILE), now)
                    except SNAPSHOT_ERRORS:
                        previous = None
                    if previous:
                        snapshot["quotes"] = previous["quotes"] | snapshot["quotes"]
                        snapshot["captured_at"] = max(previous["captured_at"], snapshot["captured_at"])
                    write_atomic(CLOSE_FILE, json.dumps(snapshot))
            else:
                batch = checked_batch(data, now)
                stock_names = None
                if self.server.notify_line:
                    stock_names = {
                        stock["code"]: stock["name"]
                        for stock in read_json(ROOT / "watchlist.json")
                    }
                record_batch(SIGNAL_DB, batch, notify_at=now if self.server.notify_line else None,
                             stock_names=stock_names)
        except (KeyError, ValueError, TypeError, AttributeError, InvalidOperation):
            self.respond(HTTPStatus.BAD_REQUEST, b"Invalid signal batch\n")
            return
        except (OSError, sqlite3.Error):
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, b"Signal store unavailable\n")
            return
        self.respond(HTTPStatus.NO_CONTENT, b"")

    def do_GET(self):
        if self.path == "/healthz":
            self.respond(HTTPStatus.OK, b"ok\n")
            return
        if self.path == LATEST_PATH:
            if not self.has_token(self.server.signal_read_authorization):
                self.respond(HTTPStatus.UNAUTHORIZED, b"Authentication required\n")
                return
            try:
                payload = read_json(JSON_REPORT)
                payload["stale"] = payload["trade_date"] != datetime.now(TAIPEI).date().isoformat()
                payload["research_current"] = (
                    RESEARCH_VERSION.is_file()
                    and payload["research_version"] == RESEARCH_VERSION.read_text().strip()
                )
            except (OSError, ValueError, KeyError, TypeError):
                self.respond(HTTPStatus.SERVICE_UNAVAILABLE, b"JSON report not ready\n")
                return
            self.respond(HTTPStatus.OK, json.dumps(payload, ensure_ascii=False).encode(),
                         "application/json; charset=utf-8")
            return
        if self.path == CLOSE_PATH:
            if not self.has_token(self.server.signal_read_authorization):
                self.respond(HTTPStatus.UNAUTHORIZED, b"Authentication required\n")
                return
            try:
                data = checked_snapshot(read_json(CLOSE_FILE), datetime.now(TAIPEI))
            except SNAPSHOT_ERRORS:
                self.respond(HTTPStatus.NOT_FOUND, b"No current closing quotes\n")
                return
            self.respond(HTTPStatus.OK, json.dumps(data).encode(), "application/json")
            return
        if self.path == SIGNALS_PATH:
            if not self.has_token(self.server.signal_read_authorization):
                self.respond(HTTPStatus.UNAUTHORIZED, b"Authentication required\n")
                return
            try:
                batch = read_batch(SIGNAL_DB, datetime.now(TAIPEI))
            except (OSError, ValueError, sqlite3.Error):
                self.respond(HTTPStatus.SERVICE_UNAVAILABLE, b"Signal store unavailable\n")
                return
            if batch is None:
                self.respond(HTTPStatus.NOT_FOUND, b"No signal yet\n")
                return
            self.respond(HTTPStatus.OK, json.dumps(batch, ensure_ascii=False).encode(),
                         "application/json; charset=utf-8")
            return
        if self.path == "/api/v1/intraday-context":
            if not self.has_token(self.server.worker_authorization):
                self.respond(HTTPStatus.UNAUTHORIZED, b"Authentication required\n")
                return
            try:
                today = datetime.now(TAIPEI).date()
                payload = intraday_context(today)
            except (OSError, ValueError, sqlite3.Error):
                self.respond(HTTPStatus.SERVICE_UNAVAILABLE, b"Context not ready\n")
                return
            self.respond(HTTPStatus.OK, json.dumps(payload).encode(), "application/json")
            return
        if self.path not in ("/", "/latest.html"):
            self.respond(HTTPStatus.NOT_FOUND, b"Not found\n")
            return
        authorization = self.headers.get("Authorization", "").encode("utf-8")
        if not secrets.compare_digest(authorization, self.server.authorization):
            self.respond(HTTPStatus.UNAUTHORIZED, b"Authentication required\n", authenticate=True)
            return
        try:
            report = REPORT.read_bytes()
        except FileNotFoundError:
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, b"Report not ready\n")
            return
        self.respond(HTTPStatus.OK, report, "text/html; charset=utf-8")

    do_HEAD = do_GET


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Collect and render once without opening an HTTP port")
    args = parser.parse_args()
    initialize_data()

    if args.once:
        return 0 if refresh(datetime.now(TAIPEI), allow_partial=True) else 1

    password = os.environ.get("PQC_REPORT_PASSWORD")
    if not password:
        parser.error("PQC_REPORT_PASSWORD must be set")
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), ReportHandler)
    token = base64.b64encode(f"pqc:{password}".encode("utf-8"))
    server.authorization = b"Basic " + token
    worker_token = os.environ.get("PQC_CONTEXT_TOKEN")
    server.worker_authorization = f"Bearer {worker_token}".encode() if worker_token else None
    read_token = os.environ.get("PQC_SIGNALS_READ_TOKEN")
    server.signal_read_authorization = f"Bearer {read_token}".encode() if read_token else None
    line_credentials = line_settings()
    server.notify_line = line_credentials is not None
    if line_credentials:
        with sqlite3.connect(SIGNAL_DB, timeout=5) as db:
            create_tables(db)
        threading.Thread(target=delivery_loop, args=(SIGNAL_DB, line_credentials), daemon=True).start()
    threading.Thread(target=backfill_on_start, daemon=True).start()
    threading.Thread(target=schedule, daemon=True).start()
    with server:
        server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
