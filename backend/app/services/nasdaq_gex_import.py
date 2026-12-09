"""Read a single dated NQ chain, retaining both the original bytes and pricing inputs."""
import csv
import hashlib
import io
import json
import math
import re
from collections import Counter
from dataclasses import asdict
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache

from .nasdaq_gex_model import MODEL, YEAR, Series, implied_vol
from .trading_day import TRADING_TZ, futures_holiday_schedule

MAX_BYTES = 8 * 1024**2
MAX_ROWS = 24000
VENDOR = "Trading-Commodity Guide"
NATIVE = {"Date", "Symbol", "Expiry", "Strike", "Type", "Last", "IV", "OI", "Spot_Price"}
FIELDS = ("series", "underlying", "expiry_at", "exercise", "strike", "right", "multiplier",
          "open_interest", "oi_as_of", "iv", "option_price", "vol_as_of", "future_price", "future_as_of")
DELIVERY = re.compile(r"NQ([HMUZ])(\d{2})\Z")
CHART = re.compile(r"(?:CON\.F\.US\.MNQ\.|MNQ)([HMUZ]\d{2})\Z")


@lru_cache(maxsize=4096)
def timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Use a timestamp with an explicit UTC offset")
    return stamp.timestamp()


def numeric(text, *, optional=False):
    if not text and optional:
        return None
    value = float(text)
    if not math.isfinite(value) or abs(value) > 1e10:
        raise ValueError("Numeric field is outside the supported range")
    return value


@lru_cache(maxsize=2048)
def native_expiry(day, delivery):
    """Use the actual underlying to distinguish same-date quarterly AM and weekly PM."""
    code = DELIVERY.fullmatch(delivery)
    quarter = {"H": 3, "M": 6, "U": 9, "Z": 12}[code[1]]
    year = 2000 + int(code[2])
    first = date(year, quarter, 1)
    third_friday = first + timedelta(days=(4-first.weekday()) % 7 + 14)
    # A date-only file cannot identify special fixings. Require explicit definitions there.
    if (day.weekday() >= 5 or futures_holiday_schedule(day, symbol="NQ")
        or (day.month, day.day) in {(7, 3), (12, 24)}
        or (day != third_friday and abs((third_friday-day).days) <= 1
            and futures_holiday_schedule(third_friday, symbol="NQ"))):
        return None, "unknown"
    previous_month = quarter-3 or 12
    previous_start = date(year-(quarter==3), previous_month, 1)
    previous_expiry = previous_start + timedelta(days=(4-previous_start.weekday()) % 7 + 14)
    if not previous_expiry <= day <= third_friday:
        return None, "unknown"
    am = day == third_friday
    return datetime.combine(day, time(9, 30) if am else time(16), TRADING_TZ).timestamp(), (
        "American" if am else "European")


def _vendor(row, trade_day):
    delivery = row["Symbol"].strip()
    if not DELIVERY.fullmatch(delivery):
        raise ValueError("Expected an explicit quarterly NQ delivery such as NQZ26")
    day = date.fromisoformat(row["Expiry"])
    expiry, style = native_expiry(day, delivery)
    # The vendor only dates the session. Use its standard fixing as the valuation
    # clock; holiday sessions need an explicit clock in the normalized file.
    holiday = futures_holiday_schedule(trade_day, symbol="NQ")
    if holiday or (trade_day.month, trade_day.day) in {(7, 3), (12, 24)}:
        raise ValueError("Holiday export requires explicit settlement and expiration timestamps")
    clock = datetime.combine(trade_day, time(16), TRADING_TZ).isoformat()
    return dict(series=f"{delivery}/{day}/{style}", underlying=delivery, expiry_day=day.isoformat(),
                expiry_at=datetime.fromtimestamp(expiry, timezone.utc).isoformat() if expiry else "",
                exercise=style, strike=row["Strike"], right=row["Type"], multiplier="20", open_interest=row["OI"],
                oi_as_of="", iv=row["IV"], option_price=row["Last"], vol_as_of=clock,
                future_price=row["Spot_Price"], future_as_of=clock)


def parse_chain(raw, *, source="", trade_date="", stage="unclassified", published_at="", kind="daily", now):
    if not 0 < len(raw) <= MAX_BYTES:
        raise ValueError("Choose one UTF-8 daily CSV up to 8 MiB")
    if stage not in {"preliminary", "final", "unclassified"} or kind not in {"daily", "quotes"}:
        raise ValueError("Invalid source stage or input type")
    published = timestamp(published_at) if published_at else None
    if published is not None and published > now:
        raise ValueError("Publication is in the future")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    headers = reader.fieldnames or []
    if len(headers) != len(set(headers)):
        raise ValueError("Duplicate CSV header")
    vendor = NATIVE.issubset(headers)
    if not vendor and not set(FIELDS).issubset(headers):
        raise ValueError("Expected the NQ daily export or the normalized CSV columns: " + ", ".join(FIELDS))
    if vendor:
        source, stage, kind = VENDOR, "unclassified", "daily"
    elif not (source.strip() and trade_date):
        raise ValueError("A normalized file requires a named source and trade date")
    source = source.strip()
    if len(source) > 120:
        raise ValueError("Source name exceeds 120 characters")
    day = date.fromisoformat(trade_date) if trade_date else None
    rows, forwards, micro_forwards = {}, {}, {}
    input_rows = {}
    duplicates = 0
    for line, fields in enumerate(reader, 2):
        if line > MAX_ROWS + 1:
            raise ValueError("One chain can contain at most 24,000 rows")
        try:
            if None in fields or any(value is None for value in fields.values()):
                raise ValueError("CSV row width differs from the header")
            if vendor:
                row_day = date.fromisoformat(fields["Date"])
                if day and day != row_day:
                    raise ValueError("Choose a single trade date per revision")
                day = row_day
                fields = _vendor(fields, day)
            delivery = fields["underlying"].strip()
            if not DELIVERY.fullmatch(delivery) or fields["right"] not in {"C", "P"}:
                raise ValueError("Expected a dated NQ underlying and C or P")
            name = fields["series"].strip()
            if not name or len(name) > 100:
                raise ValueError("Expected a series identifier of 1–100 characters")
            multiplier, strike = numeric(fields["multiplier"]), numeric(fields["strike"])
            if multiplier != 20 or not 0 < strike <= 1e7:
                raise ValueError("NQ requires a $20 multiplier and a positive strike")
            expiry = timestamp(fields["expiry_at"]) if fields["expiry_at"] else None
            expiry_day = (datetime.fromtimestamp(expiry, TRADING_TZ).date().isoformat() if expiry
                          else fields.get("expiry_day", "unknown"))
            oi = numeric(fields["open_interest"], optional=True)
            if oi is not None and (oi < 0 or not oi.is_integer()):
                raise ValueError("Open interest must be a nonnegative contract count")
            future = numeric(fields["future_price"], optional=True)
            f_at = timestamp(fields["future_as_of"]) if fields["future_as_of"] else None
            v_at = timestamp(fields["vol_as_of"]) if fields["vol_as_of"] else None
            oi_at = timestamp(fields["oi_as_of"]) if fields["oi_as_of"] else None
            if any(t > (published if published is not None else now) for t in (f_at, v_at, oi_at) if t is not None):
                raise ValueError("An input is later than publication or receipt")
            if future is not None and future <= 0:
                raise ValueError("The underlying price must be positive")
            if future and f_at:
                if delivery in forwards and forwards[delivery] != [future, f_at]:
                    raise ValueError("Conflicting futures marks within a delivery")
                forwards[delivery] = [future, f_at]
            if any(fields.get(k) for k in ("mnq_contract", "mnq_price", "mnq_as_of")):
                micro = CHART.fullmatch(fields.get("mnq_contract", ""))
                micro_price = numeric(fields.get("mnq_price", ""))
                micro_at = timestamp(fields.get("mnq_as_of", ""))
                if not micro or micro_price <= 0 or micro_at > (published if published is not None else now):
                    raise ValueError("Invalid MNQ basis quote")
                micro_delivery = "NQ"+micro[1]
                if micro_delivery in micro_forwards and micro_forwards[micro_delivery] != [micro_price, micro_at]:
                    raise ValueError("Conflicting MNQ basis quotes")
                micro_forwards[micro_delivery] = [micro_price, micro_at]
            iv = numeric(fields["iv"], optional=True)
            price = numeric(fields["option_price"], optional=True)
            method = "vendor IV" if vendor else "supplied IV"
            if iv is None or iv == 0:
                iv = None
                if price and price > 0 and future and expiry and v_at and f_at and abs(f_at - v_at) <= 60:
                    iv = implied_vol(future, strike, (expiry-v_at)/YEAR, price, fields["right"])
                    method = "implied from option price"
            if iv is not None and not 0 < iv <= 6:
                raise ValueError("IV must be an annualized decimal in (0, 6]")
            issue = next((msg for fail, msg in (
                (not expiry or fields["exercise"] not in {"American", "European"}, "unresolved expiry or exercise style"),
                (oi is None, "missing open interest"), (not future or not f_at, "missing underlying price"),
                (not iv or not v_at, "missing usable volatility or price")) if fail), None)
            row = Series(name, delivery, expiry, expiry_day, fields["exercise"], strike, fields["right"], multiplier,
                         int(oi) if oi is not None else None, oi_at, iv, v_at, method, issue)
            key = (name, delivery, expiry_day, expiry, strike, row.right)
            values = tuple(fields[k] for k in FIELDS)
            if key in rows:
                if input_rows[key] != values:
                    raise ValueError("Conflicting duplicate series and strike")
                duplicates += 1
            else:
                rows[key] = row
                input_rows[key] = values
        except (KeyError, ValueError, OverflowError, OSError) as exc:
            raise ValueError(f"Line {line}: {exc}") from exc
    if not rows or not day or day > trading_date_limit(published if published is not None else now):
        raise ValueError("Expected a dated, nonempty option chain")
    # At zero rates call and put gamma/IV coincide at the same strike. The native
    # export often quotes IV on only its OTM side. Use only its supplied twin IV.
    if vendor:
        for key, row in rows.items():
            if row.vol_source == "vendor IV" and row.iv is not None:
                continue
            twin = rows.get((*key[:-1], "P" if row.right == "C" else "C"))
            if twin and twin.iv and twin.vol_source == "vendor IV" and row.vol_at == twin.vol_at:
                row.iv, row.vol_source = twin.iv, "paired strike vendor IV"
                if row.issue == "missing usable volatility or price":
                    row.issue = None
    skipped = Counter(r.issue for r in rows.values() if r.issue)
    digest = hashlib.sha256(raw).hexdigest()
    meta = dict(source=source, trade_date=day.isoformat(), stage=stage, kind=kind, published=published,
                model=MODEL, raw_sha256=digest, vendor=vendor)
    identity = hashlib.sha256(json.dumps(meta, sort_keys=True).encode()).hexdigest()
    return dict(meta, id=identity, forwards=forwards, micro_forwards=micro_forwards, rows=[asdict(r) for r in rows.values()],
                duplicates=duplicates, issues=dict(skipped))


def trading_date_limit(now):
    from .trading_day import trading_day_date
    return trading_day_date(datetime.fromtimestamp(now, timezone.utc))
