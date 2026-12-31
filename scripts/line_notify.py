"""Queue and send LINE direct-message alerts for intraday signal transitions."""

import argparse
from datetime import datetime
import json
import os
import re
import sqlite3
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

PUSH_URL = "https://api.line.me/v2/bot/message/push"
PUSH_STATES = {"進場候選", "出場觀察（若持有）"}
ALERT_LABELS = {
    "breakout": "突破觀察",
    "overheated": "過熱觀察｜避免追高",
    "institutional_risk": "籌碼風險提示",
    "positive_bias": "停利觀察（若持有）",
    "ma10_breakdown": "跌破 10 日線觀察（若持有）",
}
MAX_AGE = 180
RETRY_DELAYS = (2, 5, 15)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def settings():
    token = os.environ.get("PQC_LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    recipient = os.environ.get("PQC_LINE_USER_ID", "").strip()
    if not token or not re.fullmatch(r"U[0-9a-fA-F]{32}", recipient):
        return None
    return token, recipient


def create_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS line_signal_state (
               code TEXT PRIMARY KEY, session TEXT NOT NULL, status TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS line_outbox (
               id TEXT PRIMARY KEY, code TEXT NOT NULL, body TEXT NOT NULL,
               expires REAL NOT NULL, next_attempt REAL NOT NULL, attempts INTEGER NOT NULL)""")


    db.execute("""CREATE TABLE IF NOT EXISTS line_exit_alert (
               session TEXT NOT NULL, code TEXT NOT NULL, branch TEXT NOT NULL,
               outbox_id TEXT NOT NULL, PRIMARY KEY (session, code, branch))""")


def enqueue_transitions(db, batch, now, stock_names=None):
    minute = datetime.fromisoformat(batch["minute"])
    age = (now - minute).total_seconds()
    if not 60 <= age <= MAX_AGE:
        return
    create_tables(db)
    session = minute.date().isoformat()
    for row in batch["signals"]:
        code, status = row["code"], row["status"]
        name = (stock_names or {}).get(code)
        label = f"{code} {name}" if name else code
        alerts = row.get("alerts", [])
        if "branch" in row:  # Accept an older Worker during rolling deployment.
            alerts = [dict(kind=row["branch"], reason=row["reason"])]
        for alert in alerts:
            enqueue_alert(db, minute, now, code, label, alert["kind"], alert["reason"])

        if not row["bar"] or status == "待補資料":
            continue
        previous = db.execute(
            "SELECT session, status FROM line_signal_state WHERE code=?", (code,)
        ).fetchone()
        if previous == (session, status):
            continue
        db.execute(
            "INSERT OR REPLACE INTO line_signal_state VALUES (?, ?, ?)",
            (code, session, status),
        )
        if status == "進場候選" or (status in PUSH_STATES and not alerts):
            enqueue_alert(db, minute, now, code, label, status, row["reason"])


def enqueue_alert(db, minute, now, code, label, kind, reason):
    identifier = str(uuid4())
    inserted = db.execute("INSERT OR IGNORE INTO line_exit_alert VALUES (?, ?, ?, ?)",
                          (minute.date().isoformat(), code, kind, identifier))
    if not inserted.rowcount:
        return
    heading = ALERT_LABELS.get(kind, kind)
    body = f"{minute:%m/%d %H:%M}（台北）｜{label}｜{heading}\n{reason}"
    db.execute("INSERT INTO line_outbox VALUES (?, ?, ?, ?, ?, 0)",
               (identifier, code, body, minute.timestamp() + MAX_AGE, now.timestamp()))


def push_message(token, recipient, body, retry_key):
    payload = json.dumps({"to": recipient, "messages": [{"type": "text", "text": body}]},
                         ensure_ascii=False).encode("utf-8")
    request = Request(PUSH_URL, data=payload, method="POST", headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "X-Line-Retry-Key": retry_key,
    })
    try:
        with build_opener(NoRedirect).open(request, timeout=8) as response:
            return "accepted", response.status
    except HTTPError as error:
        if error.code == 409 and error.headers.get("X-Line-Accepted-Request-Id"):
            return "accepted", 409
        return ("retry" if error.code in (408, 429) or error.code >= 500 else "failed"), error.code
    except (URLError, TimeoutError, ConnectionError):
        return "retry", "network"


def deliver_next(path, credentials):
    with sqlite3.connect(path, timeout=5) as db:
        now = time.time()
        db.execute("DELETE FROM line_outbox WHERE expires <= ?", (now,))
        row = db.execute("""SELECT id, code, body, expires, attempts FROM line_outbox
                          WHERE next_attempt <= ? ORDER BY next_attempt LIMIT 1""",
                         (now,)).fetchone()
    if row is None:
        return False

    identifier, code, body, expiry, attempts = row
    status, detail = push_message(*credentials, body, identifier)
    with sqlite3.connect(path, timeout=5) as db:
        if status == "retry" and attempts < len(RETRY_DELAYS):
            next_attempt = time.time() + RETRY_DELAYS[attempts]
            if next_attempt < expiry:
                db.execute("UPDATE line_outbox SET next_attempt=?, attempts=? WHERE id=?",
                           (next_attempt, attempts + 1, identifier))
                print(f"LINE 推播重試｜{code}｜{detail}", flush=True)
                return True
        db.execute("DELETE FROM line_outbox WHERE id=?", (identifier,))
    label = "已受理" if status == "accepted" else "失敗"
    print(f"LINE 推播{label}｜{code}｜{detail}", flush=True)
    return True


def delivery_loop(path, credentials):
    while True:
        try:
            if not deliver_next(path, credentials):
                time.sleep(2)
        except sqlite3.Error:
            print("LINE 推播佇列暫時無法讀寫。", file=sys.stderr, flush=True)
            time.sleep(5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test", action="store_true", help="Send one clearly labeled test DM")
    args = parser.parse_args()
    if not args.test:
        parser.error("Specify --test to send a test DM")
    credentials = settings()
    if credentials is None:
        parser.error("Set the LINE access token and a direct-message user ID")
    status, detail = push_message(*credentials, "【PQC 測試】Render 盤中訊號通知已連線。", str(uuid4()))
    print(f"LINE 測試推播：{status}（{detail}）")
    return 0 if status == "accepted" else 1


if __name__ == "__main__":
    raise SystemExit(main())
