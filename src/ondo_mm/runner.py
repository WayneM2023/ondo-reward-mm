import asyncio
import logging
import math
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .market import BPS, Book, D, Feed, contract, decimal, distance, get, utc
from .paper import Paper
from .storage import dump

log = logging.getLogger(__name__)
# A short stall reconnects by itself. Only tell the group after it stays down,
# and do not repeat that notice for every market or every flap.
FEED_QUIET_SECONDS = 180
FEED_REPEAT_SECONDS = 1800


class Runner:
    def __init__(self, config, market, store, paper=True, *, fleet=False, session_label=None, archive=None, notifier=None, allow_equity_quotes=False):
        self.cfg, self.market, self.store = config, market, store
        self.paper = Paper(config, market, store.emit) if paper else None
        self.book = self.book_received = self.mark_at = self.funding_at = None
        self.mark = self.oracle = self.external = self.rate = self.contract_data = None
        self.contract_at = None
        self.started = datetime.now(UTC)
        self.connected = False
        self.market_mids = deque()
        self.trend_mids = deque()
        self.trend_side = self.trend_until = None
        self.oracle_history = deque()
        self.seen_trades = {}
        self.pending_markouts = []
        self.previous_sample = None
        self.previous_liquidity = {}
        self.last_status = None
        self.api_errors = {}
        self.kill = Path(config.raw["risk"]["kill_switch_file"])
        self.fleet = fleet
        self.session_label = session_label
        self.archive = archive
        self.discovery = False
        self.notifier = notifier
        self.allow_equity_quotes = allow_equity_quotes
        self._beat_books = self._beat_trades = 0
        self._heartbeat_at = None
        self._announced_book = False
        self._feed_down = False
        self._down_at = None
        self._down_reason = None
        self._down_notified = False

    def emit(self, kind, now, data):
        self.store.emit(kind, now, data, source="public")
        if kind == "book":
            self._beat_books += 1
        elif kind == "trade":
            self._beat_trades += 1

    def age_ok(self, now, timestamp, key):
        return timestamp is not None and -2 <= (now - timestamp).total_seconds() <= float(self.cfg.d("risk", key))

    def healthy_book(self, now):
        return (self.connected and self.book is not None and self.age_ok(now, self.book.time, "stale_book_seconds")
                and self.age_ok(now, self.book_received, "stale_book_seconds"))

    def reason(self, now):
        if self.kill.exists():
            return "kill_switch"
        if max(self.api_errors.values(), default=0) >= int(self.cfg.d("risk", "max_consecutive_api_errors")):
            return "api_errors"
        if not self.healthy_book(now):
            return "stale_book_or_disconnect"
        if not self.fleet and not self.allow_equity_quotes and "Crypto" not in self.market.tags:
            return "equity_session_unverified"
        if (not self.contract_data or self.contract_at is None or
                (now - self.contract_at).total_seconds() > 2 * float(self.cfg.d("market_data", "contract_poll_seconds"))
                or self.contract_data.get("isClosed") or self.contract_data.get("reduceOnly")):
            return "market_state"
        if self.discovery and not self.fleet:
            return "price_discovery"
        if (self.external is None or self.external <= 0 or self.mark is None or self.mark <= 0
                or not self.age_ok(now, self.mark_at, "stale_reference_seconds")):
            return "stale_or_missing_fair_price"
        if not self.age_ok(now, self.funding_at, "stale_funding_seconds") or self.rate is None:
            return "stale_or_missing_funding"
        if abs(self.rate) > self.cfg.d("risk", "max_abs_funding_rate"):
            return "funding_limit"
        if distance(self.book.mid, self.external) > self.cfg.d("risk", "max_external_deviation_bps"):
            return "external_deviation"
        if self.market_mids:
            prices = [mid for _, mid in self.market_mids]
            if distance(max(prices), min(prices)) > self.cfg.d("risk", "max_short_term_move_bps"):
                return "market_volatility"
        return None

    def message(self, channel, data, sent, received=None):
        now = datetime.now(UTC)
        if channel == "depthBooksPerps":
            if self.archive:
                self.archive.record(self.market.symbol, channel, data, received or now)
            if self.fleet and (not data["bids"] or not data["asks"]):
                if self.paper and (self.book is not None or self.paper.orders):
                    self.paper.cancel_all(now, immediate=True)
                self.book = self.book_received = None
                self.previous_liquidity = {}
                return
            book = Book.parse(data)
            if self.book is not None and book.time < self.book.time:
                return
            self.book, self.book_received = book, received or now
            if self.connected is False:
                self.connected = True
                if self._feed_down and self.notifier:
                    told = self._down_notified
                    self._feed_down = False
                    self._down_at = self._down_reason = None
                    self._down_notified = False
                    if told:
                        self.notifier.send(f"行情已恢复\n{self.market.symbol} 中间价 {book.mid}")
            if not self._announced_book and self.notifier:
                self._announced_book = True
                self.notifier.send(f"已收到盘口\n{self.market.symbol} 中间价 {book.mid}")
            self.market_mids.append((now, book.mid))
            window = float(self.cfg.d("risk", "volatility_window_seconds"))
            while (now - self.market_mids[0][0]).total_seconds() > window:
                self.market_mids.popleft()
            self.update_trend(now, book)
            self.markouts(now)
            self.update_paper(now)
        elif channel == "markPricesPerps":
            stamp = utc(data.get("lastUpdatedTime") or sent.isoformat())
            if self.mark_at is not None and stamp < self.mark_at:
                return
            self.mark_at = stamp
            self.mark = decimal(data["markPrice"])
            self.external = decimal(data["lastExternalPrice"]) if data.get("lastExternalPrice") else None
            self.oracle = decimal(data["oraclePrice"]) if data.get("oraclePrice") else None
            self.discovery = data.get("inPriceDiscovery") is True
            if self.archive:
                self.archive.record(self.market.symbol, channel, data, received or now)
            if self.oracle is not None and self.oracle > 0:
                if not self.oracle_history or self.oracle_history[-1][0] < stamp:
                    self.oracle_history.append((stamp, self.oracle))
                while (now - self.oracle_history[0][0]).total_seconds() > 7200:
                    self.oracle_history.popleft()
                    if not self.oracle_history:
                        break
            self.update_paper(now)
        elif channel == "fundingRatesPerps":
            self.rate, self.funding_at = decimal(data["rate"]), sent
            if self.archive:
                self.archive.record(self.market.symbol, channel, {k: v for k, v in data.items() if k != "premiums"}, now)
            self.update_paper(now)
        elif channel == "tradesPerps":
            when, trade_id = utc(data["time"]), data["id"]
            if trade_id in self.seen_trades:
                return
            price, size = decimal(data["price"]), decimal(data["size"])
            if min(price, size) <= 0 or data["aggressor_side"] not in {"buy", "sell"}:
                raise ValueError("invalid trade")
            self.seen_trades[trade_id] = now
            self.emit("trade", when, data)
            if self.archive:
                self.archive.record(self.market.symbol, channel, data, received or now)
            def diagnosis(reason, order):
                spread = None
                if self.book is not None and self.book.mid:
                    spread = (self.book.ask - self.book.bid) / self.book.mid * BPS
                self.store.emit("fill_check", when, dict(trade_id=trade_id, outcome=reason,
                                price=price, size=size, order_id=order.id if order else None,
                                order_price=order.price if order else None, receive_utc=received or now,
                                spread_bps=spread, block_reason=self.reason(now)))

            if self.paper and self.healthy_book(now):
                result = self.paper.trade(data, when, now, self.book, self.external, diagnosis)
                if result:
                    self.pending_markouts.extend((when + timedelta(seconds=h), h, result) for h in (1, 5, 30, 60))
                    self.update_paper(now, allow_placement=False)
            elif self.paper:
                diagnosis("no_fresh_book", None)

    def update_trend(self, now, book):
        if not self.cfg.trend_trigger or not self.healthy_book(now):
            return
        history = self.trend_mids
        if history and book.time <= history[-1][0]:
            return
        history.append((book.time, book.mid))
        cutoff = book.time - timedelta(seconds=self.cfg.trend_window)
        while history[0][0] < cutoff:
            history.popleft()
        if (book.time - history[0][0]).total_seconds() < self.cfg.trend_window / 2:
            return
        anchor = history[0][1]
        move = (book.mid / anchor - 1) * BPS
        if abs(move) >= self.cfg.trend_trigger:
            self.trend_side = "sell" if move > 0 else "buy"
            self.trend_until = now + timedelta(seconds=self.cfg.trend_hold)
        elif self.trend_until and now >= self.trend_until:
            self.trend_side = self.trend_until = None

    def update_paper(self, now, allow_placement=True):
        if self.paper and self.book:
            self.paper.tick(now, self.book, self.mark or self.book.mid, self.reason(now), allow_placement,
                            trend=self.trend_side)

    def markouts(self, now):
        if not self.healthy_book(now):
            return
        pending = []
        for due, horizon, fill in self.pending_markouts:
            if self.book.time < due:
                pending.append((due, horizon, fill))
                continue
            late = (self.book.time - due).total_seconds()
            value = None
            if late <= float(self.cfg.d("risk", "stale_book_seconds")):
                sign = 1 if fill["side"] == "buy" else -1
                value = sign * (self.book.mid - fill["price"]) / fill["price"] * BPS
            self.store.emit("markout", self.book.time, dict(
                trade_id=fill["trade_id"], order_id=fill["order_id"], horizon_seconds=horizon,
                fill_time=due-timedelta(seconds=horizon),
                markout_bps=value, status="estimated" if value is not None else "missing_fresh_book"))
        self.pending_markouts = pending

    def liquidity(self, now):
        orders = [order for order in self.paper.orders.values() if order.status in {"resting", "cancel_pending"}]
        bid = max([self.book.bid] + [o.price for o in orders if o.side == "buy"])
        ask = min([self.book.ask] + [o.price for o in orders if o.side == "sell"])
        midpoint = (bid + ask) / 2
        current = {}
        depth = {(row["side"], row["upper_bps"]): row for row in
                 self.book.depth(self.cfg.thresholds, midpoint)} if self.fleet and orders and bid < ask else {}
        for order in orders:
            bps = distance(order.price, midpoint)
            tier = self.cfg.campaign_tier(now, self.market.symbol, bps) if bid < ask else None
            if tier is not None:
                current[order.id] = dict(order_id=order.id, side=order.side, distance_bps=bps,
                                        tier_bps=self.cfg.thresholds[tier], notional=order.price * order.remaining)
                if self.fleet:
                    row = current[order.id]
                    competition = depth[order.side, row["tier_bps"]]
                    # Flat, equal-size per-side/tier proxy. No official decay or
                    # bid/ask pool split is implied.
                    row["share_proxy"] = (row["notional"] / (row["notional"] + competition["notional"])
                                          if competition["observed_to_boundary"] else None)
        if self.previous_sample and self.previous_sample.date() == now.date():
            elapsed = D(str((now - self.previous_sample).total_seconds()))
            if elapsed <= self.cfg.d("market_data", "sample_seconds") * 2:
                for identifier in self.previous_liquidity.keys() & current.keys():
                    before, after = self.previous_liquidity[identifier], current[identifier]
                    if before["tier_bps"] != after["tier_bps"]:
                        continue
                    notional = min(before["notional"], after["notional"])
                    self.store.emit("liquidity", now, dict(
                        **{k: v for k, v in after.items() if k != "notional"}, effective_notional=notional,
                        eligible_seconds=elapsed, notional_seconds=elapsed * notional,
                        official_score=None, estimated_score_proxy=elapsed * notional,
                        campaign=self.cfg.rewards["campaign_id"], status="estimated_from_samples"))
        self.previous_liquidity, self.previous_sample = current, now
        return midpoint, current

    def _maybe_feed_alert(self, now):
        if not (self._feed_down and self._down_at and self.notifier and not self._down_notified):
            return
        if (now - self._down_at).total_seconds() < FEED_QUIET_SECONDS:
            return
        last = getattr(self.notifier, "_feed_alert_at", None)
        if last is not None and (now - last).total_seconds() < FEED_REPEAT_SECONDS:
            return
        self.notifier._feed_alert_at = now
        self._down_notified = True
        self.notifier.send(
            f"行情断了\n{self.market.symbol}\n原因 {self._down_reason}\n程序会自己重连")

    def sample(self, now, allow_placement=True):
        self._maybe_feed_alert(now)
        self.update_paper(now, allow_placement)
        reason = self.reason(now)
        if not self.healthy_book(now):
            self.previous_liquidity = {}
            return
        book = self.book
        returns = [math.log(float(b / a)) for (_, a), (_, b) in zip(self.market_mids, list(self.market_mids)[1:])]
        extras = dict(
            market_state=self.contract_data and self.contract_data.get("isClosed"),
            volume_24h_usd=self.contract_data and self.contract_data.get("usdVolume"),
            index_price=self.contract_data and self.contract_data.get("indexPrice"), funding_rate=self.rate,
            mark_price=self.mark, external_fair_price=self.external, oracle_price=self.oracle,
            realized_volatility_bps=math.sqrt(sum(r*r for r in returns)) * 10000 if returns else None)
        self.emit("book", now, dict(exchange_time=book.time, best_bid=book.bid, best_ask=book.ask,
                  orderbook_mid=book.mid, reward_reference_mid=book.mid, spread_bps=(book.ask-book.bid)/book.mid*BPS,
                  **({} if self.fleet else dict(bids=list(book.bids.items()), asks=list(book.asks.items()))),
                  depth=book.depth(self.cfg.thresholds),
                  **extras))
        stats = {"market": self.market.symbol, "mid": book.mid, "spread_bps": (book.ask-book.bid)/book.mid*BPS,
                 "ws": "connected", "risk": reason,
                 "api_errors": dict(self.api_errors), "trend_paused_side": self.trend_side}
        if self.session_label:
            stats.update(underlying_session=self.session_label(self.market.symbol, now),
                         ondo_is_closed=extras["market_state"], in_price_discovery=self.discovery)
        if self.paper:
            paper = self.paper
            reward_mid, liquidity = self.liquidity(now)
            mark = self.mark or book.mid
            stats.update(inventory=paper.qty, inventory_usd=paper.qty * mark, volume=paper.volume,
                         realized_price_pnl=paper.realized, unrealized_price_pnl=paper.unrealized(mark),
                         fees=paper.fees, rebates=paper.rebates, funding=paper.funding, equity=paper.equity(mark),
                         eligible_sides=len(liquidity),
                         funding_status="estimated", paper_reward_reference_mid=reward_mid, halt=paper.halt,
                         quotes=[dict(id=o.id, price=o.price, side=o.side, remaining=o.remaining,
                                      status=o.status, distance_bps=distance(o.price, reward_mid),
                                      tier_bps=liquidity.get(o.id, {}).get("tier_bps"))
                                 for o in paper.orders.values()])
            self.store.emit("state", now, stats)
        if self.last_status is None or (now-self.last_status).total_seconds() >= (60 if self.fleet else 5):
            log.info("%s", dump(stats))
            self.last_status = now

    def maybe_heartbeat(self, now):
        notifier = self.notifier
        if notifier is None or not notifier.enabled:
            return
        if self._heartbeat_at is None:
            self._heartbeat_at = now
            return
        if (now - self._heartbeat_at).total_seconds() < notifier.interval:
            return
        self._beat_books = self._beat_trades = 0
        self._heartbeat_at = now
        from .digest import claim_digest, render_mm
        stamp = Path("data") / "digest_at"
        if claim_digest(stamp, now, notifier.interval):
            image = render_mm(Path("data"))
            notifier.send_photo(
                image,
                caption="做市算法 paper。BTC、CRCL、NVDA、MU 纸面做市：中间价外 4bp，有仓只减仓，不利 12bp 平仓。这是模拟，不是实盘。",
            )

    def disconnect(self, reason):
        was_connected = self.connected
        now = datetime.now(UTC)
        if self.paper:
            self.paper.cancel_all(now, immediate=True)
        self.connected = False
        self.book = self.book_received = self.mark_at = self.funding_at = None
        self.mark = self.external = self.rate = self.oracle = None
        self.discovery = False
        self.market_mids.clear()
        self.trend_mids.clear()
        self.previous_liquidity = {}
        self.emit("feed_status", now, {"status": "disconnected", "reason": reason})
        self.store.flush()
        if was_connected and reason != "shutdown" and self.notifier:
            self._feed_down = True
            if self._down_at is None:
                self._down_at = now
                self._down_reason = reason

    async def feed(self):
        source = Feed(self.market.symbol, int(self.cfg.d("market_data", "depth_levels")),
                      float(self.cfg.d("market_data", "heartbeat_seconds")))
        delay = 5
        loop = asyncio.get_running_loop()
        while True:
            started = loop.time()
            try:
                await source.read(self.message)
            except Exception as error:
                if loop.time() - started >= 60:
                    delay = 5
                self.disconnect(type(error).__name__)
                log.warning("public feed interrupted %s", str(error).strip() or type(error).__name__)
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)

    async def refresh_contract(self):
        while True:
            try:
                self.contract_data = await asyncio.to_thread(contract, self.market.symbol)
                self.contract_at = datetime.now(UTC)
                self.api_errors["contract"] = 0
            except Exception as error:
                self.api_errors["contract"] = self.api_errors.get("contract", 0) + 1
                log.warning("contract poll failed %s", error)
            await asyncio.sleep(float(self.cfg.d("market_data", "contract_poll_seconds")))

    async def funding_history(self):
        while True:
            try:
                result = await asyncio.to_thread(get, "/v1/perps/funding_rate_history", market=self.market.symbol, limit=10)
                now = datetime.now(UTC)
                for row in sorted(result["result"], key=lambda x: utc(x["time"])):
                    paid_at = utc(row["time"])
                    interval = paid_at.replace(minute=0, second=0, microsecond=0)
                    if interval < self.started or interval in self.paper.settlement_ids:
                        continue
                    mark = next((p for t, p in reversed(self.oracle_history) if 0 <=
                                 (paid_at-t).total_seconds() <= float(self.cfg.d("risk", "stale_reference_seconds"))), None)
                    self.paper.settle(now, interval, decimal(row["fundingRate"]), mark)
                self.api_errors["funding"] = 0
            except Exception as error:
                self.api_errors["funding"] = self.api_errors.get("funding", 0) + 1
                log.warning("funding poll failed %s", error)
            await asyncio.sleep(float(self.cfg.d("market_data", "funding_poll_seconds")))

    async def run(self, duration, shared_contracts=False, shared_feed=False):
        tasks = [] if shared_feed else [asyncio.create_task(self.feed())]
        if not shared_contracts:
            tasks.append(asyncio.create_task(self.refresh_contract()))
        if self.paper:
            tasks.append(asyncio.create_task(self.funding_history()))
        if self.paper and self.fleet:
            tasks.append(asyncio.create_task(self.order_clock()))
        loop = asyncio.get_running_loop()
        end = loop.time() + duration if duration else math.inf
        try:
            while loop.time() < end:
                now = datetime.now(UTC)
                self.sample(now)
                self.maybe_heartbeat(now)
                self.seen_trades = {key: time for key, time in self.seen_trades.items()
                                    if (now-time).total_seconds() < 3600}
                self.store.flush()
                await asyncio.sleep(min(end-loop.time(), float(self.cfg.d("market_data", "sample_seconds"))))
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.sample(datetime.now(UTC), allow_placement=False)
            self.disconnect("shutdown")

    async def order_clock(self):
        # A quiet book should not stretch the configured placement/cancel
        # latency to the next WebSocket update or two-second report sample.
        while True:
            await asyncio.sleep(.05)
            if self.book and any(o.status in {"placing", "cancel_pending"} for o in self.paper.orders.values()):
                now = datetime.now(UTC)
                self.paper.advance(now, self.book, self.reason(now) is None and not self.paper.halt,
                                   self.mark or self.book.mid)
