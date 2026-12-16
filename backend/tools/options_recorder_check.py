"""Reprice fixed DOM decisions on a separate sealed recorder. Read-only, one ET day."""
import argparse
from bisect import bisect_left
from collections import Counter
from contextlib import closing, ExitStack
from dataclasses import dataclass
from datetime import date, datetime
import json
from operator import attrgetter
from pathlib import Path
from statistics import mean, median
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import mnq_coverage as coverage
from app.services.mnq_research_dataset import best_sizes
from app.services.nasdaq_gex_store import DailyWalls, store_path
from app.services.qqq_history import location, readonly
from app.services.qqq_levels import TRADING_TZ, session
from tools.options_study import END, TEST, decisions, original_outcome, report
from tools.read_depth_history import timestamp

FORWARD = datetime(2026, 12, 16, 14, tzinfo=TRADING_TZ)
BY_TIME = attrgetter("at")


@dataclass(frozen=True, slots=True)
class Book:
    at: float
    contract: str
    stream: tuple
    index: int
    bid: float | None
    ask: float | None
    issue: str | None


def book_at(row):
    p = row["payload"]
    capture, generation = p.get("source_capture_id"), p.get("generation")
    state = coverage.quality(p)
    issue = None if state == coverage.GOOD else state
    if not capture or type(generation) is not int:
        issue = "missing_stream"
    elif any(size is None or size < 1 for size in best_sizes(p)):
        issue = issue or "missing_size"
    return Book(timestamp(row["received_at"]).timestamp(), row["contract_id"],
                (row["capture_id"], capture, generation), row["index"],
                p.get("best_bid"), p.get("best_ask"), issue)


def read_books(root, owner, cohort):
    if not cohort:
        return []
    start, end = min(d.at for d in cohort), max(d.at for d in cohort)+122
    books = []

    def collect(key, manifest, rows):
        for row in rows:
            book = book_at(row)
            if start <= book.at <= end:
                books.append(book)

    # Read committed, checksummed segments only. Do not write the coverage cache.
    _, errors, _ = coverage.market_facts(root, owner, start, end+1, observe=collect, persist=False)
    if errors:
        raise ValueError("Recorder verification failed. No sensitivity results produced.")
    books.sort(key=BY_TIME)
    return books


def reprice(books, decision):
    """Require one contiguous stream from qualification through the delayed exit."""
    start = bisect_left(books, decision.at, key=BY_TIME)
    selected = []
    for seconds in (0, 30, 120):
        due = decision.at + seconds
        pos = bisect_left(books, due+.25, lo=start, key=BY_TIME)
        if pos == len(books) or books[pos].at > due+2:
            return None, f"missing_{seconds}s"
        selected.append(books[pos])
    previous = None
    last_at = decision.at
    for i in range(start, pos+1):
        book = books[i]
        if book.contract != decision.contract:
            return None, "delivery"
        if book.issue:
            return None, book.issue
        if previous and (book.stream != previous.stream or book.index != previous.index+1):
            return None, "stream_boundary"
        if book.at-last_at > 2 or int(book.at) > int(last_at)+1:
            return None, "gap"
        last_at = book.at
        previous = book
    first, early, final = selected
    if decision.sign == 1:
        entry, exit30, exit120 = first.ask, early.bid, final.bid
    else:
        entry, exit30, exit120 = first.bid, early.ask, final.ask
    return (decision.score(entry, exit30, exit120), entry, first.at-decision.at), None


def compare(rows, books):
    counts, issues = Counter(), Counter()
    initial, replayed, additional = [], [], []
    moves, waits, differences = [], [], []
    changed = 0
    for decision, original in rows:
        if original:
            initial.append(original)
        result, reason = reprice(books, decision)
        if reason:
            issues[reason] += 1
            counts["original_only" if original else "neither"] += 1
            continue
        score, entry, wait = result
        replayed.append(score)
        moves.append(abs(entry-decision.price))
        waits.append(wait)
        changed += int(decision.near != (decision.ahead(entry) is not None))
        if original:
            counts["both"] += 1
            differences.append(score[2]-original[2])
        else:
            counts["recorder_only"] += 1
            additional.append(score)
    absent = len(rows)-len(initial)
    return dict(eligible=len(rows), eligible_near=sum(d.near for d, _ in rows),
                coverage={k: counts[k] for k in ("both", "original_only", "recorder_only", "neither")},
                original=report(initial, {"missing_outcome": absent} if absent else {}, False),
                recorder=report(replayed, issues, False), recorder_only=report(additional, {}, False),
                paired_baseline_change_usd=round(mean(differences), 3) if differences else None,
                entry_wait_median_ms=round(1000*median(waits)) if waits else None,
                entry_abs_move_median_points=median(moves) if moves else None,
                entry_classification_changes=changed)


def run(root, owner, account, day, now, *, native=False):
    hours = session(day)
    if not hours or now <= hours[0]:
        raise ValueError("Choose a session that has already started.")
    start, end = hours[0], min(now, hours[1]-900)
    if TEST <= start < END and now < END:
        raise ValueError("The reserved test period remains sealed until 2027-02-13 ET")
    path = store_path(owner, root) if native else location(root, owner)
    evidence = root/"imbalance-study-v1"/owner/str(account)/"study.sqlite3"
    result = dict(protocol="recorder-sensitivity-v1", observation_only=True, session=day.isoformat(),
                  options="daily NQ" if native else "Public QQQ",
                  cutoff=datetime.fromtimestamp(end, TRADING_TZ).isoformat())
    if not path.is_file() or not evidence.is_file():
        return dict(result, status="Options history or DOM study unavailable")
    samples = {}
    with ExitStack() as stack:
        study = stack.enter_context(closing(readonly(evidence)))
        daily = DailyWalls(path) if native else None
        db = None if native else stack.enter_context(closing(readonly(path)))
        for source in ("Independent", "Worker"):
            counts = Counter()
            cohort = list(decisions(db, study, source, start, end, counts, daily))
            samples[source] = [(d, original_outcome(study, d)[0]) for d in cohort]
            result[source] = dict(decision_exclusions=dict(counts))
    books = read_books(root, owner, [d for rows in samples.values() for d, _ in rows])
    for source, rows in samples.items():
        result[source].update(compare(rows, books))
        if not native and day == FORWARD.date() and end > FORWARD.timestamp():
            result[source]["forward_from_1400"] = compare(
                [(d, original) for d, original in rows if d.at >= FORWARD.timestamp()], books)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--account", type=int, required=True)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--native", action="store_true", help="Use eligible historical daily NQ revisions")
    args = parser.parse_args()
    if not args.root.is_absolute() or args.account <= 0:
        parser.error("Absolute cache path and positive account required")
    owner = json.loads((args.root/"depth-recordings-v1/recording-health.json").read_bytes())["owner_hash"]
    try:
        data = run(args.root, owner, args.account, args.day, time.time(), native=args.native)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(data, indent=2, allow_nan=False))
