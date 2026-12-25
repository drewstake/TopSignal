from datetime import date, datetime, timedelta, timezone
import pytest
from app.services import location_study as study

DAY = date(2026,12,21)
CONTRACT = "CON.F.US.MNQ.H27"
START = datetime(2026,12,21,14,30,tzinfo=timezone.utc).timestamp()


def sample():
    quotes = [dict(at=START+i+.5,bid=99.75,ask=100,bid_size=10,ask_size=10,depth=200,spread=1)
              for i in range(1800)]
    trades = [dict(at=START+t,sign=s,price=p,size=v) for t,s,p,v in [
        (1,-1,98,5),(5,1,100,10),(301,1,100,4),(302,1,100.25,8),(303,-1,99.75,1),
        (318,1,100,5)]]
    quotes[301]["ask_size"] = 3
    for i in range(376,400):
        quotes[i].update(bid=98.75,ask=99)
    return quotes,trades


def test_frozen_level_pressure_replenishment_and_delayed_marketable_outcomes():
    quotes,trades = sample()
    events = study.opportunities(DAY,CONTRACT,quotes,trades)
    assert len(events) == 1
    event = events[0]
    assert event["name"] == "Opening high" and event["price"] == 100
    assert event["inferred_delta"] == 11 and event["response_ticks"] == 0
    assert event["beyond_volume"] == 8 and event["excursion_ticks"] == 1
    assert all(event[k] for k in study.GROUPS)
    assert event["estimated_cancellations"] == 3
    # Sell 99.75, buy 99.00. Two dollars per point before round-trip costs.
    assert event["net"] == -.72 and event["stress"] == -1.72
    # The first eligible recorded quote wins even when the second closes higher.
    fine = [*quotes[:316],dict(quotes[316],at=START+316.1,bid=99.5),*quotes[316:]]
    assert study.opportunities(DAY,CONTRACT,quotes,trades,executions=fine)[0]["net"] == -1.22
    # A new best at another price cannot restore queue size at the old price.
    quotes[302]["ask"] = 100.25
    assert not study.opportunities(DAY,CONTRACT,quotes,trades)[0]["replenishment"]
    with pytest.raises(ValueError,match="incomplete_quotes"):
        study.opportunities(DAY,CONTRACT,quotes[1:],trades)


def test_matched_controls_precede_validation_and_are_never_reused_or_crossed():
    event = study.opportunities(DAY,CONTRACT,*sample())[0]
    control = dict(event,low_response=False,failed_auction=False,replenishment=False,net=-2,stress=-3)
    future = dict(event,day="2026-12-28",week="2026-12-28",at=START+7*86400)
    events = [event,control,dict(control,contract="CON.F.US.MNQ.M27"),
              dict(control,match=(1,2)),future,dict(future,at=future["at"]+180)]
    for report in study.walk_forward(events,["2026-12-21","2026-12-28"]).values():
        assert [f["matched"] for f in report["folds"]] == [0,1]
        assert report["unmatched"] == 2
        assert report["baseline"]["mean_difference_usd"] is None


def test_intervals_use_signal_sessions_and_require_twenty():
    pairs = [(dict(day=str(i),net=2),dict(net=1)) for i in range(20)]
    assert study._summary(pairs[:-1],"net")["interval_95_usd"] is None
    result = study._summary(pairs+[pairs[0]]*10,"net")
    assert result["interval_95_usd"] == [1,1] and result["sessions"] == 20
    assert result["effective_sessions"] < 10


def test_reserved_or_incomplete_weeks_rejected_before_read(monkeypatch):
    monkeypatch.setattr(study,"read_session",lambda *args:pytest.fail("opened recordings"))
    with pytest.raises(ValueError,match="Sealed"):
        study.study("a",CONTRACT,date(2027,1,4),date(2027,1,8),now=datetime(2027,3,1,tzinfo=timezone.utc))
    with pytest.raises(ValueError,match="completed"):
        study.study("a",CONTRACT,DAY,DAY+timedelta(days=4),now=datetime(2026,12,24,tzinfo=timezone.utc))


def test_missing_raw_capture_and_unclassified_trades_excluded(monkeypatch):
    quotes,_ = sample()
    for i,q in enumerate(quotes):
        q.update(capture="c",index=i+1)
    monkeypatch.setattr(study,"observed_window",lambda *args,**kwargs:(quotes,None))
    monkeypatch.setattr(study,"recorded_events",lambda *args,**kwargs:[])
    with pytest.raises(ValueError,match="missing_trade_capture"):
        study.read_session("a",DAY,CONTRACT)
    raw = dict(index=1,contract_id=CONTRACT,capture_id="c",kind="trade",provider_at=START,
               payload=dict(price=100,volume=1,type=9))
    monkeypatch.setattr(study,"recorded_events",lambda *args,**kwargs:[(START,raw)])
    with pytest.raises(ValueError,match="unclassified_trade"):
        study.read_session("a",DAY,CONTRACT)


def test_walk_forward_receipts_across_ten_generated_weeks(monkeypatch):
    first = date(2026,9,28)
    def session(owner,day,contract):
        quotes,trades = sample()
        offset = datetime.combine(day,study.time(9,30),study.TRADING_TZ).timestamp()-START
        for row in quotes+trades:
            row["at"] += offset
        if day < first+timedelta(weeks=5):
            # Same initial quote, session band, level and volume. No drop,
            # no trade through the level, no directional pressure.
            quotes[301]["ask_size"] = 10
            trades[3].update(price=100,sign=-1)
            for q in quotes[376:400]:
                q.update(bid=99.75,ask=100)
        return study.opportunities(day,contract,quotes,trades),"fixture"
    monkeypatch.setattr(study,"read_session",session)
    report = study.study("a",CONTRACT,first,first+timedelta(days=67),now=datetime(2026,12,23,tzinfo=timezone.utc))
    for comparison in report["comparisons"].values():
        assert len(comparison["folds"]) == 10
        assert all(f["matched"] == 0 for f in comparison["folds"][:5])
        assert comparison["baseline"]["sessions"] >= 20
        assert comparison["baseline"]["mean_difference_usd"] == 2
        assert comparison["stress"]["interval_95_usd"] == [2,2]
