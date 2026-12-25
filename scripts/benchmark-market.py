"""Offline market-path benchmark. Use the backend venv from the repository root."""
import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import closing, nullcontext
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import math
import os
from pathlib import Path
import platform
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
from urllib.error import HTTPError

from websockets.asyncio.server import serve

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.update(DATABASE_URL="sqlite+pysqlite:///:memory:", TOPSIGNAL_BOT_WORKER_ENABLED="false")
from app.services import projectx_client as px, qqq_collector, terminal_options
try:
    from app.services import projectx_budget
except ImportError:
    projectx_budget = None  # Pre-accounting checkout
from app.services.bot_service import resolve_market_contract
from app.services.projectx_order_book import MarketByPriceBook
from app.services.qqq_levels import Option, Quote
from app.main import _serialize_sse_event

VERSION = "market-path-v1"
CONTRACT = "CON.F.US.MNQ.H27"
DAY = date(2026, 12, 16)
AT = datetime(2026, 12, 16, 15, 30, tzinfo=timezone.utc)
OWNER = "a"*64
# (start ms, duration ms, events/s) with two quiet intervals and an epoch change.
PHASES = [(0, 800, 150), (800, 1000, 1250), (1900, 200, 9300), (2700, 800, 300), (3500, 400, 2250)]


def clock():
    return time.perf_counter_ns()/1e6


def series():
    for start, duration, rate in PHASES:
        if start == 2700:
            yield start-1, None
        for i in range(rate*duration//1000):
            bid = i % 2 == 0
            price = 20100 + (-1 if bid else 1)*(1+i//2 % 128)/4
            yield start+i*1000/rate, dict(type=2 if bid else 1, volume=(i*17)%71+1, price=price)


def digest(value):
    return sha256(json.dumps(value, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


async def host_clock(profile):
    """Optional read-only round trips over the pinned release SSH connection."""
    from ship import Host
    h = Host(json.loads(profile.read_text(encoding="utf-8-sig")))
    cmd = ('python.exe -I -u -c "import sys,time; '
           '[print(time.time_ns()) for i in range(16) if sys.stdin.readline()]"')
    process = await asyncio.create_subprocess_exec("ssh", *h.options, h.config["host"], cmd,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    samples = []
    try:
        async with asyncio.timeout(12):
            for _ in range(16):
                start = clock()
                local = time.time_ns()/1e6
                process.stdin.write(b"time\n")
                await process.stdin.drain()
                remote = int(await process.stdout.readline())/1e6
                rtt = clock()-start
                samples.append((rtt, remote-local-rtt/2))
            process.stdin.close()
            if await process.wait():
                raise RuntimeError("host clock read failed")
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    rtt, offset = min(samples)
    return dict(samples=len(samples), best_rtt_ms=round(rtt,3), host_minus_local_ms=round(offset,3),
                uncertainty_ms=round(rtt/2+17,3))


def dist(values):
    rows = sorted(values)
    return {name: round(rows[math.ceil(len(rows)*q)-1], 4)
            for name, q in zip(("p50", "p95", "p99", "max"), (.50, .95, .99, 1))}


def peak_mib():
    if os.name != "nt":
        import resource
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss /
                     (1048576 if sys.platform == "darwin" else 1024), 2)
    import ctypes as c
    class Memory(c.Structure):
        _fields_ = [("size", c.c_uint32), ("faults", c.c_uint32), ("peak", c.c_size_t),
                    ("other", c.c_size_t*7)]
    block = Memory()
    block.size = c.sizeof(block)
    if not c.windll.psapi.GetProcessMemoryInfo(c.c_void_p(-1), c.byref(block), block.size):
        raise OSError("Unable to measure working set")
    return round(block.peak/1048576, 2)


def levels(snap):
    return [[[v["price"], v["size"]] for v in snap[side]] for side in ("bids", "asks")]


class Provider:
    """Transport stub records actual attempts including one authorized retry."""
    def __init__(self, fail):
        self.fail = fail
        self.calls = Counter()
        self.required = []
        self.fills = []
        self.client = px.ProjectXClient(base_url="https://example.test", username="synthetic", api_key="fixture")
        self.client._get_access_token = lambda **_: "fixture"

    def open(self, req, **_):
        path = req.selector
        self.calls[path] += 1
        if path == "/api/History/retrieveBars" and (self.calls[path] == 1 or self.fail):
            raise HTTPError(req.full_url, 401 if self.calls[path] == 1 else 429, "fixture", {}, BytesIO())
        if path.startswith(("/api/Position/", "/api/Order/")):
            self.required.append((path, json.loads(req.data)))
        if path == "/api/Position/closeContract":
            self.fills.append((20100, 20101.25, 2, 244))
        return BytesIO(json.dumps(dict(success=True, errorCode=0, positions=[], orders=[], bars=[],
            contracts=[dict(id=CONTRACT, activeContract=True, symbolId="F.US.MNQ")])).encode())

    def history(self):
        delivery, _ = resolve_market_contract(self.client, contract_id="MNQ", symbol="MNQ", live=False)
        assert delivery == CONTRACT
        self.client.retrieve_bars(contract_id=delivery, live=False, start=AT-timedelta(days=1),
                                  end=AT, unit=2, unit_number=1, limit=500)

    def protect(self):
        self.client.search_open_positions(account_id=1)
        self.client.search_open_orders(account_id=1)
        if not self.fills:
            self.client.close_position(account_id=1, contract_id=CONTRACT)
            self.client.search_open_positions(account_id=1)


def publication():
    feed = qqq_collector.Collector()
    feed.owner = OWNER
    at = AT.timestamp()
    chains = {DAY: ([Option(side, DAY, k, 50+k, .02, .22, at) for side in "CP" for k in range(550, 711)],
                    Counter(C=161, P=161))}
    data = qqq_collector.build([DAY], chains, Quote(630, at-1), CONTRACT, Quote(26145, at-2),
                               41.5, at, feed.intelligence)
    data.update(available=at+1, duration=1)
    feed.publish(data, chains)
    return feed


def detail(feed, poll, compact, reuse, known):
    inputs = terminal_options.qqq_inputs(feed, OWNER, CONTRACT, "auto", AT.timestamp()+2+poll)
    if compact or reuse:
        return terminal_options.terminal_qqq(*inputs, contract=CONTRACT, scope="auto",
                                            detail=not compact, known=known if reuse else None)
    return terminal_options.qqq_detail(*inputs)


def append(path, batch):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        start = clock()
        db.executemany("INSERT INTO tape VALUES(?,?)", batch)
        db.commit()
        return clock()-start


async def replay(desks, fail, path, experiment):
    def enabled(name):
        return experiment in (name, "combined")
    if projectx_budget:
        from app.services.contract_discovery import Discovery
        px.discovery = Discovery(ttl=60 if enabled("discovery") else 0)
        projectx_budget.budget = projectx_budget.RequestBudget()
    def chart_history():
        if experiment == "discovery":
            # Isolate discovery from the congestion policy on the fake transport.
            with patch.object(projectx_budget, "chart_read", return_value=True):
                provider.history()
        else:
            with projectx_budget.consumer("chart") if projectx_budget and enabled("budget") else nullcontext():
                provider.history()
    inputs = list(series())
    provider = Provider(fail)
    feed = publication()
    book = MarketByPriceBook(CONTRACT)
    checks, records, projections = [], [], []
    metrics = defaultdict(list)
    queues = [asyncio.Queue(512) for _ in range(desks)]
    results, online = {}, set()
    losses = Counter()
    route = "/"+secrets.token_hex(16)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE tape(seq INTEGER PRIMARY KEY, payload TEXT)")
    wire_count = 0

    async def viewer(ws):
        nonlocal wire_count
        if ws.request.path not in {route+"/"+str(n) for n in range(desks)}:
            return
        index = int(ws.request.path.split("/")[-1])
        while (await ws.recv()) == "clock":
            await ws.send(json.dumps({"time": clock()}))
        online.add(index)
        q = queues[index]
        while (first := await q.get()) is not None:
            if enabled("batch"):
                from app.main import _depth_frames
                from app.services.display_drain import depth_batch
                batch, ended = await depth_batch(first, q)
                wire = _depth_frames(batch)
            else:
                batch, ended = [first], False
                wire = _serialize_sse_event(first)
            sent = clock()
            receipts = [event["receipt"] for event in batch]
            metrics["queue_age"].extend(sent-at for at in receipts)
            await ws.send(json.dumps(dict(receipts=receipts, wire=wire, slow=any(e["slow"] for e in batch))))
            wire_count += 1
            if ended:
                break
        await ws.send('{"stop":true}')
        results[index] = json.loads(await ws.recv())

    async def deadline(due):
        remaining = due-clock()
        if remaining > 0:
            # asyncio on Windows can wake up one coarse clock tick early.
            await asyncio.to_thread(time.sleep, remaining/1000)
        else:
            await asyncio.sleep(0)
        return max(0, clock()-due)

    async def produce(t):
        # Align each synthetic epoch to this run for real browser freshness checks.
        base = datetime.now(timezone.utc)
        for seq, (ms, row) in enumerate(inputs, 1):
            if seq % 16 == 1 or ms > clock()-t+1:
                await deadline(t+ms)
            receipt = clock()
            metrics["input_lag"].append(max(0, receipt-t-ms))
            if row:
                stamp = (base+timedelta(milliseconds=ms)).isoformat()
                data = book.apply(dict(row, timestamp=stamp))
            else:
                data = book.clear_for_reconnect()
            assert data and data["sequence"] == seq
            event = dict(event="snapshot" if "bids" in data else "update", data=data)
            if seq % 128 == 0:
                checks.append([seq, *levels(book.snapshot())])
            records.append((seq, json.dumps([ms, row], separators=(",", ":"))))
            for q in queues:
                try:
                    q.put_nowait(dict(event, receipt=receipt, slow=seq == 1540))
                except asyncio.QueueFull:
                    losses["viewer"] += 1
        for q in queues:
            await q.put(None)

    async def recorder(t):
        written = 0
        for tick in range(1, 42):
            await deadline(t+tick*100)
            batch = records[written:]
            if batch:
                metrics["commit"].append(await asyncio.to_thread(append, path, batch))
                written += len(batch)
        if written != len(inputs):
            raise RuntimeError("recording backlog")

    async def worker(t):
        for tick in range(40):
            target = t+tick*100
            await deadline(target)
            def read():
                metrics["worker_drift"].append(max(0, clock()-target))
                provider.protect()
            await asyncio.to_thread(read)

    async def heartbeat(t):
        for tick in range(400):
            metrics["loop_lag"].append(await deadline(t+tick*10))

    async def background(t):
        latest = [None]*desks
        for poll in range(12):
            await deadline(t+poll*330)
            for desk in range(desks):
                try:
                    await asyncio.to_thread(chart_history)
                except px.ProjectXClientError as exc:
                    if not fail or exc.status_code != 429:
                        raise
                    losses["optional_history"] += 1
                start = clock()
                known = (latest[desk] or {}).get("publication")
                compact = enabled("overlay") and (experiment != "combined" or desk == 0)
                view = await asyncio.to_thread(detail, feed, poll, compact, enabled("detail"), known)
                payload = json.dumps(view, separators=(",", ":"))
                metrics["options"].append(clock()-start)
                metrics["bytes"].append(len(payload))
                metrics["detail"].append(int(bool(view.get("series"))))
                if view.get("unchanged"):
                    assert known and known == view["publication"]
                else:
                    latest[desk] = view
                snap = latest[desk]["snapshot"]
                projections.append([snap["available"],snap["walls"],snap["flip"]])

    def page(connection, request):
        if request.path == "/":
            response = connection.respond(200, "<!doctype html><body></body>")
            del response.headers["Content-Type"]
            response.headers["Content-Type"] = "text/html"
            return response

    async with serve(viewer, "127.0.0.1", 0, compression=None, max_size=8*1024**2,
                     process_request=page) as server:
        port = server.sockets[0].getsockname()[1]
        proc = await asyncio.create_subprocess_exec("node", "scripts/market-browser.cjs",
                                                     f"ws://127.0.0.1:{port}{route}", str(desks),
                                                     "revision" if enabled("revision") else "reference")
        try:
            async with asyncio.timeout(55):
                while len(online) < desks:
                    if proc.returncode is not None:
                        raise RuntimeError("Chromium fixture exited early")
                    await asyncio.sleep(.02)
                start, cpu = clock(), time.process_time()
                with patch.object(px, "_open_projectx_request", provider.open):
                    await asyncio.gather(*(job(start) for job in (produce, recorder, worker, heartbeat, background)))
                while len(results) < desks:
                    await asyncio.sleep(.01)
                cpu_pct = (time.process_time()-cpu)*100000/(clock()-start)
                if await proc.wait():
                    raise RuntimeError("browser failed")
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    with closing(sqlite3.connect(path)) as db:
        saved = [(seq,json.loads(payload)) for seq,payload in db.execute("SELECT * FROM tape ORDER BY seq")]
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    final = levels(book.snapshot())
    for view in results.values():
        metrics["receipt_to_paint"].extend(view["paints"])
        metrics["depth_sample"].extend(view["costs"])
        losses["viewer"] += view["invalid"]+abs(len(inputs)-len(view["paints"]))
        if view["seq"] != len(inputs) or checks != view["checkpoints"] or final != [view["book"][s] for s in ("bids","asks")]:
            raise RuntimeError(f"book divergence at desk {view['seq']} with {view['invalid']} invalid updates")
    net = sum(round((b-a)*200*q)-fee for a,b,q,fee in provider.fills)
    assert net == 256 and len(provider.required) == 82
    assert not losses["viewer"] and saved == [(n, list(row)) for n,row in enumerate(inputs, 1)]
    return dict(desks=desks, failure=fail, events=len(inputs), wire_messages=wire_count,
                provider=dict(provider.calls), requests=projectx_budget.budget.snapshot() if projectx_budget else [],
                losses=dict(losses, recording=len(inputs)-len(saved)), detail_builds=sum(metrics.pop("detail")),
                option_bytes=sum(metrics.pop("bytes")), ms={k:dist(v) for k,v in metrics.items()},
                python_cpu_one_core_pct=round(cpu_pct,2), peak_python_mib=peak_mib(),
                chromium_heap_mib=round(max(v["heap"] for v in results.values())/1048576,2),
                renders=sum(v["renders"] for v in results.values()),
                samples=sum(v["samples"] for v in results.values()),
                paint_clock_bound_ms=round(max(v["bound"] for v in results.values()),4),
                browser=results[0]["browser"].split("Chrome/")[-1].split()[0],
                invariants=dict(book=digest([checks,final]), required=digest(provider.required),
                                recording=digest(saved), overlays=digest(projections), net_cents=net))


def compare(before, after):
    for key in ("version","input_sha256","hardware"):
        if before[key] != after[key]:
            raise ValueError("incomparable "+key)
    for a,b in zip(before["runs"],after["runs"],strict=True):
        for key in ("desks","failure","events","invariants","browser"):
            if a[key] != b[key]:
                raise ValueError("parity failure "+key)
        if b["losses"].get("viewer") or b["losses"].get("recording"):
            raise ValueError("loss")


async def main(args):
    result = dict(experiment=args.experiment, version=VERSION, input_sha256=digest(list(series())),
                  hardware=dict(os=platform.platform(), cpu=platform.processor(),
                                logical=os.cpu_count(), python=platform.python_version()), runs=[])
    if args.host_clock:
        result["clock"] = await host_clock(args.host_clock)
    with tempfile.TemporaryDirectory() as folder:
        for desks,fail in ((1,False),(2,False),(2,True)):
            row = await replay(desks, fail, Path(folder)/f"{desks}-{fail}.db", args.experiment)
            result["runs"].append(row)
            print(desks, fail, row["wire_messages"], row["provider"], row["ms"]["receipt_to_paint"], flush=True)
    if not __debug__:
        raise RuntimeError("Enable Python assertions to run parity checks")
    if args.compare:
        compare(json.loads(args.compare.read_bytes()), result)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True)+"\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--experiment", default="reference", choices=[
        "reference","budget","discovery","batch","overlay","detail","revision","combined"])
    parser.add_argument("--host-clock", type=Path, help="optional release profile for a read-only UTC sample")
    asyncio.run(main(parser.parse_args()))
