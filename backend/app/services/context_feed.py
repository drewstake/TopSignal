"""Bounded, one-way fan-out. The tape and core scanners never wait for research."""
from queue import Empty, Full, Queue

from .context_participation import STOCKS

BASKET = (*STOCKS, "SPY")
EQUITIES = (*BASKET, "QQQ")


class Inbox:
    def __init__(self, owner):
        self.owner = owner
        self.queue = Queue(maxsize=4096)
        self.basket = Queue(maxsize=4096)
        self.dropped = 0

    def push(self, item, *, auxiliary=False):
        # A basket burst must not exhaust QQQ and options queue capacity.
        try:
            (self.basket if auxiliary else self.queue).put_nowait(item)
        except Full:
            self.dropped += 1

    def reset_basket(self):
        previous = self.basket
        self.basket = Queue(maxsize=4096)
        # The old producer has stopped. Charge any unread events to the queue
        # loss counter instead of replaying them after a reconnect.
        for _ in range(previous.qsize()):
            try:
                previous.get_nowait()
            except Empty:
                break
            self.dropped += 1

    def drain(self):
        for queue in (self.queue, self.basket):
            for _ in range(queue.qsize()):
                if queue is not self.queue and queue is not self.basket:
                    break
                try:
                    yield queue.get_nowait()
                except Empty:
                    break


active = None
connection = None
auxiliary = dict(state="waiting", generation=0)


def offer(owner, kind, symbol, received, rows):
    inbox = active
    if inbox and inbox.owner == owner:
        inbox.push((kind, symbol, received, rows))
