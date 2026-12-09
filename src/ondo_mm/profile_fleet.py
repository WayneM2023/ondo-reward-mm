"""Compare synchronous and mailbox/writer paths on the same replay stream."""
import argparse
import asyncio
import cProfile
import json
import pstats
import tempfile
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from .archive import Archive
from .benchmark import percentiles
from .config import Config
from .market import D, Market
from .pipeline import DatabaseWriter, Mailbox, consume
from .runner import Runner
from .storage import Store


async def scenario(rows, markets, optimized):
    cfg = Config(Path("config/strategy.yaml"), Path("config/rewards.yaml"))
    config_poll = cfg.raw["market_data"]
    config_poll["sample_seconds"] = .5
    selected = sorted({r["market"] for r in rows})[:markets]
    by_market = {s: [] for s in selected}
    for row in rows:
        if row["market"] in by_market:
            by_market[row["market"]].append(row)
    if len(selected) != markets:
        raise ValueError("not enough replay markets")
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)
        archive = Archive(path/"archive", interval_seconds=1)
        writer = DatabaseWriter(path) if optimized else None
        runners, boxes, tasks, metrics = {}, {}, [], defaultdict(list)
        loop = asyncio.get_running_loop()
        def dispatch(runner, channel, p, sent, received, ns):
            started = time.perf_counter_ns()
            runner.message(channel, p, sent, received)
            metrics["queue_wait_ms"].append((started-ns)/1e6)
            metrics["processing_ms"].append((time.perf_counter_ns()-started)/1e6)
        for market in selected:
            store = writer.sink(market) if writer else Store(path/(market+".db"),market,"paper")
            runner = Runner(cfg, Market(market,D(".01"),D(".0001"),D(".0002"),("Crypto",)),
                            store,fleet=True,archive=archive)
            runner.contract_data = {}
            runners[market] = runner
            if optimized:
                box = boxes[market] = Mailbox(loop)
                tasks.append(asyncio.create_task(consume(box, lambda e,r=runner:
                             dispatch(r,e.channel,e.payload,e.sent,e.received,e.received_ns))))
        async def clock():
            while True:
                target = loop.time()+.005
                await asyncio.sleep(.005)
                metrics["loop_lag_ms"].append((loop.time()-target)*1000)
        clock_task = asyncio.create_task(clock())
        try:
            for index in range(220):
                now = datetime.now(UTC)
                for market, entries in by_market.items():
                    row = entries[index%len(entries)]
                    channel = row["channel"]
                    p = dict(row["payload"])
                    if channel in {"depthBooksPerps","tradesPerps"}:
                        p["time"] = now.isoformat()
                    if channel=="markPricesPerps":
                        p["lastUpdatedTime"]=now.isoformat()
                    if channel=="tradesPerps":
                        p["id"]=p["id"]+str(index)
                    runner = runners[market]
                    if not runner.contract_data:
                        runner.contract_data = {"isClosed": False}
                        runner.contract_at = now
                    ns = time.perf_counter_ns()
                    if optimized:
                        boxes[market].put(channel,p,now,now,ns)
                    else:
                        dispatch(runner,channel,p,now,now,ns)
                if index%10==0:
                    began = time.perf_counter_ns()
                    for runner in runners.values():
                        runner.sample(now)
                        runner.store.flush()
                    metrics["sample_and_flush_ms"].append((time.perf_counter_ns()-began)/1e6)
                await asyncio.sleep(.01)
            await asyncio.sleep(.1)
        finally:
            for task in tasks+[clock_task]:
                task.cancel()
            await asyncio.gather(*tasks,clock_task,return_exceptions=True)
            if writer:
                await asyncio.to_thread(writer.close)
            else:
                for r in runners.values():
                    r.store.close()
            await archive.flush()
        return dict(markets=markets,path="optimized" if optimized else "baseline",
                    processed=len(metrics["processing_ms"]), p50_p95_p99_ms={k:percentiles(v) for k,v in metrics.items()})


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("fixture",type=Path)
    args=parser.parse_args()
    rows=json.loads(args.fixture.read_text())
    for markets in (1,20):
        for optimized in (False,True):
            with cProfile.Profile() as profile:
                print(json.dumps(asyncio.run(scenario(rows,markets,optimized))))
            pstats.Stats(profile).sort_stats("cumulative").print_stats("storage.py|runner.py|market.py",9)
