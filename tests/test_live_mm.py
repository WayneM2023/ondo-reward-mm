from datetime import UTC, datetime, timedelta

from ondo_mm.live_mm import D, adverse_bps, clip_size, decide, next_trend
from ondo_mm.market import distance

NOW = datetime(2026, 12, 15, 13, 20, tzinfo=UTC)
TICK = D("0.01")
LOT = D("0.1")
MID = D("43.28")


def test_clip_is_one_small_lot():
    size = clip_size(MID, LOT)
    assert size == D("0.3")
    assert size * MID <= D(15)
    assert size * MID >= D(10)


def test_flat_quotes_both_sides_about_four_bps():
    choice = decide(MID, D("43.27"), D("43.29"), D(0), D(0), MID, None, None, NOW, TICK, LOT)
    assert choice.flatten is False
    assert set(choice.quotes) == {"buy", "sell"}
    buy, sell = choice.quotes["buy"], choice.quotes["sell"]
    assert buy[1] == sell[1] == D("0.3")
    assert buy[2] is False and sell[2] is False
    assert buy[0] < MID < sell[0]
    assert buy[0] < D("43.29") and sell[0] > D("43.27")
    assert D(3) <= distance(buy[0], MID) <= D(5)
    assert D(3) <= distance(sell[0], MID) <= D(5)


def test_long_quotes_only_the_reduce_sell():
    choice = decide(MID, D("43.27"), D("43.29"), D("0.3"), MID, MID, None, None, NOW, TICK, LOT)
    assert choice.flatten is False
    assert set(choice.quotes) == {"sell"}
    price, size, reduce_only = choice.quotes["sell"]
    assert size == D("0.3") and reduce_only is True
    assert price > D("43.27")


def test_trend_while_flat_quotes_nothing_and_a_long_keeps_the_sell():
    flat = decide(MID, D("43.27"), D("43.29"), D(0), D(0), MID, "sell", None, NOW, TICK, LOT)
    assert flat.quotes == {} and flat.flatten is False
    held = decide(MID, D("43.27"), D("43.29"), D("0.3"), MID, MID, "buy", None, NOW, TICK, LOT)
    assert set(held.quotes) == {"sell"}


def test_twelve_bp_flattens_and_cooldown_stays_flat():
    assert adverse_bps(D("0.3"), D(100), D("99.88")) == D(12)
    stopped = decide(MID, D("43.27"), D("43.29"), D("0.3"), D(100), D("99.88"), None, None, NOW, TICK, LOT)
    assert stopped.flatten is True and stopped.quotes == {}
    held = decide(MID, D("43.27"), D("43.29"), D("0.3"), D(100), D("99.90"), None, None, NOW, TICK, LOT)
    assert held.flatten is False and "sell" in held.quotes
    cooling = decide(MID, D("43.27"), D("43.29"), D(0), D(0), MID, None, NOW + timedelta(seconds=30), NOW, TICK, LOT)
    assert cooling.quotes == {} and cooling.flatten is False


def test_half_cent_mid_still_quotes_inside_the_band():
    mid = D("43.105")
    choice = decide(mid, D("43.10"), D("43.11"), D(0), D(0), mid, None, None, NOW, TICK, LOT)
    assert set(choice.quotes) == {"buy", "sell"}
    for _side, (price, _size, _reduce) in choice.quotes.items():
        assert D(3) <= distance(price, mid) <= D(5)
        assert price != mid


def test_eight_bp_sets_the_pause_side():
    start = NOW
    history = [(start, MID)]
    later = start + timedelta(seconds=10)
    up = MID * (1 + D(8) / D(10000))
    side, until = next_trend(history, later, up, later, None, None)
    assert side == "sell"
    assert until == later + timedelta(seconds=60)
