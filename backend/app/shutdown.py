"""One monotonic shutdown budget shared by HTTP drains, workers and writers."""
import asyncio
from concurrent.futures import Future
import logging
from threading import Thread
from time import monotonic

logger = logging.getLogger(__name__)


def background_stop(name, stop):
    # A long join submitted to asyncio's default pool is joined *again* on
    # loop exit. These helpers only wait for existing service threads to stop.
    result = Future()

    def run():
        if not result.set_running_or_notify_cancel():
            return
        try:
            result.set_result(stop())
        except Exception as error:
            result.set_exception(error)

    Thread(target=run, name="shutdown-"+name, daemon=True).start()
    return asyncio.wrap_future(result)


async def drain(worker, stops, deadline):
    if worker and hasattr(worker, "request_stop"):
        worker.request_stop()
    jobs = {"bot_worker": asyncio.create_task(worker.stop())} if worker else {}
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
        logger.error("%s_shutdown_incomplete", name)
    return completed
