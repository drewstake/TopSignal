from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timezone
from hashlib import sha256
import json
import sqlite3
from types import SimpleNamespace

import pytest

from app.services import qqq_collector, qqq_history
from tools import options_trade_check as check
from tools.depth_recording import SegmentRecorder
from tools.depth_totals import TotalsRecorder
from test_qqq_levels import AT, CONTRACT, DAY, snap

OWNER = sha256(b"local").hexdigest()


@pytest.fixture(autouse=True)
def local_audit(monkeypatch):
    monkeypatch.delenv("TOPSIGNAL_TOPBOT_AUDIT_DIR", raising=False)
    monkeypatch.setattr(qqq_history.shutil, "disk_usage", lambda _: SimpleNamespace(free=12*1024**3))


def clock(seconds):
    return datetime.fromtimestamp(AT+seconds, timezone.utc).isoformat()


def setup_day(root):
    audit = root/"topbot-audit"/OWNER/"actions.sqlite3"
    archive = root/"trade-history-sync-v1"/"state.sqlite3"
    audit.parent.mkdir(parents=True)
    archive.parent.mkdir()
    qqq_collector.archive(qqq_history.location(root, OWNER), snap())
    qqq_history.record_availability(qqq_history.location(root, OWNER), "levels", AT+1, AT+1.1, AT+1.2, AT+1.3)
    scope = dict(config_id=1, run_id=2, correlation_id="c", decision_id=3, contract_id=CONTRACT)
    with closing(sqlite3.connect(audit)) as db, db:
        db.execute("CREATE TABLE events(seq INTEGER PRIMARY KEY,account,kind,at,payload)")
        for k, received, payload in [
            ("evaluation_result", 3, dict(action="BUY", price="26144.75", order_attempt_id=4,
                                          depth=dict(checked_at=clock(2), ready=True, bid=26144.5, ask=26144.75))),
            ("entry_fill_verified", 4, dict(entry_id=4, side="BUY", fill_id="a", order_id=1,
                                            quantity=2, fill_at=clock(3), price=26145)),
            ("exit_fill_verified", 49, dict(entry_id=4, fill_id="b", order_id=2, quantity=2, exit_at=clock(48),
                                            exit_price=26142, gross_pnl_usd=-12, net_pnl_usd=-14.44, fees_usd=2.44)),
        ]:
            db.execute("INSERT INTO events(account,kind,at,payload) VALUES(7,?,?,?)",
                       (k, clock(received), json.dumps(dict(scope, **payload))))
    with closing(sqlite3.connect(archive)) as db, db:
        db.execute("CREATE TABLE windows(owner,account,day,state)")
        db.execute("INSERT INTO windows VALUES('local',7,'2026-12-16','provisional')")
        db.execute("CREATE TABLE revisions(owner,account,trade,digest,payload)")
        for key, side, price, offset, order, pnl in [("a","BUY",26145,3,1,None), ("b","SELL",26142,48,2,-12)]:
            doc = json.dumps(dict(source_trade_id=key, side=side, price=price, size=2, account_id=7, order_id=order,
                                  timestamp=clock(offset), contract_id=CONTRACT, voided=False, pnl=pnl))
            db.execute("INSERT INTO revisions VALUES('local',7,?,?,?)", (key, sha256(doc.encode()).hexdigest(), doc))
    assert qqq_history.observe(root, OWNER, AT+60)
    return archive, audit


def run(root):
    return check.run(root, OWNER, 7, DAY, AT+36000)


def test_verified_round_trip_on_read_only_stores(tmp_path):
    setup_day(tmp_path)
    recorder = TotalsRecorder(SegmentRecorder(tmp_path/"depth-recordings-v1", OWNER))
    for i in range(160):
        typ = 2 if i % 2 == 0 else 1
        stamp = clock(-1+i*.25)
        recorder.append(CONTRACT, "depth", dict(type=typ, volume=i+2, price=26144.5 if typ == 2 else 26144.75,
                        timestamp=stamp), received_at=stamp, monotonic_ns=i*250000000)
    recorder.close()
    before = {p:sha256(p.read_bytes()).digest() for p in tmp_path.rglob("*.sqlite3")}
    result = run(tmp_path)
    assert before == {p:sha256(p.read_bytes()).digest() for p in tmp_path.rglob("*.sqlite3")}
    assert not (tmp_path/"mnq-coverage-v1").exists()
    assert result["broker_day"] == "provisional"
    assert result["receipts"]["verified"] == 1 and result["contexts"]["near_at_entry"] == 1
    assert result["selection"]["change"]["total_usd"] == 14.44
    assert result["entry"]["near_quote_improvement"]["mean_usd"] == 1.
    assert result["entry"]["adverse_tick"]["mean_usd"] == 0.
    assert result["exit"]["change"]["total_usd"] == 10
    assert result["exit"]["at_30s"]["total_usd"] == -4.44
    assert result["contexts"].get("exit_context", 0) == 0
    assert "correlation_id" not in json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("issue", ["digest", "duplicate", "partial", "void", "side", "account", "delivery",
                                   "pnl", "order", "clock", "ambiguous", "mismatched_decision", "future"])
def test_wrong_or_ambiguous_fills_do_not_score(tmp_path, issue):
    ledger, audit = setup_day(tmp_path)
    with closing(sqlite3.connect(ledger)) as db, db:
        if issue == "digest":
            db.execute("UPDATE revisions SET digest='bad'")
        elif issue == "duplicate":
            db.execute("INSERT INTO revisions SELECT * FROM revisions WHERE trade='a'")
        elif issue in ("ambiguous", "mismatched_decision","future"):
            with closing(sqlite3.connect(audit)) as other, other:
                if issue == "ambiguous":
                    other.execute("INSERT INTO events(account,kind,at,payload) SELECT account,kind,at,payload FROM events WHERE seq=2")
                elif issue == "future":
                    other.execute("UPDATE events SET at=? WHERE seq=2", (clock(2.9),))
                else:
                    other.execute("UPDATE events SET payload=json_set(payload,'$.decision_id',20) WHERE seq=3")
        else:
            fields = dict(partial=dict(size=1), void=dict(voided=True), side=dict(side="BUY"), account=dict(account_id=8),
                          delivery=dict(contract_id="CON.F.US.MNQ.M27"), pnl=dict(pnl=12),
                          order=dict(order_id=5), clock=dict(timestamp=clock(50)))
            row = json.loads(db.execute("SELECT payload FROM revisions WHERE trade='b'").fetchone()[0])
            encoded = json.dumps({**row, **fields[issue]})
            db.execute("UPDATE revisions SET payload=?,digest=? WHERE trade='b'", (encoded, sha256(encoded.encode()).hexdigest()))
    result = run(tmp_path)
    assert result["selection"]["recorded"] == {"n":0,"total_usd":None,"mean_usd":None}


def test_unlinked_decision_cannot_use_entry_publication(tmp_path):
    setup_day(tmp_path)
    with closing(sqlite3.connect(qqq_history.location(tmp_path, OWNER))) as db, db:
        db.execute("UPDATE observations SET available=NULL WHERE kind='signal'")
    result = run(tmp_path)
    assert result["selection"]["recorded"]["n"] == 0
    assert result["contexts"]["near_at_entry"] == 1
    assert result["exit"]["at_30s"]["n"] == 0
    assert result["exit"]["excluded"] == {"no_timely_quote":1}


def event(t, price, side="SELL"):
    return check.Event(t, "test", AT+t, AT+t+.3, CONTRACT, side, price, {})


def test_reused_broker_fill_excludes_both_attempts(tmp_path):
    _, audit = setup_day(tmp_path)
    with closing(sqlite3.connect(audit)) as db, db:
        db.execute("""INSERT INTO events(account,kind,at,payload)
                   SELECT account,kind,at,json_set(payload,CASE WHEN seq=1 THEN '$.order_attempt_id'
                   ELSE '$.entry_id' END,8) FROM events WHERE seq<=3""")
    result = run(tmp_path)
    assert result["receipts"]["reused_fill"] == 2
    assert result["selection"]["recorded"]["n"] == 0


@pytest.mark.parametrize("case,side,reason", [
    ("small", "BUY", "insufficient_size"), ("small", "SELL", None), ("ok", "BUY", None),
    ("boundary", "BUY", "stream_boundary"), ("gap", "BUY", "gap"), ("delay", "BUY", "no_timely_quote"),
    ("stale", "SELL", "stale"), ("delivery", "SELL", "wrong_delivery"),
    ("error", "BUY", "unverified_recording"),
])
def test_first_timely_quote_needs_size_and_continuous_recording(tmp_path, monkeypatch, case, side, reason):
    def facts(root, owner, start, end, *, observe, persist):
        assert not persist and (root, owner, start, end) == (tmp_path, OWNER, AT, AT+8)
        rows = []
        for t in (0, 1, 2, 3, 4, 5, 5.25, 5.5):
            if (case == "gap" and t == 2) or (case == "delay" and t > 5):
                continue
            sizes = dict(best_bid_quantity=2, best_ask_quantity=1 if case == "small" and t == 5.25 else 2)
            p = dict(source_capture_id="a", generation=2 if case == "boundary" and t >= 5 else 1,
                     quality_flags=[], side_age_ms=dict(bid=2001 if case == "stale" and t == 3 else 1, ask=1),
                     provider_age_ms=dict(bid=1, ask=1), features=sizes, best_bid=99.75, best_ask=100)
            rows.append(dict(index=len(rows), capture_id="b", received_at=clock(t), payload=p,
                             contract_id="CON.F.US.MNQ.M27" if case == "delivery" else CONTRACT))
        observe(None, None, rows)
        return None, int(case == "error"), None
    monkeypatch.setattr(check.coverage, "market_facts", facts)
    result = check.delayed_quote(tmp_path, OWNER, event(0, 100), 5, side, 2)
    price = 100 if side == "BUY" else 99.75
    assert result == ((None, reason) if reason else ((AT+5.25, price), None))


def test_native_checks_each_event_at_its_own_time_without_qqq_substitution(tmp_path, monkeypatch):
    setup_day(tmp_path)
    path = check.store_path(OWNER, tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    stamps = []
    def native_at(self, contract, at):
        assert contract == CONTRACT and self.path == path
        stamps.append(at)
        return dict(walls=[dict(price=26145)]) if at >= AT+3 else None
    monkeypatch.setattr(check.DailyWalls, "at", native_at)
    result = check.run(tmp_path, OWNER, 7, DAY, AT+36000, native=True)
    assert stamps == [AT+2, AT+3, AT+48]
    assert result["selection"]["recorded"]["n"] == 0
    assert result["contexts"]["entry_context"] == result["contexts"]["exit_context"] == 1


def test_actual_short_direction_and_independent_classifications():
    trade = check.Trade(event(0, 100), event(2, 99), event(50, 105), 2, -26.44)
    def lookup(row):
        return dict(walls=[dict(price=100)])
    def quote(row, h, side, size):
        assert size == 2
        assert (h, side) in ((5, "SELL"), (30, "BUY"))
        return (row.at+h+.3, 101), None
    first = check.compare([trade], lookup, quote)
    assert first["selection"]["near"]["n"] == 1
    assert first["entry"]["near_quote_improvement"]["total_usd"] == 8.
    assert first["exit"]["change"]["n"] == 0
    assert first["contexts"]["changed_classification"] == 1
    second = check.compare([replace(trade, signal=event(0, 98), entry=event(2, 100))], lookup, quote)
    assert second["selection"]["near"]["n"] == 0
    assert second["selection"]["change"]["total_usd"] == 0
    assert second["exit"]["change"]["total_usd"] == 16.
    assert second["exit"]["adverse_tick"]["total_usd"] == 15.


def test_exited_first_and_receipts_after_decision_do_not_use_quotes():
    signal, fill = event(0, 100), event(2, 100)
    trade = check.Trade(replace(signal, receipt=AT+6), fill, event(10, 98), 1, 2.78)
    late = replace(trade, entry=replace(fill, receipt=AT+40), exit=event(60, 98))
    report = check.compare([trade,late], lambda _: dict(walls=[dict(price=99)]), lambda *_: pytest.fail())
    assert report["contexts"]["exited_first"] == 1
    assert report["entry"]["excluded"] == {"late_signal_receipt":2}
    assert report["exit"]["excluded"] == {"late_entry_receipt":1}


@pytest.mark.parametrize("native", [False,True])
def test_sealed_or_open_sessions_refused_before_any_store_reads(tmp_path, native):
    with pytest.raises(ValueError, match="sealed"):
        check.run(tmp_path, OWNER, 7, date(2027,1,4), check.END-1, native=native)
    with pytest.raises(ValueError, match="closed"):
        check.run(tmp_path, OWNER, 7, DAY, AT, native=native)
