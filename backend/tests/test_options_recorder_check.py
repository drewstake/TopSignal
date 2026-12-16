from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timezone
import json

import pytest

from app.services import qqq_collector as feed, qqq_history as history
from app.services.imbalance_study import open_store
from tools import options_recorder_check as check, options_study as study
from tools.depth_recording import SegmentRecorder
from tools.depth_totals import TotalsRecorder
from test_qqq_levels import AT, CONTRACT, DAY, OWNER, snap


def decision(**change):
    return replace(study.Decision(1, AT, CONTRACT, 1, 100, (100, 130), "balanced", None), **change)


def tape():
    # The first delayed long pays 101. The wall has already been passed at fill.
    return [check.Book(AT+.25+i, CONTRACT, ("a", "b", 1), i,
                       100.75+i/4, 101+i/4, None) for i in range(121)]


def test_selection_frozen_before_latency_and_costs():
    books = tape()
    original = decision().score(100, 101, 102)
    result = check.compare([(decision(), original)], books)
    assert result["entry_classification_changes"] == 1
    assert result["recorder"]["near_ahead"] == 1
    assert result["entry_wait_median_ms"] == 250
    assert result["recorder"]["dom_mean_usd"] == 58.28
    assert result["recorder"]["skip_near_wall"]["incremental_usd"] == -58.28
    assert result["recorder"]["early_exit_near_wall"]["incremental_usd"] == -45
    assert result["paired_baseline_change_usd"] == 55.5
    short = decision(sign=-1, walls=(90,))
    result = check.compare([(short, None)], books)
    assert result["coverage"]["recorder_only"] == 1
    assert result["original"]["matched"] == 0
    assert result["recorder"]["dom_mean_usd"] == -61.72
    assert result["recorder"]["near_ahead"] == 1
    assert result["paired_baseline_change_usd"] is None


@pytest.mark.parametrize("change,issue", [
    (dict(stream=("a", "b", 2)), "stream_boundary"),
    (dict(index=31), "stream_boundary"),
    (dict(contract="CON.F.US.MNQ.Z26"), "delivery"),
    (dict(issue="clock"), "clock"),
    (dict(issue="missing_size"), "missing_size"),
])
def test_one_bad_measurement_is_not_skipped(change, issue):
    books = tape()
    books[30] = replace(books[30], **change)
    assert check.reprice(books, decision()) == (None, issue)
    original = decision().score(100, 101, 102)
    result = check.compare([(decision(), original)], books)
    assert result["coverage"]["original_only"] == 1
    assert result["recorder"]["matched"] == 0


def test_late_receipt_gap_and_unrelated_future_quote():
    books = tape()
    assert check.reprice(books[:-1], decision())[1] == "missing_120s"
    assert check.reprice(books[2:], decision())[1] == "missing_0s"
    # The first quote is within two seconds, but a whole second was missing before it.
    assert check.reprice(books[1:], decision(at=AT-.25))[1] == "gap"
    assert check.reprice(books[:16]+books[17:], decision())[1] == "stream_boundary"
    gap = [replace(q, index=i) for i, q in enumerate(books[:16]+books[17:])]
    assert check.reprice(gap, decision())[1] == "gap"
    books.append(replace(books[-1], at=AT+121, issue="stale"))
    assert check.reprice(books, decision())[1] is None


def test_read_only_sealed_replay_with_overlapping_signal_and_missing_original(tmp_path):
    at = check.FORWARD.timestamp()
    data = snap()
    data.update(available=at, valued=at-1, qqq_at=at-1, future_at=at-2)
    for scope in data["scopes"].values():
        scope["oldest"] = at-3
    feed.archive(history.location(tmp_path, OWNER), data)
    study_path = tmp_path/"imbalance-study-v1"/OWNER/"7"/"study.sqlite3"
    study_path.parent.mkdir(parents=True)
    with closing(open_store(study_path)) as db, db:
        for t in [at-.001, at, at+1]:
            db.execute("INSERT INTO anchors(source,contract,rule,at,side,bid,ask) "
                       "VALUES('Independent',?,'0.1/30',?,-1,26144.75,26145)", (CONTRACT, t))
    recorder = TotalsRecorder(SegmentRecorder(tmp_path/"depth-recordings-v1", OWNER))
    for i in range(502):
        stamp = datetime.fromtimestamp(at-2+i*.25, timezone.utc).isoformat()
        typ = 2 if i % 2 == 0 else 1
        recorder.append(CONTRACT, "depth", dict(type=typ, volume=i+1, price=26144.75 if typ == 2 else 26145,
                        timestamp=stamp), received_at=stamp, monotonic_ns=i*250000000)
    recorder.close()
    result = check.run(tmp_path, OWNER, 7, DAY, at+200)
    json.dumps(result, allow_nan=False)
    assert result["Worker"]["eligible"] == 0
    data = result["Independent"]
    assert data["decision_exclusions"] == {"missing_context_or_book": 1, "overlap": 1}
    assert data["original"]["matched"] == 0
    assert data["recorder"]["dom_mean_usd"] == -1.72
    assert data["recorder_only"]["matched"] == data["forward_from_1400"]["eligible"] == 1
    assert not (tmp_path/"mnq-coverage-v1").exists()
    with closing(history.readonly(study_path)) as db:
        assert db.execute("SELECT count(*) FROM marks").fetchone()[0] == 0
    assert check.read_books(tmp_path, "b"*64, [decision(at=at)]) == []
    segment = next((tmp_path/"depth-recordings-v1"/"totals").rglob("*.ndjson.gz"))
    segment.write_bytes(b"x"*segment.stat().st_size)
    with pytest.raises(ValueError, match="verification failed"):
        check.run(tmp_path, OWNER, 7, DAY, at+200)


@pytest.mark.parametrize("native", [True, False])
def test_recorder_also_respects_reserved_period(tmp_path, native):
    with pytest.raises(ValueError, match="sealed"):
        check.run(tmp_path, OWNER, 7, date(2027, 1, 4), study.END-1, native=native)
    with pytest.raises(ValueError, match="already started"):
        check.run(tmp_path, OWNER, 7, date(2026, 12, 17), AT, native=native)
