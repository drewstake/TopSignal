"""Display-only GatewayTrade subscribers on the chart's existing price hub."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import datetime
from decimal import Decimal
from time import time_ns
from uuid import uuid4

from .projectx_order_book import _json_number, _parse_decimal
from . import display_drain


def _loss_data(dropped, times):
    data = {"dropped": dropped}
    if times:
        data.update(gap_from_ms=min(times), gap_to_ms=max(times))
    return data


class MarketTradeQueue(asyncio.Queue):
    """A slow print viewer loses only its own backlog. Carry the loss forward."""

    def offer(self, event):
        if self.full():
            dropped, times = 0, []
            last_state = None
            while not self.empty():
                old = self.get_nowait()
                data = old["data"]
                if old["event"] == "trade":
                    dropped += 1
                    times.append(int(datetime.fromisoformat(data["timestamp"]).timestamp() * 1000))
                elif old["event"] == "trade_gap":
                    dropped += data["dropped"]
                    if "gap_from_ms" in data:
                        times.extend((data["gap_from_ms"], data["gap_to_ms"]))
                elif old["event"] == "state":
                    times.append(data["observed_at_ms"])
                    last_state = old
            self.put_nowait({"event": "trade_gap", "data": _loss_data(dropped, times)})
            # A lost disconnect may still be in progress beyond the gap bounds.
            if last_state is not None:
                self.put_nowait(last_state)
        self.put_nowait(event)


class MarketTradePublisher:
    def __init__(self):
        self._epoch = uuid4().hex
        self._sequence = 0
        self._seen_ids: OrderedDict[tuple[str, str], None] = OrderedDict()

    def publish(self, queues, contract, entry, price: Decimal | None, timestamp: datetime | None, now):
        volume = _parse_decimal(entry.get("volume"))
        raw_time = str(entry.get("timestamp", ""))
        zoned = raw_time.endswith("Z") or "+" in raw_time[10:] or "-" in raw_time[10:]
        price_value = _json_number(price)
        volume_value = _json_number(volume)
        if (price_value is None or price_value <= 0 or volume_value is None or volume_value <= 0 or
                timestamp is None or not zoned):
            at = timestamp if timestamp is not None and zoned else now()
            event = {"event": "trade_gap", "data": _loss_data(1, [int(at.timestamp() * 1000)])}
        else:
            native_id = entry.get("tradeId")
            if isinstance(native_id, (str, int)) and not isinstance(native_id, bool) and str(native_id).strip():
                key = (contract, str(native_id))
                if key in self._seen_ids:
                    return
                self._seen_ids[key] = None
                if len(self._seen_ids) > 20_000:
                    self._seen_ids.popitem(last=False)
            # Repeated time, price and volume are ordinary distinct executions.
            self._sequence += 1
            kind = entry.get("type")
            side = {0: "buy", 1: "sell"}.get(kind, "unknown") if type(kind) is int else "unknown"
            event = {"event": "trade", "data": {
                "id": f"{self._epoch}:{self._sequence}", "timestamp": timestamp.isoformat(),
                "price": price_value, "volume": volume_value, "side": side,
            }}
        for queue in queues:
            queue.offer(event)


async def stream_market_trades(request, subscription, *, interval_seconds: float = .1):
    """Batch up to 256 prints, preserving state changes and loss bounds in order."""
    def batch(trades, dropped, times):
        return {"event": "trades", "data": {"contract_id": subscription.contract_id,
                "trades": trades, **_loss_data(dropped, times)}}

    try:
        for event in subscription.initial_events:
            if event.get("event") == "state":
                yield {"event": "state", "data": {**event["data"],
                       "observed_at_ms": time_ns() // 1_000_000}}
        while not await request.is_disconnected():
            try:
                first = await display_drain.next_event(subscription.queue, timeout=15)
                if first is None:
                    break
            except asyncio.TimeoutError:
                yield None
                continue
            if first["event"] == "state":
                yield first
                continue
            # A full batch is already ready under burst load. Yield to other
            # subscribers without imposing another 100 ms on a full queue.
            await asyncio.sleep(0 if subscription.queue.qsize() >= 255 else interval_seconds)
            pending = [first]
            for _ in range(min(255, subscription.queue.qsize())):
                pending.append(subscription.queue.get_nowait())
            trades, dropped, times = [], 0, []
            for event in pending:
                data = event["data"]
                if event["event"] == "trade":
                    trades.append(data)
                elif event["event"] == "trade_gap":
                    dropped += data["dropped"]
                    if "gap_from_ms" in data:
                        times.extend((data["gap_from_ms"], data["gap_to_ms"]))
                elif event["event"] == "state":
                    if trades or dropped or times:
                        yield batch(trades, dropped, times)
                        trades, dropped, times = [], 0, []
                    yield event
            if trades or dropped or times:
                yield batch(trades, dropped, times)
    finally:
        await subscription.close()
