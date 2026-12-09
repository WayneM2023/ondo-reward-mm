"""Read-only Ondo public WebSocket benchmark, with no paper orders."""
import argparse
import asyncio
import json
import math
import time
from collections import defaultdict
from datetime import datetime

from websockets.asyncio.client import connect

URL = "wss://api.ondoperps.xyz/ws"
SYMBOLS = tuple(x+"-USD.P" for x in (
    "BTC ETH NVDA TSLA META AMD INTC MU SNDK COIN MSTR CRCL SPCX US500 US100 DRAM SOXL XAU XAG WTI".split()
))


def timestamp(value):
    return datetime.fromisoformat(value).timestamp()


def percentiles(values):
    ordered = sorted(values)
    return [round(ordered[max(0,math.ceil(p*len(ordered))-1)],3) for p in (.50,.95,.99)] if ordered else None


async def case(count, depth, size, seconds):
    aggregate = defaultdict(list)
    per_market = defaultdict(lambda: defaultdict(list))
    previous = {}
    errors = []
    async def clock():
        loop = asyncio.get_running_loop()
        while True:
            due = loop.time() + .02
            await asyncio.sleep(max(0,due-loop.time()))
            aggregate["event_loop_lag_ms"].append((loop.time()-due)*1000)
    async def receiver(symbols):
        try:
            async with connect(URL,open_timeout=8,close_timeout=1,ping_interval=None) as ws:
                for channel in ("depthBooksPerps","tradesPerps","markPricesPerps","fundingRatesPerps"):
                    request = dict(op="subscribe", channel=channel, markets=symbols)
                    if channel=="depthBooksPerps": request["limit"]=depth
                    if channel=="tradesPerps": request["numPastTrades"]=0
                    await ws.send(json.dumps(request))
                while True:
                    try:
                        raw = await asyncio.wait_for(ws.recv(),10)
                    except TimeoutError:
                        await ws.send('{"op":"ping"}')
                        continue
                    received, started = time.time(), time.perf_counter()
                    message = json.loads(raw)
                    if message["type"]=="error":
                        errors.append(str(message))
                    if message.get("channel")!="depthBooksPerps" or message["type"]!="update":
                        continue
                    sent = timestamp(message["timestamp"])
                    for row in message["data"]:
                        instrument = row["market"]
                        if not row["bids"] or not row["asks"]: continue
                        made = timestamp(row["time"])
                        metrics = dict(snapshot_to_exchange_send_ms=(sent-made)*1000,
                                       exchange_send_to_app_receive_ms=(received-sent)*1000,
                                       snapshot_age_at_receive_ms=(received-made)*1000,
                                       decode_dispatch_ms=(time.perf_counter()-started)*1000)
                        if instrument in previous:
                            old_sent, old_received, old_made = previous[instrument]
                            if sent > old_sent:
                                metrics["exchange_push_interval_ms"]=(sent-old_sent)*1000
                                metrics["app_receive_interval_ms"]=(received-old_received)*1000
                            if made > old_made: metrics["exchange_snapshot_interval_ms"]=(made-old_made)*1000
                        previous[instrument]=sent,received,made
                        for key,value in metrics.items():
                            aggregate[key].append(value)
                            per_market[instrument][key].append(value)
        except Exception as e:
            errors.append(f"{type(e).__name__}: {e}")
    tasks = [asyncio.create_task(clock())]
    for i in range(0,count,size):
        tasks.append(asyncio.create_task(receiver(SYMBOLS[i:min(i+size,count)])))
    try:
        await asyncio.sleep(seconds)
    finally:
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
    samples=aggregate.get("snapshot_age_at_receive_ms",[])
    return dict(markets=count,depth=depth,group_size=size,seconds=seconds,covered=len(per_market),
                samples=len(samples),fresh_at_receive_pct=round(100*sum(-2000<=x<=8000 for x in samples)/len(samples),1) if samples else None,
                p50_p95_p99_ms={k:percentiles(v) for k,v in aggregate.items()},
                per_market={k:dict(samples=len(v["snapshot_age_at_receive_ms"]),metrics={a:percentiles(b) for a,b in v.items()})
                            for k,v in per_market.items()},errors=errors)


async def run(cases, seconds):
    for specification in cases:
        count, depth, size = map(int,specification.split(":"))
        print(json.dumps(await case(count,depth,size,seconds)),flush=True)
        await asyncio.sleep(2)


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--seconds",type=float,default=18)
    parser.add_argument("cases",nargs="+")
    args=parser.parse_args()
    asyncio.run(run(args.cases,args.seconds))
