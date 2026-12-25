"""Owner-scoped read-only scan. Use 'events', 'review' or 'evaluate' with --help."""
import argparse
from contextlib import closing
from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
import sqlite3
import zlib

if __name__ == "__main__" and not __package__:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.context_research import evaluate
from app.services.trading_day import TRADING_TZ
from app.services.webull_tape import owner_hash


def frames(root, start, stop):
    """Release each read snapshot between pages so live WAL checkpoints can progress."""
    path = root/"webull-context-v1"/owner_hash(root)/"context.sqlite3"
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=.5)) as db:
        measured = db.execute("SELECT 1 FROM sqlite_master WHERE name='availability_v2'").fetchone()
        query = ("SELECT f.at,f.payload,c.calculated,c.committed,c.published FROM frames f "
                 "LEFT JOIN availability_v2 c ON c.at=f.at " if measured else
                 "SELECT f.at,f.payload,NULL,NULL,NULL FROM frames f ")
        cursor = start
        op = ">="
        while True:
            page = db.execute(query+f"WHERE f.at{op}? AND f.at<? ORDER BY f.at LIMIT 128",
                              (cursor, stop)).fetchall()
            if not page:
                return
            for at, compressed, calculated, committed, published in page:
                decoder = zlib.decompressobj()
                raw = decoder.decompress(compressed, 1024*1024)
                if not decoder.eof or decoder.unused_data:
                    raise ValueError("Invalid context payload")
                frame = json.loads(raw)
                if frame["at"] != at:
                    raise ValueError("Frame availability mismatch")
                frame["availability"] = dict(calculated=calculated, committed=committed, published=published)
                yield frame
                cursor, op = at, ">"


def _midnight(day):
    return datetime.combine(day, time.min, TRADING_TZ).timestamp()


def events(root, day):
    for frame in frames(root, _midnight(day), _midnight(day+timedelta(days=1))):
        p = frame["participation"]
        event = p.get("event")
        if event and event["at"] == p["at"]:
            yield dict(timestamp=datetime.fromtimestamp(frame["at"], TRADING_TZ).isoformat(), availability=frame["availability"],
                       contract=frame.get("contract"), session=p["session"], **event)


def review(root, at):
    if at.tzinfo is None:
        raise ValueError("Supply an ISO timestamp with UTC offset")
    stamp = at.timestamp()
    for frame in frames(root, stamp-60, stamp+61):
        yield dict(seconds_from_event=round(frame["at"]-stamp, 3), at=frame["at"],
                   availability=frame["availability"], future=frame.get("future"), participation=frame["participation"], options=frame.get("options"))


def report(root, start, split, end):
    if not start < split <= end or (end-start).days >= 92:
        raise ValueError("Use up to 92 calendar days and a later holdout day inside the range")
    observations = frames(root, _midnight(start), _midnight(end+timedelta(days=1)))
    return evaluate(observations, _midnight(split))


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(".env")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("events").add_argument("--day", type=date.fromisoformat, required=True)
    commands.add_parser("review").add_argument("--at", type=datetime.fromisoformat, required=True)
    summary = commands.add_parser("evaluate")
    for arg in ("--start", "--split", "--end"):
        summary.add_argument(arg, type=date.fromisoformat, required=True)
    args = parser.parse_args()
    root = Path(os.environ["TOPSIGNAL_DATABENTO_CACHE_DIR"])
    if args.command == "evaluate":
        print(json.dumps(report(root, args.start, args.split, args.end), allow_nan=False, indent=2))
    else:
        rows = events(root, args.day) if args.command == "events" else review(root, args.at)
        for row in rows:
            print(json.dumps(row, allow_nan=False))
