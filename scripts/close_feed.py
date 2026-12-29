"""Validate regular-session closing snapshots shared by the Render services."""

from datetime import datetime, time
from decimal import Decimal, InvalidOperation

CLOSE_PATH = "/api/v1/closing-quotes"
CLOSE_START = time(13, 32)
CLOSE_END = time(14, 15)


def normalize_quote(quote, code, now):
    close = Decimal(str(quote["closePrice"]))
    shares = Decimal(str(quote["total"]["tradeVolume"])) * 1000
    observed = datetime.fromtimestamp(quote["closeTime"] / 1_000_000, now.tzinfo)
    if (quote["symbol"] != code or quote["date"] != now.date().isoformat()
            or quote.get("isClose") is not True or quote.get("isDelayedClose")
            or observed.date() != now.date() or observed > now
            or not time(9) <= observed.time() <= CLOSE_START
            or not close.is_finite() or close <= 0
            or not shares.is_finite() or shares <= 0 or shares != shares.to_integral_value()):
        raise ValueError("Invalid regular-session closing quote")
    return {"close": str(close), "volume": int(shares)}


def checked_snapshot(payload, now):
    captured = datetime.fromisoformat(payload["captured_at"])
    if captured.tzinfo is None:
        raise ValueError("Missing capture timezone")
    captured = captured.astimezone(now.tzinfo)
    if (captured.date() != now.date() or captured > now
            or not CLOSE_START <= captured.time() < CLOSE_END):
        raise ValueError("Invalid closing snapshot time")
    quotes = {}
    for code, row in payload["quotes"].items():
        close = Decimal(row["close"])
        volume = row["volume"]
        if (len(code) != 4 or not code.isascii() or not code.isdecimal()
                or not close.is_finite() or close <= 0 or type(volume) is not int or volume <= 0):
            raise ValueError("Invalid closing snapshot row")
        quotes[code] = {"close": str(close), "volume": volume}
    return {"captured_at": captured.isoformat(), "quotes": quotes}


SNAPSHOT_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, InvalidOperation)
