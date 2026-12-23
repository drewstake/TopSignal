"""One low-priority, production-only refresh using the vendor's normal browser export."""
from datetime import date, datetime, time as local_time
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sys
from time import time
from urllib.parse import urlsplit

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import nasdaq_gex_store as store
from app.services.nasdaq_gex_daily import INTERVAL, RETRY
from app.services.nasdaq_gex_import import CHART, MAX_BYTES, MAX_ROWS, VENDOR, parse_chain
from app.services.nasdaq_gex_model import MAX_AGE
from app.services.qqq_collector import recorder
from app.services.qqq_health import status_json
from app.services.trading_day import TRADING_TZ, futures_holiday_schedule
from app.services.webull_tape import owner_hash

SITE = "https://trading-commodity.com"
PAGE = "/download/nq/"
CATALOG = "/data/downloads.json"
CATALOG_LIMIT = 1024 * 1024


def binding(root, status):
    owner = owner_hash(root)
    contract, _ = recorder(status, root, owner)
    storage = status_json(status)["storage"]
    match = CHART.fullmatch(contract)
    if storage.get("blocked_reason") or storage.get("scan_stalled") or not match:
        raise ValueError("Recorder unavailable")
    return store.store_path(owner, root), "NQ" + match[1]


class InterruptedCheckPending(Exception):
    """Another worker may still own this attempt. Check again after the retry delay."""


def claim(path, now):
    """Persist pacing across service restarts without holding a lock during HTTP."""
    if not path.is_file():
        return None
    with store.writer(path) as db:
        previous = store.latest_daily(db)
        if not previous or previous[2] != VENDOR:
            return None
        db.execute("CREATE TABLE IF NOT EXISTS daily_refresh (slot INTEGER PRIMARY KEY CHECK(slot=1), "
                   "attempt REAL NOT NULL, state TEXT NOT NULL)")
        last = db.execute("SELECT attempt, state FROM daily_refresh WHERE slot=1").fetchone()
        if last:
            # An interrupted worker cannot finish after the 90-second hard deadline.
            # Keep successful and rejected requests on the normal hourly cooldown.
            if last[1] == "checking":
                if now - last[0] < RETRY:
                    raise InterruptedCheckPending
            elif now - last[0] < INTERVAL:
                return None
        db.execute("INSERT OR REPLACE INTO daily_refresh VALUES (1, ?, 'checking')", (now,))
        return previous[:2]


def catalog():
    with requests.Session() as session:
        session.trust_env = False
        with session.get(SITE + CATALOG, headers={"User-Agent": "TopSignal/1.0 (private NQ daily research)",
                         "Accept-Encoding": "identity"}, stream=True, allow_redirects=False, timeout=(5, 10)) as reply:
            if reply.status_code != 200 or reply.headers.get("Content-Encoding", "identity") != "identity":
                raise ValueError("Catalog unavailable")
            raw = reply.raw.read(CATALOG_LIMIT + 1)
    if len(raw) > CATALOG_LIMIT:
        raise ValueError("Catalog too large")
    item, = (r["chain"] for r in json.loads(raw)["markets"] if r["id"] == "NQ")
    if item["root"] != "NQ" or any(type(item[k]) is not int or not 0 < item[k] <= limit
                                  for k, limit in (("rows", MAX_ROWS), ("bytes", MAX_BYTES),
                                                   ("contracts", MAX_ROWS), ("expiries", MAX_ROWS))):
        raise ValueError("Invalid catalog")
    return item


def permitted(url):
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.netloc == "trading-commodity.com"
            and (parts.path in {PAGE, CATALOG, "/assets/js/dl_static.js", "/assets/js/dlpow.js"}
                 or parts.path.startswith("/api/dl/")))


def download(day):
    # The service runs on a noninteractive desktop. Use an ephemeral, sandboxed
    # Chrome profile and let the vendor's button handle its own single-use link.
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=False, chromium_sandbox=True, timeout=15000)
        try:
            context = browser.new_context(service_workers="block", accept_downloads=True)
            context.route("**/*", lambda route: route.continue_() if (
                route.request.method == "GET" and permitted(route.request.url)) else route.abort())
            page = context.new_page()
            response = page.goto(SITE + PAGE, wait_until="domcontentloaded", timeout=15000)
            if not response or response.status != 200 or page.url != SITE + PAGE:
                raise ValueError("Download page unavailable")
            with page.expect_download(timeout=25000) as pending:
                page.locator('button[data-dl="chain"][data-id="NQ"]').click(timeout=5000)
            file = pending.value
            if not permitted(file.url) or file.suggested_filename != f"NQ_option_chain_{day}.csv":
                raise ValueError("Unexpected export")
            with file.path().open("rb") as stream:
                return stream.read(MAX_BYTES + 1)
        finally:
            browser.close()


def refresh(root, status, path, delivery, previous):
    item = catalog()
    day = date.fromisoformat(item["date"])
    if day.isoformat() <= previous[1]:
        return "no_new_session"
    settled = datetime.combine(day, local_time(16), TRADING_TZ).timestamp()
    if (not 0 <= time() - settled <= MAX_AGE or day.weekday() >= 5
            or futures_holiday_schedule(day, symbol="NQ") or (day.month, day.day) in {(7, 3), (12, 24)}):
        return "ineligible_session"
    if shutil.disk_usage(path.parent).free < store.FREE_FLOOR + MAX_BYTES:
        return "storage_paused"
    raw = download(day)
    if len(raw) != item["bytes"]:
        raise ValueError("Export size mismatch")
    now = time()
    chain = parse_chain(raw, trade_date=day.isoformat(), now=now)
    preview = store.preview(path, chain)
    rows = chain["rows"]
    if (not chain["vendor"] or preview["rows"] != item["rows"] or preview["duplicates"]
            or len({r["delivery"] for r in rows}) != item["contracts"]
            or len({r["expiry_day"] for r in rows}) != item["expiries"]
            or preview["raw_sha256"] != sha256(raw).hexdigest()):
        raise ValueError("Incomplete daily export")
    if ({r["right"] for r in rows if r["delivery"] == delivery and not r["issue"]
         and r["expiry"] > now and r["oi"]} != {"C", "P"}
            or not store.levels(chain, delivery, now, "all", primary_only=True)):
        raise ValueError("No usable two-sided coverage")
    # Confirm the exact preview bytes and metadata, just like the manual import.
    confirmed = parse_chain(raw, trade_date=day.isoformat(), now=time())
    if confirmed["id"] != preview["id"]:
        raise ValueError("Revision changed after preview")
    if binding(root, status) != (path, delivery):
        raise ValueError("Recorder changed during export")
    store.save(path, confirmed, raw, clock=time, previous_daily=previous[0])
    return "imported"


def main(root, status):
    try:
        path, delivery = binding(root, status)
    except (ValueError, KeyError, OSError, TypeError):
        return 2
    started = time()
    try:
        previous = claim(path, started)
    except InterruptedCheckPending:
        return 2
    if not previous:
        return 0
    state = "failed"
    try:
        state = refresh(root, status, path, delivery, previous)
    except Exception as exc:
        state = "failed_" + type(exc).__name__
        return 1
    finally:
        with store.writer(path) as db:
            db.execute("UPDATE daily_refresh SET state=? WHERE slot=1 AND attempt=?", (state, started))
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
