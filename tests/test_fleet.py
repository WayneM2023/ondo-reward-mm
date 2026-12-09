from datetime import timedelta

from ondo_mm.fleet_report import comparison
from ondo_mm.market import D, market_details
from ondo_mm.runner import Runner
from ondo_mm.storage import Store

from test_paper import MARKET, NOW, book, cfg


def test_report_keeps_actual_activity_and_paper_reward_proxy_separate(tmp_path):
    store = Store(tmp_path/"BTC-USD.P.db", MARKET.symbol, "paper")
    runner = Runner(cfg(), MARKET, store, fleet=True)
    public_book = book(NOW)
    runner.book = public_book
    runner.paper.tick(NOW, public_book, D(50000), None)
    runner.paper.tick(NOW+timedelta(seconds=1), public_book, D(50000), None)
    runner.liquidity(NOW+timedelta(seconds=1))
    runner.liquidity(NOW+timedelta(seconds=2))
    runner.emit("trade", NOW, {"price": "50000", "size": ".1"})
    row = comparison(store.db, MARKET.symbol, NOW, NOW+timedelta(seconds=4))
    assert row["public_volume_usd"] == 5000
    assert row["paper_volume_usd"] == 0
    assert row["paper_net_cost_per_million_usd"] is None
    assert row["share_proxy_5bps_per_100usd"] is None  # outer depth not observed
    assert store.db.execute("SELECT count(*) FROM events WHERE kind='liquidity'").fetchone()[0] == 2
    store.close()


def test_intraday_report_uses_prior_paper_state_for_pnl_and_does_not_mix_runs(tmp_path):
    store = Store(tmp_path/"market.db", MARKET.symbol, "paper")
    def state(t, realized, unrealized, fee, funding):
        store.emit("state", t, dict(realized_price_pnl=realized, unrealized_price_pnl=unrealized,
                                   fees=fee, rebates=0, funding=funding, inventory_usd="50", risk=None,
                                   halt=None, eligible_sides=2))
    state(NOW-timedelta(seconds=1), 10, 10, 1, 0)
    state(NOW+timedelta(seconds=1), 10, 13, 2, -1)
    state(NOW+timedelta(seconds=3), 12, 14, 2, -1)
    store.emit("fill", NOW+timedelta(seconds=2), dict(notional="100", quantity=".002",
                    price="50000", position_before=".001", side="sell"))
    row = comparison(store.db, MARKET.symbol, NOW, NOW+timedelta(seconds=4))
    assert row["paper_net_pnl_usd"] == 4
    assert row["paper_net_cost_per_million_usd"] == -40000
    assert row["estimated_eligible_side_uptime"] == 1
    assert row["paper_inventory_turnover"] == 1
    store.close()


def test_venue_metadata_preserves_unknown_minimum():
    metadata = [dict(market="NVDA-USD.P", quoteIncrement=".01", baseIncrement=".001",
                     makerFee=".0002", tags=["Stock"])]
    market = market_details("NVDA-USD.P", metadata)
    assert market.tick == D(".01")
    assert market.lot == D(".001")
    assert market.min_size is None and market.min_notional is None


def test_archive_round_trip_and_ten_second_sampling(tmp_path):
    import asyncio
    from ondo_mm.archive import Archive, replay

    archive = Archive(tmp_path, interval_seconds=10)
    payload = {"time": NOW.isoformat(), "bids": [["50", "1"]], "asks": [["51", "2"]]}
    archive.record(MARKET.symbol, "depthBooksPerps", payload, NOW)
    archive.record(MARKET.symbol, "depthBooksPerps", payload, NOW+timedelta(seconds=1))
    for i in range(2):
        archive.record(MARKET.symbol, "tradesPerps", {"id": str(i), "time": NOW.isoformat()},
                       NOW+timedelta(seconds=2+i))
    asyncio.run(archive.flush())
    rows = list(replay(tmp_path, MARKET.symbol, NOW, NOW+timedelta(seconds=5)))
    assert [row["channel"] for row in rows] == ["depthBooksPerps","tradesPerps","tradesPerps"]
    assert rows[0]["exchange_utc"] == NOW


def test_fleet_overnight_session_is_label_not_a_risk_gate(tmp_path):
    store = Store(tmp_path/"NVDA-USD.P.db", "NVDA-USD.P", "paper")
    market = market_details("NVDA-USD.P", [dict(market="NVDA-USD.P", quoteIncrement=".01",
                            baseIncrement=".001", makerFee=".0002", tags=["Stock"])])
    runner = Runner(cfg(), market, store, fleet=True, session_label=lambda *_: "weekend_closed")
    runner.kill = tmp_path/"STOP"
    runner.book, runner.book_received, runner.connected = book(NOW), NOW, True
    runner.external = runner.mark = D(50000)
    runner.mark_at = runner.funding_at = runner.contract_at = NOW
    runner.rate, runner.contract_data, runner.discovery = D(0), {"isClosed": False}, True
    assert runner.reason(NOW) is None
    runner.sample(NOW)
    assert len(runner.paper.orders) == 2
    assert "weekend_closed" in store.db.execute("SELECT payload FROM events WHERE kind='state'").fetchone()[0]
    runner.contract_data["isClosed"] = True
    assert runner.reason(NOW) == "market_state"
    store.close()


def test_session_aggregation_weights_share_and_cost_by_correct_denominators():
    from ondo_mm.fleet_report import aggregate

    base = dict(market="BTC-USD.P", session="crypto_weekday", window_start_utc="a", window_end_utc="b")
    a = dict(base,paper_volume_usd=100,paper_net_pnl_usd=-1,share_proxy_5bps_per_100usd=.1,
             share_proxy_5bps_notional_seconds=100,paper_markout_1s_bps=-2,paper_markout_1s_count=1)
    b = dict(base,paper_volume_usd=900,paper_net_pnl_usd=-2,share_proxy_5bps_per_100usd=.2,
             share_proxy_5bps_notional_seconds=300,paper_markout_1s_bps=2,paper_markout_1s_count=3)
    result = aggregate([a,b])[0]
    assert result["paper_net_cost_per_million_usd"] == 3000
    assert abs(result["share_proxy_5bps_per_100usd"]-.175) < 1e-10
    assert result["paper_markout_1s_bps"] == 1


def test_pending_order_activates_on_timer_during_quiet_book(tmp_path):
    import asyncio
    from datetime import UTC, datetime

    async def run():
        store = Store(tmp_path/"clock.db", MARKET.symbol, "paper")
        runner = Runner(cfg(), MARKET, store, fleet=True)
        runner.kill = tmp_path/"STOP"
        now = datetime.now(UTC)
        runner.book, runner.book_received, runner.connected = book(now), now, True
        runner.external = runner.mark = D(50000)
        runner.mark_at = runner.funding_at = runner.contract_at = now
        runner.rate, runner.contract_data = D(0), {"isClosed": False}
        runner.sample(now)
        assert all(order.status == "placing" for order in runner.paper.orders.values())
        timer = asyncio.create_task(runner.order_clock())
        try:
            await asyncio.sleep(.24)
            assert all(order.status == "resting" for order in runner.paper.orders.values())
        finally:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)
            store.close()

    asyncio.run(run())
