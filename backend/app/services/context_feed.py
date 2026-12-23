"""Bounded, one-way fan-out. The tape and core scanners never wait for research."""
from queue import Empty, Full, Queue

from .context_participation import STOCKS

EQUITIES = (*STOCKS, "SPY", "QQQ")


class Inbox:
    def __init__(self, owner):
        self.owner = owner
        self.queue = Queue(maxsize=4096)
        self.dropped = 0

    def push(self, item):
        try:
            self.queue.put_nowait(item)
        except Full:
            self.dropped += 1

    def drain(self):
        for _ in range(self.queue.qsize()):
            try:
                yield self.queue.get_nowait()
            except Empty:
                break


active = None
connection = None


def offer(owner, kind, symbol, received, rows):
    inbox = active
    if inbox and inbox.owner == owner:
        inbox.push((kind, symbol, received, rows))
