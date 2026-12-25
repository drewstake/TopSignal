import csv
import hashlib
import io
import json
import math
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timezone

import numpy as np
import pytest
from scipy.integrate import quad

from app.services import nasdaq_gex_store as store
from app.services.nasdaq_gex_import import FIELDS, native_expiry, parse_chain, timestamp
from app.services.nasdaq_gex_model import YEAR, _crossings, implied_vol, levels

DAY = "2026-12-07"
SETTLE = DAY+"T21:00:00Z"
ENTRY = timestamp("2026-12-08T14:50:40.130961Z")
PUB = "2026-12-08T06:00:00Z"
EXP = "2026-12-08T21:00:00Z"
CONTRACT = "CON.F.US.MNQ.Z26"


@pytest.fixture(autouse=True)
def small_test_drive(monkeypatch):
    monkeypatch.setattr(store, "FREE_FLOOR", 0)


def series(**overrides):
    base = dict(series="NQ weekly", underlying="NQZ26", expiry_at=EXP, exercise="European", strike=26800,
                right="C", multiplier=20, open_interest=100, oi_as_of=SETTLE, iv=.25, option_price="",
                vol_as_of=SETTLE, future_price=26812, future_as_of=SETTLE)
    return dict(base, **overrides)


def chain(rows, **overrides):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=FIELDS)
    w.writeheader()
    w.writerows(rows)
    raw = buf.getvalue().encode()
    return parse_chain(raw, **dict(dict(source="Research export", trade_date=DAY, published_at=PUB,
                                        stage="preliminary", now=ENTRY), **overrides)), raw


def test_terminal_expiration_scopes_preserve_native_pricing():
    data, _ = chain([series(), series(right="P", expiry_at="2026-12-09T21:00:00Z")])
    regular = levels(data, "NQZ26", ENTRY, "all")
    result = levels(data, "NQZ26", ENTRY, "auto", terminal=True)
    assert result["major"] == regular["major"] and result["flips"] == regular["flips"]
    assert "series" not in regular
    assert result["dates"] == ["2026-12-08", "2026-12-09"]
    assert result["series"] == levels(data, "NQZ26", ENTRY, "week", terminal=True)["series"]
    for scope in ("next", "2026-12-09"):
        one = levels(data, "NQZ26", ENTRY, scope, terminal=True)
        assert [row["side"] for row in one["series"]] == ["P"]
        assert one["series"][0]["exposure"] == regular["major"][0]["put"]


def test_gamma_and_usd_multiplier_against_integrated_lognormal_payoff():
    # Independent numerical expectation and central second difference. No Black formula.
    def reference(f, k, t, vol):
        w = vol*math.sqrt(t)
        edge = (math.log(k/f)+w*w/2)/w
        def payoff(z):
            return (f*math.exp(w*z-w*w/2)-k)*math.exp(-z*z/2)/math.sqrt(2*math.pi)
        return quad(payoff, edge, 12, epsabs=1e-10)[0]
    f, k, v, years = 26812, 26800, .25, 86400/YEAR
    p = reference(f,k,years,v)
    assert implied_vol(f,k,years,p,"C") == pytest.approx(v,rel=1e-8)
    half = .5
    gamma = (reference(f+half,k,years,v)-2*p+reference(f-half,k,years,v))/half**2
    data,_ = chain([series(),series(right="P",open_interest=40)])
    result = levels(data,"NQZ26",ENTRY,"all")
    wall = result["major"][0]
    unit = gamma*20*f*f*.01
    assert wall["gross"] == pytest.approx(140*unit, rel=2e-6)
    assert wall["signed"] == pytest.approx(60*unit, rel=2e-6)
    assert wall["put"] == pytest.approx(40*unit, rel=2e-6)
    assert wall["expirations"] == [(timestamp(EXP),wall["gross"])]


def test_zero_rate_american_futures_premium_against_early_exercise_tree():
    # Discount=1. The risk-neutral futures tree allows exercise at every node.
    f,k,t,vol,n = 100.,105.,.5,.27,400
    u = math.exp(vol*math.sqrt(t/n))
    prob = (1-1/u)/(u-1/u)
    spots = f*u**(2*np.arange(n+1)-n)
    values = np.maximum(k-spots,0)
    for _ in range(n):
        spots = spots[:-1]*u
        values = np.maximum(k-spots, prob*values[1:] + (1-prob)*values[:-1])
    assert implied_vol(f,k,t,float(values[0]),"P") == pytest.approx(vol,abs=.0004)


def test_expiry_clock_session_roll_basis_and_missing_inputs():
    assert native_expiry(date(2026,12,18),"NQZ26")[0] == timestamp("2026-12-18T09:30:00-05:00")
    assert native_expiry(date(2026,12,18),"NQH27")[0] == timestamp("2026-12-18T16:00:00-05:00")
    assert native_expiry(date(2026,7,8),"NQU26")[0] == timestamp("2026-07-08T20:00:00Z")
    assert native_expiry(date(2026,12,24),"NQH27")[0] is None
    data,_=chain([series(),series(underlying="NQH27",future_price=26912,strike=26900,open_interest=25),
                  series(strike=26750,iv="",option_price=""),series(strike=26000,open_interest=""),
                  series(strike=26100,oi_as_of="2026-11-01T20:00:00Z")])
    r=levels(data,"NQZ26",ENTRY,"today",dict(price=26813,received=ENTRY))
    assert r["major"][0]["price"] == 26800 and r["major"][0]["distance"] == -13
    assert r["major"][0]["strikes"] == [("NQH27",26900),("NQZ26",26800)]
    assert r["coverage"]["included"] == 2
    assert set(r["coverage"]["excluded"]) == {"stale open interest","missing open interest","missing usable volatility or price"}
    assert levels(data,"NQH27",ENTRY,"all")["major"][0]["price"] == 26900
    assert levels(data,"NQM27",ENTRY,"all")["major"] == []
    assert levels(data,"NQZ26",timestamp(EXP)-.01,"today")["coverage"]["included"] == 2
    assert levels(data,"NQZ26",timestamp(EXP),"today")["major"] == []
    assert levels(data,"NQZ26",timestamp("2026-12-07T23:30:00Z"),"today")["session"]=="2026-12-08"


def test_multiple_gamma_flips_and_no_crossings():
    k=np.array([98.,100.,102.])
    basis=np.zeros(3)
    vols=np.full(3,.006)
    roots,bounds=_crossings(100,k,basis,vols,np.array([1.,-1.,1.]))
    assert bounds == [95,105] and len(roots)==2 and 98<roots[0]<100<roots[1]<102
    assert not _crossings(100,k,basis,vols,np.ones(3))[0]
    assert not _crossings(100,np.array([100.,100.]),basis[:2],vols[:2],np.array([1.,-1.]))[0]


def test_preview_idempotence_and_revision_replay(tmp_path):
    db=store.store_path("a"*64,tmp_path)
    a,raw=chain([series(),series()])
    assert store.preview(db,a)["duplicates"]==1 and not db.exists()
    store.save(db,a,raw,clock=lambda:ENTRY-100)
    with ThreadPoolExecutor(2) as pool:
        results=list(pool.map(lambda _: store.save(db,a,raw),range(2)))
    assert all(r["duplicate"] and r["received"]==ENTRY-100 for r in results)
    b,corrected=chain([series(open_interest=200)],stage="final",published_at="2026-12-08T16:00:00Z",now=ENTRY+7200)
    store.save(db,b,corrected,clock=lambda:ENTRY+7200)
    before=store.snapshot(db,CONTRACT,ENTRY)
    after=store.snapshot(db,CONTRACT,ENTRY+7300)
    assert before["id"]==a["id"] and after["id"]==b["id"]
    assert after["major"][0]["gross"]==pytest.approx(before["major"][0]["gross"]*2)
    assert store.snapshot(db,CONTRACT,ENTRY-101)["mode"]=="unavailable"
    assert store.snapshot(db,CONTRACT,ENTRY,mode="intraday")["mode"]=="unavailable"
    assert len(store.preview(db,b)["revisions"])==2
    with closing(store.reader(db)) as con:
        import zlib
        assert zlib.decompress(con.execute("SELECT original FROM snapshots WHERE id=?",(a["id"],)).fetchone()[0])==raw


def test_later_import_needs_exact_reviewed_availability_receipt(tmp_path):
    db=store.store_path("b"*64,tmp_path)
    a,raw=chain([series()])
    store.save(db,a,raw,clock=lambda:ENTRY+100)
    assert store.snapshot(db,CONTRACT,ENTRY,reconstruct=True)["mode"]=="unavailable"
    proof=dict(schema="nq-publication-receipt-v1",id=a["id"],raw_sha256=a["raw_sha256"],source=a["source"],
               available_at=PUB,reference="Archived timestamped distributor delivery ticket 123 (test)",
               evidence_sha256=hashlib.sha256(b"dated source receipt fixture").hexdigest())
    with pytest.raises(ValueError):
        store.attest(db,json.dumps(dict(proof,raw_sha256="0"*64)).encode(),b"dated source receipt fixture")
    with pytest.raises(ValueError):
        store.attest(db,json.dumps(proof).encode(),b"changed evidence")
    store.attest(db,json.dumps(proof).encode(),b"dated source receipt fixture")
    assert store.snapshot(db,CONTRACT,ENTRY)["mode"]=="unavailable"
    assert store.snapshot(db,CONTRACT,ENTRY,reconstruct=True)["reconstructed"]
    assert store.snapshot(db,CONTRACT,timestamp(PUB)-.1,reconstruct=True)["mode"]=="unavailable"


def test_bad_duplicates_nonfinite_and_missing_zone_rejected():
    for rows in ([series(),series(open_interest=0)], [series(iv="NaN")], [series(multiplier=2)],
                 [series(expiry_at="2026-12-08")], [series(future_as_of=EXP)]):
        with pytest.raises(ValueError):
            chain(rows)


def test_measured_micro_basis_and_unsynchronized_quotes():
    data,_=chain([series(),series(underlying="NQH27",future_price=26912,strike=26900)])
    data["micro_forwards"]={"NQZ26":[26812.75,timestamp(SETTLE)]}
    assert levels(data,"NQZ26",ENTRY,"all")["major"][0]["price"]==26800.75
    data["micro_forwards"]["NQZ26"][1]-=61
    assert levels(data,"NQZ26",ENTRY,"all")["coverage"]["excluded"]=={"missing synchronized delivery basis":2}


def test_http_preview_and_confirm_require_matching_bytes_and_metadata(tmp_path, monkeypatch):
    from fastapi import HTTPException, UploadFile
    from app.nasdaq_gex_routes import import_file
    monkeypatch.setattr("app.nasdaq_gex_routes.time", lambda: ENTRY)
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR",str(tmp_path))
    _,raw=chain([series()])
    def submit(action, expected=""):
        return import_file(action,UploadFile(io.BytesIO(raw)), "Licensed export", DAY, "final", "", expected, "owner")
    view=submit("preview")
    assert view["rows"]==1 and not list(tmp_path.iterdir())
    with pytest.raises(HTTPException,match="Preview") as err:
        submit("confirm","wrong")
    assert err.value.status_code==409
    assert submit("confirm",view["id"])["duplicate"] is False
    assert submit("confirm",view["id"])["duplicate"] is True


def test_native_vendor_paired_iv_and_settlement_clock():
    raw=b"Date,Symbol,Expiry,Strike,Type,Last,IV,OI,Spot_Price\n2026-12-07,NQZ26,2026-12-08,26800,C,1,.21,80,26813\n2026-12-07,NQZ26,2026-12-08,26800,P,0,0,10,26813\n"
    data=parse_chain(raw,now=ENTRY)
    result=levels(data,"NQZ26",ENTRY,"all")
    assert result["coverage"]["vol_sources"]=={"vendor IV":1,"paired strike vendor IV":1}
    assert result["coverage"]["unknown_oi_age"]==2 and data["stage"]=="unclassified"


def test_recorded_marks_and_live_quotes_are_time_and_owner_scoped(tmp_path):
    owner="c"*64
    db=store.store_path(owner,tmp_path)
    data,raw=chain([series()])
    store.save(db,data,raw,clock=lambda:ENTRY-10)
    iso=lambda x:datetime.fromtimestamp(x,timezone.utc).isoformat()
    status=tmp_path/"status.json"
    common=dict(state="recording",pid=5,started_at=iso(ENTRY-3600),at=iso(ENTRY-1))
    sample=dict(source_capture_id="run",source_index=42,quality_flags=[],last_trade_price=26813,
                trade_age_ms=125,received_at=iso(ENTRY-1))
    status.write_text(json.dumps(dict(common,data_live=False,contract_id=CONTRACT,
                                      recording=dict(run_id="run",contract_totals=dict(latest=sample)))))
    health=tmp_path/"depth-recordings-v1/recording-health.json"
    health.parent.mkdir()
    health.write_text(json.dumps(dict(common,owner_hash=owner)))
    store.collect_mark(status,tmp_path,clock=lambda:ENTRY)
    assert store.snapshot(db,CONTRACT,ENTRY-.001)["mode"]=="daily"
    assert store.snapshot(db,CONTRACT,ENTRY)["reference"]==26813
    display = store.snapshot(db, CONTRACT, ENTRY, terminal=True)
    token = display["publication"]
    assert store.snapshot(db, CONTRACT, ENTRY+.1, terminal=True, known=token)["unchanged"]
    compact = store.snapshot(db, CONTRACT, ENTRY+.1, terminal=True, detail=False, known=token)
    assert "series" not in compact
    assert compact["overlay"] == [tuple(r[k] for k in ("side","price","strike","expiry","oi","exposure","delivery"))
                                  for r in display["series"]]
    assert not store.snapshot(db, CONTRACT, ENTRY+91, terminal=True, known=token).get("unchanged")
    assert store.snapshot(db,CONTRACT,ENTRY+91)["mode"]=="daily"
    assert store.snapshot(store.store_path("d"*64,tmp_path),CONTRACT,ENTRY)["mode"]=="unavailable"
    assert store.snapshot(db,CONTRACT,ENTRY,mode="live")["mode"]=="unavailable"
    quotes,raw=chain([series(vol_as_of=iso(ENTRY),future_as_of=iso(ENTRY))],kind="quotes",published_at=iso(ENTRY))
    store.save(db,quotes,raw,clock=lambda:ENTRY+1)
    assert store.snapshot(db,CONTRACT,ENTRY+2)["mode"]=="live"
    assert store.snapshot(db,CONTRACT,ENTRY+95)["mode"]=="daily"


def test_native_wall_pair_uses_known_revision_same_delivery_and_prior_mark(tmp_path):
    db = store.store_path("e"*64, tmp_path)
    history = store.DailyWalls(db)
    assert history.at(CONTRACT, ENTRY) is None
    # The top put sits outside the ten largest gross strikes above spot.
    calls = [series(strike=26825+5*j, open_interest=1000) for j in range(13)]
    original, raw = chain([*calls, series(right="P", strike=26925, open_interest=10, oi_as_of="")])
    store.save(db, original, raw, clock=lambda: ENTRY-10)
    assert history.at(CONTRACT, ENTRY) is None
    revised, raw = chain([series(), series(right="P", strike=26750)], stage="final")
    store.save(db, revised, raw, clock=lambda: ENTRY+5)
    with store.writer(db) as writer:
        writer.execute("INSERT INTO marks VALUES(?,?,?,?,?,?)", (CONTRACT, ENTRY-20, ENTRY-21, 26812, "x", 1))
        writer.execute("INSERT INTO marks VALUES(?,?,?,?,?,?)", (CONTRACT, ENTRY+10, ENTRY+9, 26811, "x", 2))
    before = history.at(CONTRACT, ENTRY)
    assert before["mark_at"] == ENTRY-20 and before["mark_age"] == 21
    assert before["received"] == ENTRY-10 and before["unknown_oi_age"] == 1
    assert before["walls"][1]["price"] == 26925
    assert before["walls"][1]["exposure"] > 0
    assert history.at(CONTRACT, ENTRY+6)["walls"][1]["price"] == 26750
    assert history.at(CONTRACT, ENTRY) == before  # The cached correction cannot leak backward.
    assert history.at(CONTRACT, ENTRY-11) is None
    assert history.at(CONTRACT, ENTRY+100) is None
    assert history.at("CON.F.US.MNQ.H27", ENTRY) is None
    assert store.DailyWalls(store.store_path("f"*64, tmp_path)).at(CONTRACT, ENTRY) is None
    with store.writer(db) as writer:
        writer.execute("INSERT INTO marks VALUES(?,?,?,?,?,?)", (CONTRACT, ENTRY+11, ENTRY+12, 26811, "x", 3))
    assert history.at(CONTRACT, ENTRY+13) is None


def test_daily_research_exclusions_costs_and_sealed_dates(tmp_path):
    from app.services.imbalance_study import open_store
    from tools import options_study

    owner = "c"*64
    db = store.store_path(owner, tmp_path)
    data, raw = chain([series(), series(right="P", strike=26725)])
    store.save(db, data, raw, clock=lambda: ENTRY-100)
    with store.writer(db) as writer:
        for seq in range(3):
            writer.execute("INSERT INTO marks VALUES(?,?,?,?,?,?)",
                           (CONTRACT, ENTRY+seq*200, ENTRY+seq*200-1, 26800, "y", seq))
    path = tmp_path/"imbalance-study-v1"/owner/"7"/"study.sqlite3"
    path.parent.mkdir(parents=True)
    with closing(open_store(path)) as study, study:
        for idx, sec in enumerate([0, 1, 200, 400, 600], start=1):
            study.execute("INSERT INTO anchors(source,contract,rule,at,side,bid,ask) "
                          "VALUES('Worker',?,'0.1/30',?,-1,26798.75,26799)", (CONTRACT, ENTRY+sec))
            study.execute("INSERT INTO marks VALUES(?,30,26802,26802.25,NULL)", (idx,))
            if sec != 400:
                reason = "quote gap" if sec == 200 else None
                study.execute("INSERT INTO marks VALUES(?,120,26809,26809.25,?)", (idx,reason))
    day = date(2026,12,8)
    result = options_study.native_check(tmp_path,owner,7,day,day,ENTRY+86400)
    assert result["Independent"]["matched"] == 0
    worker = result["Worker"]
    assert worker["matched"] == worker["near_ahead"] == 1
    assert worker["exclusions"] == {"overlap": 1, "missing_outcome": 2, "missing_context_or_book": 1}
    assert worker["coverage_by_distance"]["near"] == {
        "eligible": 3, "scored": 1, "missing_30s": {}, "missing_120s": {"quote gap": 1, "unrecorded": 1}}
    assert worker["skip_near_wall"]["incremental_usd"] == -18.78
    assert worker["skip_incremental_with_slippage_usd"] == -17.78
    assert worker["early_exit_near_wall"]["incremental_usd"] == -14.
    assert worker["wall_reactions"] == {"breakout": 1}
    with pytest.raises(ValueError, match="completed"):
        options_study.native_check(tmp_path,owner,7,day,day,ENTRY)
    with pytest.raises(ValueError, match="sealed"):
        options_study.native_check(tmp_path,owner,7,day,date(2027,1,4),options_study.END-1)
