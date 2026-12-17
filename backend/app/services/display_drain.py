"""Cooperative stop for long-lived browser subscriptions in the production API."""
import asyncio


# Single Uvicorn worker, one event loop, one lifetime. No cross-process signal,
# no impact on the shared market session, recorder or worker shutdown sequence.
requested = False


def request() -> None:
    global requested
    requested = True


async def next_event(queue, timeout: float):
    """Keep the original heartbeat deadline while allowing idle viewers to drain."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not requested:
        try:
            return await asyncio.wait_for(queue.get(), timeout=min(0.5, max(0.0, end - loop.time())))
        except asyncio.TimeoutError:
            if loop.time() >= end:
                raise
    return None
