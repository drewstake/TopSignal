"""Display hub only. The worker, research inputs and recorder never consume this cache."""
import asyncio
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3

from .probabilistic_shadow import cache_root, scope_hash
from .projectx_order_book import _parse_dom_type, _parse_timestamp, _side_for_dom_type
from .qqq_health import status_json
from .resting_liquidity import Profile
from .short_signal_research import ShortResearchDepthSession

LOG = logging.getLogger(__name__)
CONTRACT = re.compile(r"CON\.F\.US\.(?:[EM]?NQ|MES)\.[HMUZ][0-9]{2}")
MAX_CONTRACTS = 12
MAX_BYTES = 32 * 1024**2
CHECKPOINT_SECONDS = 10


def location(owner):
    return cache_root() / "terminal-depth-v1" / scope_hash(str(owner)) / "current.sqlite3"


def restore(owner, now):
    path = location(owner)
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        row = db.execute("SELECT body FROM checkpoint WHERE id=1 AND length(body)<=?", (MAX_BYTES,)).fetchone()
    if not row:
        return {}
    saved = json.loads(row[0])
    if saved["owner"] != scope_hash(str(owner)) or len(saved["contracts"]) > MAX_CONTRACTS:
        raise ValueError("Invalid resting checkpoint")
    profiles = {}
    for contract, data in saved["contracts"].items():
        if not CONTRACT.fullmatch(contract):
            raise ValueError("Invalid delivery")
        profile = Profile(contract, now)
        if profile.start == data["start"]:
            profile.restore(data, now)
            profiles[contract] = profile
    return profiles


def save(owner, contracts):
    path = location(owner)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(dict(owner=scope_hash(str(owner)), contracts=contracts),
                      separators=(",", ":"), allow_nan=False).encode()
    if len(body) > MAX_BYTES or shutil.disk_usage(path.parent).free < 10 * 1024**3 + MAX_BYTES * 2:
        raise OSError("Resting cache storage bound")
    # One replaceable state per owner, never an append-only tick history.
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA max_page_count=16384")
        db.execute("CREATE TABLE IF NOT EXISTS checkpoint(id INTEGER PRIMARY KEY CHECK(id=1), body BLOB NOT NULL)")
        db.execute("INSERT OR REPLACE INTO checkpoint VALUES(1,?)", (body,))


class TerminalDepthSession(ShortResearchDepthSession):
    """Observe accepted depth and actual trade prints on the existing display socket."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.profiles = {}
        self.writer = None
        self.stopping = asyncio.Event()

    async def subscribe(self, contract_id, **kwargs):
        contract = contract_id.strip()
        # Registry serializes subscription setup per user before the first frame.
        if self._observation_user_id and CONTRACT.fullmatch(contract):
            if self.writer is None:
                try:
                    self.profiles = await asyncio.to_thread(restore, self._observation_user_id, self._now())
                except Exception as exc:
                    LOG.warning("terminal_depth_restore_failed error_type=%s", type(exc).__name__)
                self.writer = asyncio.create_task(self._persist(), name="terminal-depth-checkpoint")
            if contract not in self.profiles and len(self.profiles) < MAX_CONTRACTS:
                self.profiles[contract] = Profile(contract, self._now())
        return await super().subscribe(contract_id, **kwargs)

    async def _persist(self):
        saved = {}
        while True:
            try:
                await asyncio.wait_for(self.stopping.wait(), CHECKPOINT_SECONDS)
            except asyncio.TimeoutError:
                pass
            final = self.stopping.is_set()
            try:
                now = self._now()
                for p in self.profiles.values():
                    p.roll(now)
                current = {c: p.revision for c, p in self.profiles.items()}
                if current != saved:
                    data = {c: p.checkpoint() for c, p in self.profiles.items()}
                    await asyncio.to_thread(save, self._observation_user_id, data)
                    saved = current
            except Exception as exc:
                LOG.warning("terminal_depth_checkpoint_failed error_type=%s", type(exc).__name__)
            if final:
                return

    async def close(self):
        await super().close()
        self.stopping.set()
        if self.writer is not None:
            await self.writer

    def _observes_trades(self, contract_id):
        return contract_id in self.profiles or super()._observes_trades(contract_id)

    def _broadcast_to_channel_locked(self, channel, event):
        if event["event"] == "snapshot" and event["data"].get("reset"):
            profile = self.profiles.get(channel.book.contract_id)
            if profile:
                profile.reset()
        super()._broadcast_to_channel_locked(channel, event)

    def _observe(self, method, **kwargs):
        super()._observe(method, **kwargs)
        contract = kwargs["contract_id"]
        profile = self.profiles.get(contract)
        if not profile or method not in ("capture_trade", "capture_depth"):
            return
        try:
            if method == "capture_trade":
                item = kwargs["payload"]
                side, best, missing = "trade", False, False
            else:
                item = kwargs["entry"]
                kind = _parse_dom_type(item.get("type"))
                side = _side_for_dom_type(kind)
                if side is None:
                    return
                best = kind not in (1, 2)
                missing = False
                if best:
                    # A displaced quote-only price is not confirmed resting depth.
                    book = self._channels[contract].book
                    levels = profile.bids if side == "bid" else profile.asks
                    current = book._bids if side == "bid" else book._asks
                    missing = levels.best is not None and levels.best * levels.sign not in current
            stamp = _parse_timestamp(item.get("timestamp"))
            if stamp and not isinstance(item.get("price"), bool) and not isinstance(item.get("volume"), bool):
                profile.apply(side, float(item["price"]), float(item["volume"]), stamp, self._now(),
                              best=best, prior_missing=missing)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            return


def recording_scope(path, sessions):
    """Match the host's active paper delivery to its owner without using account or bot state."""
    from ..models import ProviderCredential

    status = status_json(path)
    health = status_json(cache_root() / "depth-recordings-v1" / "recording-health.json")
    contract = status["contract_id"]
    if (status["data_live"] is not False or not CONTRACT.fullmatch(contract) or ".MNQ." not in contract
            or status["pid"] != health["pid"] or status["started_at"] != health["started_at"]):
        raise ValueError("Invalid depth recorder scope")
    with sessions() as db:
        owners = db.query(ProviderCredential.user_id).filter(ProviderCredential.provider == "projectx")
        for (owner,) in owners:
            if scope_hash(str(owner)) == health["owner_hash"]:
                return str(owner), contract
    raise ValueError("No matching recorder owner")


async def collect(registry, sessions, client_for_user):
    """Warm active MNQ at boot and roll, plus previously viewed deliveries after a restart."""
    path = Path(os.getenv("TOPSIGNAL_DEPTH_RECORDER_STATUS", ""))
    if not path.is_absolute():
        return
    active = None
    while True:
        try:
            owner, contract = await asyncio.to_thread(recording_scope, path, sessions)
            if (owner, contract) != active:
                client = await asyncio.to_thread(client_for_user, owner)

                async def warm(delivery):
                    sub = await registry.subscribe(user_id=owner, client=client, contract_id=delivery)
                    # keep_alive_without_viewers retains the hub without a queue
                    # or enabling unattended raw observation writes.
                    await sub.close()
                    return sub.session

                session = await warm(contract)
                for other in tuple(session.profiles):
                    if other != contract and other not in session._channels:
                        await warm(other)
                active = owner, contract
        except Exception as exc:
            LOG.warning("terminal_depth_discovery_failed error_type=%s", type(exc).__name__)
        await asyncio.sleep(60)
