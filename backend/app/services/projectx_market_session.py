"""One ProjectX Market Hub login per credential on the protected recording host."""
import base64
from contextlib import closing
from hashlib import sha256
import hmac
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import time

from cryptography.fernet import Fernet


def _cache_path(directory):
    if directory is None:
        status = os.getenv("TOPSIGNAL_DEPTH_RECORDER_STATUS")
        if not status:
            return None
        directory = Path(status).parent
    directory = Path(directory)
    if not directory.is_absolute():
        raise ValueError("Absolute protected market-session directory required")
    return directory / "projectx-market-session-v1.sqlite3"


def _scope(client):
    # Domain-separated keys. The database stores neither the broker key nor a
    # value that can decrypt a bearer. Rotating credentials selects a new row.
    key = bytes.fromhex(client._token_cache_key())
    ident = hmac.digest(key, b"TopSignal Market Hub scope v1", sha256).hex()
    cipher = Fernet(base64.urlsafe_b64encode(hmac.digest(key, b"TopSignal Market Hub token v1", sha256)))
    return ident, cipher


def _expires(token, now):
    # Only a freshness hint for a token already obtained through authenticated
    # ProjectX TLS. Neither these claims nor this cache authorizes an account.
    try:
        part = token.split(".")[1]
        exp = float(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["exp"])
        if math.isfinite(exp):
            return min(exp, now + 86400)
    except (ValueError, TypeError, KeyError, IndexError):
        pass
    return now + 1200


def market_token(client, directory=None):
    path = _cache_path(directory)
    if path is None:
        return client.get_access_token()
    ident, cipher = _scope(client)
    with closing(sqlite3.connect(path, timeout=20)) as db, db:
        # Coordinate the login itself across threads AND processes, including
        # the independent recorder. This lock is used only on hub connection.
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS sessions(scope TEXT PRIMARY KEY, sealed BLOB NOT NULL)")
        row = db.execute("SELECT sealed FROM sessions WHERE scope=?", (ident,)).fetchone()
        now = time.time()
        if row is not None:
            previous, expiry = json.loads(cipher.decrypt(row[0]))
            if expiry > now + 60:
                return previous
            client.invalidate_access_token(previous)
        token = client.get_access_token()
        expiry = _expires(token, now)
        if expiry <= now + 60:
            client.invalidate_access_token(token)
            raise RuntimeError("ProjectX returned an expiring market session")
        sealed = cipher.encrypt(json.dumps([token, expiry]).encode())
        db.execute("INSERT OR REPLACE INTO sessions VALUES (?,?)", (ident, sealed))
        return token


def reject_market_token(client, token, directory=None):
    """An old socket's 401 cannot evict another process's replacement."""
    try:
        _reject_market_token(client, token, directory)
    except Exception as error:
        # Keep the supervised connection loop alive through a busy disk or a
        # rotating credential. The next connection must still use this store.
        logging.getLogger(__name__).warning("market_session_invalidation_failed error_type=%s", type(error).__name__)


def _reject_market_token(client, token, directory):
    path = _cache_path(directory)
    if path is not None:
        ident, cipher = _scope(client)
        with closing(sqlite3.connect(path, timeout=20)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT sealed FROM sessions WHERE scope=?", (ident,)).fetchone()
            if row and hmac.compare_digest(json.loads(cipher.decrypt(row[0]))[0], token):
                db.execute("DELETE FROM sessions WHERE scope=?", (ident,))
    client.invalidate_access_token(token)


def http_status(error):
    if isinstance(error, MarketSessionRevoked):
        return 401
    return getattr(getattr(error, "response", None), "status_code", None) or getattr(error, "status_code", None)


class MarketSessionRevoked(ConnectionError):
    pass


def market_frame(frame):
    """Surface provider session loss even if the websocket still sends pings."""
    if frame.get("type") == 1:
        target = str(frame.get("target") or "").casefold()
        if target == "gatewaylogout":
            raise MarketSessionRevoked("ProjectX revoked the market session")
        if target == "gatewaymarketdatareplaced":
            raise ConnectionError("ProjectX replaced the market data stream")
    result = frame.get("result")
    if frame.get("type") == 3 and (result == 4 or isinstance(result, dict) and result.get("errorCode") == 4):
        raise ConnectionError("ProjectX market subscription was replaced")


def rejected_subscription(frame):
    result = frame.get("result")
    if isinstance(result, dict):
        return bool(frame.get("error") or result.get("errorCode") or result.get("success") is False)
    return bool(frame.get("error") or (type(result) is int and result != 0))
