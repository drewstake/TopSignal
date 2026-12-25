import asyncio
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.services import blocked_trades, short_signal_research as research
from app.services.market_archive import Archive
from app.services import market_observations
from app.services.projectx_order_book import ProjectXMarketDepthSession, ProjectXOrderBookRegistry
from app.services.short_exit_replay import replay_pair, simulate_pair
from app.services.topbot_evidence import Capture
from app.services.topbot_depth import DepthState, feed
from app.services.topbot_strategy import DEFAULTS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"tools"))
from capture_trade_review import short_signals
from weekly_rebound import recap
from weekly_shorts import markdown

CONTRACT = "CON.F.US.MNQ.Z26"
AT = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)


def emit(tape, seconds, price, *, receipt=None):
    stamp = AT+timedelta(seconds=seconds)
    tape.receive(dict(event="trade", data=dict(timestamp=stamp.isoformat(), price=price)),
                 (stamp if receipt is None else AT+timedelta(seconds=receipt)).timestamp())


def window(recent, *, omit=None):
    tape = research.PrintWindow()
    tape.receive(dict(event="state", data=dict(state="connected")), AT.timestamp()-605)
    for t in range(-602, 1, 2):
        if not (omit and omit[0] <= t < omit[1]):
            emit(tape, t, 26855 if t < -300 else recent if t < 0 else 30000)
    return tape


@pytest.mark.parametrize(("recent", "label"), [(26845.75, "lower"), (26855, "equal"), (26856, "higher")])
def test_ten_completed_trade_minutes_as_of_decision(recent, label):
    tape = window(recent)
    original = tape.as_of(AT)
    assert (original["earlier_high"], original["recent_high"], original["classification"],
            original["difference_points"]) == (26855, recent, label, recent-26855)
    emit(tape, -.5, 27000, receipt=.3)
    assert tape.as_of(AT) == original
    assert tape.as_of(AT+timedelta(seconds=.5))["recent_high"] == 27000


def test_missing_minute_stale_interruption_and_late_arrival_stay_unknown():
    tape = window(26845.75, omit=(-180, -120))
    assert tape.as_of(AT)["classification"] == "unknown"
    emit(tape, -155, 26860, receipt=120)
    assert tape.as_of(AT)["classification"] == "unknown"
    tape = window(26845.75)
    assert tape.as_of(AT+timedelta(seconds=11))["classification"] == "unknown"
    tape.receive(dict(event="trade_gap", data={"dropped": 1}), AT.timestamp()+.1)
    emit(tape, 1, 26844)
    assert tape.as_of(AT+timedelta(seconds=1))["classification"] == "unknown"
    assert tape.as_of(AT)["classification"] == "lower"
    del tape.highs[int(AT.timestamp()//60)-1]
    missing = tape.as_of(AT)
    assert (missing["classification"], missing["coverage_reason"], missing["earlier_high"], missing["recent_high"]) == (
        "unknown", "missing_trade_minute", 26855, None)


class StudyDepth(research.ShortResearchDepthSession):
    def __init__(self, **kwargs):
        super().__init__(now=lambda: AT, **kwargs)

    async def _run_connection_loop(self):
        await asyncio.Event().wait()


def test_final_viewer_pause_does_not_interrupt_the_warm_research_tape(monkeypatch):
    async def scenario():
        tape = window(26845.75)
        monkeypatch.setitem(research.TAPES, ("owner", CONTRACT), tape)
        monkeypatch.setattr(research, "time", lambda: AT.timestamp())
        registry = ProjectXOrderBookRegistry(session_factory=StudyDepth, keep_alive_without_viewers=True)
        try:
            viewer = await registry.subscribe(user_id="owner", client=object(), contract_id=CONTRACT)
            session = viewer.session
            await viewer.close()
            emit(tape, 1, 26844)
            assert tape.as_of(AT+timedelta(seconds=1))["classification"] == "lower"
            monkeypatch.setattr(research, "time", lambda: AT.timestamp()+2)
            session._observe("capture_gap", contract_id=CONTRACT, reason="connection_reset",
                             source_epoch=session._observation_epoch)
            emit(tape, 3, 26844)
            assert tape.as_of(AT+timedelta(seconds=3))["classification"] == "unknown"
        finally:
            await registry.close()
    asyncio.run(scenario())


def test_study_and_chart_share_one_depth_connection_and_private_print_tape(monkeypatch):
    async def scenario():
        monkeypatch.setenv("TOPSIGNAL_BOT_WORKER_ENABLED", "true")
        monkeypatch.setenv("TOPSIGNAL_RAW_MARKET_CAPTURE_ENABLED", "false")
        raw_write = Mock()
        monkeypatch.setattr(market_observations.writer, "enqueue", raw_write)
        receipt = [AT]
        monkeypatch.setattr(research, "time", lambda: receipt[0].timestamp())
        tape, other_tape = research.PrintWindow(), research.PrintWindow()
        monkeypatch.setitem(research.TAPES, ("owner", CONTRACT), tape)
        monkeypatch.setitem(research.TAPES, ("other", CONTRACT), other_tape)
        registry = ProjectXOrderBookRegistry(session_factory=StudyDepth)
        try:
            study = await registry.subscribe(user_id="owner", client=object(), contract_id=CONTRACT)
            chart = await registry.subscribe(user_id="owner", client=object(), contract_id=CONTRACT)
            session = study.session
            assert chart.session is session
            monkeypatch.setenv("TOPSIGNAL_DEPTH_RECORDER_STATUS", "/private/recorder/status.json")
            prices = await research.subscribe_chart(registry, None, user_id="owner", client=object(), contract_id=CONTRACT)
            prints = await research.subscribe_chart(registry, None, user_id="owner", client=object(), contract_id=CONTRACT, trades=True)
            assert prices.session is prints.session is session
            socket = AsyncMock()
            generation = await session._activate_connection(socket)
            await session._subscribe_provider_if_active(CONTRACT)
            await session._subscribe_provider_if_active(CONTRACT)
            sent = [json.loads(call.args[0].rstrip("\x1e")) for call in socket.send.call_args_list]
            assert [m["target"] for m in sent] == ["SubscribeContractMarketDepth", "SubscribeContractTrades"]
            assert all(m["arguments"] == [CONTRACT] for m in sent)
            for t in range(-602, 1, 2):
                receipt[0] = AT+timedelta(seconds=t)
                trade = dict(price=26855 if t < -300 else 26845.75, volume=2, timestamp=receipt[0].isoformat())
                await session.process_signalr_frame(dict(type=1, target="GatewayTrade", arguments=[CONTRACT, trade]),
                                                    connection_generation=generation)
            assert tape.as_of(AT)["difference_points"] == -9.25 and not other_tape.highs
            assert chart.queue.empty() and study.queue.empty()
            assert prices.queue.get_nowait()["event"] == "price"
            assert prints.queue.get_nowait()["event"] == "trade"
            assert session.last_price_event(CONTRACT)["data"]["price"] == 26845.75
            # A retired connection's rejection cannot damage the current tape.
            rejection = dict(type=3, invocationId=sent[1]["invocationId"], error="rejected")
            await session.process_signalr_frame(rejection, connection_generation=generation-1)
            assert tape.as_of(AT)["classification"] == "lower"
            await session.process_signalr_frame(rejection, connection_generation=generation)
            assert tape.as_of(AT)["classification"] == "unknown"
            assert session.last_price_event(CONTRACT) is None
            await prices.close()
            await prints.close()
            raw_write.assert_not_called()
            assert not ProjectXMarketDepthSession(client=object())._observes_trades(CONTRACT)
        finally:
            await registry.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("depth_first", [True, False])
def test_mes_prices_and_prints_share_depth_without_joining_mnq_research(monkeypatch, depth_first):
    mes = "CON.F.US.MES.H27"
    monkeypatch.setenv("TOPSIGNAL_DEPTH_RECORDER_STATUS", "/private/recorder/status.json")
    monkeypatch.setenv("TOPSIGNAL_RAW_MARKET_CAPTURE_ENABLED", "false")
    monkeypatch.setenv("TOPSIGNAL_BOT_WORKER_ENABLED", "true")
    monkeypatch.setattr(research, "TAPES", {("owner", CONTRACT): research.PrintWindow()})
    raw_write = Mock()
    monkeypatch.setattr(market_observations.writer, "enqueue", raw_write)

    async def scenario():
        registry = ProjectXOrderBookRegistry(session_factory=StudyDepth, keep_alive_without_viewers=True)
        args = dict(user_id="owner", client=object(), contract_id=mes)
        try:
            mnq = await research.subscribe_chart(registry, None, **dict(args, contract_id=CONTRACT))
            session = mnq.session
            socket = AsyncMock()
            generation = await session._activate_connection(socket)
            await session._sync_provider_subscriptions(websocket=socket, connection_generation=generation)
            if depth_first:
                book = await registry.subscribe(**args)
            prices = await research.subscribe_chart(registry, None, **args)
            prints = await research.subscribe_chart(registry, None, **args, trades=True)
            if not depth_first:
                book = await registry.subscribe(**args)
            assert book.session is prices.session is prints.session is session
            sent = [json.loads(call.args[0].rstrip("\x1e")) for call in socket.send.call_args_list]
            assert [(m["target"], m["arguments"]) for m in sent] == [
                (target, [contract]) for contract in (CONTRACT, mes)
                for target in ("SubscribeContractMarketDepth", "SubscribeContractTrades")]

            def trade(price):
                data = dict(price=price, volume=2, timestamp=AT.isoformat())
                return dict(type=1, target="GatewayTrade", arguments=[mes, data])

            await session.process_signalr_frame(trade(7400), connection_generation=generation-1)
            assert prices.queue.empty() and prints.queue.empty()
            await session.process_signalr_frame(trade(7400.25), connection_generation=generation)
            assert prices.queue.get_nowait()["data"] == dict(contract_id=mes, price=7400.25,
                                                            symbol=None, timestamp=AT.isoformat())
            assert prints.queue.get_nowait()["data"]["price"] == 7400.25
            assert book.queue.empty() and mnq.queue.empty()
            assert list(research.TAPES) == [("owner", CONTRACT)]
            assert research.TAPES[("owner", CONTRACT)].last_received is None

            await prints.close()
            await prices.close()
            await session.process_signalr_frame(trade(7400.5), connection_generation=generation)
            again = await research.subscribe_chart(registry, None, **args)
            assert again.session.last_price_event(mes)["data"]["price"] == 7400.5
            assert socket.send.await_count == 4
            await session._clear_books_for_reconnect()
            assert session.last_price_event(mes) is None
            raw_write.assert_not_called()
        finally:
            await registry.close()
    asyncio.run(scenario())


def test_mes_rejection_marks_only_trade_viewers_unavailable_until_recovery(monkeypatch):
    monkeypatch.setenv("TOPSIGNAL_DEPTH_RECORDER_STATUS", "/private/recorder/status.json")
    monkeypatch.setenv("TOPSIGNAL_RAW_MARKET_CAPTURE_ENABLED", "false")
    mes = "CON.F.US.MES.H27"

    async def scenario():
        registry = ProjectXOrderBookRegistry(session_factory=StudyDepth, keep_alive_without_viewers=True)
        args = dict(user_id="owner", client=object(), contract_id=mes)
        try:
            book = await registry.subscribe(**args)
            session = book.session
            socket = AsyncMock()
            generation = await session._activate_connection(socket)
            await session._subscribe_provider_if_active(mes)
            await session._broadcast_state("connected")
            prices = await research.subscribe_chart(registry, None, **args)
            assert prices.initial_events[0]["data"]["state"] == "connected"
            sent = [json.loads(call.args[0].rstrip("\x1e")) for call in socket.send.call_args_list]
            rejected = dict(type=3, invocationId=sent[1]["invocationId"], error="rejected")
            await session.process_signalr_frame(rejected, connection_generation=generation)
            assert prices.queue.get_nowait()["data"]["state"] == "unavailable"
            # A later depth acknowledgment is valid for the book alone.
            await session.process_signalr_frame(dict(type=3, invocationId=sent[0]["invocationId"], result=0),
                                                connection_generation=generation)
            assert prices.queue.get_nowait()["data"]["state"] == "unavailable"
            assert session.feed_status(mes)["state"] == "unavailable"
            assert book.queue.get_nowait()["data"]["state"] == "connected"
            assert book.queue.get_nowait()["data"]["state"] == "connected"
            late = await research.subscribe_chart(registry, None, trades=True, **args)
            assert late.initial_events[0]["data"]["state"] == "unavailable"

            trade = dict(price=7400.25, volume=1, timestamp=AT.isoformat())
            await session.process_signalr_frame(dict(type=1, target="GatewayTrade", arguments=[mes, trade]),
                                                connection_generation=generation)
            assert prices.queue.get_nowait()["data"]["state"] == "connected"
            assert prices.queue.get_nowait()["data"]["price"] == trade["price"]
            assert session.feed_status(mes)["state"] == "connected"
            assert late.queue.get_nowait()["data"]["state"] == "connected"
            assert late.queue.get_nowait()["event"] == "trade"
            await session.process_signalr_frame(rejected, connection_generation=generation)
            assert session.last_price_event(mes) is None
            new_generation = await session._activate_connection(AsyncMock())
            assert new_generation != generation
            await session._broadcast_state("connected")
            assert session.feed_status(mes)["state"] == "connected"
        finally:
            await registry.close()
    asyncio.run(scenario())


def test_mes_routing_is_scoped_to_recording_host_and_exact_delivery(monkeypatch):
    async def scenario():
        prices = SimpleNamespace(subscribe=AsyncMock())
        args = dict(user_id="owner", client=object(), contract_id="CON.F.US.MES.H27")
        monkeypatch.delenv("TOPSIGNAL_DEPTH_RECORDER_STATUS", raising=False)
        await research.subscribe_chart(None, prices, **args)
        prices.subscribe.assert_awaited_once_with(**args)
        assert not StudyDepth(client=object())._observes_trades(args["contract_id"])
        monkeypatch.setenv("TOPSIGNAL_DEPTH_RECORDER_STATUS", "/private/recorder/status.json")
        for contract in ("CON.F.US.ES.H27", "CON.F.US.MES.H27.extra", "CON.F.US.MES"):
            args["contract_id"] = contract
            await research.subscribe_chart(None, prices, **args)
            prices.subscribe.assert_awaited_with(**args)
            assert not StudyDepth(client=object())._observes_trades(contract)
    monkeypatch.setenv("TOPSIGNAL_RAW_MARKET_CAPTURE_ENABLED", "false")
    asyncio.run(scenario())


def config():
    return SimpleNamespace(user_id="owner", account_id=1, id=40, contract_id=CONTRACT, execution_mode="live",
        strategy_params=dict(DEFAULTS, exit_mode="fixed", take_profit_points=37.5),
        max_daily_loss=500, max_contracts=2, max_trades_per_day=10, cooldown_seconds=5,
        trading_start_time="00:00", trading_end_time="14:30", allowed_contracts=[CONTRACT],
        max_open_position=2, order_size=1, max_data_staleness_seconds=10)


def test_committed_and_latched_receipts_deduplicate_with_first_unknown(tmp_path, monkeypatch):
    c = config()
    episode = (AT-timedelta(seconds=30)).isoformat()
    ev = dict(capture_id="a"*32, event_index=10, received_at=AT.isoformat())
    depth = dict(checked_at=AT.isoformat(), episode_at=episode, evidence=ev)
    check = dict(depth, ready=True, failed_checks=[], signal_episode_at=episode, bid=26828.5, ask=26828.75)
    decision = SimpleNamespace(id=42, action="SELL", raw_payload=dict(depth_entry=depth, depth_recheck=check,
        entry_checks={"phase":"broker"}, exit_mode="fixed", signal_category="entry",
        strategy_revision="dom_contrarian_v1", effective_order_size=1))
    receipt = research.signal_receipt(c, decision, skip_reason="daily_loss_limit_reached")
    prepared = dict(decision_id=42, account=1, config=40, at=AT.isoformat(), candles=[], forecast={},
                    contract=CONTRACT, short_signal=receipt)
    archive = Archive(c.user_id, tmp_path)
    archive.decision(prepared)
    later = AT+timedelta(seconds=1)
    assert not short_signals(tmp_path, c.user_id, later.isoformat())
    archive.decision(prepared, confirmed_at=AT.isoformat())
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(blocked_trades, "FREE_FLOOR", 0)
    monkeypatch.setitem(research.TAPES, (c.user_id, CONTRACT), window(26845.75))
    depth["checked_at"] = later.isoformat()
    block = SimpleNamespace(code="daily_loss_limit_reached", message="Daily loss limit")
    transient = blocked_trades.candidate(c, decision, [block], run_id=1)
    blocked_trades.enqueue(transient)
    blocked_trades.enqueue(transient)
    recorded = short_signals(tmp_path, c.user_id, later.isoformat())
    assert [r["classification"] for r in recorded] == ["unknown", "lower"]
    assert len({r["version"] for r in recorded}) == 1
    data = dict(accounts=[dict(user_id="owner", external_id="1", provider_simulated=True)],
                bot_order_attempts=[], projectx_trade_events=[], mnq_short_signals=recorded)
    study = recap(data, [], None, "owner", 1, 40, AT.timestamp(), later.timestamp(),
                  short_study=dict(cache=tmp_path, saved={}, manual=[]))["short_research"]
    s, = study["signals"]
    assert (s["at"], s["disposition"], s["classification"], s["skip_reasons"], s["blocked_ids"]) == (
        AT.isoformat(), "skipped", "unknown", [block.code], [1])
    assert study["by_version"][0]["signals"][-1]["coverage_unknown"] == 1
    assert not short_signals(tmp_path, "other-owner", later.isoformat())


def entry():
    return dict(entry_at=AT.isoformat(), entry_id=11, entry_price=26828.5, initial_stop_points=25,
                take_profit_points=37.5, quantity=2, strategy_version_id="saved", contract_id=CONTRACT)


def paper(quotes):
    return simulate_pair(entry(), ((AT+timedelta(seconds=s), ask, size, sweep) for s, ask, size, sweep in quotes))


def market_quote(at, seq, ask, bid_size=2):
    return dict(event="snapshot", data=dict(contract_id=CONTRACT, timestamp=at.isoformat(), sequence=seq,
        bids=[dict(price=ask-.25, size=bid_size)], asks=[dict(price=ask, size=2)]))


def test_worker_qualification_without_an_attempt_is_frozen_and_exported(tmp_path, monkeypatch):
    cap = Capture("owner", CONTRACT, root=tmp_path/"topbot-worker-evidence-v1", free_floor=0)
    state = DepthState(CONTRACT)
    state.capture = cap
    key = ("owner", CONTRACT)
    monkeypatch.setitem(feed.streams, key, {"state":state})
    monkeypatch.setitem(research.TAPES, key, window(26845.75))
    monkeypatch.setitem(research.QUALIFICATION_SETTINGS, key, [
        (1, 40, DEFAULTS, ("00:00", "14:30"), "version-v", AT.timestamp()-1)])
    try:
        for seq in range(32):
            now = AT+timedelta(seconds=seq-30)
            state.apply(market_quote(now, seq+1, 26828.5, bid_size=18), now)
    finally:
        cap.close()
    through = max(datetime.now(UTC), AT+timedelta(seconds=5)).isoformat()
    row, = short_signals(tmp_path, "owner", through)
    assert (row["at"], row["episode"], row["origin"], row["capture"], row["classification"]) == (
        AT.isoformat(), (AT-timedelta(seconds=30)).isoformat(), "worker_qualification", cap.capture_id, "lower")
    assert research.print_health("owner", AT)[CONTRACT]["coverage"] == "complete"
    assert research.print_health("someone else", AT) == {}


def test_weekly_reconciles_verified_broker_short_against_both_paper_legs(tmp_path):
    cap = Capture("owner", CONTRACT, root=tmp_path/"topbot-worker-evidence-v1", free_floor=0)
    try:
        for seq, (seconds, ask) in enumerate([(-.1, 26828.5), (.5, 26803.5), (1, 26828.5),
                                              (1.3, 26830.5), (2.5, 26790.75)], start=1):
            now = AT+timedelta(seconds=seconds)
            cap.append(market_quote(now, seq, ask), now, [])
    finally:
        cap.close()
    episode = (AT-timedelta(seconds=30)).isoformat()
    signal = dict(episode_at=episode, checked_at=AT.isoformat(), evidence={"capture_id":cap.capture_id})
    plan = dict(exit_mode="fixed", initial_stop_points=25, take_profit_points=37.5)
    request = dict(strategySnapshot=dict(strategy_version_id="saved", rules=dict(entry=DEFAULTS, exit=plan)),
                   entryEvidence={"signal":signal}, timeExit=dict(runner=dict(plan, entry_order_id="101",
                   entry_fill_id="1", exit_order_id="102", exit_fill_id="2", target_order_id="102")))
    attempt = dict(id=11, user_id="owner", account_id=1, bot_config_id=40, created_at=AT.isoformat(),
                   side="SELL", contract_id=CONTRACT, status="submitted", provider_order_id="101", raw_request=request)
    close = (AT+timedelta(seconds=3)).isoformat()
    legs = [dict(id=i, source_trade_id=str(i), user_id="owner", account_id=1, contract_id=CONTRACT,
            order_id=str(i+100), size=2, fees=1.22, commissions=0, side=side, price=price, pnl=pnl, trade_timestamp=t)
            for i, side, price, pnl, t in [(1, "SELL", 26828.5, None, AT.isoformat()), (2, "BUY", 26790.75, 151, close)]]
    receipt = dict(window(26845.75).as_of(AT), at=AT.isoformat(), account=1, config=40, episode=episode,
                   capture=cap.capture_id, contract=CONTRACT, version="saved", origin="worker_decision", decision_id=8)
    data = dict(accounts=[dict(user_id="owner", external_id="1", provider_simulated=True)], bot_order_attempts=[attempt],
                projectx_trade_events=legs, mnq_short_signals=[receipt, receipt])
    study = recap(data, [], None, "owner", 1, 40, AT.timestamp()-1, AT.timestamp()+5,
                  short_study=dict(cache=tmp_path, saved={}, manual=[]))["short_research"]
    summary, = study["by_version"]
    assert (summary["signals"][0]["signals"], summary["signals"][0]["fills"], summary["paired"],
            summary["net_difference"], summary["winners_cut_short"], summary["discrepancies"]) == (1, 1, 1, -159, 1, 1)
    t, = study["trades"]
    assert t["actual"]["net"] == 148.56 and t["simulated"]["baseline"]["net"] == 147.56
    assert t["reconciliation"]["baseline_minus_actual_net"] == -1
    assert t["reconciliation"]["differences"] == ["price", "net", "time"]
    assert not study["manual"]


def test_ask_sweep_activation_latency_slippage_and_full_quantity():
    # The best ask first reaches +25 for only one of two contracts.
    result = paper([(0, 26828.5, 2, 26828.5), (.5, 26803.5, 1, 26803.625), (1, 26803.5, 2, 26803.5),
                    (1.1, 26829, 2, 26829), (1.3, 26828.5, 2, 26828.5), (1.6, 26830.5, 2, 26830.5),
                    (2, 26791, 2, 26791), (2.5, 26790.75, 2, 26790.75)])
    assert result["activation_at"] == (AT+timedelta(seconds=1)).isoformat()
    assert result["stop_effective_at"] == (AT+timedelta(seconds=1.25)).isoformat()
    assert result["baseline"]["price"] == 26791 and result["baseline"]["net"] == 147.56
    assert result["breakeven"]["price"] == 26830.75 and result["breakeven"]["net"] == -11.44
    assert result["net_difference"] == -159

    stopped = paper([(0, 26828.5, 2, 26828.5), (.5, 26803.5, 2, 26803.5),
                     (1, 26828.5, 2, 26828.5), (1.3, 26828.5, 2, 26828.5),
                     (2, 26853.5, 2, 26853.5), (2.3, 26854, 2, 26854)])
    assert stopped["breakeven"]["net"] == -3.44
    assert stopped["baseline"]["net"] == -105.44 and stopped["net_difference"] == 102


def test_verified_worker_gap_with_opposite_barriers_is_unresolved(tmp_path):
    cap = Capture("owner", CONTRACT, root=tmp_path, free_floor=0)
    def quote(seconds, seq, ask):
        at = AT+timedelta(seconds=seconds)
        cap.append(dict(event="snapshot", data=dict(contract_id=CONTRACT, timestamp=at.isoformat(),
            sequence=seq, bids=[dict(price=ask-.25, size=2)], asks=[dict(price=ask, size=2)])), at, [])
    try:
        quote(-.1, 1, 26828.5)
        quote(.5, 2, 26803.5)
        # A fresh full snapshot cannot tell whether the missing stop or target came first.
        quote(.8, 4, 26790.75)
        quote(1, 5, 26854)
    finally:
        cap.close()
    result = replay_pair(cap.path, cap.capture_id, "owner", entry())
    assert result["status"] == "unresolved" and result["net_difference"] is None
    assert result["reason"] == "interrupted_quote_sequence"


def test_december_six_manual_print_path_never_enters_bot_totals(tmp_path):
    opened = "2026-12-06T22:51:28.154518-05:00"
    closed = "2026-12-06T23:24:00-05:00"
    def leg(id_, side, price, at, pnl):
        return dict(id=id_, source_trade_id=str(id_), order_id=str(id_+100), side=side, user_id="owner", account_id=1,
                    contract_id=CONTRACT, trade_timestamp=at, price=price, size=5, pnl=pnl, fees=3.05, commissions=0)
    data = dict(accounts=[dict(user_id="owner", external_id="1", provider_simulated=True)], bot_order_attempts=[],
                projectx_trade_events=[leg(1, "SELL", 26828.5, opened, None), leg(2, "BUY", 26746.25, closed, 822.5)])
    study = recap(data, [], None, "owner", 1, 40, AT.timestamp()-86400, AT.timestamp(),
                  short_study=dict(cache=tmp_path, saved={}, manual=[dict(account=1, contract=CONTRACT,
                                                                         fill_ids=["1", "2"])]))["short_research"]
    assert not study["by_version"] and not study["trades"] and not study["signals"]
    m, = study["manual"]
    assert m["attribution"] == "manual" and m["actual_net"] == 816.4
    rendered = markdown(dict(short_research=study, week_ending="2026-12-11", through=AT.isoformat(), account=1, config=40))
    assert "Dec 06, 22:51:28 EST" in rendered
    assert window(26845.75).as_of(AT)["difference_points"] == -9.25
    # These are traded prices. They do not establish an executable paper fill.
    path = [26828.5, 26803.5, 26828.5, 26790.75]
    assert path[0]-path[1] == 25 and path[2] == path[0] and path[3] < path[0]-37.5
