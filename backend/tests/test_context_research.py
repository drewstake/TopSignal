from contextlib import closing
from datetime import datetime, timedelta
import json
import sqlite3
import zlib

import pytest

from app.services.context_research import evaluate
from app.services.trading_day import TRADING_TZ
from tools import context_report as cli

DAY = datetime(2026, 12, 22, 19, tzinfo=TRADING_TZ)
NOW = DAY.timestamp()
CONTRACT = "CON.F.US.MNQ.H27"


def frame(i, base=NOW, *, kind="break", event_at=None, held=1):
    provider = i-i % 5
    mid = {0: 100, 5: 102, 10: 101, 15: 97}.get(provider, 105 if i < 65 else 106)
    book = dict(at=base+provider, price=mid, bid=mid-.25, ask=mid+.25, contract=CONTRACT)
    event = dict(kind=kind, at=base+(event_at or 0), level=99, side="high", extreme=100,
                 held=held, observed=8, divergent=held > 4, qqq_held=False)
    p = dict(at=base+i, session="evening", up=7, down=0, covered=8, momentum=2,
             mnq_momentum=1, qqq=dict(volume_ratio=2.3, buy=100, sell=40), event=event)
    options = dict(comparison=dict(spx="confirms", spy="diverges"),
                   SPX=dict(status="live", spot_source="parity", quoted=base+i, expires=base+i+10),
                   SPY=dict(status="stale"),
                   NDX=dict(status="live", quoted=base+i, expires=base+i+10, basis_expires=base+i+3,
                            basis=1, overlap_sources=["QQQ"],
                            walls=[dict(side="C", price=100, overlap=["QQQ"]), dict(side="P", price=94)]),
                   QQQ=dict(flow=dict(at=base-15, large=2)), VIX=dict(flow=dict(at=base-61, large=2)))
    return dict(at=base+i, availability=dict(calculated=base+i, committed=base+i, published=base+i),
                contract=CONTRACT, future=book, participation=p, options=options)


def test_event_flags_frozen_fill_on_next_distinct_quote_and_costs():
    rows = [frame(i, held=8 if i else 1) for i in range(66)]
    result = evaluate(rows, NOW-1)
    assert result["excluded"] == {"incomplete": 0}
    group, = result["groups"]
    assert group["split"] == "out_of_sample" and group["session"] == "evening"
    assert group["all"] == dict(n=1, expectancy_usd=4.78, mean_mae_points=5.5, mean_mfe_points=3.5,
                               reversal_rate=0, continuation_rate=1, profit_factor=None,
                               win_rate=1, reclaimed_30s_rate=1)
    tests = group["tests"]
    for name in ("stocks_qqq_spx", "qqq_large_print", "spx_parity", "ndx_overlap", "qqq_pressure"):
        assert tests[name]["yes"]["n"] == 1
    for name in ("spy_support", "spx_cash", "vix_large_print"):
        assert tests[name]["unknown"] == 1
    assert tests["stocks_held"]["no"]["n"] == 1


def test_break_and_reclaim_independent_and_same_kind_overlap_purged():
    rows = [frame(i) if i < 10 else frame(i, event_at=10) if i < 15 else
            frame(i, kind="reclaim", event_at=15) for i in range(81)]
    result = evaluate(rows, NOW+1000)
    assert result["excluded"]["overlap"] == 1
    first, second = result["groups"]
    assert first["all"]["n"] == second["all"]["n"] == 1
    assert second["kind"] == "reclaim" and second["all"]["sweep_success_rate"] == 0
    assert second["all"]["expectancy_usd"] == -5.22
    assert second["all"]["profit_factor"] == 0


def test_expired_or_partial_options_never_count_as_unconfirmed_levels():
    rows = [frame(i) for i in range(66)]
    options = rows[0]["options"]
    options["SPX"]["expires"] = NOW
    options["NDX"]["overlap_sources"] = []
    tests = evaluate(rows, NOW)["groups"][0]["tests"]
    assert tests["spx_support"]["unknown"] == 1
    assert tests["ndx_wall"]["yes"]["n"] == 1
    assert tests["ndx_overlap"]["unknown"] == 1
    options["NDX"]["basis_expires"] = NOW
    assert evaluate(rows, NOW)["groups"][0]["tests"]["ndx_wall"]["unknown"] == 1
    options["NDX"]["basis_expires"] = NOW+3
    options["NDX"]["walls"].pop()
    assert evaluate(rows, NOW)["groups"][0]["tests"]["ndx_wall"]["unknown"] == 1


@pytest.mark.parametrize("error", ["stale", "clock", "split", "contract", "gap", "missing", "crossed"])
def test_purge_discontinuities_and_missing_data(error):
    rows = [frame(i) for i in range(66)]
    changed = rows[15]["future"]
    if error == "gap":
        del rows[15:27]
    elif error == "stale":
        changed["at"] = NOW
    elif error == "clock":
        changed["at"] = NOW+16
    elif error == "contract":
        changed["contract"] = rows[15]["contract"] = "CON.F.US.MNQ.M27"
    elif error == "missing":
        changed["ask"] = None
    elif error == "crossed":
        changed["ask"], changed["bid"] = changed["bid"], changed["ask"]
    result = evaluate(rows, NOW+15 if error == "split" else NOW)
    assert not result["groups"] and sum(result["excluded"].values()) == 1
    with pytest.raises(ValueError):
        evaluate([rows[1], rows[0]], NOW)


def test_cli_owner_scoped_read_only_review_and_chronological_holdout(tmp_path):
    owner = "a"*64
    folder = tmp_path/"webull-context-v1"/owner
    folder.mkdir(parents=True)
    receipt = tmp_path/"depth-recordings-v1"/"recording-health.json"
    receipt.parent.mkdir()
    receipt.write_text(json.dumps(dict(owner_hash=owner)))
    file = folder/"context.sqlite3"
    with closing(sqlite3.connect(file)) as db, db:
        db.execute("CREATE TABLE frames(at REAL PRIMARY KEY,payload BLOB NOT NULL)")
        db.executemany("INSERT INTO frames VALUES(?,?)", (
            (base+i, zlib.compress(json.dumps(frame(i, base)).encode()))
            for base in (NOW, NOW+86400) for i in range(66)
        ))
    day, tomorrow = DAY.date(), DAY.date()+timedelta(days=1)
    assert cli.report(tmp_path, day, tomorrow, tomorrow)["excluded"]["availability"] == 2
    with closing(sqlite3.connect(file)) as db, db:
        db.execute("CREATE TABLE availability_v2(at REAL PRIMARY KEY,calculated,committed,published)")
        db.execute("INSERT INTO availability_v2 SELECT at,at,at+.1,at+.2 FROM frames")
    before = file.read_bytes()
    result = cli.report(tmp_path, day, tomorrow, tomorrow)
    assert result["frames"] == 132
    assert [g["split"] for g in result["groups"]] == ["development", "out_of_sample"]
    event, = cli.events(tmp_path, day)
    assert event["timestamp"] == DAY.isoformat()
    rows = list(cli.review(tmp_path, DAY+timedelta(seconds=30)))
    assert rows[0]["seconds_from_event"] == -30 and rows[-1]["seconds_from_event"] == 35
    assert rows[30]["options"]["SPX"]["spot_source"] == "parity"
    assert file.read_bytes() == before
    with pytest.raises(ValueError):
        cli.report(tmp_path, day, day, tomorrow)
    with pytest.raises(ValueError):
        list(cli.review(tmp_path, DAY.replace(tzinfo=None)))
    receipt.write_text(json.dumps(dict(owner_hash="../invalid")))
    with pytest.raises(ValueError):
        list(cli.events(tmp_path, day))


@pytest.mark.parametrize("field", ["committed", "delivered"])
def test_delayed_consumer_cannot_fill_at_earlier_book(field):
    rows = [frame(i) for i in range(66)]
    clock = rows[0]["availability"]
    clock.update({field: NOW+4.5})
    if field == "committed":
        clock["published"] = NOW+4.6
    assert evaluate(rows, NOW-1)["excluded"]["incomplete"] == 1
    assert evaluate(rows, NOW+2)["excluded"]["boundary"] == 1
    clock["published"] = NOW-1
    assert evaluate(rows, NOW-1)["excluded"]["availability"] == 1
