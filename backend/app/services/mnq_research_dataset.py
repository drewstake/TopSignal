"""Build receipt-time MNQ research rows directly from sealed independent observations."""
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from typing import NamedTuple

import pyarrow as pa
import pyarrow.parquet as pq

from tools.depth_recording import atomic_json, checksum
from tools.read_depth_history import timestamp
from . import mnq_coverage as coverage
from .depth_research import TICK, digest
from .mnq_coverage_report import decision_windows
from .mnq_research_store import SCHEMA, directory, save_version, session_manifest, verify_files
from .trading_day import TRADING_TZ

LOOKBACK = HORIZON = 60
US = 1_000_000
LATENCY_US = 250_000
DEFINITIONS = {
    "profile": "Independent ProjectX MNQ book totals, research subscription, every eligible decision second",
    "coverage_version": coverage.CACHE_VERSION, "lookback_s": LOOKBACK, "horizon_s": HORIZON,
    "decision_s": "UTC Unix second at the start of the coverage bucket",
    "asof": "Latest receipt at or before the cutoff within the usable stretch, ties by sealed row index",
    "stream": "Contract / raw capture / generation / totals capture",
    "spread_ticks": "(best ask - best bid) / tick size at decision",
    "eastern_seconds": "America/New_York wall-clock seconds since midnight at decision",
    "mid_change_ticks": "(decision midpoint - midpoint as of decision minus 60s) / tick size",
    "imbalance": "(best bid quantity - best ask quantity) / (best bid quantity + best ask quantity)",
    "higher": "1 if midpoint as of decision + 60s exceeds decision midpoint, otherwise 0, including ties",
    "paper_quotes": "Observed ask as of decision + latency and bid as of decision + horizon + latency",
    "latency_us": LATENCY_US, "tick_size": TICK, "receipt_units": "Unix microseconds",
}
ROW_SCHEMA = pa.schema([
    ("decision_s", pa.int64()), ("stream", pa.string()), ("lookback_quote_us", pa.int64()),
    ("decision_quote_us", pa.int64()), ("outcome_quote_us", pa.int64()), ("lookback_mid", pa.float64()),
    ("bid", pa.float64()), ("ask", pa.float64()), ("bid_size", pa.float64()), ("ask_size", pa.float64()),
    ("outcome_mid", pa.float64()), ("spread_ticks", pa.float64()), ("eastern_seconds", pa.int32()),
    ("mid_change_ticks", pa.float64()), ("imbalance", pa.float64()), ("higher", pa.int8()),
    ("entry_quote_us", pa.int64()), ("entry_ask", pa.float64()), ("exit_quote_us", pa.int64()),
    ("exit_bid", pa.float64()),
])
EXCLUDED_SCHEMA = pa.schema([("decision_s", pa.int64()), ("stream", pa.string()), ("reason", pa.string())])


class Quote(NamedTuple):
    us: int
    index: int
    bid: float
    ask: float
    bid_size: float | None
    ask_size: float | None

    @property
    def mid(self):
        return (self.bid + self.ask) / 2


def best_sizes(payload):
    # Both representations measure exactly one resting price level.
    nearest = payload.get("nearest")
    level = nearest.get("1") if isinstance(nearest, dict) else None
    features = payload.get("features")
    sizes = []
    for side in ("bid", "ask"):
        size = features.get("best_" + side + "_quantity") if isinstance(features, dict) else None
        if size is None and isinstance(level, dict) and level.get(side + "_levels") == 1:
            size = level.get(side + "_contracts")
        sizes.append(size if coverage.number(size) and size > 0 else None)
    return sizes


class Observations:
    def __init__(self, start, end):
        self.start, self.end = start, end
        self.streams = defaultdict(list)
        self.sources = {}

    def accept(self, key, manifest, rows):
        self.sources[Path(key).as_posix()] = manifest
        for row in rows:
            p = row["payload"]
            if not (coverage.CONTRACT.fullmatch(row["contract_id"]) and p.get("source_capture_id")
                    and p.get("generation") is not None and coverage.number(p.get("best_bid"))
                    and coverage.number(p.get("best_ask"))):
                continue
            at = timestamp(row["received_at"])
            second = int(at.timestamp())
            if self.start <= second < self.end:
                stream = f'{row["contract_id"]}/{p["source_capture_id"]}/{p["generation"]}/{manifest["capture_id"]}'
                self.streams[stream].append(Quote(second * US + at.microsecond, row["index"],
                                                  p["best_bid"], p["best_ask"], *best_sizes(p)))


def features_at(second, previous, decision):
    if decision is None:
        return None, "missing_decision_quote"
    if decision.bid_size is None or decision.ask_size is None:
        return None, "missing_best_level_sizes"
    if previous is None:
        return None, "missing_lookback_quote"
    local = datetime.fromtimestamp(second, TRADING_TZ)
    return dict(lookback_quote_us=previous.us, decision_quote_us=decision.us, lookback_mid=previous.mid,
                bid=decision.bid, ask=decision.ask, bid_size=decision.bid_size, ask_size=decision.ask_size,
                spread_ticks=(decision.ask - decision.bid) / TICK,
                eastern_seconds=3600 * local.hour + 60 * local.minute + local.second,
                mid_change_ticks=(decision.mid - previous.mid) / TICK,
                imbalance=(decision.bid_size - decision.ask_size) / (decision.bid_size + decision.ask_size)), None


def examples(streams, windows):
    times = {}
    for stream, quotes in streams.items():
        quotes.sort()  # Receipt time, then source index, including identical receipt timestamps.
        times[stream] = [q.us for q in quotes]
    for start, end, stream, _ in windows:
        quotes, receipts = streams.get(stream, []), times.get(stream, [])
        floor = (start - LOOKBACK) * US

        def asof(us):
            i = bisect_right(receipts, us) - 1
            return quotes[i] if i >= 0 and receipts[i] >= floor else None

        for second in range(start, end):
            at = second * US
            previous, decision = asof(at - LOOKBACK * US), asof(at)
            features, reason = features_at(second, previous, decision)
            key = dict(decision_s=second, stream=stream)
            if reason:
                yield None, dict(**key, reason=reason)
                continue
            future = at + HORIZON * US
            outcome = asof(future)
            if outcome is None:
                yield None, dict(**key, reason="missing_outcome_quote")
                continue
            entry, exit_quote = asof(at + LATENCY_US), asof(future + LATENCY_US)
            yield dict(**key, **features, outcome_quote_us=outcome.us, outcome_mid=outcome.mid,
                       higher=int(outcome.mid > decision.mid), entry_quote_us=entry.us, entry_ask=entry.ask,
                       exit_quote_us=exit_quote.us, exit_bid=exit_quote.bid), None


def write_rows(folder, streams, windows):
    counts = Counter()
    exported = 0
    with pq.ParquetWriter(folder / "rows.parquet", ROW_SCHEMA, compression="zstd") as output, \
         pq.ParquetWriter(folder / "exclusions.parquet", EXCLUDED_SCHEMA, compression="zstd") as excluded:
        batch, rejects = [], []
        for row, rejection in examples(streams, windows):
            if row is None:
                counts[rejection["reason"]] += 1
                rejects.append(rejection)
            else:
                batch.append(row)
                exported += 1
            if len(batch) == 8192:
                output.write_table(pa.Table.from_pylist(batch, schema=ROW_SCHEMA))
                batch.clear()
            if len(rejects) == 8192:
                excluded.write_table(pa.Table.from_pylist(rejects, schema=EXCLUDED_SCHEMA))
                rejects.clear()
        if batch:
            output.write_table(pa.Table.from_pylist(batch, schema=ROW_SCHEMA))
        if rejects:
            excluded.write_table(pa.Table.from_pylist(rejects, schema=EXCLUDED_SCHEMA))
    return exported, dict(counts)


def completed_periods(day, now=None):
    periods = coverage.schedule(day)
    if not periods or periods[-1][1] > (now or datetime.now(timezone.utc)).timestamp():
        raise ValueError(f"{day} is not a completed MNQ trading session.")
    return periods


def build_session(root, owner, day):
    periods = completed_periods(day)
    start, end = periods[0][0], periods[-1][1]
    estimate = sum(b - a for a, b in periods) * 512
    if shutil.disk_usage(root).free < coverage.FREE_FLOOR + estimate:
        raise ValueError("Insufficient cache space for this research session and the recorder reserve.")
    observations = Observations(start, end)
    facts, errors, _ = coverage.market_facts(root, owner, start, end, observe=observations.accept)
    spans = coverage.partition(facts, periods, "unknown" if errors else "absent")
    windows = decision_windows(spans, LOOKBACK, HORIZON)
    eligible = sum(b - a for a, b, _, _ in windows)
    scope = directory(root, owner)
    sessions = scope / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=sessions, prefix=".build-") as work:
        folder = Path(work) / "session"
        folder.mkdir()
        rows, reasons = write_rows(folder, observations.streams, windows)
        if rows + sum(reasons.values()) != eligible:
            raise ValueError("Coverage and exported population do not reconcile.")
        summary = dict(day=day.isoformat(), eligible=eligible, rows=rows, excluded=eligible-rows,
                       reasons=reasons, coverage_errors=errors, windows=len(windows))
        manifest = dict(schema=SCHEMA, owner_hash=owner, **summary, definitions=DEFINITIONS,
                        sources=observations.sources, coverage_spans=spans, eligible_windows=windows,
                        files={name: checksum(folder / name) for name in ("rows.parquet", "exclusions.parquet")})
        version = digest(manifest)
        destination = sessions / version
        if destination.exists():
            verify_files(destination, session_manifest(scope, version))
        else:
            atomic_json(folder / "manifest.json", manifest)
            folder.rename(destination)
    return dict(**summary, version=version)


def trading_dates(first, last):
    if not 0 <= (last - first).days < 31:
        raise ValueError("Choose a range of one to 31 calendar days.")
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    days = [day for day in days if coverage.schedule(day)]
    if not days:
        raise ValueError("The range contains no MNQ trading sessions.")
    completed_periods(days[-1])
    return days


def build_dataset(root, owner, first, last, progress):
    days = trading_dates(date.fromisoformat(first), date.fromisoformat(last))
    sessions = []
    for day in days:
        progress(f"Verifying and exporting {day} ({len(sessions) + 1} of {len(days)})")
        sessions.append(build_session(root, owner, day))
    value = dict(schema=SCHEMA, owner_hash=owner, first=first, last=last, definitions=DEFINITIONS,
                 sessions=sessions, **{k: sum(s[k] for s in sessions) for k in ("eligible", "rows", "excluded")})
    version = digest(value)
    save_version(directory(root, owner) / "datasets" / (version + ".json"), value)
    return version
