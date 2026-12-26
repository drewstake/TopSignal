"""One monotonic shutdown budget shared by HTTP drains, workers and writers."""
import asyncio
from concurrent.futures import Future
import logging
from threading import Thread
from time import monotonic

from .bot_diagnostics import event

logger = logging.getLogger(__name__)


def timing(stage, started, *, complete=True, error=None, worker_id=None):
    """Use shutdown-local ordinals only. Never record accounts or provider text."""
    try:
        status = getattr(error, "status_code", None)
        event(logger, "shutdown_timing", stage=stage, worker_id=worker_id,
              duration_ms=round((monotonic()-started)*1000, 2),
              state="failed" if error is not None else "complete" if complete else "incomplete",
              error_type=type(error).__name__ if error is not None else None,
              status_code=status if isinstance(status, int) and 100 <= status < 600 else None)
    except Exception:
        # Diagnostics must never strand a joiner or control lease release.
        pass


def start_stop(name, stop, *, worker_id=None):
    # A long join submitted to asyncio's default pool is joined *again* on
    # loop exit. These helpers only wait for existing service threads to stop.
    result = Future()

    def run():
        if not result.set_running_or_notify_cancel():
            return
        started = monotonic()
        try:
            stopped = stop()
        except Exception as error:
            timing(name, started, error=error, worker_id=worker_id)
            result.set_exception(error)
        else:
            timing(name, started, complete=stopped is not False, worker_id=worker_id)
            result.set_result(stopped)

    Thread(target=run, name="shutdown-"+name, daemon=True).start()
    return result


def background_stop(name, stop):
    return asyncio.wrap_future(start_stop(name, stop))


async def _stop_worker(worker):
    started = monotonic()
    try:
        stopped = await worker.stop()
    except BaseException as error:
        timing("bot_worker", started, error=error)
        raise
    timing("bot_worker", started, complete=stopped is not False)
    return stopped


async def drain(worker, stops, deadline):
    if worker and hasattr(worker, "request_stop"):
        worker.request_stop()
    started = monotonic()
    jobs = {"bot_worker": asyncio.create_task(_stop_worker(worker))} if worker else {}
    jobs.update({name: background_stop(name, stop) for name, stop in stops.items()})
    if jobs:
        await asyncio.wait(jobs.values(), timeout=max(0., deadline-monotonic()))
    completed = set()
    for name, job in jobs.items():
        if job.done() and not job.cancelled():
            try:
                if job.result() is not False:
                    completed.add(name)
                    continue
            except Exception:
                if name == "bot_worker":
                    raise
                logger.exception("%s_shutdown_failed", name)
        else:
            timing(name, started, complete=False)
        logger.error("%s_shutdown_incomplete", name)
    return completed
