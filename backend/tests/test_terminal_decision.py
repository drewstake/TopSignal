import json
import sqlite3
from datetime import datetime, timezone
from datetime import timedelta

import pytest
from tools import depth_heatmap as heat
from app.services import session_references as refs
from app.services import terminal_decision as strip
from app.services import trade_progress_store as store
from app.services.trading_day import trading_day_key

OWNER = "a"
CONTRACT = "CON.F.US.MNQ.H27"
NOW = datetime(2026,12,23,16,tzinfo=timezone.utc)
T = NOW.timestamp()


def test_account_snapshot_scoped_read_and_independent_expiry(monkeypatch, tmp_path):
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(store, "now", lambda: T)
    guard = tmp_path/"audit.sqlite3"
    monkeypatch.setattr(strip.topbot_audit, "_journal", lambda owner: (guard,None))
    with sqlite3.connect(guard) as db:
        db.execute("CREATE TABLE daily_profit_guard(account INTEGER,state TEXT)")
        db.execute("INSERT INTO daily_profit_guard VALUES(1,?)", (json.dumps(dict(
            loss_limit=500,loss_pnl=-100,loss_config_id=7,observed_at=T-4,trading_day=trading_day_key(NOW))),))
    with store.connect(write=True) as db:
        db.execute("INSERT INTO trade_progress_scopes VALUES(?,?,1,?,NULL)", (OWNER,1,T))
        db.execute("INSERT INTO trade_progress_meta VALUES(?,?)", (store.diagnostics_key(OWNER,1),
                   json.dumps(dict(coverage_ready=True,observed_at=T,active_positions=1,oldest_queued_seconds=0))))
        db.execute("INSERT INTO trade_progress_positions VALUES('p',?,?,?, ?,NULL,?)",
                   (OWNER,1,CONTRACT,T-60,json.dumps(dict(identity="provider",quantity=-2,average_entry=100))))
        sample = dict(owner=OWNER,account=1,position_id="p",ts=T,mark_timestamp=T-.5,issue=None,
                      quantity=2,direction="short",average_entry=100,contract=CONTRACT,unrealized_dollars=8)
        db.execute("INSERT INTO trade_progress_samples(position,ts,kind,payload) VALUES('p',?,'periodic',?)",
                   (T,json.dumps(sample)))
    def read():
        return strip.decision(OWNER,1,CONTRACT)
    assert read()["position"]["quantity"] == -2 and read()["position"]["pnl"] == 8
    assert read()["room"]["remaining"] == 400 and read()["room"]["scope"] == "TopBot"
    assert strip.decision(OWNER,2,CONTRACT)["position"] is None
    assert strip.decision("other",1,CONTRACT)["room"] is None
    other = strip.decision(OWNER,1,"CON.F.US.MNQ.M27")["position"]
    assert other["quantity"] == 0 and other["other"] == 1
    monkeypatch.setattr(store,"now",lambda: T+2)
    assert read()["room"] is None and read()["position"]["pnl"] == 8
    monkeypatch.setattr(store,"now",lambda: T+4.5)
    assert read()["position"] is None
    monkeypatch.setattr(store,"now",lambda: T+6)
    assert strip.decision(OWNER,1,"CON.F.US.MNQ.M27")["position"] is None


def test_only_completed_minutes_before_handoff_and_no_cross_capture_overlap(monkeypatch, tmp_path):
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(refs,"time",lambda: T)
    start = heat.session_start_ms(T*1000)
    regular = start+930*60000
    path = heat.owner_dir(refs.heatmap_cache_root(), refs.scope_hash(OWNER))/"sessions"/(heat.session_key(start)+".sqlite3")
    path.parent.mkdir(parents=True)
    groups = {(at//60000,px):vol for at,px,vol in [
        (regular-1,400,3), (regular,404,5), (regular+60000,408,8), (regular+120000,412,99)]}
    with sqlite3.connect(path) as db:
        db.executescript(heat.SESSION_SCHEMA)
        db.execute("INSERT INTO meta VALUES('derived_version',?)",(heat.DERIVED_VERSION,))
        db.execute("INSERT INTO chunks VALUES(1,'s',?,0,'c',1,?,?,?,?)",
                   (CONTRACT,start,regular+120000+heat.PROFILE_SETTLE_MS+heat.FRAME_MS,
                    json.dumps([[start+1,start+5,"gap"]]),"[]"))
        db.execute("INSERT INTO tier_data VALUES(1,'trades2',?)",
                   (heat.encode_trades({(regular//250,404,1):[regular,99,1]},2),))
    legacy = refs.references(OWNER,CONTRACT,931)
    assert legacy["cut"] == start and not legacy["day"] and not legacy["volume"]
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO tier_data VALUES(1,?,?)",(heat.PROFILE_KIND,heat.encode_profile(groups,[])))
    result = refs.references(OWNER,CONTRACT,931)
    assert result["cut"] == regular+120000
    assert result["overnight"] == [(100,3)] and result["day"] == [(101,5),(102,8)]
    assert result["partial"] == [True,False,False]
    assert result["weighted"] == 816 and result["volume"] == 8
    assert refs.references("other",CONTRACT,0)["day"] == []
    assert refs.references(OWNER,"CON.F.US.MNQ.M27",0)["day"] == []
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO chunks SELECT 2,'s2',contract_id,0,'other',2,start_ms,end_ms,gaps,notes FROM chunks")
    with pytest.raises(ValueError,match="Overlapping"):
        refs.references(OWNER,CONTRACT,0)


def test_calendar_only_fresh_observed_in_scope_events_with_date_only_kept_untimed():
    source = dict(source="bls",label="BLS",status="connected",last_success_at=NOW,
                  coverage_start=NOW-timedelta(days=1),coverage_end=NOW+timedelta(days=1))
    event = dict(source="bls",kind="calendar",state="scheduled",available_at=NOW,time_precision="exact",
                 scheduled_at=NOW+timedelta(hours=1),title="Release")
    events = [dict(event,state="cancelled"),dict(event,available_at=NOW+timedelta(seconds=1)),
              dict(event,scheduled_at=NOW+timedelta(days=2)),dict(event,source="trading_economics"),
              dict(event,time_precision="date",scheduled_date="2026-12-23",title="Meeting"),event]
    result = strip.scheduled(dict(as_of=NOW,events=events,sources=[source,dict(source,source="trading_economics",status="stale")]))
    assert [entry["title"] for entry in result["timed"]] == ["Release"]
    assert result["dates"][0]["date"] == "2026-12-23" and "at" not in result["dates"][0]
