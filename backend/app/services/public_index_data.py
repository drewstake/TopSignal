"""Validate Public index observations before they reach the context model."""
from datetime import date, datetime

from .context_options import INDEX_AGE, _active, parse_code
from .nasdaq_gex_import import timestamp
from .qqq_levels import (
    EQUITY_CLOSE_LEAD, MULTIPLIER, TRADING_TZ, Option, Quote, number, optional, session, size,
)

# Index points. Reject obvious scale and instrument mistakes before computing a basis.
CASH_RANGES = {"NDX": (10_000, 100_000), "SPX": (1_000, 20_000), "VIX": (1, 500)}


def _index(symbol, data):
    if (not isinstance(symbol, str) or symbol not in CASH_RANGES or not isinstance(data, dict)
            or data.get("baseSymbol") != symbol+"-INDEX"):
        raise ValueError("Unexpected Public index")


def dates(symbol: str, data: dict, received_s: float) -> list[date]:
    """Keep the exact Public calendar, restricted to supported trading dates."""
    _index(symbol, data)
    values = data.get("expirations")
    if not isinstance(values, list) or not 0 < len(values) <= 150:
        raise ValueError("Invalid index expiration list")
    today = datetime.fromtimestamp(received_s, TRADING_TZ).date()
    result = set()
    for value in values:
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError("Invalid index expiration")
        day = date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError("Invalid index expiration")
        hours = session(day)
        if day < today or not hours:
            continue
        # Only NDXP and SPXW can still be trading on the expiration day.
        if day == today and (symbol == "VIX" or received_s >= hours[1]-EQUITY_CLOSE_LEAD):
            continue
        result.add(day)
    return sorted(result)


def quotes(data: dict, received_s: float) -> dict[str, Quote]:
    """Use only actual index last values and preserve both quote and arrival clocks."""
    rows = data.get("quotes") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) > 50:
        raise ValueError("Invalid Public index quotes")
    hours = session(datetime.fromtimestamp(received_s, TRADING_TZ).date())
    if not hours or not hours[0] <= received_s < hours[1]-EQUITY_CLOSE_LEAD:
        return {}
    result, seen = {}, set()
    for row in rows:
        try:
            instrument = row["instrument"]
            symbol = instrument["symbol"]
            if instrument["type"] != "INDEX" or symbol not in CASH_RANGES:
                continue
            if symbol in seen:
                result.pop(symbol, None)
                continue
            seen.add(symbol)
            floor, ceiling = CASH_RANGES[symbol]
            price = number(row["last"], ceiling)
            at = timestamp(row["lastTimestamp"])
            if (row["outcome"] == "SUCCESS" and price >= floor and at >= hours[0]
                    and 0 <= received_s-at < 4):
                result[symbol] = Quote(price, at, received_s)
        except (TypeError, ValueError, KeyError, OverflowError):
            continue
    return result


def _option(row, side, day, strike, opened, received):
    detail = row["optionDetails"]
    if (row["outcome"] != "SUCCESS" or row["instrument"]["type"] != "OPTION"
            or number(detail["strikePrice"], 1e5) != strike):
        return None
    for obj in (row, detail, row["instrument"]):
        for key in ("multiplier", "contractMultiplier", "contractSize"):
            if key in obj and number(obj[key], 1e4) != MULTIPLIER:
                return None
    bt, at = timestamp(row["bidTimestamp"]), timestamp(row["askTimestamp"])
    quoted = min(bt, at)
    if not (opened <= quoted <= max(bt, at) <= received and received-quoted < INDEX_AGE):
        return None
    bid, ask = number(row["bid"], 1e5), number(row["ask"], 1e5)
    oi = size(row["openInterest"])
    if ask < bid or oi is None:
        return None
    greeks = detail["greeks"]
    gamma = number(greeks["gamma"], 10, zero=True)
    iv = optional(greeks.get("impliedVolatility"), 6)
    return Option(side, day, strike, oi, gamma, iv if iv and iv >= 1e-6 else None,
                  quoted, volume=size(row.get("volume")), bid=bid, ask=ask,
                  bid_at=bt, ask_at=at, source="public")


def chain(symbol: str, day: date, data: dict, received_s: float) -> dict[str, Option]:
    """One expiry of a Public index chain. Keep each valid contract at most once."""
    _index(symbol, data)
    if (type(day) is not date
            or any(not isinstance(data.get(k), list) or not 0 < len(data[k]) <= 3000 for k in ("calls", "puts"))
            or data.get("expirationDate", day.isoformat()) != day.isoformat()):
        raise ValueError("Invalid Public index chain")
    today = datetime.fromtimestamp(received_s, TRADING_TZ).date()
    hours = session(today)
    if not hours or not hours[0] <= received_s < hours[1] or not session(day) or day < today:
        return {}
    result, seen = {}, set()
    for side, key in (("C", "calls"), ("P", "puts")):
        for row in data[key]:
            try:
                raw = row["instrument"]["symbol"]
                if not isinstance(raw, str) or not 18 <= len(raw) <= 21:
                    continue
                # Public can pad the root to six characters. No spaces inside OSI fields.
                code = raw[:-15].rstrip(" ")+raw[-15:]
                if code in seen:
                    result.pop(code, None)
                    continue
                seen.add(code)
                root, expiry, right, strike = parse_code(code)
                if (root[:3] != symbol or expiry != day or right != side
                        or not _active(root, day, today, received_s)):
                    continue
                option = _option(row, side, day, strike, hours[0], received_s)
                if option is not None:
                    result[code] = option
            except (TypeError, ValueError, KeyError, OverflowError):
                continue
    return result
