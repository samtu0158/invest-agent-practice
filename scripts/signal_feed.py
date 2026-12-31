"""Persist the latest minute decision batch and expose only its public schema."""

from datetime import datetime, time, timedelta
import json
import re
import sqlite3
from zoneinfo import ZoneInfo

from line_notify import ALERT_LABELS, enqueue_transitions

TAIPEI = ZoneInfo("Asia/Taipei")
SIGNALS_PATH = "/api/v1/intraday-signals"
SIGNAL_STATES = {"待補資料", "進場候選", "出場觀察（若持有）", "續看"}
MAX_BODY = 32_768


def checked_batch(payload, now):
    minute = datetime.fromisoformat(payload["minute"])
    if minute.tzinfo is None:
        raise ValueError("invalid minute")
    minute = minute.astimezone(TAIPEI)
    if (minute.second or minute.microsecond or minute.date() != now.date()
            or minute + timedelta(minutes=1) > now
            or not time(9) <= minute.time() < time(13, 30)):
        raise ValueError("invalid minute")
    rows = payload["signals"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError("invalid signals")
    seen = set()
    normalized = []
    for row in rows:
        code, bar, status, reason = (row[k] for k in ("code", "bar", "status", "reason"))
        if (not isinstance(code, str) or not re.fullmatch(r"[0-9]{4}", code)
                or code in seen or type(bar) is not bool or status not in SIGNAL_STATES
                or not isinstance(reason, str) or len(reason) > 300
                or (not bar and status != "待補資料")):
            raise ValueError("invalid signal")
        seen.add(code)
        item = dict(code=code, bar=bar, status=status, reason=reason)
        if "branch" in row:
            branch = row["branch"]
            if (status != "出場觀察（若持有）" or not isinstance(branch, str)
                    or branch not in {"positive_bias", "ma10_breakdown"}):
                raise ValueError("invalid exit branch")
            item["branch"] = branch
        if "alerts" in row:
            alerts = row["alerts"]
            if "branch" in row or not isinstance(alerts, list) or len(alerts) > len(ALERT_LABELS):
                raise ValueError("invalid alerts")
            kinds = set()
            item["alerts"] = []
            for alert in alerts:
                kind, detail = alert["kind"], alert["reason"]
                if (not isinstance(kind, str) or kind not in ALERT_LABELS or kind in kinds
                        or not isinstance(detail, str) or len(detail) > 300
                        or (not bar and kind != "institutional_risk")):
                    raise ValueError("invalid alert")
                kinds.add(kind)
                item["alerts"].append(dict(kind=kind, reason=detail))
        normalized.append(item)
    return dict(minute=minute.isoformat(), valid=sum(row["bar"] for row in normalized),
                count=len(normalized), signals=normalized)


def record_batch(path, batch, notify_at=None, stock_names=None):
    ready = sum(row["status"] != "待補資料" for row in batch["signals"])
    with sqlite3.connect(path, timeout=5) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS latest (
                   id INTEGER PRIMARY KEY CHECK (id=1), minute TEXT NOT NULL,
                   valid INTEGER NOT NULL, ready INTEGER NOT NULL, body TEXT NOT NULL)""")
        result = db.execute("""INSERT INTO latest VALUES (1, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET minute=excluded.minute, valid=excluded.valid,
                   ready=excluded.ready, body=excluded.body
                   WHERE excluded.minute > latest.minute OR
                   (excluded.minute = latest.minute AND
                    (excluded.valid > latest.valid OR
                     (excluded.valid = latest.valid AND excluded.ready > latest.ready)))""",
                   (batch["minute"], batch["valid"], ready,
                    json.dumps(batch, ensure_ascii=False)))
        if result.rowcount and notify_at is not None:
            enqueue_transitions(db, batch, notify_at, stock_names)


def read_batch(path, now):
    if not path.is_file():
        return None
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='latest'").fetchone():
            return None
        row = db.execute("SELECT body FROM latest WHERE id=1").fetchone()
    if not row:
        return None
    batch = json.loads(row[0])
    age = now - datetime.fromisoformat(batch["minute"])
    batch["stale"] = not timedelta() <= age <= timedelta(minutes=3)
    return batch
