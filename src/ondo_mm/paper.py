"""Single-market, one-level maker simulation. Public trades drive fills."""
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from uuid import uuid4

from .market import BPS, Book, D, Market, distance

ZERO = D(0)


def round_step(value: Decimal, step: Decimal, rounding=ROUND_FLOOR) -> Decimal:
    return (value / step).to_integral_value(rounding=rounding) * step


def quote_price(mid, side, low, high, target, tick):
    """Pick the tick inside the band. One cent can jump a 4bp-wide band."""
    sign = D(1) if side == "buy" else D(-1)
    rounding = ROUND_FLOOR if sign > 0 else ROUND_CEILING
    price = round_step(mid * (1 - sign * target / BPS), tick, rounding)
    for _ in range(6):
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
        if (gap > high and nxt_gap < low) or (gap < low and nxt_gap > high):
            return None
        price = nxt
    return None


@dataclass
class Order:
    id: str
    side: str
    price: Decimal
    size: Decimal
    remaining: Decimal
    created_at: datetime
    active_at: datetime
    status: str = "placing"
    ahead: Decimal = ZERO
    cancel_at: datetime | None = None


class Paper:
    def __init__(self, config, market: Market, emit):
        self.config, self.market, self.emit = config, market, emit
        self.orders: dict[str, Order] = {}
        self.qty = self.entry = self.realized = self.fees = self.rebates = self.funding = self.volume = ZERO
        self.peak = self.daily_start = config.capital
        self.day = None
        self.halt = None
        self.last_place = {}
        self.positions = []
        self.settlement_ids = set()
        self.cooldown_until = None
        self.mid_history = deque()
        self.exit_edge_live = None

    def unrealized(self, mark):
        return self.qty * (mark - self.entry)

    def equity(self, mark):
        return self.config.capital + self.realized + self.unrealized(mark) - self.fees + self.rebates + self.funding

    def log_order(self, order, now, reason=None):
        self.emit("order", now, dict(order_id=order.id, client_order_id=order.id, side=order.side,
                  price=order.price, size=order.size, remaining=order.remaining, notional=order.price * order.remaining,
                  queue_ahead=order.ahead, created_at=order.created_at, active_at=order.active_at,
                  cancel_at=order.cancel_at, status=order.status, post_only=True,
                  cancellation_at=now if order.status == "cancelled" else None, reason=reason))

    def cancel(self, order, now, immediate=False, reason=None):
        if immediate or order.status == "placing":
            order.status = "cancelled"
            self.orders.pop(order.side, None)
        elif order.status != "cancel_pending":
            order.status = "cancel_pending"
            order.cancel_at = now + timedelta(milliseconds=float(self.config.d("paper", "cancel_latency_ms")))
        else:
            return
        self.log_order(order, now, reason)

    def cancel_all(self, now, immediate=False):
        for order in tuple(self.orders.values()):
            self.cancel(order, now, immediate)

    def crossing(self, side, price, book):
        other = self.orders.get("sell" if side == "buy" else "buy")
        boundary = book.ask if side == "buy" else book.bid
        if other:
            boundary = min(boundary, other.price) if side == "buy" else max(boundary, other.price)
        return price >= boundary if side == "buy" else price <= boundary

    def advance(self, now, book, allow_activation, mark):
        for order in tuple(self.orders.values()):
            if order.cancel_at is not None and now >= order.cancel_at:
                self.cancel(order, order.cancel_at, immediate=True)
            elif allow_activation and order.status == "placing" and now >= order.active_at:
                exceeds_capacity = order.remaining > self.capacity(order.side, order.price, mark, order)
                if self.crossing(order.side, order.price, book) or exceeds_capacity:
                    order.status = "rejected"
                    self.orders.pop(order.side)
                    self.log_order(order, now, "risk_capacity" if exceeds_capacity else "post_only_would_cross")
                else:
                    order.active_at = now
                    order.status = "resting"
                    levels = book.bids if order.side == "buy" else book.asks
                    order.ahead = levels.get(order.price, ZERO)
                    self.log_order(order, now)

    def capacity(self, side, price, mark, excluding=None):
        ref = max(price, mark, *(o.price for o in self.orders.values()))
        held = {s: o.remaining for s, o in self.orders.items() if o is not excluding}
        sign = D(1) if side == "buy" else D(-1)
        limit = self.config.d("inventory", "max_inventory_usd") / ref
        opposite = "sell" if side == "buy" else "buy"
        if abs(self.qty) >= limit:
            directional = max(ZERO, -sign * self.qty - held.get(side, ZERO))
        else:
            directional = limit - sign * self.qty - held.get(side, ZERO)
        gross_reserved = (abs(self.qty) + sum(held.values())) * ref
        gross_room = (self.config.d("risk", "max_gross_exposure_usd") - gross_reserved) / ref
        leverage = D(str(self.config.raw["leverage"]))
        margin_room = ((self.equity(mark) - self.config.d("risk", "min_available_margin_usd")) *
                       leverage - gross_reserved) / ref
        if abs(self.qty) >= limit and held.get(opposite, ZERO) and sign * self.qty < 0:
            return ZERO
        return max(ZERO, min(directional, gross_room, margin_room))

    def tick(self, now, book, mark, block_reason, allow_placement=True, *, trend=None):
        equity = self.equity(mark)
        if now.date() != self.day:
            self.day = now.date()
            self.daily_start = getattr(self, "last_equity", self.config.capital)
            if self.halt == "daily_loss":
                self.halt = None
        self.last_equity = equity
        self.peak = max(self.peak, equity)
        if self.peak - equity >= self.config.d("risk", "max_drawdown_usd"):
            self.halt = "drawdown"
        elif not self.halt and self.daily_start - equity >= self.config.d("risk", "max_daily_loss_usd"):
            self.halt = "daily_loss"
        if block_reason or self.halt:
            self.cancel_all(now)
            self.advance(now, book, allow_activation=False, mark=mark)
            return
        if self.cooldown_until and now < self.cooldown_until and self.qty == 0:
            self.cancel_all(now)
            self.advance(now, book, allow_activation=False, mark=mark)
            return
        low, high, target, quote_mid = self._levels(now, book.mid)
        if self._adverse_limit() and self._adverse_bps(mark) >= self._adverse_limit():
            self._force_exit(now, book)
            self.advance(now, book, allow_activation=False, mark=mark)
            return
        self.advance(now, book, allow_activation=False, mark=mark)
        s = self.config
        mid = book.mid
        ratio = self.qty * mark / s.d("inventory", "max_inventory_usd")
        price_skew = min(D(1), max(-D(1), ratio)) * s.inventory_price_skew
        reduce_only = self.qty != 0
        for side, sign in (("buy", D(1)), ("sell", D(-1))):
            order = self.orders.get(side)
            reducing = reduce_only and sign * self.qty < 0
            # A pause blocks new risk. The reducing quote stays up so a favorable move can flatten.
            if trend and not reducing and (side == trend or sign * self.qty >= 0):
                if order:
                    self.cancel(order, now, reason="one_way_pause")
                continue
            if reduce_only and not reducing:
                if order:
                    self.cancel(order, now, reason="inventory_reduce_only")
                continue
            if reducing and s.exit_edge_bps > 0:
                self._quote_anchored_exit(now, book, mark, side, allow_placement)
                continue
            reduction_limit = abs(self.qty) if trend or reduce_only else None
            offset = sign * price_skew
            side_low = min(high, max(low, low + offset))
            side_high = min(high, max(low, high + offset))
            side_target = min(side_high, max(side_low, target + offset))
            if order:
                if (order.remaining > self.capacity(side, order.price, mark, order)
                        or (reduction_limit is not None and order.remaining > reduction_limit)
                        or not side_low <= distance(order.price, quote_mid) <= side_high):
                    self.cancel(order, now, reason="quote_outside_policy")
                continue
            if not allow_placement:
                continue
            last = self.last_place.get(side)
            if last and (now - last).total_seconds() * 1000 < float(s.d("strategy", "min_refresh_interval_ms")):
                continue
            price = quote_price(quote_mid, side, side_low, side_high, side_target, self.market.tick)
            spread_bps = (book.ask - book.bid) / mid * BPS
            if price is None or self.crossing(side, price, book):
                if price is None:
                    skip_reason = "outside_quote_band"
                else:
                    skip_reason = "spread_would_cross"
                self.emit("quote_skip", now, dict(
                    side=side, reason=skip_reason, spread_bps=spread_bps, bid=book.bid, ask=book.ask,
                    mid=mid, target_bps=side_target))
                continue
            skew = max(ZERO, 1 - sign * ratio) if s.raw["inventory"]["enable_size_skew"] else D(1)
            size = min(s.d("strategy", "base_order_size_usd") * skew / price,
                       s.d("risk", "max_order_notional_usd") / price, self.capacity(side, price, mark))
            if reduction_limit is not None:
                size = min(size, reduction_limit)
            size = round_step(size, self.market.lot)
            if (size <= 0 or size < (self.market.min_size or ZERO) or
                    size * price < max(s.minimum, self.market.min_notional or ZERO)):
                continue
            active_at = now + timedelta(milliseconds=float(s.d("paper", "placement_latency_ms")))
            order = Order(uuid4().hex, side, price, size, size, now, active_at)
            self.orders[side] = order
            self.last_place[side] = now
            self.log_order(order, now)
        self.advance(now, book, allow_activation=allow_placement, mark=mark)

    def trade(self, trade, when, received, book: Book, external, diagnose=None):
        side = {"buy": "sell", "sell": "buy"}.get(trade["aggressor_side"])
        order = self.orders.get(side)
        def skip(reason):
            if diagnose is not None:
                diagnose(reason, order)

        if order is None:
            skip("no_order")
            return
        if order.status == "placing" or when < order.active_at:
            skip("placement_latency")
            return
        if order.status not in {"resting", "cancel_pending"} or (order.cancel_at is not None and when >= order.cancel_at):
            skip("cancel_already_effective")
            return
        price, quantity = D(trade["price"]), D(trade["size"])
        # Same-price prints deplete displayed queue ahead. Trade-through also
        # requires actual print volume, even though the observed book traded past us.
        if (side == "buy" and price > order.price) or (side == "sell" and price < order.price):
            skip("price_did_not_reach_quote")
            return
        if price != order.price:
            order.ahead = ZERO
        consumed = min(quantity, order.ahead)
        order.ahead -= consumed
        fill = round_step(min(quantity - consumed, order.remaining), self.market.lot)
        if fill <= 0:
            skip("queue_ahead" if quantity == consumed else "less_than_lot_after_queue")
            return
        result = self._account_fill(side, order.price, fill, when, book, external, "maker", None,
                                     order=order, trade_id=trade["id"], log_at=received)
        skip("filled")
        return result

    def _quote_anchored_exit(self, now, book, mark, side, allow_placement):
        """Rest the flatten at entry ± exit_edge_bps. A new mid does not give the fill back."""
        sign = D(1) if side == "buy" else D(-1)
        rounding = ROUND_FLOOR if side == "buy" else ROUND_CEILING
        edge = self.exit_edge_live or self.config.exit_edge_bps
        price = round_step(
            self.entry * (1 - sign * edge / BPS), self.market.tick, rounding)
        order = self.orders.get(side)
        if price <= 0 or self.crossing(side, price, book):
            if order:
                self.cancel(order, now, reason="exit_would_cross")
            return
        if order:
            if order.price != price or order.remaining > abs(self.qty):
                self.cancel(order, now, reason="exit_reprice")
            return
        if not allow_placement:
            return
        last = self.last_place.get(side)
        if last and (now - last).total_seconds() * 1000 < float(self.config.d("strategy", "min_refresh_interval_ms")):
            return
        size = round_step(min(abs(self.qty), self.capacity(side, price, mark)), self.market.lot)
        if size <= 0 or size < (self.market.min_size or ZERO):
            return
        minimum = max(self.config.minimum, self.market.min_notional or ZERO)
        if minimum and size * price < minimum:
            return
        active_at = now + timedelta(milliseconds=float(self.config.d("paper", "placement_latency_ms")))
        order = Order(uuid4().hex, side, price, size, size, now, active_at)
        self.orders[side] = order
        self.last_place[side] = now
        self.log_order(order, now)

    def _levels(self, now, mid):
        """Quote band. Volatility mode replaces the fixed distance; a shift moves the reference."""
        low = self.config.d("strategy", "refresh_lower_bps")
        high = self.config.d("strategy", "refresh_upper_bps")
        target = self.config.d("strategy", "target_distance_bps")
        quote_mid = mid
        if mid > 0 and (self.config.vol_quote or self.config.shift_enabled):
            self._remember_mid(now, mid)
            span = self._span_bps()
            move = self._move_bps()
            if self.config.vol_quote and span is not None:
                target = min(self.config.vol_max, max(self.config.vol_min, span))
                low = max(self.config.vol_min, target - D(4))
                high = target + D(4)
                if low > target:
                    low = target
                if high < target:
                    high = target
            if self.config.shift_enabled and span is not None and move is not None:
                cap = span / D(2)
                shift = min(cap, max(-cap, move))
                quote_mid = mid * (1 + shift / BPS)
        if self.qty == 0 and self.config.vol_quote:
            self.exit_edge_live = target
        return low, high, target, quote_mid

    def _remember_mid(self, now, mid):
        history = self.mid_history
        if history and now <= history[-1][0]:
            return
        history.append((now, mid))
        cutoff = now - timedelta(seconds=self.config.vol_window)
        while history and history[0][0] < cutoff:
            history.popleft()

    def _span_bps(self):
        history = self.mid_history
        if len(history) < 2:
            return None
        if (history[-1][0] - history[0][0]).total_seconds() < self.config.vol_window / 3:
            return None
        last = history[-1][1]
        if last <= 0:
            return None
        prices = [price for _, price in history]
        return (max(prices) - min(prices)) / last * BPS

    def _move_bps(self):
        history = self.mid_history
        if len(history) < 2 or history[0][1] <= 0:
            return None
        return (history[-1][1] / history[0][1] - 1) * BPS

    def _adverse_limit(self):
        limit = self.config.max_adverse_bps
        edge = self.exit_edge_live
        if self.config.vol_stop_multiple and edge:
            scaled = edge * self.config.vol_stop_multiple
            limit = scaled if limit <= 0 else max(limit, scaled)
        return limit

    def _adverse_bps(self, mark):
        if self.qty == 0 or self.entry == 0 or not mark:
            return ZERO
        direction = D(1) if self.qty > 0 else D(-1)
        return (self.entry - mark) / self.entry * BPS * direction

    def _force_exit(self, now, book):
        side = "sell" if self.qty > 0 else "buy"
        price = book.bid if side == "sell" else book.ask
        self.cancel_all(now, immediate=True)
        self._account_fill(side, price, abs(self.qty), now, book, None, "taker", "adverse_stop",
                           trade_id=uuid4().hex)
        self.cooldown_until = now + timedelta(seconds=self.config.trend_hold)

    def _account_fill(self, side, price, fill, when, book, external, liquidity, reason, order=None,
                      trade_id=None, log_at=None):
        before = self.qty
        delta = fill if side == "buy" else -fill
        realized = ZERO
        if before * delta < 0:
            direction = D(1) if before > 0 else D(-1)
            realized = min(abs(before), fill) * (price - self.entry) * direction
        self.qty += delta
        if before * delta >= 0:
            self.entry = (self.entry * abs(before) + price * fill) / abs(self.qty)
        elif before * self.qty < 0:
            self.entry = price
        elif self.qty == 0:
            self.entry = ZERO
        notional = price * fill
        if liquidity == "taker":
            rate = self.config.taker_fee_rate
        else:
            rate = self.config.maker_fee_rate if self.config.maker_fee_rate is not None else self.market.maker_fee
        raw_fee = notional * rate
        fee = max(ZERO, raw_fee)
        # A negative maker rate is the volume-tier rebate. A referral discount is a
        # separate credit on a positive fee, and does not stack onto a zero or negative rate.
        rebate = max(ZERO, -raw_fee) + fee * self.config.referral_rebate_fraction
        self.fees += fee
        self.rebates += rebate
        self.realized += realized
        self.volume += notional
        self.positions.append((when, self.qty))
        if order is not None:
            order.remaining -= fill
            if not order.remaining:
                order.status = "filled"
                self.orders.pop(side, None)
            self.log_order(order, log_at or when)
        result = dict(trade_id=trade_id, order_id=order.id if order else None, side=side, price=price,
                      quantity=fill, notional=notional, liquidity=liquidity, fee=fee, rebate=rebate,
                      realized_price_pnl=realized, position_before=before, position_after=self.qty,
                      mid_at_fill=book.mid, external_at_fill=external, reason=reason)
        self.emit("fill", when, result)
        return result

    def settle(self, when, interval, rate, mark):
        if interval in self.settlement_ids:
            return
        self.settlement_ids.add(interval)
        quantity = next((qty for t, qty in reversed(self.positions) if t < interval), ZERO)
        amount = -quantity * mark * rate if mark is not None else (ZERO if quantity == 0 else None)
        if amount is not None:
            self.funding += amount
        self.emit("funding", when, dict(interval=interval, rate=rate, oracle_price=mark, quantity=quantity, pnl=amount,
                                       status="estimated" if amount is not None else "missing_oracle"))
