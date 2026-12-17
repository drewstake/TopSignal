"""Measure graceful Uvicorn shutdown with four disposable idle SSE clients."""
import asyncio
import importlib.util
import json
from pathlib import Path
import socket
import sys
import tempfile
import time

import uvicorn
from starlette.applications import Starlette
from starlette.responses import StreamingResponse
from starlette.routing import Route

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.services import display_drain


async def trial(marker, optimized):
    spec = importlib.util.spec_from_file_location("supervisor", ROOT / "scripts/serve-production-backend.py")
    supervisor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(supervisor)
    closed = []

    async def events():
        queue = asyncio.Queue()
        try:
            yield ": connected\n\n"
            while True:
                try:
                    if optimized:
                        if await display_drain.next_event(queue, 15) is None:
                            break
                    else:
                        await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": idle\n\n"
        finally:
            closed.append(True)

    async def show(request):
        return StreamingResponse(events(), media_type="text/event-stream")

    app = Starlette(routes=[Route("/", show)])
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="critical",
                                           timeout_graceful_shutdown=30))
    clients = []
    display_drain.requested = False
    task = asyncio.create_task(supervisor.serve_until_stopped(
        server, marker, drain_viewers=display_drain.request if optimized else None))
    try:
        while not server.started:
            if task.done():
                await task
                raise RuntimeError("fixture server did not start")
            await asyncio.sleep(.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        for _ in range(4):
            reader, writer = await asyncio.open_connection("127.0.0.1", port, family=socket.AF_INET)
            clients.append(writer)
            writer.write(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            await asyncio.wait_for(reader.readuntil(b": connected"), 3)
        start = time.monotonic()
        marker.write_text("fixture")
        await asyncio.wait_for(task, 40)
        await asyncio.sleep(0)
        if len(closed) != len(clients):
            raise RuntimeError("an SSE generator did not close")
        return round(time.monotonic() - start, 3)
    finally:
        server.should_exit = True
        for writer in clients:
            writer.close()
        await task


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as scratch:
        print(json.dumps({name: asyncio.run(trial(Path(scratch) / name, optimized))
                          for name, optimized in (("baseline_seconds", False), ("drain_seconds", True))}))
