from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
import multiprocessing
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services.projectx_market_session import (
    http_status, market_frame, market_token, reject_market_token, rejected_subscription,
)


class MarketClient:
    def __init__(self, directory, identity="fixture"):
        self.directory, self.identity = Path(directory), identity

    def _token_cache_key(self):
        return sha256(self.identity.encode()).hexdigest()

    def get_access_token(self):
        token = "offline-bearer-" + uuid4().hex
        (self.directory / ("login-" + uuid4().hex)).touch()
        return token

    def invalidate_access_token(self, token):
        pass


def connect_market(directory):
    return market_token(MarketClient(directory), directory)


def test_separate_processes_share_one_encrypted_login_and_reject_only_their_token(tmp_path, monkeypatch):
    with ProcessPoolExecutor(max_workers=3, mp_context=multiprocessing.get_context("spawn")) as pool:
        tokens = list(pool.map(connect_market, [tmp_path] * 6))
    first = tokens[0]
    assert len(set(tokens)) == 1 and len(list(tmp_path.glob("login-*"))) == 1
    monkeypatch.setenv("TOPSIGNAL_DEPTH_RECORDER_STATUS", str(tmp_path / "status.json"))
    client = MarketClient(tmp_path)
    assert market_token(client) == first
    reject_market_token(client, first)
    second = market_token(client)
    assert second != first
    reject_market_token(client, first)
    assert market_token(client) == second
    assert market_token(MarketClient(tmp_path, "rotated-key")) not in (first, second)
    for path in tmp_path.glob("*.sqlite3*"):
        assert b"offline-bearer-" not in path.read_bytes()


def test_replaced_revoked_rejected_and_rate_limited_sessions_are_distinct():
    market_frame({"type": 6})
    with pytest.raises(ConnectionError, match="replaced"):
        market_frame({"type": 1, "target": "GatewayMarketDataReplaced"})
    with pytest.raises(ConnectionError, match="revoked") as revoked:
        market_frame({"type": 1, "target": "GatewayLogout"})
    assert http_status(revoked.value) == 401
    assert http_status(SimpleNamespace(response=SimpleNamespace(status_code=429))) == 429
    with pytest.raises(ConnectionError, match="replaced"):
        market_frame({"type": 3, "result": 4})
    assert rejected_subscription({"type": 3, "result": {"success": False, "errorCode": 4}})
    assert not rejected_subscription({"type": 3, "result": 0})
