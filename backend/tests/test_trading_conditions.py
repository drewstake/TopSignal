from datetime import datetime, timedelta, timezone
from time import monotonic

from app.services import trading_conditions as conditions
from app.services.probabilistic_shadow import scope_hash
from tools.depth_recording import SegmentRecorder

NOW = datetime(2026,12,23,15,32,20,tzinfo=timezone.utc)
CONTRACT = "CON.F.US.MNQ.H27"


def test_same_minute_only_prior_complete_sessions_and_censored_recovery(monkeypatch):
    starts = []
    def sample(owner,contract,start,stop,deadline):
        assert owner == "a" and contract == CONTRACT
        starts.append(datetime.fromtimestamp(start,timezone.utc))
        if len(starts) == 2:
            return [],"reset"
        rows = [dict(at=t,depth=100,volume=20,spread=1) for t in range(start,stop)]
        if len(starts) == 1:
            for r in rows:
                r.update(volume=30,depth=90)
            rows[5]["depth"] = 40
            rows[6]["spread"] = 2
            rows[59]["depth"] = 40
        return rows,None
    monkeypatch.setattr(conditions,"observed_window",sample)
    report = conditions.conditions("a",CONTRACT,now=NOW)
    assert len(report["sessions"]) == 9 and report["excluded"] == {"reset":1}
    assert all(t.hour == 15 and t.minute == 30 and t < starts[0] for t in starts[1:])
    assert [report["metrics"][k]["percentile"] for k in ("depth","spread","volume")] == [0,50,100]
    assert [e["recovery"] for e in report["shocks"]] == [3,None]
    starts.clear()
    assert conditions.conditions("a",CONTRACT,now=NOW.replace(year=2027,month=1))["metrics"] is None
    assert not starts


def test_verified_totals_and_missing_or_bad_seconds(tmp_path,monkeypatch):
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR",str(tmp_path))
    start = int(NOW.timestamp())
    sizes = dict(bid_levels=10,ask_levels=10,bid_contracts=20,ask_contracts=30)
    feed = SegmentRecorder(tmp_path/"depth-recordings-v1"/"totals",scope_hash("a"))
    for i in range(4):
        ages = dict(bid=100,ask=100)
        p = dict(schema="mnq-book-totals-v2",source_capture_id="a"*32,source_index=10*i,generation=1,
                 best_bid=100,best_ask=100.25,spread=.25,quality_flags=[] if i<3 else ["reset"],
                 side_age_ms=ages,provider_age_ms=ages,nearest={"10":sizes,"1":sizes},
                 features=dict(feature_version=conditions.FEATURE_VERSION,tick_size=.25,
                               activity={"5":{"traded_volume":8}}))
        feed.append(CONTRACT,"book_totals",p,received_at=(NOW+timedelta(seconds=i)).isoformat())
    feed.close()
    def read(n,owner="a"):
        return conditions.observed_window(owner,CONTRACT,start,start+n,monotonic()+5)
    rows, reason = read(3)
    assert reason is None and conditions.summarize(rows) == dict(spread=1,depth=50,volume=8)
    assert read(4)[1] == "reset" and read(3,"b")[1] == "missing_seconds"
    assert conditions.conditions("a",CONTRACT,now=NOW)["metrics"] is None
