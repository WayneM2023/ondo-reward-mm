import asyncio
import sqlite3
from datetime import UTC, datetime

from ondo_mm.pipeline import DatabaseWriter, Mailbox


def test_latest_book_with_all_trades_in_receive_order():
    async def run():
        box = Mailbox(asyncio.get_running_loop())
        now = datetime.now(UTC)
        for kind, number in (("depthBooksPerps",1),("tradesPerps",2),("depthBooksPerps",3),("tradesPerps",4)):
            box.put(kind,{"number":number},now,now,number)
        await box.ready.wait()
        assert [box.pop().payload["number"] for _ in range(3)] == [2,3,4]
        assert box.replaced == 1
        assert box.pop() is None
    asyncio.run(run())


def test_writer_batches_and_drains_per_market_order(tmp_path):
    writer = DatabaseWriter(tmp_path)
    a,b = writer.sink("A"),writer.sink("B")
    now = datetime.now(UTC)
    for i in range(100):
        a.emit("trade",now,{"id":i})
        b.emit("trade",now,{"id":i})
    writer.close()
    for market in ("A","B"):
        with sqlite3.connect(tmp_path/(market+".db")) as db:
            rows=db.execute("SELECT json_extract(payload,'$.id') FROM events ORDER BY id").fetchall()
            assert [row[0] for row in rows] == list(range(100))


def test_full_fleet_wires_timed_messages_to_persisted_book(tmp_path, monkeypatch):
    from ondo_mm import fleet
    from test_paper import cfg

    config = cfg()
    config.rewards["eligible_markets"] = ["BTC-USD.P"]
    market = "BTC-USD.P"
    config.raw["market_data"]["funding_poll_seconds"] = 60
    monkeypatch.setattr(fleet,"Sessions",lambda: lambda *_: "crypto_weekday")
    def public(path, **params):
        if path == "/v1/markets":
            return {"result":{"perps":{"tradingPairs":[dict(market=market,quoteIncrement="1",
                     baseIncrement=".0001",makerFee=".0002",tags=["Crypto"])]}}}
        return {"result":[dict(market=market,isClosed=False,fundingRate="0.0001",
                               )]}
    monkeypatch.setattr(fleet,"get", public)
    async def no_funding(self):
        await asyncio.Future()
    monkeypatch.setattr(fleet.Runner,"funding_history",no_funding)
    async def feed(self, handler, *, timed=False):
        from time import perf_counter_ns
        now=datetime.now(UTC)
        handler("depthBooksPerps",dict(market=market,time=now.isoformat(),
                bids=[["49999","1"]],asks=[["50001","2"]]),now,now,perf_counter_ns())
        await asyncio.Future()
    monkeypatch.setattr(fleet.Feed,"read",feed)
    asyncio.run(fleet.serve(config,tmp_path/"fleet",.4))
    with sqlite3.connect(tmp_path/"fleet"/(market+".db")) as db:
        assert db.execute("SELECT count(*) FROM events WHERE kind='book'").fetchone()[0] > 0
