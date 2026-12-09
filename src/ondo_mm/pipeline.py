"""Fleet transport mailboxes and off-loop durable SQLite batching."""
import asyncio
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import count

from .storage import Store


@dataclass
class Update:
    sequence: int
    channel: str
    payload: dict
    sent: datetime
    received: datetime
    received_ns: int


class Mailbox:
    """One replaceable book and an ordered, lossless lane for other events."""

    def __init__(self, loop):
        self.loop = loop
        self.ready = asyncio.Event()
        self.lock = threading.Lock()
        self.latest = None
        self.others = deque()
        self.sequence = count()
        self.replaced = 0
        self.scheduled = False

    def put(self, channel, data, sent, received, received_ns):
        with self.lock:
            event = Update(next(self.sequence), channel, data, sent, received, received_ns)
            if channel == "depthBooksPerps":
                self.replaced += self.latest is not None
                self.latest = event
            else:
                if channel == "disconnect":
                    self.latest = None
                self.others.append(event)
            if not self.scheduled:
                self.scheduled = True
                self.loop.call_soon_threadsafe(self.ready.set)

    def pop(self):
        with self.lock:
            if self.others and (self.latest is None or self.others[0].sequence < self.latest.sequence):
                return self.others.popleft()
            if self.latest is not None:
                event, self.latest = self.latest, None
                return event
            self.scheduled = False
            self.ready.clear()
            return None


class DatabaseWriter:
    """Own SQLite connections on one dedicated thread; preserve per-market ordering."""

    def __init__(self, directory):
        self.directory = directory
        self.queue = queue.SimpleQueue()
        self.error = None
        self.thread = threading.Thread(target=self.run, name="ondo-sqlite")
        self.thread.start()

    def sink(self, market):
        writer = self
        class Sink:
            def emit(self, kind, now, data, source="paper"):
                if writer.error:
                    raise RuntimeError("SQLite writer failed") from writer.error
                # Mutable dictionaries (API error counters, etc.) are copied by caller.
                writer.queue.put((market, kind, now, data, source))

            def flush(self):
                pass
        return Sink()

    def run(self):
        stores = {}
        try:
            while True:
                event = self.queue.get()
                stop = False
                deadline = time.monotonic() + .25
                touched = set()
                while event is not None:
                    market, *args = event
                    if market not in stores:
                        stores[market] = Store(self.directory/(market+".db"), market, "paper")
                        stores[market].db.execute("CREATE INDEX IF NOT EXISTS event_time ON events(timestamp_utc)")
                    stores[market].emit(*args)
                    touched.add(market)
                    if time.monotonic() >= deadline:
                        break
                    try:
                        event = self.queue.get(timeout=min(.02,max(0,deadline-time.monotonic())))
                    except queue.Empty:
                        break
                    if event is None:
                        stop = True
                for market in touched:
                    stores[market].flush()
                if event is None or stop:
                    return
        except Exception as error:
            self.error = error
        finally:
            for store in stores.values():
                store.close()

    def close(self):
        self.queue.put(None)
        self.thread.join()
        if self.error:
            raise RuntimeError("SQLite writer failed") from self.error


def now_utc():
    return datetime.now(UTC)


async def consume(mailbox, handler):
    while True:
        await mailbox.ready.wait()
        for _ in range(32):
            event = mailbox.pop()
            if event is None:
                break
            handler(event)
        await asyncio.sleep(0)


class Network:
    def __init__(self, factory):
        self.factory = factory
        self.stop = threading.Event()

    def run(self):
        async def work():
            tasks = [asyncio.create_task(coro) for coro in self.factory()]
            try:
                while not self.stop.is_set():
                    await asyncio.sleep(.1)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        asyncio.run(work())
