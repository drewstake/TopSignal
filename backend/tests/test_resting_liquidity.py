import asyncio
from datetime import UTC, datetime, timedelta
import json
from random import Random
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import main
from app.services import terminal_depth
from app.services.probabilistic_shadow import scope_hash
from app.services.projectx_order_book import ProjectXOrderBookRegistry
from app.services.resting_liquidity import Changes, Profile, micros, SIDE_LIMIT

AT = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
MNQ = "CON.F.US.MNQ.H27"
MES = "CON.F.US.MES.H27"
NEXT = "CON.F.US.MNQ.M27"


def observe(p, side, price, size=1, seconds=0):
    at = AT + timedelta(seconds=seconds)
    p.apply(side, price, size, at, at)


@pytest.mark.parametrize("side,sign", [("bid", -1), ("ask", 1)])
@pytest.mark.parametrize("zero_first", [True, False])
def test_moving_edge_zero_is_not_a_cancellation_and_reentry_is_authoritative(side, sign, zero_first):
    p = Profile(MNQ, AT)
    rows = side + "s"
    def price(i):
        return 26000 + sign*i/4

    for i in reversed(range(100)):
        observe(p, side, price(i), i+1)
    reader = Changes(p)
    initial = reader.take()
    assert len(initial[rows]) == 100 and all(r[3] for r in initial[rows])
    assert reader.take() is None
    if zero_first:
        observe(p, side, price(99), 0, 1)
    observe(p, side, price(-1), 15, 2)
    if not zero_first:
        observe(p, side, price(99), 0, 2)
    patch = reader.take()
    assert not patch["reset"] and len(patch[rows]) == 2
    assert (price(99), 100, micros(AT)//1000, False) in patch[rows]
    observe(p, side, price(55), 0, 3)
    assert reader.take()[rows] == [(price(55), 0, 0, False)]
    # A hole refilled at a new quantity and timestamp.
    observe(p, side, price(99), 18, 4)
    assert reader.take()[rows] == [(price(99), 18, micros(AT)//1000+4000, True)]
    observe(p, side, price(99), 0, 5)
    # A further level proves this price is absent, even with a sparse book.
    observe(p, side, price(103), 3, 6)
    assert (price(99), 0, 0, False) in reader.take()[rows]
    assert len(getattr(p, rows).levels) == 100
    reader.close()
    assert not p.readers


@pytest.mark.parametrize("side,sign,count", [("bid", -1, 89), ("ask", 1, 94)])
@pytest.mark.parametrize("zero_first", [True, False])
def test_cold_start_edge_moves_before_every_price_has_reported(side, sign, count, zero_first):
    p = Profile(MNQ, AT)
    rows = side + "s"
    touch = 27668.75 if side == "bid" else 27669.50
    edge = touch + sign * 99 / 4
    # The hub sends changes, so quiet interior prices may still be unknown.
    for i in range(count - 2):
        observe(p, side, touch + sign * i / 4)
    observe(p, side, edge - sign / 4, 8)
    observe(p, side, edge, 21)
    reader = Changes(p)
    assert len(reader.take()[rows]) == count
    if zero_first:
        observe(p, side, edge, 0, 1)
    observe(p, side, touch - sign / 4, 5, 2)
    if not zero_first:
        observe(p, side, edge, 0, 2)
    assert (edge, 21, micros(AT)//1000, False) in reader.take()[rows]
    observe(p, side, touch + sign / 4, 0, 3)
    assert reader.take()[rows] == [(touch + sign / 4, 0, 0, False)]
    observe(p, side, edge, 13, 4)
    assert reader.take()[rows] == [(edge, 13, micros(AT)//1000+4000, True)]


def test_outer_zero_in_a_short_book_still_removes_the_level():
    p = Profile(MNQ, AT)
    observe(p, "bid", 100)
    observe(p, "bid", 75.5)
    observe(p, "bid", 75.5, 0, 1)
    assert p.bids.keys == [-100]


def test_outer_arrival_before_inner_deletion_and_batched_edge_evictions():
    p = Profile(MNQ, AT)
    for i in range(100):
        observe(p, "bid", 200-i)
    observe(p, "bid", 100, 55, 1)
    observe(p, "bid", 160, 0, 2)
    assert p.bids.live == 100
    assert Changes(p).take()["bids"][-1] == (100, 55, micros(AT)//1000+1000, True)
    observe(p, "bid", 100, 0, 3)
    observe(p, "bid", 101, 0, 3)
    observe(p, "bid", 202, 8, 4)
    observe(p, "bid", 201, 8, 4)
    assert p.bids.live == 100
    levels = Changes(p).take()["bids"]
    assert [row[0] for row in levels if not row[3]] == [101, 100]
    observe(p, "bid", 201, 0, 5)
    assert p.bids.live == 99  # cannot revive either without a positive update
    observe(p, "bid", 100, 9, 6)
    assert p.bids.live == 100 and -101 not in p.bids.levels


def test_shuffled_multi_tick_moves_preserve_live_coverage_and_coalesced_view():
    rng = Random(90)
    p = Profile(MNQ, AT)
    reader = Changes(p)
    copies = {"bids": {}, "asks": {}}
    center = 26000

    def prices(mid, direction):
        return {mid + direction*i/4 for i in range(1, 101)}

    for n in range(200):
        new = center + rng.choice([-1.25, -.25, .25, .75, 2])
        for side, direction in (("bid", -1), ("ask", 1)):
            before = prices(center, direction) if n else set()
            after = prices(new, direction)
            events = [(px, 0) for px in sorted(before-after)] + [(px, 10) for px in sorted(after-before)]
            rng.shuffle(events)
            for px, size in events:
                observe(p, side, px, size, n)
        observe(p, "trade", new, seconds=n)
        delta = reader.take()
        for name, direction in (("bids", -1), ("asks", 1)):
            for px, size, stamp, live in delta[name]:
                if size:
                    copies[name][px] = size, stamp, live
                else:
                    copies[name].pop(px, None)
            assert {px for px, row in copies[name].items() if row[2]} == prices(new, direction)
            levels = getattr(p, name)
            assert copies[name] == {px: (q, t, live) for px, q, t, live in levels.rows(levels.keys)}
        center = new


def test_rebuild_clears_holes_without_losing_outer_levels_or_refreshing_their_clocks():
    p = Profile(MNQ, AT)
    for i in range(100):
        observe(p, "bid", 100-i/4, 10)
    p.reset()
    observe(p, "bid", 110, seconds=1)
    observe(p, "bid", 95, 17, 2)
    levels = Changes(p).take()["bids"]
    assert len(levels) == 81
    assert levels[1] == (95, 17, micros(AT)//1000+2000, True)
    assert levels[2] == (94.75, 10, micros(AT)//1000, False)
    assert not any(95 < row[0] <= 100 for row in levels)
    observe(p, "bid", 95, 2, 1)
    assert p.bids.levels[-95][0] == 17


def test_trade_invalidates_through_both_sides_preserving_newer_depth_and_partial_fills():
    p = Profile(MNQ, AT)
    for i in range(4):
        observe(p, "ask", 101+i, seconds=i)
        observe(p, "bid", 100-i, seconds=i)
    p.reset()
    observe(p, "trade", 104, seconds=1)
    assert p.asks.keys == [103, 104]
    observe(p, "trade", 104, seconds=4)
    assert p.asks.keys == [104]
    observe(p, "ask", 102, seconds=3)
    assert p.asks.keys == [104]
    observe(p, "trade", 98, seconds=5)
    assert p.bids.keys == [-98, -97]
    observe(p, "trade", 95.23, seconds=6)
    observe(p, "trade", 95, 0, 7)
    assert p.bids.keys == [-98, -97]
    observe(p, "trade", 90, seconds=8)
    assert not p.bids.levels


@pytest.mark.parametrize("month,hour", [(7, 22), (12, 23)])
def test_eastern_session_roll_and_late_prior_session_data(month, hour):
    boundary = datetime(2026, month, 15, hour, tzinfo=UTC)
    before = boundary - timedelta(hours=2)
    p = Profile(MNQ, before)
    p.apply("ask", 101, 1, before, before)
    p.reset()
    reader = Changes(p)
    assert reader.take()["asks"]
    p.apply("bid", 100, 7, boundary, boundary)
    p.apply("ask", 103, 8, before, boundary)
    patch = reader.take()
    assert patch["reset"] and not patch["asks"]
    assert patch["bids"] == [(100, 7, micros(boundary)//1000, True)]


def test_bounded_profile_and_slow_viewer_snapshot():
    p = Profile(MNQ, AT)
    reader = Changes(p)
    reader.take()
    for i in range(SIDE_LIMIT + 20):
        observe(p, "ask", 100+i/4)
    assert len(p.asks.keys) == len(p.asks.levels) == SIDE_LIMIT
    assert p.asks.live == 100
    for i in range(300):
        observe(p, "ask", 100, i+2)
    assert len(reader.pending) <= SIDE_LIMIT+20
    assert (100, 301, micros(AT)//1000, True) in reader.take()["asks"]


@pytest.fixture
def storage(monkeypatch, tmp_path):
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(terminal_depth.shutil, "disk_usage", lambda path: SimpleNamespace(free=100*1024**3))
    return tmp_path


def test_disk_owner_delivery_and_session_isolation_and_space_floor(storage, monkeypatch):
    data = {}
    for i, contract in enumerate((MNQ, MES, NEXT)):
        p = Profile(contract, AT)
        observe(p, "bid", 100, i+1)
        data[contract] = p.checkpoint()
    terminal_depth.save("alice", data)
    assert not terminal_depth.restore("bob", AT)
    assert not terminal_depth.restore("alice", AT + timedelta(days=1))
    restored = terminal_depth.restore("alice", AT)
    for i, contract in enumerate((MNQ, MES, NEXT)):
        assert Changes(restored[contract]).take()["bids"] == [(100, i+1, micros(AT)//1000, False)]
    monkeypatch.setattr(terminal_depth.shutil, "disk_usage", lambda path: SimpleNamespace(free=9*1024**3))
    with pytest.raises(OSError):
        terminal_depth.save("alice", {})
    assert len(terminal_depth.restore("alice", AT)) == 3


class Display(terminal_depth.TerminalDepthSession):
    def __init__(self, **kwargs):
        super().__init__(now=lambda: AT, **kwargs)

    async def _run_connection_loop(self):
        await asyncio.Event().wait()


async def send(session, kind, price=100, volume=1, contract=MNQ):
    payload = dict(type=kind, price=price, volume=volume, timestamp=AT.isoformat())
    await session.process_signalr_frame(dict(type=1, target="GatewayTrade" if kind == 0 else "GatewayDepth",
                                           arguments=[contract, payload]))


def test_unattended_display_hub_trade_reconciliation_restart_and_sse_opt_in(storage, monkeypatch):
    async def scenario():
        args = dict(user_id="owner", client=object(), contract_id=MNQ)
        registry = ProjectXOrderBookRegistry(session_factory=Display, keep_alive_without_viewers=True)
        monkeypatch.setattr(main, "_order_book_registry", registry)
        monkeypatch.setattr(main, "get_authenticated_user_id", lambda: "owner")
        monkeypatch.setattr(main, "_stream_client_for_user", lambda _: object())
        request = AsyncMock(is_disconnected=AsyncMock(return_value=False))
        sub = await registry.subscribe(**args)
        session = sub.session
        await sub.close()
        try:
            socket = AsyncMock()
            await session._activate_connection(socket)
            await session._subscribe_provider_if_active(MNQ)
            assert socket.send.await_count == 2
            assert not session._channels[MNQ].subscribers
            await send(session, 2, 72, 19)
            await send(session, 1, 125, 5)
            await send(session, 6)
            await send(session, 9, 100, 4)
            await send(session, 10, 101, 5)
            await send(session, 9, 100.25, 7)
            await send(session, 0, 126)
            await send(session, 1, 127, 11)
            await send(session, 2, 71, 9, MES)  # no such channel
            response = await main.stream_projectx_market_depth(request, MNQ, resting=True)
            stream = response.body_iterator
            assert "event: state" in await anext(stream)
            book = json.loads((await anext(stream)).split("data: ")[1])
            assert book["bids"] == [dict(price=100.25, size=7)]
            event = await anext(stream)
            assert "event: resting" in event
            data = json.loads(event.split("data: ")[1])
            assert data["bids"] == [[100.25, 7, micros(AT)//1000, True], [72, 19, micros(AT)//1000, False]]
            assert data["asks"] == [[127, 11, micros(AT)//1000, True]]
            await send(session, 0, 71)
            patch = json.loads((await asyncio.wait_for(anext(stream), 2)).split("data: ")[1])
            assert not patch["reset"] and [72, 0, 0, False] in patch["bids"]
            await stream.aclose()
            assert not session.profiles[MNQ].readers
            plain = (await main.stream_projectx_market_depth(request, MNQ)).body_iterator
            await anext(plain)
            await anext(plain)
            await send(session, 2, 70, 12)
            assert "event: update" in await anext(plain)
            await plain.aclose()
            assert socket.send.await_count == 2
        finally:
            await registry.close()
        assert session.writer.done()
        restored = terminal_depth.restore("owner", AT)
        assert Changes(restored[MNQ]).take()["bids"] == [(70, 12, micros(AT)//1000, False)]
    asyncio.run(scenario())


def test_boot_warms_recorder_delivery_for_matching_owner_without_a_viewer(storage, monkeypatch):
    health = storage / "depth-recordings-v1" / "recording-health.json"
    health.parent.mkdir()
    status = storage / "status.json"
    common = dict(pid=1, started_at=AT.isoformat())
    health.write_text(json.dumps(dict(**common, owner_hash=scope_hash("owner"))))
    status.write_text(json.dumps(dict(**common, contract_id=MNQ, data_live=False)))
    monkeypatch.setenv("TOPSIGNAL_DEPTH_RECORDER_STATUS", str(status))
    sessions = SimpleNamespace(query=lambda *_: SimpleNamespace(filter=lambda *_: [("wrong",), ("owner",)]))
    from contextlib import nullcontext

    async def scenario():
        registry = ProjectXOrderBookRegistry(session_factory=Display, keep_alive_without_viewers=True)
        task = asyncio.create_task(terminal_depth.collect(registry, lambda: nullcontext(sessions), lambda _: object()))
        try:
            for _ in range(200):
                if registry._sessions.get("owner") and MNQ in registry._sessions["owner"]._channels:
                    break
                await asyncio.sleep(.01)
            assert list(registry._sessions) == ["owner"]
            session = registry._sessions["owner"]
            assert not session._channels[MNQ].subscribers
            await send(session, 2, 90, 6)
            await session._clear_books_for_reconnect()
            assert not session.profiles[MNQ].bids.live
            assert session.profiles[MNQ].bids.keys == [-90]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await registry.close()
    asyncio.run(scenario())


def test_ordered_depth_batches_preserve_sse_frames_and_stop_at_reset_and_eof():
    from app.main import _depth_frames, _serialize_sse_event
    from app.services.display_drain import depth_batch

    async def replay():
        q = asyncio.Queue()
        items = [dict(event="update", data=dict(sequence=i, contract_id=MNQ, price=100.25, size=7))
                 for i in range(110)]
        items[103] = dict(event="snapshot", data=dict(sequence=103, reset=True, bids=[], asks=[]))
        items.insert(0, dict(event="state", data=dict(state="connected")))
        for item in items+[None]:
            q.put_nowait(item)
        frames, sizes = [], []
        while True:
            batch, ended = await depth_batch(await q.get(), q)
            sizes.append(len(batch))
            frames.append(_depth_frames(batch))
            if ended:
                break
        assert sizes == [1,96,8,6] and q.empty()
        assert "".join(frames) == "".join(map(_serialize_sse_event, items))

    asyncio.run(replay())
