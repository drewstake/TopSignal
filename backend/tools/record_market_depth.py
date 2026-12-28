"""Independent paper-only continuous recorder, using a read-only market client."""
import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Full, Queue
from threading import Lock, Thread
import shutil

SUBSCRIPTION_TIMEOUT_SECONDS = 15
TRANSPORT_TIMEOUT_SECONDS = 45
MAX_RECORDING_BYTES = 250 * 1024**3


def validate_bounds(config, *, seconds=0):
    """An explicit null disables age review; size and free-space limits remain."""
    review_days = config['review_after_days']
    if not (type(config['max_bytes']) is int and 32*1024**2 <= config['max_bytes'] <= MAX_RECORDING_BYTES
            and type(config['reserve_bytes']) is int and config['reserve_bytes'] >= 5*1024**3
            and (review_days is None or type(review_days) is int and 1 <= review_days <= 30)
            and type(config['segment_seconds']) is int and 1 <= config['segment_seconds'] <= 300
            and type(seconds) is int and seconds >= 0):
        raise ValueError('Invalid bounds')

if __package__:
    from .depth_recording import SegmentRecorder, StorageLimit, atomic_json, inventory, utc, verify_segments
else:
    from depth_recording import SegmentRecorder, StorageLimit, atomic_json, inventory, utc, verify_segments


class StatusPublisher:
    """A blocked health-file reader must not tear down a durable market feed."""
    def __init__(self):
        self.failures = 0
        self.last_error = None

    def write(self, path, value):
        value = dict(value, status_publication=dict(failures=self.failures, last_error=self.last_error))
        try:
            atomic_json(path, value)
            return True
        except PermissionError as error:
            self.failures += 1
            self.last_error = dict(at=utc(), file=Path(path).name, type=type(error).__name__,
                                   errno=error.errno, winerror=getattr(error, 'winerror', None))
            # Raw receipts and disk-capacity checks retain their fatal handling.
            # Failed status stays stale; the next successful publication reports
            # the failure counter. No exception text or credentials are logged.
            return False


def _wall():
    return datetime.now(timezone.utc).timestamp()


class CapacityMonitor:
    """One bounded inventory job; never scan the archive on the socket thread.

    A full inventory walks every retained file. On the recording disk that walk
    ran for most of every 30-second interval and, whenever one exceeded 90
    seconds, ended the recorder until the scheduler started it again. Those
    restarts leave gaps in recorded history.

    The limits are unchanged and stay enforced between walks. Every uncompressed
    byte written since the last walk STARTED is charged against its result (a
    deliberate overestimate), free space is read from the volume on every check,
    and review age is measured from the oldest file already seen. A slow or
    failed walk is reported and retried. Capture stops only when no walk has
    completed within the stale limit, never silently waiving the limits.
    """
    STALL_SECONDS = 90
    RESTART_ALLOWANCE = 256 * 1024**2

    def __init__(self, root, config, *, cache=None, clock=None):
        self.root, self.config = root, config
        self.clock = clock or (lambda: time.monotonic())  # resolved per call
        self.interval = min(3600, max(30, int(config.get('capacity_scan_interval_seconds', 900))))
        self.stale_after = min(86400, max(self.interval*2, int(config.get('capacity_scan_stale_seconds', 21600))))
        self.cache = Path(cache) if cache else None
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='depth-capacity')
        self.pending = None
        self.baseline = self.scan_bytes = self.failures = self.allowance = 0
        self.last_error = None
        self.started = self.clock()
        cached = self._cached()
        if cached is None:
            self.value = self._scan()
            self.completed = self.clock()
            self.completed_wall = _wall()
            self.last_scan_seconds = self.completed - self.started
            self._remember()
            self.next = self.completed + self.interval
        else:
            # A recent result from the previous run avoids a blocking walk before
            # reconnecting. Charge a fixed allowance for whatever that run wrote
            # after its last walk, and refresh in the background immediately.
            self.value, age = cached
            self.completed = self.clock() - age
            self.completed_wall = _wall() - age
            self.last_scan_seconds = self.value.pop('scan_seconds', None)
            self.allowance = self.RESTART_ALLOWANCE
            self.next = self.clock()

    def _cached(self):
        try:
            saved = json.loads(self.cache.read_text(encoding='utf-8'))
            age = _wall() - float(saved['at'])
            value = saved['value']
            if not 0 <= age < self.stale_after or saved['root'] != str(self.root) or type(value['bytes']) is not int:
                return None
            return value, age
        except (AttributeError, OSError, ValueError, KeyError, TypeError):
            return None

    def _remember(self):
        if self.cache is None:
            return
        try:
            atomic_json(self.cache, dict(at=self.completed_wall, root=str(self.root),
                                         value=dict(self.value, scan_seconds=self.last_scan_seconds)))
        except OSError:
            pass  # Convenience only; the next start performs a full walk.

    def _scan(self):
        # Sealing atomically renames .partial files while this read-only scan is
        # running. Retry that specific race, without concealing other I/O errors.
        for attempt in range(3):
            try:
                return inventory(self.root, max_bytes=self.config['max_bytes'], reserve_bytes=self.config['reserve_bytes'],
                                 max_age_days=self.config['review_after_days'])
            except FileNotFoundError:
                if attempt == 2:
                    raise

    def check(self, written=0, *, opening=False):
        now = self.clock()
        if self.pending and self.pending.done():
            try:
                self.value = self.pending.result()
            except Exception as exc:
                self.failures += 1
                self.last_error = type(exc).__name__
                self.next = now + min(self.interval, 60*self.failures)
            else:
                self.baseline, self.allowance, self.failures, self.last_error = self.scan_bytes, 0, 0, None
                self.completed, self.completed_wall = now, _wall()
                self.last_scan_seconds = now - self.started
                self.next = now + self.interval
                self._remember()
            self.pending = None
        if self.pending is None and now >= self.next:
            self.scan_bytes, self.started = written, now
            self.pending = self.pool.submit(self._scan)
        value = dict(self.value, scan_seconds=self.last_scan_seconds, scan_pending=self.pending is not None,
                     scan_age_seconds=now - self.completed, scan_interval_seconds=self.interval,
                     scan_stalled=self.pending is not None and now - self.started > self.STALL_SECONDS,
                     scan_failures=self.failures, scan_error=self.last_error)
        growth = max(0, written - self.baseline) + self.allowance
        value['uncompressed_growth_allowance'] = growth
        value['free_bytes'] = shutil.disk_usage(self.root).free
        # A restart may reuse an inventory made under the previous policy.
        # Report and enforce the current protected config immediately.
        value.update(budget_bytes=self.config['max_bytes'], reserve_bytes=self.config['reserve_bytes'],
                     review_after_days=self.config['review_after_days'])
        oldest = value.get('oldest_mtime')
        value['blocked_reason'] = (
            'recording_budget_reached' if value['bytes'] + growth + 32*1024**2 > self.config['max_bytes'] else
            'disk_free_reserve' if value['free_bytes'] < self.config['reserve_bytes'] + 32*1024**2 else
            'retention_review_due' if self.config['review_after_days'] is not None and oldest is not None
                and _wall() - oldest > self.config['review_after_days']*86400 else
            'capacity_check_stale' if now - self.completed > self.stale_after else None)
        return value

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)


class ProcessLock:
    def __init__(self,path):self.path=Path(path);self.handle=None
    def __enter__(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.handle=self.path.open('a+b')
        if self.handle.tell()==0:self.handle.write(b'0');self.handle.flush()
        self.handle.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(self.handle.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(self.handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:self.handle.close();raise RuntimeError('Recorder already running')
        return self
    def __exit__(self,*args):self.handle.close()


def load_context(config):
    if __package__:
        from .recorder_startup import load_context as local_context
    else:
        from recorder_startup import load_context as local_context
    return local_context(config)


class OrderedCapture:
    """One bounded FIFO per writer. Only the raw writer assigns receipt indexes."""
    def __init__(self, raw, totals=None, *, limit=8192, byte_limit=16*1024**2,
                 totals_limit=8192, totals_byte_limit=16*1024**2):
        if totals_limit <= 0 or totals_byte_limit <= 0:
            raise ValueError("Invalid totals queue bounds")
        self.raw, self.pair = raw, totals
        self.events = Queue(limit)
        self.byte_limit = byte_limit
        self.queued_bytes = 0
        self.lock = Lock()
        self.failure = self.loss = self.totals_failure = None
        self.dropped = self.skipped = 0
        self.derived = Queue(totals_limit)
        self.totals_byte_limit = totals_byte_limit
        self.totals_bytes = self.totals_gaps = self.last_skipped_index = 0
        self.pending_gap = None
        self.totals_lock = Lock()
        self.derive_thread = None
        if totals:
            self.derive_thread = Thread(target=self._derive, daemon=True)
            self.derive_thread.start()
        self.writer = Thread(target=self._write, daemon=True)
        self.writer.start()

    def _queue_totals(self, event, size):
        # Only the raw writer produces here. Never wait for optional disk I/O.
        with self.totals_lock:
            if self.totals_failure:
                self.skipped += 1
                return
            try:
                if self.totals_bytes + size > self.totals_byte_limit:
                    raise Full
                self.derived.put_nowait((self.pending_gap, event, size))
            except Full:
                self.skipped += 1
                self.last_skipped_index = event["index"]
                if self.pending_gap is None:
                    self.totals_gaps += 1
                    # This boundary belongs only to the derived stream. Keep
                    # the first missed receipt's clocks and no market payload.
                    self.pending_gap = dict(event, kind="gap", provider_at=None,
                                            payload=dict(reason="totals_backlog", first_index=event["index"]))
                self.pending_gap["payload"].update(last_index=event["index"], through=event["received_at"])
            else:
                self.totals_bytes += size
                self.pending_gap = None

    def _derive(self):
        try:
            while True:
                try:
                    gap, event, size = self.derived.get(timeout=0.5)
                except Empty:
                    self.pair.totals.tick()
                    continue
                with self.totals_lock:
                    self.totals_bytes -= size
                if gap is not None:
                    # Reset the book, trades, path extrema and rolling features
                    # before accepting any input from the other side of a loss.
                    self.pair.derive(gap)
                if event is None:
                    break
                self.pair.derive(event)
        except Exception as exc:
            with self.totals_lock:
                self.totals_failure = type(exc).__name__
                self.skipped += 1
        finally:
            try:
                self.pair.totals.close()
            except Exception as exc:
                self.totals_failure = type(exc).__name__

    def _write(self):
        try:
            while True:
                try:
                    item = self.events.get(timeout=0.5)
                except Empty:
                    self.raw.tick()
                    continue
                if item is None:
                    break
                if item == "seal":
                    self.raw.seal()
                    continue
                args, stamps, size = item
                with self.lock:
                    self.queued_bytes -= size
                before = self.raw.index
                try:
                    event = self.raw.append(*args, **stamps)
                except ValueError:
                    if self.raw.index != before:
                        raise
                    event = self.raw.append(args[0], "gap", {"reason": "invalid_or_oversized_payload"}, **stamps)
                if self.pair:
                    self._queue_totals(event, size)
            self.raw.close()
        except Exception as exc:
            self.failure = exc

    def check(self):
        if self.failure:
            raise self.failure

    def _put(self, item):
        while True:
            self.check()
            try:
                self.events.put(item, timeout=0.1)
                return
            except Full:
                continue

    def _gap(self, wait=False):
        if self.loss:
            contract, stamps, data = self.loss
            item = ((contract, "gap", data), stamps, 0)
            if wait:
                self._put(item)
            else:
                self.events.put_nowait(item)
            self.loss = None

    def append(self, contract, kind, payload, *, received_at=None, monotonic_ns=None):
        self.check()
        stamps = dict(received_at=received_at or utc(),
                      monotonic_ns=time.monotonic_ns() if monotonic_ns is None else monotonic_ns)
        if kind in {"depth", "quote", "trade"} and payload.get("contractId", contract) != contract:
            kind, payload = "gap", {"reason": "delivery_mismatch"}
        size = len(json.dumps(payload, separators=(",", ":")))
        if size > 70000:
            kind, payload, size = "gap", {"reason": "invalid_or_oversized_payload"}, 0
        try:
            self._gap()
            with self.lock:
                if self.queued_bytes + size > self.byte_limit:
                    raise Full
                self.events.put_nowait(((contract, kind, payload), stamps, size))
                self.queued_bytes += size
        except Full:
            self.dropped += 1
            if not self.loss:
                self.loss = (contract, stamps, dict(reason="raw_writer_backlog", lost=0))
            self.loss[2].update(lost=self.loss[2]["lost"]+1, through=stamps["received_at"])

    def seal(self):
        self._gap(wait=True)
        self._put("seal")

    def close(self):
        try:
            if not self.failure:
                self._gap(wait=True)
                self._put(None)
            self.writer.join()
            self.check()
        finally:
            if self.derive_thread:
                if self.derive_thread.is_alive():
                    try:
                        self.derived.put((self.pending_gap, None, 0), timeout=1)
                    except Full:
                        self.totals_failure = "totals_shutdown_backlog"
                self.derive_thread.join(timeout=2)
                if self.derive_thread.is_alive():
                    self.totals_failure = "totals_shutdown_timeout"

    def status(self):
        status = (self.pair or self.raw).status()
        loss = self.loss
        if self.pair:
            totals = status["contract_totals"]
            with self.totals_lock:
                totals.update(backlog_gaps=self.totals_gaps, last_skipped_index=self.last_skipped_index,
                              backlog_bytes=self.totals_bytes, recovering=False)
                if self.totals_failure:
                    totals.update(enabled=False, error=self.totals_failure, latest=None)
                elif self.last_skipped_index and (totals["latest"] or {}).get("source_index", 0) <= self.last_skipped_index:
                    # Even a still-fresh sample in the old queue is invalid now.
                    totals.update(recovering=True, latest=None)
        return dict(status, raw_backlog=self.events.qsize(), dropped_events=self.dropped,
                    unresolved_loss=loss[2].copy() if loss else None,
                    totals_backlog=self.derived.qsize(), skipped_derivations=self.skipped,
                    writer_error=type(self.failure).__name__ if self.failure else None)


class RollCheck:
    """At most one outstanding lookup. A failed refresh never changes delivery."""
    def __init__(self, client, select, contract, now):
        self.client, self.select, self.contract = client, select, contract
        self.due = now + 300
        self.task = self.uncertain_since = None

    def poll(self, now, recorder):
        if self.task is None and now >= self.due:
            self.task = asyncio.create_task(asyncio.to_thread(self.client.search_contracts,
                                                              search_text="MNQ", live=False))
        if not self.task:
            return
        if self.task.done():
            task, self.task = self.task, None
            try:
                selected = self.select(task.result())
            except Exception:
                self.due = now + 30
            else:
                self.due = now + 300
                if self.uncertain_since:
                    recorder.append(self.contract, "gap", dict(reason="roll_reverified", delivery=selected))
                self.uncertain_since = None
                return selected
        elif now < self.due + 5:
            return
        if not self.uncertain_since:
            self.uncertain_since = utc()
            recorder.append(self.contract, "gap", dict(reason="roll_unverified", since=self.uncertain_since))

    def close(self):
        if self.task:
            self.task.cancel()
            if self.task.done() and not self.task.cancelled():
                self.task.exception()


async def record(config,client,owner,root,*,seconds=0):
    from app.services.depth_capture import active_mnq
    from app.services.projectx_market_session import http_status, market_frame, market_token, reject_market_token, rejected_subscription
    from app.services.projectx_client import validate_projectx_url,ProjectXClientError
    from app.services.projectx_hubs import _open_hub,_append_query,_signalr_handshake
    runtime=Path(config['runtime_root']);status_path=runtime/'status.json';stop=runtime/'STOP'
    session_directory = runtime if config.get('shared_market_session') is True else None
    started=time.monotonic();recorder=None;contract=None;connections=0;errors=0;failure_streak=0;last_error=None;acks={};connection_at=None;last_frame_at=None
    storage={};last_status=0.;state='starting';reason=None;capacity=None
    publisher=StatusPublisher()
    health_pool=ThreadPoolExecutor(max_workers=1)
    publishing=None
    capacity_lock=Lock()
    roll=None
    raw=pair=None
    def written_bytes():
        if raw is None:return 0
        return raw.raw_bytes + (pair.totals.raw_bytes if pair else 0)
    def stopped():return stop.exists() or (seconds>0 and time.monotonic()-started>=seconds)
    def checkpoint(force=False):
        nonlocal publishing
        if publishing is not None:
            if not force and not publishing.done():return
            completed,publishing=publishing,None
            completed.result()
        if force:
            publish()
        elif time.monotonic()-last_status>=5:
            publishing=health_pool.submit(publish)

    def publish():
        nonlocal last_status,storage
        now=time.monotonic()
        with capacity_lock:
            storage=capacity.check(written_bytes())
        recording = recorder.status() if recorder else {}
        summary = recording.get('contract_totals', {})
        publisher.write(status_path,dict(schema='mnq-depth-recorder-status-v1',at=utc(),pid=os.getpid(),state=state,reason=reason,
            started_at=begin,contract_id=contract,data_live=False,paper_only=True,broker_mutation_calls=0,
            connections=connections,reconnects=max(0,connections-1),errors=errors,last_error=last_error,
            subscription_acknowledgements=acks,connection_started_at=connection_at,last_frame_at=last_frame_at,storage=storage,
            roll_uncertain_since=roll.uncertain_since if roll else None,
            recording=recording or None))
        totals = pair.totals.status() if pair else {}
        publisher.write(root/'recording-health.json',dict(owner_hash=owner,at=utc(),state=state,reason=reason,
            last_write_at=recording.get('last_durable_at'),last_event_at=recording.get('last_event_at'),
            last_totals_write_at=totals.get('last_durable_at'),
            totals_requested=config.get('record_contract_totals', False),
            totals_recovering=summary.get('recovering', False),totals_backlog_gaps=summary.get('backlog_gaps', 0),
            last_totals_sample_at=(summary.get('latest') or {}).get('received_at'),
            recorded_measurements=totals.get('received_events'),durable_measurement_index=totals.get('durable_event_index'),
            pending_measurements=totals.get('received_events',0)-totals.get('durable_event_index',0),
            pending_events=recording.get('received_events',0)-recording.get('durable_event_index',0)+recording.get('raw_backlog',0),
            rejected_events=recording.get('counts',{}).get('gap',0),dropped_measurements=recording.get('skipped_derivations'),
            dropped_events=recording.get('dropped_events'),roll_uncertain_since=roll.uncertain_since if roll else None,
            totals_error=recorder.totals_failure if recorder else None,
            loss_accounting='Network omissions and process-crash losses are unknown; rejected envelopes are counted.',
            reconnects=max(0,connections-1),last_error=last_error,capacity_scan_seconds=storage.get('scan_seconds'),
            capacity_scan_age_seconds=storage.get('scan_age_seconds'),capacity_scan_stalled=storage.get('scan_stalled'),
            capacity_scan_failures=storage.get('scan_failures'),storage_blocked_reason=storage.get('blocked_reason'),
            recorded_bytes=storage.get('bytes'),disk_free_bytes=storage.get('free_bytes'),
            pid=os.getpid(),started_at=begin,connection_started_at=connection_at))
        last_status=now
    begin=utc()
    def capacity_check():
        nonlocal storage
        with capacity_lock:
            storage=capacity.check(written_bytes(), opening=True)
        if storage['blocked_reason']:raise StorageLimit(storage['blocked_reason'])
    try:
        capacity=CapacityMonitor(root,config,cache=runtime/'capacity-cache.json')
        checkpoint(True)
        if storage['blocked_reason']:raise StorageLimit(storage['blocked_reason'])
        raw=SegmentRecorder(root,owner,segment_seconds=config['segment_seconds'],before_segment=capacity_check)
        totals_error=None
        if config.get('record_contract_totals', False):
            try:
                if __package__:
                    from .depth_totals import TotalsRecorder
                else:
                    from depth_totals import TotalsRecorder
                pair=TotalsRecorder(raw,before_segment=capacity_check)
            except Exception as exc:
                totals_error=type(exc).__name__
        recorder=OrderedCapture(raw,pair)
        recorder.totals_failure=totals_error
        while not stopped():
            if roll:roll.close()
            checkpoint()
            if storage['blocked_reason']:raise StorageLimit(storage['blocked_reason'])
            token = None
            try:
                rows=await asyncio.to_thread(client.search_contracts,search_text='MNQ',live=False)
                selected=active_mnq(rows)
                if contract and selected!=contract:recorder.append(contract,'roll',{'next_contract':selected})
                contract=selected
                token=await asyncio.to_thread(market_token, client, session_directory)
                hub=validate_projectx_url(os.getenv('PROJECTX_MARKET_HUB_URL') or 'https://rtc.topstepx.com/hubs/market',websocket=True)
                url=_append_query(hub,{'access_token':token})
                async with _open_hub(url,open_timeout=10,close_timeout=2,max_size=1048576,max_queue=64) as socket:
                    pending=await _signalr_handshake(socket)
                    connections+=1;connection_at=utc();acks={};state='subscribing';reason=None
                    recorder.append(contract,'connect',{'connection':connections,'source':'projectx','snapshot_completion_verified':False})
                    targets=('SubscribeContractQuotes','SubscribeContractTrades','SubscribeContractMarketDepth')
                    for i,target in enumerate(targets):
                        await socket.send(json.dumps({'type':1,'invocationId':str(i),'target':target,'arguments':[contract]})+'\x1e')
                    connected=time.monotonic();last_frame=connected;last_frame_at=None
                    next_ping=connected+10
                    roll=RollCheck(client,active_mnq,contract,connected)
                    checkpoint(True)
                    while not stopped():
                        recorder.check();checkpoint()
                        if storage['blocked_reason']:raise StorageLimit(storage['blocked_reason'])
                        if len(acks)<len(targets) and time.monotonic()-connected>=SUBSCRIPTION_TIMEOUT_SECONDS:
                            raise TimeoutError('Subscription acknowledgement timeout')
                        # Server heartbeats keep a closed/quiet market distinct from
                        # a silently stalled connection. No price event is required.
                        if time.monotonic()-last_frame>=TRANSPORT_TIMEOUT_SECONDS:
                            raise TimeoutError('Transport heartbeat timeout')
                        if time.monotonic()>=next_ping:
                            await socket.send('{"type":6}\x1e');next_ping=time.monotonic()+10
                        selected=roll.poll(time.monotonic(),recorder)
                        if selected and selected!=contract:reason='active_contract_changed';break
                        if pending:
                            frames=pending;pending=[]
                        else:
                            try:message=await asyncio.wait_for(socket.recv(),timeout=1.)
                            except asyncio.TimeoutError:continue
                            if isinstance(message,bytes):message=message.decode('utf-8')
                            try:frames=[json.loads(s) for s in message.split('\x1e') if s]
                            except (ValueError,TypeError):
                                recorder.append(contract,'gap',{'reason':'malformed_frame'});raise ConnectionError('Malformed frame')
                        received=utc();mono=time.monotonic_ns();last_frame=time.monotonic();last_frame_at=received
                        if state=='recording' and time.monotonic()-connected>=30:failure_streak=0
                        for frame in frames:
                            market_frame(frame)
                            if frame.get('type')==3:
                                ident=frame.get('invocationId')
                                if ident in {'0','1','2'}:
                                    rejected = rejected_subscription(frame)
                                    acks[targets[int(ident)]]='rejected' if rejected else 'accepted'
                                    if rejected:raise PermissionError('Market subscription rejected')
                                    if len(acks)==len(targets):state='recording'
                                continue
                            if frame.get('type')==7:raise ConnectionError('Provider closed stream')
                            kind={'GatewayDepth':'depth','GatewayQuote':'quote','GatewayTrade':'trade'}.get(frame.get('target'))
                            if not kind:continue
                            args=frame.get('arguments',[])
                            if len(args)!=2 or args[0]!=contract:
                                recorder.append(contract,'gap',{'reason':'unexpected_market_envelope'});continue
                            entries=args[1] if isinstance(args[1],list) else [args[1]]
                            for payload in entries:
                                if not isinstance(payload,dict):
                                    recorder.append(contract,'gap',{'reason':'unrecognized_payload','raw':payload});continue
                                try:recorder.append(contract,kind,payload,received_at=received,monotonic_ns=mono)
                                except ValueError:
                                    recorder.append(contract,'gap',{'reason':'invalid_or_oversized_payload'});raise ConnectionError('Invalid event')
                    recorder.append(contract,'disconnect',{'reason':reason or 'collector_stop'})
                    await asyncio.to_thread(recorder.seal)
            except StorageLimit:raise
            except Exception as exc:
                # Exception strings may contain bearer tokens: persist type/code only.
                status = http_status(exc)
                errors+=1;failure_streak+=1;last_error=dict(at=utc(),type=type(exc).__name__,status_code=status)
                if isinstance(exc,OSError) and getattr(exc,'errno',None) in {13,28,30}:raise
                state='reconnecting';reason='provider_or_transport_error'
                if contract:recorder.append(contract,'disconnect',{'reason':type(exc).__name__})
                await asyncio.to_thread(recorder.seal);checkpoint(True)
                # A revoked session may be replaced by another process before this retry.
                if status in {401,403} and token is not None:
                    await asyncio.to_thread(reject_market_token, client, token, session_directory)
                if isinstance(exc,PermissionError):raise
                for _ in range(min(60,2**min(failure_streak,6))):
                    if stopped():break
                    checkpoint();await asyncio.sleep(1)
        state='stopped';reason='stop_file' if stop.exists() else 'bounded_verification_complete'
    except StorageLimit as exc:
        state='storage_blocked';reason=str(exc)
    except BaseException as exc:
        state='failed';reason=type(exc).__name__
        raise
    finally:
        if roll:roll.close()
        try:
            if recorder:
                if contract and not recorder.failure:
                    recorder.append(contract,'end',{'reason':reason or 'process_end'})
                await asyncio.to_thread(recorder.close)
        except StorageLimit as exc:
            state='storage_blocked';reason=str(exc)
        except Exception as exc:
            state='failed';reason=type(exc).__name__
            raise
        finally:
            health_pool.shutdown(wait=True)
            if capacity:
                try:checkpoint(True)
                finally:capacity.close()
    return state


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path)
    parser.add_argument('--verify',type=Path)
    parser.add_argument('--seconds',type=int,default=0)
    args=parser.parse_args()
    if args.verify:print(json.dumps(verify_segments(args.verify)));return
    if not args.config:parser.error('--config required')
    config=json.loads(args.config.read_text(encoding='utf-8-sig'))
    validate_bounds(config, seconds=args.seconds)
    runtime=Path(config['runtime_root']);runtime.mkdir(parents=True,exist_ok=True)
    with ProcessLock(runtime/'recorder.lock'):
        if (runtime/'STOP').exists():return
        try:
            client,owner,root=load_context(config)
            asyncio.run(record(config,client,owner,root,seconds=args.seconds))
        except BaseException as exc:
            path=runtime/'status.json'
            try:
                prior=json.loads(path.read_text()) if path.exists() else {}
            except (OSError,ValueError):
                prior={}
            StatusPublisher().write(path,dict(prior,at=utc(),state='failed',reason=type(exc).__name__,paper_only=True,broker_mutation_calls=0))
            raise SystemExit(1) from None


if __name__=='__main__':main()
