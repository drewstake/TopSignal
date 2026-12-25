import os
os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from datetime import datetime, timezone
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.main as main
from app.db import Base
from app.models import Account, ProjectXTradeEvent
from app.services import trade_progress_store as store
from app.services.trade_progress import ProgressEngine

OWNER="11111111-1111-1111-1111-111111111111"
OTHER="22222222-2222-2222-2222-222222222222"


@pytest.fixture
def db(monkeypatch,tmp_path):
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR",str(tmp_path))
    monkeypatch.setattr(main,"get_authenticated_user_id",lambda:OWNER)
    engine=create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine,tables=[Account.__table__,ProjectXTradeEvent.__table__])
    with Session(engine) as session:
        session.add_all([Account(user_id=OWNER,provider="projectx",external_id="1",name="Mine"),
                         Account(user_id=OTHER,provider="projectx",external_id="2",name="Theirs")])
        session.add_all([ProjectXTradeEvent(id=1,user_id=OWNER,account_id=1,contract_id="MNQ",side="SELL",size=1,
                            price=101,trade_timestamp=datetime.now(timezone.utc),fees=0,pnl=2,order_id="1"),
                         ProjectXTradeEvent(id=2,user_id=OTHER,account_id=2,contract_id="MNQ",side="SELL",size=1,
                            price=101,trade_timestamp=datetime.now(timezone.utc),fees=0,pnl=2,order_id="2")])
        session.commit()
        yield session
    engine.dispose()


def test_all_routes_require_existing_authentication(monkeypatch):
    monkeypatch.setattr(main,"auth_required",lambda:True)
    client=TestClient(main.app)
    try:
        for path in ("status", "positions/unknown"):
            assert client.get("/api/accounts/1/trade-progress/"+path).status_code==401
        assert client.get("/api/accounts/1/trades/1/progress").status_code==401
        assert client.get("/api/accounts/1/trades/1/execution-path").status_code==401
        assert client.get("/api/accounts/1/terminal-decision?contract_id=CON.F.US.MNQ.H27").status_code==401
        assert client.get("/api/terminal/session-references?contract_id=CON.F.US.MNQ.H27").status_code==401
        assert client.get("/api/terminal/conditions?contract_id=CON.F.US.MNQ.H27").status_code==401
        assert client.get("/api/terminal/calendar").status_code==401
        assert client.put("/api/accounts/1/trade-progress/enrollment?enabled=true").status_code==401
    finally:
        client.close()


@pytest.mark.parametrize("operation", [
    lambda db: main.get_trade_progress_status(2,db),
    lambda db: main.set_trade_progress_enrollment(2,True,db),
    lambda db: main.get_trade_progress(2,2,db),
    lambda db: main.get_execution_path(2,2,db),
    lambda db: main.terminal_decision(2,"CON.F.US.MNQ.H27",main.Response(),db),
    lambda db: main.get_trade_progress_timeline(2,"unknown",0,db),
])
def test_ownership_required_before_local_access(db,operation,monkeypatch):
    monkeypatch.setattr(store,"connect",lambda **kwargs: pytest.fail("local store touched before ownership check"))
    with pytest.raises(HTTPException) as error: operation(db)
    assert error.value.status_code==404


def test_trade_id_cannot_cross_accounts(db):
    with pytest.raises(HTTPException) as error: main.get_trade_progress(1,2,db)
    assert error.value.status_code==404
    result=main.get_trade_progress(1,1,db)
    assert result["matches"]==[] and not result["status"]["enrolled"]


def test_same_external_account_number_does_not_leak_other_owner_position(db):
    recorder=ProgressEngine(OTHER,1,{"MNQ":2})
    recorder.position(dict(id=1,accountId=1,contractId="MNQ",netQty=1,avgPrice=100),store.now())
    identity=recorder.active["MNQ"]["id"]
    recorder.flush()
    with pytest.raises(HTTPException) as error: main.get_trade_progress_timeline(1,identity,0,db)
    assert error.value.status_code==404


def test_enrollment_requires_verified_disk_and_stays_local(db):
    with pytest.raises(HTTPException) as error: main.set_trade_progress_enrollment(1,True,db)
    assert error.value.status_code==409
    report=store.disk_report()
    store.verify_and_register(expected_host=report["host"],expected_root=report["root"],expected_drive=report["drive"])
    status=main.set_trade_progress_enrollment(1,True,db)
    assert status["enrolled"]
    assert status["sample_seconds"]==1
    assert not db.dirty and not db.new
    assert not main.set_trade_progress_enrollment(1,False,db)["enrolled"]


def test_review_links_two_original_fragments_to_verified_broker_interval(db):
    from datetime import timedelta
    t=datetime(2026,12,1,22,35,tzinfo=timezone.utc)
    end=t+timedelta(seconds=30)
    contract='CON.F.US.ENQ.Z26'
    db.add_all([ProjectXTradeEvent(id=51,user_id=OWNER,account_id=1,contract_id=contract,side='SELL',size=2,
        price=100,trade_timestamp=t,fees=1,source_trade_id='open',order_id='entry'),
        ProjectXTradeEvent(id=52,user_id=OWNER,account_id=1,contract_id=contract,side='BUY',size=2,
        price=101,trade_timestamp=end,fees=1,pnl=-40,source_trade_id='close',order_id='exit')])
    db.commit()
    at=t.timestamp()
    early=dict(id='a',identity=None,first_observed=at+.1,opened=at+.1,ended=at+7,quantity=-2,average_entry=100,
               contract=contract,reasons=['lifecycle_identity_uncertain'],best=None,worst=None)
    tracked=dict(early,id='b',identity='provider',first_observed=at+7,opened=at,ended=at+31,reasons=['sampling_gap'])
    with store.connect(write=True) as local:
        for r in (early,tracked):
            local.execute('insert into trade_progress_positions values(?,?,?,?,?,?,?)',
                          (r['id'],OWNER,1,contract,r['opened'],r['ended'],store.encode(r)))
        for position,offset,points in [('a',1,1),('b',8,3),('b',30.5,999)]:
            s=dict(ts=at+offset,mark_timestamp=at+offset,points=points,quantity=2,contract=contract,dollar_issue='unknown_point_value')
            local.execute('insert into trade_progress_samples(position,ts,kind,payload) values(?,?,?,?)',(position,s['ts'],'periodic',store.encode(s)))
    result=main.get_trade_progress(1,52,db)
    assert result['matching']=='broker_linked_fragments'
    assert result['evidence']['missing_live_fill_ids']==['open','close']
    linked=result['linked_timeline']
    assert len(linked['samples'])==2 and linked['position']['best']['unrealized_dollars']==120
    assert linked['position']['ended']==end.timestamp() and linked['coverage']=='partial'


def test_execution_path_exact_delivery_and_recorder_agreement(db, tmp_path):
    from datetime import timedelta
    from app.services.probabilistic_shadow import scope_hash
    from tools.depth_recording import SegmentRecorder

    contract = "CON.F.US.MNQ.H27"
    start = datetime(2026, 12, 23, 15, tzinfo=timezone.utc)
    def at(offset):
        return start + timedelta(seconds=offset)

    with pytest.raises(HTTPException) as missing:
        main.get_execution_path(1, 2, db)
    assert missing.value.status_code == 404
    with store.connect(write=True) as local:
        for key, second, side, px, qty, pnl in [
            (11, 0, "SELL", 100, 2, None), (12, 2, "BUY", 99, 1, 2), (13, 4, "BUY", 98, 1, 4),
        ]:
            db.add(ProjectXTradeEvent(id=key, user_id=OWNER, account_id=1, contract_id=contract,
                side=side, size=qty, price=px, trade_timestamp=at(second), fees=.2*qty,
                raw_payload=dict(accountId=1,contractId=contract,fees=.2*qty,commissions=.1*qty),
                pnl=pnl, source_trade_id=str(key), order_id=str(key)))
            fill = dict(trade_id=str(key), contract=contract, ts=at(second).timestamp(), order_id=key,
                        price=px, quantity=qty, fees=.2*qty, commissions=.1*qty, realized_dollars=pnl)
            local.execute("insert into trade_progress_fills values(?,?,?,?,?,?)",
                          (OWNER, 1, str(key), contract, fill["ts"], store.encode(fill)))
    db.commit()
    recorder = SegmentRecorder(tmp_path / "depth-recordings-v1", scope_hash(OWNER))
    def emit(second, kind, delivery=contract, lag=0, **payload):
        recorder.append(delivery, kind, dict(timestamp=at(second).isoformat(), **payload),
                        received_at=at(second+lag).isoformat())

    emit(-.5, "quote", bestBid=100, bestAsk=100.25)
    emit(-.1, "quote", bestBid=88, bestAsk=89, lag=.2)  # known after entry
    emit(.3, "trade", "CON.F.US.MNQ.M27", price=500, volume=1)
    emit(.5, "trade", price=101, volume=1)
    emit(1, "quote", bestBid=98.75, bestAsk=99)
    emit(1.2, "trade", price=97, volume=2)
    emit(3, "quote", bestBid=97.75, bestAsk=98)
    emit(3.1, "trade", price=99, volume=1)
    emit(4.1, "trade", price=1, volume=1)
    emit(6.1, "quote", bestBid=99, bestAsk=100)
    recorder.close()
    result = main.get_execution_path(1, 13, db)
    assert result["issues"] == [] and result["eligible"]
    assert result["gross"] == 6 and result["net"] == 4.8
    assert result["mae"] == -4 and result["mfe"] == 12 and result["prints"] == 3
    assert result["fills"][0]["spread"] == .25 and result["fills"][0]["location"] == "bid"
    assert result["fills"][2]["location"] == "ask"
    db.get(ProjectXTradeEvent,13).raw_payload = {"fees":.2}
    db.commit()
    assert main.get_execution_path(1,13,db)["net"] is None
    db.get(ProjectXTradeEvent,13).commissions = .1
    db.commit()
    assert not main.get_execution_path(1, 12, db)["eligible"]  # partial cannot take the whole path
    with store.connect(write=True) as local:
        local.execute("update trade_progress_fills set payload=json_set(payload,'$.quantity',7) where trade='11'")
    assert "recorded_fill_conflict" in main.get_execution_path(1, 13, db)["issues"]
    db.get(ProjectXTradeEvent, 13).pnl = 9
    db.commit()
    mismatch = main.get_execution_path(1, 13, db)
    assert "gross_mismatch" in mismatch["issues"] and mismatch["net"] is None
    next(recorder.path.glob("*.gz")).write_bytes(b"bad")
    assert "invalid_recording" in main.get_execution_path(1, 13, db)["issues"]


def test_overlap_is_checked_before_accepting_the_first_complete_capture(tmp_path,monkeypatch):
    from app.services.market_recording import recorded_events
    from app.services.probabilistic_shadow import scope_hash
    from tools.depth_recording import SegmentRecorder
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR",str(tmp_path))
    at = datetime(2026,12,23,15,tzinfo=timezone.utc)
    for _ in range(2):
        run = SegmentRecorder(tmp_path/"depth-recordings-v1",scope_hash(OWNER))
        run.append("CON.F.US.MNQ.H27","trade",dict(price=100,volume=1),received_at=at.isoformat())
        run.close()
    with pytest.raises(ValueError,match="Ambiguous"):
        next(recorded_events(OWNER,at.timestamp()-1,at.timestamp()+1))


def test_print_gap_roll_and_stale_or_post_fill_quotes_cannot_qualify(monkeypatch):
    from app.services import execution_path as path
    contract = "CON.F.US.MNQ.H27"
    def quote(received, provider):
        return received, dict(contract_id=contract, kind="quote", provider_at=provider,
                              payload=dict(bestBid=100, bestAsk=101))
    events = [quote(8, 7.5), quote(10.5, 10), (11, None),
              (11.1, dict(contract_id=contract, kind="gap")),
              (11.5, dict(contract_id=contract, kind="trade", provider_at=11.5,
                          payload=dict(contractId="CON.F.US.MNQ.M27", price=999, volume=1))),
              quote(14, 14)]
    monkeypatch.setattr(path, "recorded_events", lambda *_: events)
    issues = set()
    fills = [dict(ts=10, price=100), dict(ts=12, price=101)]
    assert path._tape(OWNER, contract, fills, issues) == []
    assert {"recording_gap","delivery_mismatch","no_recorded_prints","quote_unavailable"} <= issues
    assert all("spread" not in f for f in fills)


def test_partial_close_equal_to_last_scale_in_is_not_a_round_trip(db):
    from datetime import timedelta
    base = datetime(2026, 12, 23, 16, tzinfo=timezone.utc)
    for i, side in enumerate(["BUY","BUY","SELL"]):
        db.add(ProjectXTradeEvent(id=70+i,user_id=OWNER,account_id=1,contract_id="CON.F.US.MNQ.H27",
            side=side,size=1,price=100+i,trade_timestamp=base+timedelta(seconds=i),fees=.25,commissions=.25,
            pnl=2 if i == 2 else None,source_trade_id=str(i),order_id=str(i)))
    db.commit()
    result = main.get_execution_path(1, 72, db)
    assert result["opened"] == 2 and result["closed"] == 1
    assert not result["eligible"] and result["net"] is None
    assert result["issues"] == ["ambiguous_or_partial_position"]
