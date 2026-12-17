"""Slow credential DB reads must not monopolize the async server loop."""
import asyncio
import os
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")
import app.main as main


@pytest.mark.parametrize("route", [main.stream_projectx_market_price, main.stream_projectx_market_depth])
def test_slow_database_keeps_event_loop_responsive_and_session_scoped(monkeypatch, route):
    entered = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    thread_ids = []
    client = object()
    class Database:
        def __enter__(self):
            thread_ids.append(threading.get_ident())
            return self
        def __exit__(self, *args):
            thread_ids.append(threading.get_ident())
            closed.set()
    def credentials(db, *, user_id):
        assert user_id == "viewer"
        entered.set()
        assert release.wait(2), "event loop was blocked by the synchronous DB wait"
        return client
    async def subscribe(**kwargs):
        assert closed.is_set()
        assert kwargs["client"] is client and kwargs["user_id"] == "viewer"
        return SimpleNamespace(initial_events=[], queue=asyncio.Queue(), close=AsyncMock())
    monkeypatch.setattr(main, "SessionLocal", Database)
    monkeypatch.setattr(main, "_projectx_client_for_user", credentials)
    monkeypatch.setattr(main, "get_authenticated_user_id", lambda: "viewer")
    monkeypatch.setattr(main, "_market_price_registry", SimpleNamespace(subscribe=subscribe))
    monkeypatch.setattr(main, "_order_book_registry", SimpleNamespace(subscribe=subscribe))
    async def scenario():
        kwargs = {"contract_id": "fixture"}
        if route is main.stream_projectx_market_price:
            kwargs.update(symbol="MNQ", throttle_ms=250)
        pending = asyncio.create_task(route(AsyncMock(), **kwargs))
        try:
            for _ in range(100):
                if entered.is_set(): break
                await asyncio.sleep(0.005)
            assert entered.is_set()
            assert not pending.done()
            assert threading.get_ident() != thread_ids[0]
        finally:
            release.set()
        response = await asyncio.wait_for(pending, 1)
        assert response.media_type == "text/event-stream"
        assert closed.is_set() and thread_ids[0] == thread_ids[1]
    asyncio.run(scenario())


@pytest.mark.parametrize("idle", [True, False])
def test_production_stop_drains_browser_sse_and_releases_subscriptions(monkeypatch, idle):
    from app.services import display_drain
    monkeypatch.setattr(display_drain, "requested", False)
    monkeypatch.setattr(main, "get_authenticated_user_id", lambda: "viewer")
    monkeypatch.setattr(main, "_stream_client_for_user", lambda _: object())
    subscriptions = []

    async def subscribe(*args, **kwargs):
        sub = SimpleNamespace(initial_events=[], queue=asyncio.Queue(), close=AsyncMock(),
                              contract_id="fixture", session=object())
        subscriptions.append(sub)
        if not idle:
            sub.queue.put_nowait({"event": "state", "data": {"state": "connected"}})
        return sub

    monkeypatch.setattr(main, "subscribe_chart", subscribe)
    monkeypatch.setattr(main, "_order_book_registry", SimpleNamespace(subscribe=subscribe))

    async def scenario():
        request = AsyncMock(is_disconnected=AsyncMock(return_value=False))
        responses = [await main.stream_projectx_market_price(request, "fixture", "MNQ", 250),
                     await main.stream_projectx_market_depth(request, "fixture"),
                     await main.stream_projectx_market_trades(request, "fixture")]
        streams = [r.body_iterator for r in responses]
        if not idle:
            assert all("state" in s for s in await asyncio.gather(*(anext(g) for g in streams)))
        pending = [asyncio.create_task(anext(g, None)) for g in streams]
        await asyncio.sleep(.02)
        assert not any(task.done() for task in pending)
        display_drain.request()
        assert await asyncio.wait_for(asyncio.gather(*pending), 2) == [None] * 3
        for sub in subscriptions:
            sub.close.assert_awaited()
        assert len(asyncio.all_tasks()) == 1

    asyncio.run(scenario())
