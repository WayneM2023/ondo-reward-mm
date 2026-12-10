"""Single-market, one-level maker simulation. Public trades drive fills."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from uuid import uuid4

from .market import BPS, Book, D, Market, distance

ZERO = D(0)


def round_step(value: Decimal, step: Decimal, rounding=ROUND_FLOOR) -> Decimal:
    return (value / step).to_integral_value(rounding=rounding) * step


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
        self.advance(now, book, allow_activation=False, mark=mark)
        s = self.config
        mid = book.mid
        low = s.d("strategy", "refresh_lower_bps")
        high = s.d("strategy", "refresh_upper_bps")
        target = s.d("strategy", "target_distance_bps")
        ratio = self.qty * mark / s.d("inventory", "max_inventory_usd")
        price_skew = min(D(1), max(-D(1), ratio)) * s.inventory_price_skew
        for side, sign in (("buy", D(1)), ("sell", D(-1))):
            order = self.orders.get(side)
            if trend and (side == trend or sign * self.qty >= 0):
                if order:
                    self.cancel(order, now, reason="one_way_pause")
                continue
            reduction_limit = abs(self.qty) if trend else None
            offset = sign * price_skew
            side_low = min(high, max(low, low + offset))
            side_high = min(high, max(low, high + offset))
            side_target = min(side_high, max(side_low, target + offset))
            if order:
                if (order.remaining > self.capacity(side, order.price, mark, order)
                        or (reduction_limit is not None and order.remaining > reduction_limit)
                        or not side_low <= distance(order.price, mid) <= side_high):
                    self.cancel(order, now, reason="quote_outside_policy")
                continue
            if not allow_placement:
                continue
            last = self.last_place.get(side)
            if last and (now - last).total_seconds() * 1000 < float(s.d("strategy", "min_refresh_interval_ms")):
                continue
            rounding = ROUND_FLOOR if sign > 0 else ROUND_CEILING
            price = round_step(mid * (1 - sign * side_target / BPS), self.market.tick, rounding)
            if offset and distance(price, mid) > side_high:
                inward = ROUND_CEILING if sign > 0 else ROUND_FLOOR
                price = round_step(mid * (1 - sign * side_high / BPS), self.market.tick, inward)
            if price <= 0 or self.crossing(side, price, book) or not side_low <= distance(price, mid) <= side_high:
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
        before = self.qty
        delta = fill if side == "buy" else -fill
        realized = ZERO
        if before * delta < 0:
            direction = D(1) if before > 0 else D(-1)
            realized = min(abs(before), fill) * (order.price - self.entry) * direction
        self.qty += delta
        if before * delta >= 0:
            self.entry = (self.entry * abs(before) + order.price * fill) / abs(self.qty)
        elif before * self.qty < 0:
            self.entry = order.price
        elif self.qty == 0:
            self.entry = ZERO
        notional = order.price * fill
        fee = notional * self.market.maker_fee
        self.fees += max(ZERO, fee)
        self.rebates += max(ZERO, -fee)
        self.realized += realized
        self.volume += notional
        self.positions.append((when, self.qty))
        order.remaining -= fill
        if not order.remaining:
            order.status = "filled"
            self.orders.pop(side)
        self.log_order(order, received)
        result = dict(trade_id=trade["id"], order_id=order.id, side=side, price=order.price, quantity=fill,
                      notional=notional, liquidity="maker", fee=max(ZERO, fee), rebate=max(ZERO, -fee),
                      realized_price_pnl=realized, position_before=before, position_after=self.qty,
                      mid_at_fill=book.mid, external_at_fill=external)
        self.emit("fill", when, result)
        skip("filled")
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
