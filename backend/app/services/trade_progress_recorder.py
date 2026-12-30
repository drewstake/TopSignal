"""Independent, read-only subscriptions for locally enrolled accounts.

Socket callbacks only enqueue. HTTP reconciliation and SQLite work have their
own threads and bounded queues; no recording work runs on an execution path.
"""
import asyncio
import logging
from collections import deque
from queue import Empty, Full, Queue
import threading
from time import monotonic, sleep

from ..shutdown import start_stop, timing
from . import projectx_budget, trade_progress_store as store
from .trade_progress import ProgressEngine
from .projectx_client import ProjectXClientError, projectx_error_reason_code
from .projectx_hubs import ProjectXHubRunner

logger = logging.getLogger(__name__)


def _read_with_retry(stop, operation, *args):
    """Retry a complete recorder read on a fresh connection, never a partial write."""
    for attempt in range(4):
        try:
            return operation(*args)
        except Exception as exc:
            if not store.is_busy(exc) or attempt == 3 or stop.is_set():
                raise
            if stop.wait(.05 * 2**attempt):
                raise


def _last_contract(owner, account):
    if store.location().exists():
        with store.connect() as db:
            row = db.execute('SELECT contract FROM trade_progress_positions WHERE owner=? AND account=? '
                             'ORDER BY opened DESC LIMIT 1', (owner, account)).fetchone()
            return row[0] if row else None


class GroupCommitter:
    """One durable commit for concurrently waiting, still account-scoped batches.

    An account writer waits until its batch commits or rolls back, so its engine
    cannot mutate pending observations during serialization. Socket callbacks
    continue to use each account's existing bounded event queue.
    """
    def __init__(self):
        self.queue = Queue(maxsize=32)
        self.halt = threading.Event()
        self.lifecycle = threading.Lock()
        self.thread = threading.Thread(target=self.run, name='trade-progress-commit', daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        with self.lifecycle:
            self.halt.set()
        self.thread.join(timeout=5)
        return not self.thread.is_alive()

    def flush(self, engine, **kwargs):
        request = dict(engine=engine, kwargs=kwargs, done=threading.Event(), error=None)
        with self.lifecycle:
            if self.halt.is_set() or not self.thread.is_alive():
                raise RuntimeError('Trade progress committer is not running')
            try:
                self.queue.put_nowait(request)
            except Full as exc:
                raise RuntimeError('Trade progress commit queue is full') from exc
        # Do not time out and retry a transaction whose outcome is still unknown.
        # This has the same fsync lifetime as direct SQLite commit; queued input
        # remains bounded and shutdown keeps the manager lease until it finishes.
        request['done'].wait()
        if request['error'] is not None:
            raise request['error']

    def run(self):
        while not self.halt.is_set() or not self.queue.empty():
            try:
                first = self.queue.get(timeout=.1)
            except Empty:
                continue
            requests = [first]
            until = monotonic()+.05
            while len(requests) < 32:
                remaining = until-monotonic()
                if remaining <= 0:
                    break
                try:
                    requests.append(self.queue.get(timeout=remaining))
                except Empty:
                    break
            try:
                with store.connect(write=True) as db:
                    for request in requests:
                        request['engine'].write_pending(db, **request['kwargs'])
                for request in requests:
                    request['engine'].accept_commit()
            except Exception as exc:
                for request in requests:
                    request['error'] = exc
            finally:
                for request in requests:
                    request['done'].set()


class RecordingTracker:
    """The hub's small tracker interface, with no execution lifecycle sink."""
    def __init__(self, worker):
        self.worker = worker
        self.contracts = frozenset()
        self.warm_only = frozenset()

    def active_contracts(self):
        return set(self.contracts)

    def reset_observations(self):
        # on_connection records the gap; retain subscriptions until reconciliation.
        pass

    def ingest_market_event(self, payload):
        self.worker.submit("quote", dict(payload))

    def ingest_position_event(self, payload, **_scope):
        self.worker.submit("position", dict(payload))


class _RecorderStopping(Exception):
    pass


class _RecorderStarts:
    """One owner's passive recorder threads. No lock spans a wait or network call."""

    def __init__(self, interval):
        self.interval = interval
        self.lock = threading.Lock()
        self.next_start = 0.
        self.recovery_until = 0.

    def slow_snapshots(self, retry_after=None):
        # Disconnects wake all affected accounts. Spread passive reads without
        # holding up the worker or its protection reads. A shorter hint on a
        # second failed read must not shorten the first cooldown.
        with self.lock:
            now = monotonic()
            self.next_start = max(self.next_start, now+(retry_after or 0.))
            self.recovery_until = max(self.recovery_until, self.next_start+15)

    def wait(self, stopping, deadline=None):
        while not stopping.is_set():
            with self.lock:
                now = monotonic()
                delay = self.next_start - now
                if delay <= 0:
                    gap = max(.75, self.interval) if now < self.recovery_until else self.interval
                    self.next_start = now + gap
                    return True
            stopping.wait(min(delay, deadline.remaining()) if deadline else delay)
        return False


class AccountRecordingHub(ProjectXHubRunner):
    """Some user events supply the account as a separate SignalR argument."""

    def _user_session(self):
        # Called in the hub's executor on both startup and reconnect. Pace
        # after authentication so a shared login cannot release a burst.
        worker = self._tracker.worker
        if worker.quiescing.is_set():
            raise asyncio.CancelledError
        session = super()._user_session()
        if worker.market is not None and not worker.market.user_starts.wait(worker.quiescing):
            raise asyncio.CancelledError
        return session

    def _dispatch_signalr_invocation(self,stream_kind,frame):
        args=frame.get("arguments")
        target=str(frame.get("target","")).casefold()
        if (stream_kind=="user" and target in {"gatewayusertrade","gatewayuserorder","gatewayuserposition"}
                and isinstance(args,list) and len(args)==2 and isinstance(args[1],dict)):
            account,payload=args
            if isinstance(account,(str,int)) and not isinstance(account,bool):
                if str(account)!=str(self._account_id) or str(payload.get("accountId",account))!=str(account):
                    return
                frame=dict(frame,arguments=[dict(payload,accountId=self._account_id)])
        super()._dispatch_signalr_invocation(stream_kind,frame)


class LifecycleQueue(Queue):
    """One receipt order with space reserved for non-price callbacks."""
    def __init__(self, quote_limit=20000, reserve=2048):
        super().__init__(quote_limit + reserve)
        self.quote_limit = quote_limit

    def _put(self, item):
        if item[0] == "quote" and self._qsize() >= self.quote_limit:
            # At saturation a newer quote may supersede the tail, never
            # a lifecycle observation or a price preceding one.
            kind, previous, _ = self.queue[-1]
            if kind == "quote" and previous.get("contractId") == item[1].get("contractId"):
                self.queue[-1] = item
            raise Full
        super()._put(item)

    def compact(self):
        """Writer only. Retain the latest mark per delivery at its original position."""
        with self.mutex:
            prices = set()
            keep = deque()
            for event in reversed(self.queue):
                if event[0] == "quote":
                    contract = event[1].get("contractId")
                    if contract in prices:
                        continue
                    prices.add(contract)
                keep.appendleft(event)
            removed = len(self.queue) - len(keep)
            self.queue = keep
            self.unfinished_tasks -= removed
            return removed


class AccountRecorder:
    def __init__(self, owner, account, points, client_factory, *, market=None, committer=None):
        from .projectx_streaming_runtime import StreamingRuntime
        self.owner, self.account, self.points = owner, account, points
        self.client_factory = client_factory
        self.market = market
        self.planned_contracts = frozenset()
        # Warm the last traded contract while flat so quotes can precede the next order.
        self.stop_event = threading.Event()
        self.last_contract = _read_with_retry(self.stop_event, _last_contract, owner, account)
        self.committer = committer
        self.queue = LifecycleQueue()
        self.quiescing = threading.Event()
        self.shutdown_slot = None
        self.overflow = threading.Event()
        self.refresh = threading.Event()
        self.metrics_lock = threading.Lock()
        self.metrics = dict(process_started_at=store.now(), queue_overflow_events=0,
            discarded_after_overflow=0, discarded_after_write_failure=0,
            coalesced_quotes=0, lost_lifecycle_events=0, last_loss_at=None, first_loss_at=None,
            snapshot_failures=0, snapshot_successes=0, reconnects=0,
            commit_failures=0, commit_busy_retries=0, last_write_error=None,
            last_commit_seconds=None, max_commit_seconds=0,
            last_successful_write=None, last_snapshot_success=None)
        self.seen_connections = set()
        self.tracker = RecordingTracker(self)
        self.runtime = StreamingRuntime(tracker=self.tracker, runner=AccountRecordingHub(
            tracker=self.tracker, client_factory=client_factory, user_id=owner, account_id=account,
            market_hub_url="" if market else "https://rtc.topstepx.com/hubs/market", track_positions=True,
            # The worker has the first reconnect. Keep per-owner spacing too.
            reconnect_base_seconds=2. if market else 1.,
            on_connection=self.connection,
            on_archive_event=self.broker_event))
        self.thread = threading.Thread(target=self.run, name="trade-progress-writer", daemon=True)
        self.snapshot_thread = threading.Thread(target=self.reconcile, name="trade-progress-snapshot", daemon=True)

    def broker_event(self, kind, payload):
        topic = {"GatewayUserTrade":"fill", "GatewayUserOrder":"order"}.get(kind)
        if topic:
            self.submit(topic,dict(payload))

    def submit(self, kind, payload):
        if self.quiescing.is_set() and kind == "quote":
            return
        try:
            self.queue.put_nowait((kind, payload, store.now()))
        except Full:
            with self.metrics_lock:
                self.metrics['queue_overflow_events'] += 1
                self.metrics['coalesced_quotes' if kind == 'quote' else 'lost_lifecycle_events'] += 1
                self.metrics['last_loss_at'] = store.now()
                self.metrics['first_loss_at'] = self.metrics['first_loss_at'] or self.metrics['last_loss_at']
            self.overflow.set()
            self.refresh.set()

    def connection(self, stream, reason):
        if reason.startswith('connected'):
            with self.metrics_lock:
                self.metrics['reconnects'] += stream in self.seen_connections
                self.seen_connections.add(stream)
        elif stream == "user" and self.market is not None:
            self.market.snapshot_starts.slow_snapshots()
        self.submit("connection", (stream, reason.startswith("connected")))
        self.refresh.set()

    def connection_states(self):
        states = dict(self.runtime.runner.stream_states)
        if self.market:
            states['market'] = self.market.runtime.runner.stream_states.get('market', 'disconnected')
        return states

    def start(self):
        self.thread.start()
        self.runtime.start()
        self.snapshot_thread.start()

    def request_stop(self):
        self.quiescing.set()
        self.refresh.set()

    def stop(self):
        self.request_stop()
        began = monotonic()
        stopped = self.runtime.stop()
        timing("progress_user_socket", began, complete=stopped, worker_id=self.shutdown_slot)
        began = monotonic()
        self.snapshot_thread.join(timeout=20)
        timing("progress_snapshot_join", began, complete=not self.snapshot_thread.is_alive(),
               worker_id=self.shutdown_slot)
        if not stopped or self.snapshot_thread.is_alive():
            return False
        # Keep the writer alive until the last user callback and in-flight
        # reconciliation have been admitted. The manager still owns the lock.
        began = monotonic()
        self.stop_event.set()
        self.thread.join(timeout=5)
        timing("progress_writer", began, complete=not self.thread.is_alive(), worker_id=self.shutdown_slot)
        return stopped and not self.thread.is_alive() and not self.snapshot_thread.is_alive()

    def _wait_for_snapshot(self, deadline):
        if self.market is not None and not self.market.snapshot_starts.wait(self.quiescing, deadline):
            raise _RecorderStopping

    def reconcile(self):
        while not self.stop_event.is_set() and not self.quiescing.is_set():
            self.refresh.clear()
            if self.quiescing.is_set():
                return
            started = store.now()
            began = monotonic()
            try:
                client = self.client_factory()
                with projectx_budget.progress_snapshot(self._wait_for_snapshot):
                    rows = client.search_open_positions(account_id=self.account)
                with self.metrics_lock:
                    self.metrics['snapshot_successes'] += 1
                    self.metrics['last_snapshot_success'] = store.now()
                self.submit("snapshot", ([row["raw_payload"] for row in rows], started))
            except _RecorderStopping:
                return
            except Exception as exc:
                with self.metrics_lock:
                    self.metrics['snapshot_failures'] += 1
                self.submit("gap", "position_snapshot_failed")
                # Never include the exception text, request URL or account.
                cause = exc.__cause__
                reset = isinstance(getattr(cause, "reason", cause), ConnectionResetError)
                provider = isinstance(exc, ProjectXClientError)
                status = exc.status_code if provider and type(exc.status_code) is int else None
                if self.market is not None and status in (429, 502, 503, 504):
                    self.market.snapshot_starts.slow_snapshots(exc.retry_after_seconds)
                logger.warning("trade_progress_snapshot_failed error_type=%s status_code=%s "
                               "reason=%s reset=%s elapsed_ms=%d",
                               type(exc).__name__, status, projectx_error_reason_code(exc) if provider else "local",
                               reset, round((monotonic()-began)*1000))
                if self.quiescing.is_set():
                    timing("progress_snapshot_read", began, error=exc, worker_id=self.shutdown_slot)
            else:
                if self.quiescing.is_set():
                    timing("progress_snapshot_read", began, worker_id=self.shutdown_slot)
            self.refresh.wait(15)

    def flush(self, engine, **kwargs):
        # A rolled-back BUSY transaction has not lost the engine's pending
        # events. Retry that exact batch before draining more callbacks. Both
        # waits and attempts are bounded; disk/schema errors still fail closed.
        for attempt in range(4):
            try:
                if self.committer is not None:
                    return self.committer.flush(engine, **kwargs)
                return engine.flush(**kwargs)
            except Exception as exc:
                with self.metrics_lock:
                    self.metrics['last_write_error'] = dict(
                        at=store.now(), type=type(exc).__name__,
                        sqlite_code=getattr(exc, 'sqlite_errorcode', None))
                if not store.is_busy(exc) or attempt == 3 or self.stop_event.is_set():
                    raise
                with self.metrics_lock:
                    self.metrics['commit_busy_retries'] += 1
                if self.stop_event.wait(.05 * 2**attempt):
                    raise

    def run(self):
        engine = None
        last_flush = last_disk = 0
        storage_error = False
        stopping_failures = 0
        retry_commit = None
        while not self.stop_event.is_set() or not self.queue.empty() or retry_commit is not None:
            try:
                at = store.now()
                if retry_commit is not None:
                    # The transaction rolled back. Retry the same engine buffers
                    # before admitting more work or advancing receipt cursors.
                    self.flush(engine, **retry_commit)
                    retry_commit = None
                    engine.gap("storage_failure", store.now())
                    self.refresh.set()
                    last_flush = 0
                if engine is None or at-last_disk>=10:
                    _read_with_retry(self.stop_event, store.verify_destination)
                    last_disk = at
                if engine is None:
                    engine = _read_with_retry(self.stop_event, ProgressEngine, self.owner, self.account, self.points)
                    if self.market:
                        engine.shared_quote = self.market.quote_at
                    if storage_error:
                        engine.gap("storage_failure", at)
                        storage_error = False
                        self.refresh.set()
                    engine.connected = {k: v == "connected" for k,v in self.connection_states().items()}
                    for key in ("market", "user"):
                        engine.connected.setdefault(key, False)
                if self.overflow.is_set() or (self.stop_event.is_set() and self.queue.qsize() > 2000):
                    self.overflow.clear()
                    discarded = self.queue.compact()
                    with self.metrics_lock:
                        self.metrics["coalesced_quotes"] += discarded
                        self.metrics["discarded_after_overflow"] += discarded
                    engine.gap("queue_overflow", at)
                    self.refresh.set()
                # Bound each drain so prices never starve periodic sampling/commits.
                critical = False
                for _ in range(2000):
                    try:
                        kind, payload, received = self.queue.get_nowait()
                    except Empty:
                        break
                    critical |= kind != "quote"
                    if kind == "connection":
                        engine.connection(*payload, received)
                    elif kind == "snapshot":
                        engine.snapshot(*payload, received)
                    elif kind == "gap":
                        engine.gap(payload, received)
                    else:
                        getattr(engine, kind)(payload, received)
                # Queue loss must not leave a stale "connected" value behind.
                # The runner's current state is authoritative for sampling now.
                for stream in ("market", "user"):
                    connected = self.connection_states().get(stream) == "connected"
                    if connected != engine.connected.get(stream):
                        engine.connection(stream, connected, store.now())
                if not self.queue.empty():
                    # Don't label an old queued price as current, or stamp
                    # future periodic samples ahead of queued lifecycle events.
                    engine.gap("recorder_backlog", at)
                    self.refresh.set()
                else:
                    engine.tick(store.now())
                if engine.active:
                    self.last_contract = next(reversed(engine.active))
                warm = {self.last_contract} if self.last_contract else set()
                self.tracker.contracts = frozenset(warm.union(engine.active, self.planned_contracts, engine.working_orders.values()))
                self.tracker.warm_only = self.tracker.contracts - engine.active.keys()
                for contract in set(engine.books) - self.tracker.contracts:
                    engine.books.pop(contract,None)
                if critical or at-last_flush>=1 or self.stop_event.is_set():
                    healthy = all(engine.connected.values()) and engine.reconciled and not self.overflow.is_set()
                    if healthy and any(engine.observation(s, store.now())["issue"] for s in engine.active.values()):
                        healthy = False
                    with self.queue.mutex:
                        oldest = max(0, store.now()-self.queue.queue[0][2]) if self.queue.queue else 0
                        queued = len(self.queue.queue)
                    with self.metrics_lock:
                        diagnostics = dict(self.metrics, observed_at=store.now(), queued_events=queued,
                            oldest_queued_seconds=oldest, active_positions=len(engine.active),
                            positions_without_fresh_mark=sum(bool(engine.observation(s,store.now())['issue']) for s in engine.active.values()),
                            coverage_ready=healthy)
                    began = monotonic()
                    retry_commit = dict(error=None if healthy else "stream_or_position_coverage_unavailable",
                                        diagnostics=diagnostics)
                    try:
                        self.flush(engine, **retry_commit)
                        retry_commit = None
                    except Exception:
                        with self.metrics_lock:
                            self.metrics['commit_failures'] += 1
                        raise
                    with self.metrics_lock:
                        elapsed = monotonic()-began
                        self.metrics.update(last_commit_seconds=elapsed,
                            max_commit_seconds=max(elapsed,self.metrics['max_commit_seconds']),
                            last_successful_write=store.now())
                    last_flush = store.now()
                self.stop_event.wait(.05)
            except Exception as exc:
                logger.error("trade_progress_recording_failed error_type=%s sqlite_code=%s",
                             type(exc).__name__, getattr(exc, 'sqlite_errorcode', None))
                if retry_commit is None:
                    storage_error = True
                    engine = None
                if self.stop_event.is_set():
                    stopping_failures += 1
                    if stopping_failures >= 3:
                        logger.error("trade_progress_shutdown_gap queued=%s pending_commit=%s at=%s",
                                     self.queue.qsize(), retry_commit is not None, store.now())
                        return
                self.stop_event.wait(2)
        if engine is not None:
            began = monotonic()
            try:
                _read_with_retry(self.stop_event, store.verify_destination)
                engine.gap("recorder_stopped", store.now())
                self.flush(engine, error="recorder_stopped")
            except Exception as exc:
                timing("progress_final_flush", began, error=exc, worker_id=self.shutdown_slot)
                logger.error("trade_progress_final_flush_failed error_type=%s", type(exc).__name__)
            else:
                timing("progress_final_flush", began, worker_id=self.shutdown_slot)


class SharedRecorderMarket:
    """One quote subscription per owner/contract, shared only across that owner.

    Positions and fills remain account-scoped. This does not substitute the
    valuation stream for the separate depth/exit-study experiment evidence.
    """
    def __init__(self, owner, client_factory):
        from .projectx_streaming_runtime import StreamingRuntime
        self.owner = owner
        self.books = {}
        self.book_lock = threading.Lock()
        # Separate from the worker, Market Hub and the provider request budget.
        self.user_starts = _RecorderStarts(1.)
        self.snapshot_starts = _RecorderStarts(.15)
        self.workers = ()  # Copy-on-write tuple: callbacks never hold manager locks.
        self.runtime = StreamingRuntime(tracker=self, runner=ProjectXHubRunner(
            tracker=self,client_factory=client_factory,user_id=owner,user_hub_url="",
            # Leave the first reconnects to worker depth and the independent recorder.
            reconnect_base_seconds=4.,
            market_hub_url="https://rtc.topstepx.com/hubs/market",track_positions=True,on_connection=self.connection))

    def add(self, worker):
        if worker.owner != self.owner:
            raise ValueError('Market sharing requires the same credential owner')
        self.workers = (*self.workers, worker)

    def remove(self, worker):
        self.workers = tuple(w for w in self.workers if w is not worker)

    def active_contracts(self):
        contracts = set().union(*(w.tracker.contracts for w in self.workers))
        with self.book_lock:
            for contract in self.books.keys()-contracts:
                del self.books[contract]
        return contracts

    def reset_observations(self):
        pass  # Connection callback and live stream-state checks record gaps.

    def connection(self, stream, reason):
        if stream=="market" and not reason.startswith("connected"):
            self.snapshot_starts.slow_snapshots()
            with self.book_lock:
                self.books.clear()
        for worker in self.workers:
            worker.connection(stream,reason)

    def ingest_market_event(self, payload):
        from .streaming_pnl_tracker import parse_quote_trade
        from .trade_progress import paired_quote
        contract=payload.get('contractId')
        update=parse_quote_trade(payload)
        if update:
            q=paired_quote(payload,update.timestamp.timestamp(),store.now())
            if q:
                with self.book_lock:
                    book=self.books.setdefault(contract,deque(maxlen=256))
                    if not book or q['timestamp']>=book[-1]['timestamp']:
                        book.append(q)
        for worker in self.workers:
            if contract in worker.tracker.contracts and contract not in worker.tracker.warm_only:
                worker.submit('quote',dict(payload))


    def quote_at(self,contract,event_time,received):
        with self.book_lock:
            return next((q for q in reversed(self.books.get(contract,()))
                         if q['received']<=received and 0<=event_time-q['timestamp']<=2),None)


class TradeProgressRecorder:
    def __init__(self, session_factory, client_factory):
        self.session_factory, self.client_factory = session_factory, client_factory
        self.stop_event = threading.Event()
        self.thread = None
        self.workers = {}
        self.markets = {}

    def start(self):
        self.thread = threading.Thread(target=self.run, name="trade-progress-manager", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=35)
        return self.thread is None or not self.thread.is_alive()

    def client(self, owner):
        with self.session_factory() as db:
            client = self.client_factory(db, user_id=owner)
            client.timeout_seconds = min(client.timeout_seconds, 15)
            return client

    def run(self):
        from .historical_trade_excursions import recorder_lock
        while not self.stop_event.is_set():
            try:
                if _read_with_retry(self.stop_event, store.scopes):
                    _read_with_retry(self.stop_event, store.verify_destination)
                    with recorder_lock(store.location().with_suffix(".lock")) as acquired:
                        if acquired:
                            # Keep the WAL open across batches. No active read
                            # transaction, so checkpoints can still advance.
                            with store.connect() as anchor:
                                anchor.execute("SELECT count(*) FROM trade_progress_scopes").fetchone()
                                self.run_owned()
            except Exception as exc:
                logger.error("trade_progress_manager_failed error_type=%s sqlite_code=%s",
                             type(exc).__name__, getattr(exc, 'sqlite_errorcode', None))
            self.stop_event.wait(5)

    def run_owned(self):
        from ..models import Account
        from .instruments import build_point_value_lookup, load_instrument_specs
        committer = GroupCommitter()
        committer.start()
        try:
            while not self.stop_event.is_set():
                wanted = set()
                for owner, account in _read_with_retry(self.stop_event, store.scopes):
                    if self.stop_event.is_set():
                        return
                    with self.session_factory() as db:
                        valid = db.query(Account.id).filter(Account.user_id==owner, Account.external_id==str(account),
                            Account.provider=="projectx", Account.trade_data_source=="projectx").first()
                        points = build_point_value_lookup(load_instrument_specs(db)) if valid else {}
                    if valid:
                        wanted.add((owner,account))
                        if (owner,account) not in self.workers:
                            if owner not in self.markets:
                                self.markets[owner] = SharedRecorderMarket(owner,lambda owner=owner:self.client(owner))
                            market = self.markets[owner]
                            worker = AccountRecorder(owner,account,points,lambda owner=owner: self.client(owner),
                                                     market=market,committer=committer)
                            market.add(worker)
                            self.workers[owner,account] = worker
                            worker.start()
                        else:
                            self.workers[owner,account].runtime.start()
                        from .trade_capture import pending_plans
                        self.workers[owner,account].planned_contracts = frozenset(
                            plan['contract'] for plan in _read_with_retry(self.stop_event, pending_plans, owner, account))
                if self.stop_event.is_set():
                    return
                for key in list(self.workers):
                    if key not in wanted and self.workers[key].stop():
                        self.markets[key[0]].remove(self.workers[key])
                        del self.workers[key]
                for owner in list(self.markets):
                    market = self.markets[owner]
                    if market.workers:
                        market.runtime.start()
                    elif market.runtime.stop():
                        del self.markets[owner]
                self.stop_event.wait(5)
        finally:
            self._drain_recorders(committer)

    def _drain_recorders(self, committer):
        # Fence every refresh before a disconnect callback can request a new
        # read. Existing reads and lifecycle events still go to live writers.
        workers = list(self.workers.values())
        for slot, worker in enumerate(workers, 1):
            worker.shutdown_slot = slot
            worker.request_stop()
        for worker in workers:
            worker.runtime.request_stop()
        for market in self.markets.values():
            market.runtime.request_stop()

        # The shared connection can fan out a final disconnect to every writer.
        # Reap it first, while every account still accepts lifecycle events.
        self._reap("progress_market", [(slot, market.runtime.stop)
                                      for slot, market in enumerate(self.markets.values(), 1)])
        self._reap("progress_account", [(w.shutdown_slot, w.stop) for w in workers])
        self.workers.clear()
        self.markets.clear()
        self._reap("progress_committer", [(None, committer.stop)])

    @staticmethod
    def _reap(stage, pending):
        # Bounded daemon joiners, never concurrent attempts on the same handle.
        # A timeout or error retains the manager lock and WAL anchor for retry.
        while pending:
            retry = []
            for offset in range(0, len(pending), 8):
                jobs = []
                for slot, stop in pending[offset:offset+8]:
                    try:
                        jobs.append((slot, stop, start_stop(stage, stop, worker_id=slot)))
                    except RuntimeError:
                        # No joiner available. Retain ownership and try again.
                        retry.append((slot, stop))
                for slot, stop, job in jobs:
                    try:
                        if job.result():
                            continue
                    except Exception as exc:
                        logger.error("trade_progress_stop_failed error_type=%s", type(exc).__name__)
                    retry.append((slot, stop))
            pending = retry
            if pending:
                sleep(.1)
