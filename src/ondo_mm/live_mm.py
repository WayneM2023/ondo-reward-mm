"""Live post-only quotes for the Circle subaccount. One market, one small clip."""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from websockets.asyncio.client import connect

from .market import BPS, REST, WS, Book, D, contract, decimal, distance, market_details
from .paper import round_step

log = logging.getLogger("live")

ROOT = Path(__file__).resolve().parents[2]
MARKET = "CRCL-USD.P"
ACCOUNT_ID = "3606832649302196117"
ORDER_USD = D(10)
MAX_INV_USD = D(15)
MAX_ORDER_USD = D(15)
TARGET = D(4)
LOW = D(3)
HIGH = D(5)
SKEW = D("1.5")
ADVERSE = D(12)
TRIGGER = D(8)
WINDOW_SECONDS = 15
HOLD_SECONDS = 60
STALE_BOOK = 8
STALE_MARK = 20
DAILY_LOSS = D(1)
DRAWDOWN = D(2)
MIN_AVAILABLE = D(30)
ZERO = D(0)
KILL = ROOT / "data" / "STOP_LIVE"
PID = ROOT / "data" / "live-crcl.pid"


@dataclass
class Decision:
    quotes: dict
    flatten: bool


def load_sub_credentials(root=ROOT):
    found = {}
    for line in (root / ".env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        found[key.strip()] = value.strip().strip('"').strip("'")
    key_id = found.get("ONDO_SUB_KEY_ID", "")
    secret = found.get("ONDO_SUB_API_SECRET", "")
    if not key_id.startswith("ondoKeyId_") or not secret.startswith("ondoApiSecret_"):
        raise SystemExit("子账户密钥没有放进 .env")
    return key_id, secret


def clip_size(mid, lot):
    if mid <= 0 or lot <= 0:
        return ZERO
    size = round_step(ORDER_USD / mid, lot)
    if size * mid < ORDER_USD:
        nxt = size + lot
        if nxt * mid <= MAX_INV_USD and nxt * mid <= MAX_ORDER_USD:
            size = nxt
    if size * mid > MAX_INV_USD or size * mid > MAX_ORDER_USD:
        size = round_step(min(MAX_INV_USD, MAX_ORDER_USD) / mid, lot)
    return size if size >= lot else ZERO


def adverse_bps(qty, entry, mark):
    if qty == 0 or entry <= 0 or mark <= 0:
        return ZERO
    direction = D(1) if qty > 0 else D(-1)
    return (entry - mark) / entry * BPS * direction


def _band(side, qty, mark):
    sign = D(1) if side == "buy" else D(-1)
    ratio = ZERO if mark <= 0 else min(D(1), max(-D(1), qty * mark / MAX_INV_USD))
    offset = sign * ratio * SKEW
    side_low = min(HIGH, max(LOW, LOW + offset))
    side_high = min(HIGH, max(LOW, HIGH + offset))
    side_target = min(side_high, max(side_low, TARGET + offset))
    return side_low, side_high, side_target, offset


def _price_at(mid, side, distance_bps, tick):
    sign = D(1) if side == "buy" else D(-1)
    rounding = ROUND_FLOOR if sign > 0 else ROUND_CEILING
    return round_step(mid * (1 - sign * distance_bps / BPS), tick, rounding)


def _fit_price(mid, side, low, high, target, tick):
    price = _price_at(mid, side, target, tick)
    for _ in range(4):
        if price <= 0:
            return None
        gap = distance(price, mid)
        if low <= gap <= high:
            return price
        step = tick if (side == "buy") == (gap > high) else -tick
        nxt = price + step
        if nxt <= 0:
            return None
        nxt_gap = distance(nxt, mid)
        # One tick can jump from above the band to below it. No legal price then.
        if (gap > high and nxt_gap < low) or (gap < low and nxt_gap > high):
            return None
        price = nxt
    return None


def side_price(mid, bid, ask, side, qty, mark, tick):
    if mid <= 0 or tick <= 0:
        return None
    side_low, side_high, side_target, _offset = _band(side, qty, mark)
    price = _fit_price(mid, side, side_low, side_high, side_target, tick)
    if price is None:
        price = _fit_price(mid, side, LOW, HIGH, TARGET, tick)
    if price is None:
        return None
    if side == "buy" and price >= ask:
        return None
    if side == "sell" and price <= bid:
        return None
    return price


def decide(mid, bid, ask, qty, entry, mark, trend, cooldown_until, now, tick, lot):
    if adverse_bps(qty, entry, mark) >= ADVERSE and qty != 0:
        return Decision({}, True)
    if qty == 0 and cooldown_until is not None and now < cooldown_until:
        return Decision({}, False)
    reduce_only = qty != 0
    opening = clip_size(mid, lot)
    quotes = {}
    for side, sign in (("buy", D(1)), ("sell", D(-1))):
        reducing = reduce_only and sign * qty < 0
        if trend and not reducing and (side == trend or sign * qty >= 0):
            continue
        if reduce_only and not reducing:
            continue
        price = side_price(mid, bid, ask, side, qty if reducing else ZERO, mark, tick)
        if price is None:
            continue
        if reducing:
            size = round_step(abs(qty), lot)
            if size > abs(qty):
                size -= lot
        else:
            room = MAX_INV_USD / mark - abs(qty) if mark > 0 else ZERO
            size = min(opening, round_step(max(ZERO, room), lot))
        if size < lot or size * price > MAX_ORDER_USD or size * price > MAX_INV_USD:
            continue
        quotes[side] = (price, size, reducing)
    if "buy" in quotes and "sell" in quotes and quotes["buy"][0] >= quotes["sell"][0]:
        return Decision({}, False)
    return Decision(quotes, False)


def next_trend(history, book_time, mid, now, trend_side, trend_until):
    if history and book_time <= history[-1][0]:
        return trend_side, trend_until
    history.append((book_time, mid))
    cutoff = book_time - timedelta(seconds=WINDOW_SECONDS)
    while history and history[0][0] < cutoff:
        history.pop(0)
    if not history or (book_time - history[0][0]).total_seconds() < WINDOW_SECONDS / 2:
        return trend_side, trend_until
    move = (mid / history[0][1] - 1) * BPS
    if abs(move) >= TRIGGER:
        return ("sell" if move > 0 else "buy"), now + timedelta(seconds=HOLD_SECONDS)
    if trend_until is not None and now >= trend_until:
        return None, None
    return trend_side, trend_until


def format_step(value, step):
    places = max(0, -step.as_tuple().exponent)
    return f"{value:.{places}f}"


def signed_qty(row):
    quantity = decimal(row.get("netQuantity") or 0)
    direction = row.get("direction")
    if direction == "short":
        return -abs(quantity)
    if direction == "long":
        return abs(quantity)
    if direction == "neutral":
        return ZERO
    return quantity


class Reject(Exception):
    def __init__(self, status, code, message):
        self.status, self.code = status, code
        super().__init__(f"{status} {code} {message}"[:240])


class Client:
    def __init__(self, key_id, secret):
        self.key_id, self.secret = key_id, secret

    def _request(self, method, path, params=None, body=None):
        query = urlencode(params) if params else ""
        request_path = path + (("?" + query) if query else "")
        raw = "" if body is None else json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        timestamp = str(int(time.time() * 1000))
        payload = timestamp + method.upper() + request_path + raw
        signature = hmac.new(self.secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        headers = {
            "Accept": "application/json",
            "User-Agent": "ondo-reward-mm/0.1 (live quote)",
            "ONDO-KEY-ID": self.key_id,
            "ONDO-TIMESTAMP": timestamp,
            "ONDO-SIGN": signature,
        }
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = raw.encode()
        request = Request(REST + request_path, data=data, method=method.upper(), headers=headers)
        try:
            with urlopen(request, timeout=15) as response:
                parsed = json.load(response)
        except HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")[:400]
            code, message = str(exc.code), text
            try:
                parsed = json.loads(text)
                code = str(parsed.get("error_code") or exc.code)
                message = str(parsed.get("error") or text)
            except json.JSONDecodeError:
                pass
            raise Reject(exc.code, code, message) from None
        except URLError as exc:
            raise Reject(0, "network", str(exc.reason)) from None
        if parsed.get("success") is not True:
            raise Reject(200, str(parsed.get("error_code") or "rejected"), str(parsed.get("error") or "rejected"))
        return parsed

    def get(self, path, params=None):
        return self._request("GET", path, params=params).get("result")

    def post_order(self, body):
        return self._request("POST", "/v1/perps/orders", body=body).get("result") or {}

    def cancel_all(self):
        return self._request("DELETE", "/v1/perps/orders", params={"market": MARKET})

    def cancel_order(self, order_id):
        return self._request("DELETE", f"/v1/perps/orders/{order_id}")

    def account_ok(self):
        result = self.get("/v1/account")
        sub = result.get("subaccount") or {}
        disabled = result.get("disabledFunctionality") or {}
        if str(result.get("accountID")) != ACCOUNT_ID or str(sub.get("id")) != ACCOUNT_ID:
            raise SystemExit("这把密钥不是 50U 的 Circle 子账户，没有下单")
        if result.get("accountState") != "open" or not sub.get("tradingEnabled") or disabled.get("disablePerps"):
            raise SystemExit("子账户当前不能交易")
        if MARKET not in set(sub.get("enabledMarkets") or []):
            raise SystemExit("子账户没有打开 CRCL")
        return sub.get("label") or "subaccount"

    def balance(self):
        return self.get("/v1/perps/balance")

    def position(self):
        rows = self.get("/v1/perps/positions") or []
        others = [row["market"] for row in rows if row.get("market") != MARKET and signed_qty(row) != 0]
        if others:
            raise Reject(200, "foreign_position", ",".join(others))
        ours = [row for row in rows if row.get("market") == MARKET and signed_qty(row) != 0]
        if not ours:
            return ZERO, ZERO, ZERO
        row = ours[0]
        qty = signed_qty(row)
        entry = decimal(row["averageEntryPrice"]) if row.get("averageEntryPrice") else ZERO
        mark = decimal(row["markPrice"]) if row.get("markPrice") else ZERO
        return qty, entry, mark

    def open_orders(self):
        rows = self.get("/v1/perps/orders", {"market": MARKET, "status": "open", "limit": "50"}) or []
        return [row for row in rows if row.get("market") == MARKET and row.get("status") in {"open", "pending"}]

    def flatten(self, qty, bid, ask, tick, lot):
        side = "sell" if qty > 0 else "buy"
        size = round_step(abs(qty), lot)
        if size > abs(qty):
            size -= lot
        if size < lot:
            return False
        common = {"market": MARKET, "side": side, "size": format_step(size, lot), "reduceOnly": True}
        try:
            self.post_order(dict(common, type="market", clientOrderId="mm" + uuid.uuid4().hex))
            return True
        except Reject as exc:
            if exc.code not in {"market_orders_disabled", "invalid_market_order_fields", "reduce_only_invalid_tif"}:
                raise
            touch = bid if side == "sell" else ask
            if touch is None or touch <= 0:
                raise
            self.post_order(dict(
                common, type="limit", price=format_step(touch, tick), timeInForce="IOC",
                clientOrderId="mm" + uuid.uuid4().hex))
            return True


def _same(order, price, size, reduce_only):
    remaining = decimal(order.get("size") or 0) - decimal(order.get("filledSize") or 0)
    posted = order.get("price")
    return (order.get("side") in {"buy", "sell"} and order.get("side")
            and posted not in (None, "") and decimal(posted) == price and remaining == size
            and bool(order.get("reduceOnly")) is bool(reduce_only)
            and order.get("type", "limit") == "limit")


def _book_ok(state, now):
    if state.book is None or state.book_at is None:
        return False
    age = (now - state.book_at).total_seconds()
    exchange_age = (now - state.book.time).total_seconds()
    # Exchange timestamps can sit a little ahead of this PC. Receipt time is the liveness check.
    return -2 <= age <= STALE_BOOK and -30 <= exchange_age <= STALE_BOOK


def _mark_ok(state, now):
    return state.mark is not None and state.mark > 0 and state.mark_at is not None and (
        now - state.mark_at).total_seconds() <= STALE_MARK


def on_public(state, channel, row, sent):
    now = datetime.now(UTC)
    if channel == "depthBooksPerps":
        try:
            book = Book.parse(row)
        except (ValueError, KeyError):
            return
        if state.book is not None and book.time < state.book.time:
            return
        state.book, state.book_at = book, now
        state.trend_side, state.trend_until = next_trend(
            state.trend_mids, book.time, book.mid, now, state.trend_side, state.trend_until)
        state.mids.append((now, book.mid))
        state.mids = [(stamp, mid) for stamp, mid in state.mids if (now - stamp).total_seconds() <= 30]
    elif channel == "markPricesPerps":
        stamp = sent
        raw = row.get("lastUpdatedTime")
        if raw:
            stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00")).astimezone(UTC)
        if state.mark_at is not None and stamp < state.mark_at:
            return
        state.mark_at = stamp
        state.mark = decimal(row["markPrice"])
        if row.get("lastExternalPrice"):
            state.external = decimal(row["lastExternalPrice"])
        state.discovery = row.get("inPriceDiscovery") is True
    elif channel == "fundingRatesPerps":
        state.rate = decimal(row["rate"])
        state.funding_at = sent


class Run:
    def __init__(self, client):
        self.client = client
        self.stop = asyncio.Event()
        self.armed = False
        self.book = None
        self.book_at = None
        self.mark = None
        self.mark_at = None
        self.external = None
        self.discovery = False
        self.rate = None
        self.funding_at = None
        self.trend_side = None
        self.trend_until = None
        self.trend_mids = []
        self.mids = []
        self.tick = None
        self.lot = None
        self.market_open = False
        self.balance = None
        self.cooldown_until = None
        self.halt = None

    def block_reason(self, now):
        if not self.armed:
            return "switch_off"
        if not self.market_open or self.discovery:
            return "market_closed"
        if not _book_ok(self, now):
            return "stale_book"
        if not _mark_ok(self, now):
            return "stale_mark"
        if self.external is None or self.external <= 0 or distance(self.book.mid, self.external) > D(100):
            return "external_deviation"
        if self.rate is None or self.funding_at is None or (now - self.funding_at).total_seconds() > 120:
            return "stale_funding"
        if abs(self.rate) > D("0.001"):
            return "funding_limit"
        prices = [mid for _, mid in self.mids]
        if len(prices) >= 2 and distance(max(prices), min(prices)) > D(100):
            return "volatility"
        return None

    async def private_loop(self):
        key_id, secret = self.client.key_id, self.client.secret
        while not self.stop.is_set():
            try:
                async with connect(WS, open_timeout=10, close_timeout=2, ping_interval=None) as socket:
                    stamp = str(int(time.time() * 1000))
                    sign = hmac.new(secret.encode(), (stamp + "ondo_perps_ws_login").encode(), hashlib.sha256).hexdigest()
                    await socket.send(json.dumps({"op": "login", "args": {"key": key_id, "time": stamp, "sign": sign}}))
                    await self._expect(socket, {"loggedIn"})
                    await socket.send(json.dumps({
                        "op": "subscribe", "channel": "cancelAllOrdersAfterPerps", "timeout_seconds": 15}))
                    await self._expect(socket, {"subscribed"})
                    self.armed = True
                    log.info("断线保护已打开，15秒无心跳会撤掉挂单")
                    while not self.stop.is_set():
                        try:
                            raw = await asyncio.wait_for(socket.recv(), timeout=5)
                        except TimeoutError:
                            await socket.send('{"op":"ping"}')
                            continue
                        message = json.loads(raw)
                        if message.get("type") == "error":
                            log.warning("私有行情错误 %s", str(message.get("message") or message.get("msg") or message.get("code") or "error")[:160])
                            break
                        if message.get("type") == "pong":
                            continue
                        await socket.send('{"op":"ping"}')
                    if self.stop.is_set():
                        await socket.send(json.dumps({
                            "op": "subscribe", "channel": "cancelAllOrdersAfterPerps", "timeout_seconds": 0}))
            except Exception as exc:
                log.warning("私有连接断开 %s", exc)
            self.armed = False
            if not self.stop.is_set():
                await asyncio.sleep(2)

    async def _expect(self, socket, kinds):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        while loop.time() < deadline:
            raw = await asyncio.wait_for(socket.recv(), timeout=max(0.1, deadline - loop.time()))
            message = json.loads(raw)
            kind = message.get("type")
            if kind in kinds:
                return message
            if kind == "error":
                detail = message.get("message") or message.get("msg") or message.get("code") or "error"
                raise RuntimeError(str(detail)[:160])
        raise TimeoutError("private websocket")

    async def public_loop(self):
        from .market import Feed

        feed = Feed(MARKET, 20, 15)

        def handle(channel, row, sent):
            try:
                on_public(self, channel, row, sent)
            except Exception as exc:
                log.warning("行情解析失败 %s", exc)

        while not self.stop.is_set():
            task = asyncio.create_task(feed.read(handle))
            try:
                while not self.stop.is_set() and not task.done():
                    await asyncio.wait({task}, timeout=5)
                    if task.done() or self.book_at is None:
                        continue
                    age = (datetime.now(UTC) - self.book_at).total_seconds()
                    if age > STALE_BOOK:
                        log.info("盘口 %.1f 秒没有更新，重连", age)
                        break
            finally:
                if not task.done():
                    task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception) as exc:
                    if not isinstance(exc, asyncio.CancelledError):
                        log.warning("盘口断开 %s", exc)
            if self.stop.is_set():
                break
            self.book = self.book_at = None
            await asyncio.sleep(1)

    async def quote_loop(self):
        start_margin = peak = None
        errors = 0
        last_balance = 0.0
        last_meta = 0.0
        last_status = 0.0
        last_plan = None
        pending = {}
        while not self.stop.is_set():
            await asyncio.sleep(1)
            try:
                if KILL.exists():
                    self.halt = "手动停止"
                    break
                now = datetime.now(UTC)
                if time.time() - last_meta > 30:
                    self.market_open = await asyncio.to_thread(self._market_open)
                    row = await asyncio.to_thread(contract, MARKET)
                    if row.get("fundingRate") is not None:
                        self.rate = decimal(row["fundingRate"])
                        self.funding_at = now
                    if row.get("indexPrice"):
                        self.external = decimal(row["indexPrice"])
                    last_meta = time.time()
                qty, entry, position_mark = await asyncio.to_thread(self.client.position)
                orders = await asyncio.to_thread(self.client.open_orders)
                if time.time() - last_balance > 5 or self.balance is None:
                    self.balance = await asyncio.to_thread(self.client.balance)
                    last_balance = time.time()
                balance = self.balance or {}
                if balance.get("underLiquidation"):
                    self.halt = "接近强平"
                    break
                margin = decimal(balance.get("marginBalance") or 0)
                available = decimal(balance.get("availableMargin") or 0)
                if start_margin is None:
                    start_margin = peak = margin
                peak = max(peak, margin)
                if start_margin - margin >= DAILY_LOSS:
                    self.halt = "当天亏损达到1美元"
                    break
                if peak - margin >= DRAWDOWN:
                    self.halt = "回撤达到2美元"
                    break
                if abs(qty) * (position_mark or self.mark or ZERO) > MAX_INV_USD + D(1):
                    self.halt = "持仓超过上限"
                    break
                mark = position_mark if position_mark > 0 else (self.mark or ZERO)
                now = datetime.now(UTC)
                reason = self.block_reason(now)
                if reason or available < MIN_AVAILABLE and qty == 0:
                    if orders:
                        await asyncio.to_thread(self.client.cancel_all)
                    if time.time() - last_status > 30:
                        age = (now - self.book_at).total_seconds() if self.book_at else None
                        log.info("暂停挂单 %s mid %s 盘口年龄 %s 仓 %s", reason or "保证金不足",
                                 self.book.mid if self.book else "-", None if age is None else round(age, 1), qty)
                        last_status = time.time()
                    errors = 0
                    continue
                book = self.book
                choice = decide(
                    book.mid, book.bid, book.ask, qty, entry, mark, self.trend_side,
                    self.cooldown_until, now, self.tick, self.lot)
                if choice.flatten:
                    log.info("不利达到12bp，市价平仓 仓 %s 均价 %s 标记 %s", qty, entry, mark)
                    await asyncio.to_thread(self.client.cancel_all)
                    await asyncio.to_thread(self.client.flatten, qty, book.bid, book.ask, self.tick, self.lot)
                    self.cooldown_until = now + timedelta(seconds=HOLD_SECONDS)
                    errors = 0
                    continue
                wanted = choice.quotes
                extra = [row for row in orders if row.get("side") not in wanted or not _same(
                    row, *wanted[row["side"]])]
                if len(orders) > 2 or extra:
                    for row in extra or orders:
                        if row.get("orderId"):
                            await asyncio.to_thread(self.client.cancel_order, row["orderId"])
                    errors = 0
                    continue
                live = {row.get("side") for row in orders}
                for side in list(pending):
                    if side in live or time.time() - pending[side] > 3:
                        pending.pop(side, None)
                for side, (price, size, reduce_only) in wanted.items():
                    if side in live or side in pending:
                        continue
                    body = {
                        "market": MARKET, "side": side, "type": "limit",
                        "price": format_step(price, self.tick), "size": format_step(size, self.lot),
                        "timeInForce": "GTC", "postOnly": True, "reduceOnly": bool(reduce_only),
                        "clientOrderId": "mm" + uuid.uuid4().hex,
                    }
                    try:
                        result = await asyncio.to_thread(self.client.post_order, body)
                    except Reject as exc:
                        if reduce_only and exc.code == "reduce_only_invalid_tif":
                            body["reduceOnly"] = False
                            body["clientOrderId"] = "mm" + uuid.uuid4().hex
                            result = await asyncio.to_thread(self.client.post_order, body)
                        elif exc.code == "post_only_has_match":
                            log.info("这一档会吃进盘口，跳过 %s", "买" if side == "buy" else "卖")
                            continue
                        else:
                            raise
                    pending[side] = time.time()
                    log.info("挂%s %s @ %s 只减仓 %s 单号 %s",
                             "买" if side == "buy" else "卖", body["size"], body["price"],
                             body["reduceOnly"], str(result.get("orderId") or "")[:8])
                plan = (qty, tuple(sorted((side, str(price), str(size)) for side, (price, size, _) in wanted.items())))
                if plan != last_plan or time.time() - last_status > 60:
                    log.info("CRCL mid %s 仓 %s 均价 %s 保证金 %s 可用 %s 挂单 %s",
                             book.mid, qty, entry, margin, available, ",".join(sorted(live | set(wanted))))
                    last_status = time.time()
                    last_plan = plan
                errors = 0
            except Reject as exc:
                errors += 1
                log.warning("接口拒绝 %s %s", exc.code, exc)
                if exc.code in {"foreign_position", "insufficient_margin", "trading_disabled"} or errors >= 5:
                    self.halt = f"接口错误 {exc.code}"
                    break
            except Exception as exc:
                errors += 1
                log.warning("循环异常 %s", exc)
                if errors >= 5:
                    self.halt = "连续异常"
                    break
        qty = ZERO
        try:
            await asyncio.to_thread(self.client.cancel_all)
            qty, entry, mark = await asyncio.to_thread(self.client.position)
            if qty != 0 and self.halt:
                book = self.book
                bid = book.bid if book else None
                ask = book.ask if book else None
                await asyncio.to_thread(self.client.flatten, qty, bid, ask, self.tick, self.lot)
                log.info("停止前平仓 %s", qty)
        except Exception as exc:
            log.warning("停止撤单失败 %s 当前仓 %s", exc, qty)
        self.stop.set()
        log.info("实盘已停 %s", self.halt or "退出")

    def _market_open(self):
        row = contract(MARKET)
        return not row.get("isClosed") and not row.get("reduceOnly") and not row.get("disabled")


def claim_pid():
    PID.parent.mkdir(exist_ok=True)
    if PID.exists():
        text = PID.read_text(encoding="utf-8").strip()
        if text.isdigit():
            try:
                os.kill(int(text), 0)
            except OSError:
                pass
            else:
                raise SystemExit(f"实盘已经在跑，pid {text}")
    PID.write_text(str(os.getpid()), encoding="utf-8")


def preflight(client, run):
    label = client.account_ok()
    balance = client.balance()
    wallet = decimal(balance.get("walletBalance") or 0)
    available = decimal(balance.get("availableMargin") or 0)
    if wallet < D(40) or wallet > D(80):
        raise SystemExit(f"钱包是 {wallet}，不是这 50U 子账户，没有下单")
    qty, entry, mark = client.position()
    if qty != 0 and abs(qty) * (mark or D(1)) > MAX_INV_USD + D(1):
        raise SystemExit(f"子账户已有 CRCL 仓位 {qty}，超过上限，没有加仓")
    meta = market_details(MARKET)
    run.tick, run.lot = meta.tick, meta.lot
    run.market_open = run._market_open()
    run.balance = balance
    row = contract(MARKET)
    if row.get("fundingRate") is not None:
        run.rate = decimal(row["fundingRate"])
        run.funding_at = datetime.now(UTC)
    if row.get("indexPrice"):
        run.external = decimal(row["indexPrice"])
    client.cancel_all()
    log.info("子账户 %s 钱包 %s 可用 %s 持仓 %s CRCL %s tick %s lot %s 密钥 …%s",
             label, wallet, available, qty, "交易中" if run.market_open else "暂停",
             run.tick, run.lot, client.key_id[-4:])
    return entry


async def _main():
    key_id, secret = load_sub_credentials()
    client = Client(key_id, secret)
    run = Run(client)
    preflight(client, run)
    claim_pid()
    tasks = [
        asyncio.create_task(run.private_loop()),
        asyncio.create_task(run.public_loop()),
        asyncio.create_task(run.quote_loop()),
    ]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        run.stop.set()
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            task.result()
    finally:
        run.stop.set()
        try:
            client.cancel_all()
        except Exception as exc:
            log.warning("退出撤单失败 %s", exc)
        PID.unlink(missing_ok=True)


def main():
    ROOT.joinpath("data").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(ROOT / "data" / "live-crcl.log", encoding="utf-8"),
        ],
    )
    asyncio.run(_main())


if __name__ == "__main__":
    main()
