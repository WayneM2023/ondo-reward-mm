"""Documented Ondo public REST and snapshot-based WebSocket feed."""
import asyncio
import time
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from websockets.asyncio.client import connect

D = Decimal
BPS = D(10000)
REST = "https://api.ondoperps.xyz"
WS = "wss://api.ondoperps.xyz/ws"


def utc(timestamp: str) -> datetime:
    parsed = datetime.fromisoformat(timestamp)
    if parsed.utcoffset() is None:
        raise ValueError("timestamp has no timezone")
    return parsed.astimezone(UTC)


def decimal(value: str) -> Decimal:
    number = D(str(value))
    if not number.is_finite():
        raise ValueError("non-finite number")
    return number


def distance(price: Decimal, mid: Decimal) -> Decimal:
    return abs(price - mid) / mid * BPS


@dataclass(frozen=True)
class Market:
    symbol: str
    tick: Decimal
    lot: Decimal
    maker_fee: Decimal
    tags: tuple[str, ...]
    min_size: Decimal | None = None
    min_notional: Decimal | None = None


@dataclass(frozen=True)
class Book:
    time: datetime
    bids: dict[Decimal, Decimal]
    asks: dict[Decimal, Decimal]

    @classmethod
    def parse(cls, data: dict) -> "Book":
        def levels(raw):
            result = {}
            for p, q in raw:
                price, size = decimal(p), decimal(q)
                if price <= 0 or size <= 0 or price in result:
                    raise ValueError("invalid depth level")
                result[price] = size
            if not result:
                raise ValueError("empty book side")
            return result

        book = cls(utc(data["time"]), levels(data["bids"]), levels(data["asks"]))
        if book.bid >= book.ask:
            raise ValueError("locked or crossed book")
        return book

    @property
    def bid(self) -> Decimal:
        return max(self.bids)

    @property
    def ask(self) -> Decimal:
        return min(self.asks)

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2

    def depth(self, thresholds: tuple[Decimal, ...], midpoint: Decimal | None = None) -> list[dict]:
        mid = self.mid if midpoint is None else midpoint
        result = []
        for side, levels in (("buy", self.bids), ("sell", self.asks)):
            totals = [D(0) for _ in thresholds]
            for price, qty in levels.items():
                tier = tier_index(distance(price, mid), thresholds)
                if tier is not None:
                    totals[tier] += price * qty
            extent = max(distance(p, mid) for p in levels)
            for i, upper in enumerate(thresholds):
                # The subscribed top N may not reach the end of a tier.
                result.append(dict(side=side, upper_bps=upper, notional=totals[i],
                                   observed_to_boundary=extent >= upper))
        return result


def tier_index(value: Decimal, thresholds: tuple[Decimal, ...]) -> int | None:
    return next((i for i, upper in enumerate(thresholds) if value <= upper), None)


def get(path: str, **params) -> dict:
    query = "?" + urlencode(params) if params else ""
    request = Request(REST + path + query, headers={
        "Accept": "application/json",
        "User-Agent": "ondo-reward-mm/0.1 (public market data)",
    })
    with urlopen(request, timeout=8) as response:
        data = json.load(response)
    if data.get("success") is not True:
        raise RuntimeError(f"Ondo rejected {path}")
    return data


def market_details(symbol: str, rows=None) -> Market:
    if rows is None:
        rows = get("/v1/markets")["result"]["perps"]["tradingPairs"]
    row = next((row for row in rows if row["market"] == symbol), None)
    if row is None or row.get("disabled"):
        raise ValueError(f"unknown or disabled Ondo market {symbol}")
    tick, lot = decimal(row["quoteIncrement"]), decimal(row["baseIncrement"])
    if min(tick, lot) <= 0:
        raise ValueError("invalid market increments")
    return Market(symbol, tick, lot, decimal(row["makerFee"]), tuple(row.get("tags", [])))


def contract(symbol: str) -> dict:
    rows = get("/v1/perps/contracts")["result"]
    return next(row for row in rows if row["market"] == symbol)


class Feed:
    CHANNELS = ("depthBooksPerps", "tradesPerps", "markPricesPerps", "fundingRatesPerps")

    def __init__(self, symbol: str | tuple[str, ...], depth: int, heartbeat: float):
        self.symbols = (symbol,) if isinstance(symbol, str) else symbol
        self.depth, self.heartbeat = depth, heartbeat

    async def read(self, handler, *, timed=False):
        async with connect(WS, open_timeout=10, close_timeout=2, ping_interval=None) as socket:
            for channel in self.CHANNELS:
                message = dict(op="subscribe", channel=channel, markets=list(self.symbols))
                if channel == "depthBooksPerps":
                    message["limit"] = self.depth
                if channel == "tradesPerps":
                    message["numPastTrades"] = 0
                await socket.send(json.dumps(message))
            loop = asyncio.get_running_loop()
            next_ping = loop.time() + self.heartbeat
            pong_deadline = None
            ping_sent = last_frame = loop.time()
            while True:
                clock = loop.time()
                if pong_deadline is not None and clock >= pong_deadline:
                    if last_frame <= ping_sent:
                        raise TimeoutError("missing Ondo pong and public updates")
                    # Some production subscriptions keep delivering updates
                    # without returning a matching JSON pong. Each market
                    # still needs a fresh book and references to quote.
                    pong_deadline = None
                if clock >= next_ping:
                    await socket.send('{"op":"ping"}')
                    ping_sent = clock
                    next_ping = clock + self.heartbeat
                    pong_deadline = clock + self.heartbeat / 2
                deadline = min(next_ping, pong_deadline or next_ping)
                try:
                    raw = await asyncio.wait_for(socket.recv(), max(.001, deadline - loop.time()))
                except TimeoutError:
                    continue
                received, received_ns = datetime.now(UTC), time.perf_counter_ns()
                message = json.loads(raw)
                last_frame = loop.time()
                kind = message["type"]
                if kind == "pong":
                    pong_deadline = None
                if kind == "error":
                    raise RuntimeError(f"Ondo WebSocket error: {message}")
                if kind == "update" and message["channel"] in self.CHANNELS:
                    sent = utc(message["timestamp"])
                    for row in message["data"]:
                        if row["market"] in self.symbols:
                            if timed:
                                handler(message["channel"], row, sent, received, received_ns)
                            else:
                                handler(message["channel"], row, sent)
