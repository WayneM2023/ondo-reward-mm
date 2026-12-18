from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ondo_mm.config import Config
from ondo_mm.market import Book, D, Market, distance, tier_index
from ondo_mm.paper import Paper
from ondo_mm.runner import Runner
from ondo_mm.storage import Store

NOW = datetime(2026, 12, 9, tzinfo=UTC)
MARKET = Market("BTC-USD.P", D(1), D(".0001"), D(".0002"), ("Crypto",))
ROOT = Path(__file__).resolve().parents[1]


def cfg():
    return Config(ROOT/"config/strategy.yaml", ROOT/"config/rewards.yaml")


def book(now=NOW, bid="49999", ask="50001"):
    return Book.parse(dict(time=now.isoformat(), bids=[[bid, "1"], ["49980", ".0005"]],
                           asks=[[ask, "1"], ["50020", ".0005"]]))


def setup():
    events = []
    paper = Paper(cfg(), MARKET, lambda kind, now, data: events.append((kind, now, data)))
    paper.tick(NOW, book(), D(50000), None)
    active = NOW + timedelta(milliseconds=101)
    paper.tick(active, book(), D(50000), None)
    return paper, events, active


def trade(paper, active, size, price="49980", identifier="a"):
    when = active + timedelta(milliseconds=5)
    return paper.trade(dict(id=identifier, aggressor_side="sell", price=price, size=size), when, when, book(), None)


def test_boundaries_and_bad_snapshots():
    thresholds = cfg().thresholds
    assert [tier_index(D(x), thresholds) for x in ("0", "5", "5.0001", "10", "10.001", "25", "25.1")] == [0, 0, 1, 1, 2, 2, None]
    assert book().mid == 50000
    assert len(book().depth(thresholds)) == 6
    assert cfg().campaign_tier(NOW, MARKET.symbol, D(5)) == 0
    assert cfg().campaign_tier(cfg().end, MARKET.symbol, D(5)) is None
    with pytest.raises(ValueError):
        book(bid="50002")


def test_touch_is_not_fill_keep_queue_and_exact_tick():
    paper, _, active = setup()
    buy, sell = paper.orders["buy"], paper.orders["sell"]
    assert (buy.price, sell.price) == (D(49980), D(50020))
    assert distance(buy.price, book().mid) == 4
    paper.tick(active + timedelta(seconds=2), book(), book().mid, None)
    assert paper.orders["buy"] is buy
    assert trade(paper, active, ".0003") is None
    fill = trade(paper, active, ".0005", identifier="b")
    assert fill["quantity"] == D(".0003")
    assert 0 < buy.remaining < buy.size
    assert paper.fees == D(".0003") * buy.price * MARKET.maker_fee
    assert paper.rebates == paper.fees * D("0.20")
    assert paper.qty == D(".0003")


def test_cancel_race_blocks_duplicate_and_counts_pending():
    paper, _, active = setup()
    buy = paper.orders["buy"]
    paper.cancel(buy, active)
    assert buy.status == "cancel_pending"
    reserved = paper.capacity("buy", buy.price, book().mid)
    assert reserved < paper.capacity("buy", buy.price, book().mid, buy)
    assert trade(paper, active, ".0008")["quantity"] == D(".0003")
    paper.tick(active + timedelta(milliseconds=20), book(), book().mid, None)
    assert paper.orders["buy"] is buy
    assert trade(paper, active + timedelta(milliseconds=150), ".001") is None
    paper.tick(active + timedelta(milliseconds=150), book(), book().mid, None)
    assert "buy" not in paper.orders


def test_inventory_and_gross_margin_all_fill_scenarios():
    paper, _, active = setup()
    paper.qty = D(".003")
    paper.entry = D(50000)
    paper.tick(active, book(), D(50000), None)
    assert paper.orders["buy"].status == "cancel_pending"
    paper.tick(active + timedelta(seconds=2), book(), D(50000), None)
    assert "buy" not in paper.orders
    assert paper.orders["sell"].remaining <= paper.qty
    assert (abs(paper.qty) + sum(o.remaining for o in paper.orders.values())) * D(50020) <= 500


def test_disconnect_and_stale_clock_cannot_quote(tmp_path):
    store = Store(tmp_path/"test.db", MARKET.symbol, "paper")
    runner = Runner(cfg(), MARKET, store)
    paper, _, _ = setup()
    runner.paper = paper
    runner.book = book()
    runner.connected = True
    runner.book_received = NOW
    assert not runner.healthy_book(NOW + timedelta(seconds=10))
    runner.disconnect("test")
    assert not runner.paper.orders and runner.book is None and not runner.connected
    store.close()


def test_pnl_reversal_and_funding_sign():
    paper, _, active = setup()
    assert trade(paper, active, ".0015")["quantity"] == D(".001")
    sell = paper.orders["sell"]
    when = active + timedelta(seconds=1)
    paper.trade(dict(id="b", aggressor_side="buy", price="50020", size=".0025"),
                when, when, book(), None)
    assert paper.qty < 0 and paper.entry == sell.price
    assert paper.realized == D(".04")
    interval = when + timedelta(minutes=1)
    paper.settle(interval, interval, D(".001"), D(50000))
    funding = paper.funding
    assert funding > 0
    paper.settle(interval, interval, D(".001"), D(50000))
    assert paper.funding == funding


def test_snapshot_replaces_old_prices():
    first = book()
    second = Book.parse(dict(time=(NOW+timedelta(seconds=1)).isoformat(), bids=[["49995","1"]],
                             asks=[["50006","1"]]))
    assert first.bid not in second.bids
    assert second.bid == 49995 and second.ask == 50006


def test_trade_dedup_markout_and_pnl_report(tmp_path):
    from ondo_mm.report import import_rewards, summaries, write_report

    store = Store(tmp_path/"test.db", MARKET.symbol, "paper")
    runner = Runner(cfg(), MARKET, store)
    now = datetime.now(UTC)
    paper = runner.paper
    # Seed a valid but non-quoting runner, then test the same public fill twice.
    runner.connected, runner.book_received = True, now
    runner.book = book(now)
    paper.tick(now-timedelta(seconds=2), runner.book, D(50000), None)
    paper.tick(now-timedelta(seconds=1), runner.book, D(50000), None)
    runner.sample(now)
    order = paper.orders["buy"]
    assert order.status == "cancel_pending"
    payload = dict(time=now.isoformat(), id="test-print", aggressor_side="sell",
                   size=".001", price="49980")
    runner.message("tradesPerps", payload, now)
    runner.message("tradesPerps", payload, now)
    assert paper.qty == D(".0005")
    later = now + timedelta(seconds=1)
    runner.book, runner.book_received = book(later), later
    runner.markouts(later)
    runner.sample(later)
    daily = summaries(store.db, store.run_id)[0]
    assert daily["fills"] == 1
    assert daily["volume_usd"] == D("24.99")
    fee = D("24.99") * MARKET.maker_fee
    assert daily["net_pnl_ex_reward"] == D(".01") - fee + fee * D("0.20")
    assert daily["average_markout_1s_bps"] > 0
    path = tmp_path/"rewards.csv"
    path.write_text("market,campaign_id,period_start_utc,period_end_utc,kind,status,claim_status,amount\n"
                    "BTC-USD.P,test,2026-12-08T00:00:00Z,2026-12-15T00:00:00Z,liquidity_usdc,actual,credited,50\n")
    import_rewards(store.db, path)
    import_rewards(store.db, path)
    assert store.db.execute("SELECT count(*) FROM rewards").fetchone()[0] == 1
    assert summaries(store.db, store.run_id)[0]["net_pnl_ex_reward"] == daily["net_pnl_ex_reward"]
    write_report(store.db, store.run_id, tmp_path/"daily")
    assert (tmp_path/"daily.html").exists()
    assert (tmp_path/"daily-rewards.csv").exists()
    store.close()


@pytest.mark.parametrize(("position", "side", "price"), [
    (".004", "sell", D(50015)),
    ("-.004", "buy", D(49985)),
])
def test_inventory_reduce_only_quotes_the_exit(position, side, price):
    paper = Paper(cfg(), MARKET, lambda *args: None)
    paper.qty, paper.entry = D(position), D(50000)
    paper.tick(NOW, book(), D(50000), None)
    assert set(paper.orders) == {side}
    assert paper.orders[side].price == price
    assert paper.orders[side].remaining <= abs(paper.qty)


@pytest.mark.parametrize(("trend", "opposite", "position"), [
    ("buy", "sell", ".001"),
    ("sell", "buy", "-.001"),
])
def test_trend_cancels_add_side_and_caps_reduction(trend, opposite, position):
    paper, events, active = setup()
    paper.qty, paper.entry = D(position), D(50000)
    paper.tick(active, book(), D(50000), None, trend=trend)
    assert paper.orders[trend].status == "cancel_pending"
    assert any(data.get("reason") == "one_way_pause" for _, _, data in events)
    assert paper.orders[opposite].status == "cancel_pending"
    later = active + timedelta(seconds=2)
    paper.tick(later, book(), D(50000), None, trend=trend)
    assert set(paper.orders) == {opposite}
    assert paper.orders[opposite].size == abs(paper.qty)
    paper.tick(later + timedelta(milliseconds=110), book(), D(50000), None, trend=trend)
    assert paper.orders[opposite].status == "resting"


def test_trend_requires_fresh_history_and_holds_until_cooldown(tmp_path):
    store = Store(tmp_path / "trend.db", MARKET.symbol, "paper")
    runner = Runner(cfg(), MARKET, store)
    runner.connected = True

    def observe(seconds, mid, lag=0):
        now = NOW + timedelta(seconds=seconds)
        runner.book = Book.parse(dict(time=(now - timedelta(seconds=lag)).isoformat(),
                                      bids=[[str(mid - 1), "1"]], asks=[[str(mid + 1), "1"]]))
        runner.book_received = now
        runner.update_trend(now, runner.book)

    observe(0, 50000)
    observe(8, 50000)
    assert runner.trend_side is None
    observe(15, 49800)
    assert runner.trend_side == "buy"
    observe(20, 49800)
    assert runner.trend_side == "buy"
    observe(80, 49800)
    observe(88, 49800)
    assert runner.trend_side is None
    store.close()


def test_favorable_trend_keeps_the_exit():
    paper, events, active = setup()
    paper.qty, paper.entry = D("0.0004"), D(50000)
    paper.tick(active, book(), D(50000), None, trend="sell")
    assert any(data.get("reason") == "one_way_pause" and data.get("side") == "buy" for _, _, data in events)
    assert not any(data.get("reason") == "one_way_pause" and data.get("side") == "sell" for _, _, data in events)
    later = active + timedelta(seconds=2)
    paper.tick(later, book(), D(50000), None, trend="sell")
    paper.tick(later + timedelta(milliseconds=110), book(), D(50000), None, trend="sell")
    assert set(paper.orders) == {"sell"}
    assert paper.orders["sell"].status == "resting"
    assert paper.orders["sell"].remaining <= paper.qty


def test_exit_stays_on_entry_when_the_mid_moves():
    paper, _, active = setup()
    paper.config.exit_edge_bps = D(8)
    paper.qty, paper.entry = D(".002"), D(50000)
    placed = active + timedelta(seconds=1.2)
    paper.tick(placed, book(), D(50000), None)
    paper.tick(placed + timedelta(milliseconds=110), book(), D(50000), None)
    assert set(paper.orders) == {"sell"}
    assert paper.orders["sell"].price == D(50040)
    later = placed + timedelta(seconds=2)

    def snap(when, bid, ask):
        return Book.parse(dict(time=when.isoformat(), bids=[[bid, "1"]], asks=[[ask, "1"]]))

    moved = snap(later, "50010", "50012")
    paper.tick(later, moved, moved.mid, None)
    paper.tick(later + timedelta(milliseconds=110), moved, moved.mid, None)
    assert paper.orders["sell"].price == D(50040)
    hot_at = later + timedelta(seconds=2)
    hot = snap(hot_at, "50050", "50052")
    paper.tick(hot_at, hot, hot.mid, None)
    paper.tick(hot_at + timedelta(milliseconds=110), hot, hot.mid, None)
    assert "sell" not in paper.orders


def test_volatility_replaces_the_fixed_distance():
    paper, _, active = setup()
    paper.config.vol_quote = True
    paper.config.vol_window = 180
    paper.config.vol_min = D(8)
    paper.config.vol_max = D(40)
    paper.config.vol_stop_multiple = D(2)
    paper.config.shift_enabled = False
    paper.mid_history.append((active - timedelta(seconds=120), D(50000)))
    _, _, target, quote_mid = paper._levels(active, D(50100))
    assert D("19.9") < target < D("20")
    assert quote_mid == D(50100)
    assert paper.exit_edge_live == target
    assert paper._adverse_limit() == max(paper.config.max_adverse_bps, target * 2)


def test_shift_moves_the_reference_down_after_a_drop():
    paper, _, active = setup()
    paper.config.vol_quote = True
    paper.config.shift_enabled = True
    paper.config.vol_window = 180
    paper.config.vol_min = D(8)
    paper.config.vol_max = D(40)
    paper.config.vol_stop_multiple = D(0)
    paper.mid_history.append((active - timedelta(seconds=120), D(50200)))
    _, _, _, quote_mid = paper._levels(active, D(50000))
    assert quote_mid < D(50000)


def test_v2_quotes_ten_bp_and_one_lot():
    crcl = Market("CRCL-USD.P", D("0.01"), D("0.1"), D("0.0002"), ("Equity",))
    config = Config(ROOT / "config/strategy-crcl-v2.yaml", ROOT / "config/rewards.yaml")
    assert config.exit_edge_bps == 8 and config.max_adverse_bps == 12
    now = NOW
    snap = Book.parse(dict(time=now.isoformat(), bids=[["40.00", "20"], ["39.90", "20"]],
                           asks=[["40.02", "20"], ["40.12", "20"]]))
    paper = Paper(config, crcl, lambda *args: None)
    paper.tick(now, snap, snap.mid, None)
    paper.tick(now + timedelta(milliseconds=110), snap, snap.mid, None)
    buy, sell = paper.orders["buy"], paper.orders["sell"]
    assert (buy.price, sell.price) == (D("39.97"), D("40.05"))
    assert buy.remaining == sell.remaining == D("0.3")


def test_adverse_stop_flattens_at_the_touch_then_waits():
    events = []
    paper = Paper(cfg(), MARKET, lambda kind, now, data: events.append((kind, now, data)))
    paper.qty, paper.entry = D(".002"), D(50040)
    paper.tick(NOW, book(), D(50000), None)
    assert paper.qty == D(".002")
    assert not any(data.get("reason") == "adverse_stop" for _, _, data in events)
    paper.entry = D(50200)
    paper.tick(NOW + timedelta(seconds=2), book(), D(50000), None)
    assert paper.qty == 0
    assert paper.realized == D(".002") * (D(49999) - D(50200))
    stopped = [data for _, _, data in events if data.get("reason") == "adverse_stop"]
    assert len(stopped) == 1 and stopped[0]["liquidity"] == "taker" and stopped[0]["price"] == D(49999)
    fee = D(".002") * D(49999) * D("0.0005")
    assert paper.fees == fee and paper.rebates == fee * D("0.20")
    paper.tick(NOW + timedelta(seconds=3), book(), D(50000), None)
    assert paper.orders == {}
    paper.tick(NOW + timedelta(seconds=70), book(), D(50000), None)
    assert set(paper.orders) == {"buy", "sell"}
