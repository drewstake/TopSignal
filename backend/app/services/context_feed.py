"""Bounded, one-way fan-out. The tape and core scanners never wait for research."""
from queue import Empty, Full, Queue

from .context_participation import STOCKS

BASKET = (*STOCKS, "SPY")
EQUITIES = (*BASKET, "QQQ")


class Inbox:
    def __init__(self, owner):
        self.owner = owner
        self.queue = Queue(maxsize=4096)
        self.basket = Queue(maxsize=128)
        # One owner-bound request for the next auxiliary option snapshot slot.
        self.spy_requests = Queue(maxsize=1)
        # Single scanner writer replaces this bounded map in one assignment.
        self.spy_snapshots = {}
        self.dropped = 0

    def push(self, item, *, auxiliary=False):
        # A basket burst must not exhaust QQQ and options queue capacity.
        try:
            (self.basket if auxiliary else self.queue).put_nowait(item)
        except Full:
            self.dropped += 1

    def drain(self):
        for queue in (self.queue, self.basket):
            for _ in range(queue.qsize()):
                try:
                    yield queue.get_nowait()
                except Empty:
                    break


active = None
connection = None


def offer(owner, kind, symbol, received, rows):
    inbox = active
    if inbox and inbox.owner == owner:
        inbox.push((kind, symbol, received, rows))
