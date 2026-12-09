"""One independent paper account per eligible market, with shared metadata polls."""
import argparse
import asyncio
import logging
import shutil
import signal
import sys
from time import perf_counter_ns
from collections import defaultdict, deque
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from .config import Config
from .archive import Archive, backfill, replay
from .main import JSONFormatter
from .market import Feed, decimal, get, market_details, utc
from .runner import Runner
from .sessions import Sessions
from .pipeline import DatabaseWriter, Mailbox, Network, consume
from .benchmark import percentiles

log = logging.getLogger(__name__)


def utc_now():
    return datetime.now(UTC)


async def serve(config, directory, seconds):
    directory.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(directory).free < 750 * 1024**2:
        raise RuntimeError("insufficient disk space for fleet")
    for attempt in range(5):
        try:
            pairs = (await asyncio.to_thread(get, "/v1/markets"))["result"]["perps"]["tradingPairs"]
            break
        except OSError as error:
            if attempt == 4:
                raise
            log.warning("initial market metadata unavailable %s", error)
            await asyncio.sleep(5*(attempt+1))
    config.raw["market_data"]["sample_seconds"] = 2
    config.raw["market_data"]["funding_poll_seconds"] = max(
        60, int(config.d("market_data", "funding_poll_seconds"))
    )
    session_label = Sessions()
    archive = Archive(directory.parent/"parquet", interval_seconds=1)
    writer = DatabaseWriter(directory)
    runners = []
    loop = asyncio.get_running_loop()
    mailboxes = {}
    timings = defaultdict(lambda: defaultdict(lambda: deque(maxlen=2000)))
    event_loop = deque(maxlen=3000)
    try:
        for symbol in config.rewards["eligible_markets"]:
            market = market_details(symbol, pairs)
            store = writer.sink(symbol)
            mailboxes[symbol] = Mailbox(loop)
            runner = Runner(config, market, store, fleet=True, session_label=session_label, archive=archive)
            runners.append(runner)
            runner.emit("market_spec", utc_now(), dict(
                tick=market.tick, lot=market.lot, minimum_order_size=market.min_size,
                minimum_order_notional=market.min_notional, maker_fee=market.maker_fee,
                tags=market.tags, minimum_status="unavailable"))
        async def refresh():
            while True:
                try:
                    response = await asyncio.to_thread(get, "/v1/perps/contracts")
                    indexed = {row["market"]: row for row in response["result"]}
                    now = utc_now()
                    for runner in runners:
                        runner.contract_data = indexed.get(runner.market.symbol)
                        runner.contract_at = now
                        runner.api_errors["contract"] = 0
                        if (runner.contract_data and runner.contract_data.get("fundingRate") is not None
                                and not runner.age_ok(now, runner.funding_at, "stale_funding_seconds")):
                            runner.rate = decimal(runner.contract_data["fundingRate"])
                            runner.funding_at = now
                except Exception as error:
                    for runner in runners:
                        runner.api_errors["contract"] = runner.api_errors.get("contract", 0) + 1
                    log.warning("fleet contracts poll failed %s", error)
                if shutil.disk_usage(directory).free < 500 * 1024**2:
                    raise RuntimeError("disk reserve reached, stopping fleet")
                await asyncio.sleep(float(config.d("market_data", "contract_poll_seconds")))

        async def one(index, runner):
            # Stagger connection and hourly-funding REST polls.
            await asyncio.sleep(index * .5)
            await runner.run(seconds, shared_contracts=True, shared_feed=True)

        async def public_group(group, stagger):
            await asyncio.sleep(stagger)
            indexed = {runner.market.symbol: runner for runner in group}
            feed = Feed(tuple(indexed), int(config.d("market_data", "depth_levels")),
                        float(config.d("market_data", "heartbeat_seconds")))
            def dispatch(channel, data, sent, received, received_ns):
                mailboxes[data["market"]].put(channel, data, sent, received, received_ns)
            delay = 5
            while True:
                try:
                    await feed.read(dispatch, timed=True)
                except Exception as error:
                    now = utc_now()
                    for symbol in indexed:
                        mailboxes[symbol].put("disconnect", {"reason": type(error).__name__},
                                              now, now, perf_counter_ns())
                    log.warning("group feed interrupted markets=%s error=%s", tuple(indexed), error)
                    limited = getattr(getattr(error, "response", None), "status_code", None) == 429
                    await asyncio.sleep(max(delay, 30) if limited else delay)
                    delay = min(90, delay*2)

        def handle(runner, event):
            start = perf_counter_ns()
            stats = timings[runner.market.symbol]
            if event.channel == "disconnect":
                runner.disconnect(event.payload["reason"])
                return
            try:
                runner.message(event.channel, event.payload, event.sent, event.received)
            except (ValueError, KeyError, ArithmeticError) as error:
                runner.disconnect(type(error).__name__)
                log.warning("invalid public row %s %s", runner.market.symbol, error)
                return
            stats["processing_ms"].append((perf_counter_ns()-start)/1e6)
            stats["queue_wait_ms"].append((start-event.received_ns)/1e6)
            if event.channel == "depthBooksPerps":
                stats["receive_ms"].append((event.received-event.sent).total_seconds()*1000)
                if event.payload.get("time"):
                    stats["snapshot_age_ms"].append((event.received-utc(event.payload["time"])).total_seconds()*1000)

        async def monitor():
            cycles = 0
            coverage = defaultdict(int)
            while True:
                due = loop.time()+.05
                await asyncio.sleep(.05)
                event_loop.append((loop.time()-due)*1000)
                cycles += 1
                if cycles % 20 == 0:
                    now = utc_now()
                    for runner in runners:
                        coverage[runner.market.symbol] += runner.healthy_book(now)
                    if writer.error or writer.queue.qsize() > 100000:
                        raise RuntimeError("SQLite writer unhealthy or lagging")
                if cycles == 1200:
                    now = utc_now()
                    for runner in runners:
                        symbol = runner.market.symbol
                        mailbox = mailboxes[symbol]
                        runner.emit("pipeline_health", now, dict(
                            market=symbol, coverage_pct=coverage[symbol]/60*100,
                            queue_size=len(mailbox.others)+(mailbox.latest is not None),
                            book_replacements=mailbox.replaced, sqlite_queue_size=writer.queue.qsize(),
                            event_loop_p50_p95_p99_ms=percentiles(event_loop),
                            sample_counts={k:len(v) for k,v in timings[symbol].items()},
                            **{k:percentiles(v) for k,v in timings[symbol].items()}))
                    cycles = 0
                    coverage.clear()

        jobs = [asyncio.create_task(one(i, runner)) for i, runner in enumerate(runners)]
        # Strategy state is owned by per-market consumers; the WS thread only publishes.
        consumers = [asyncio.create_task(consume(mailboxes[r.market.symbol], lambda event, r=r: handle(r,event)))
                     for r in runners]
        network = Network(lambda: [public_group(runners[i:i+5], i/5) for i in range(0,len(runners),5)])
        feeds = asyncio.create_task(asyncio.to_thread(network.run))
        monitoring = asyncio.create_task(monitor())
        metadata = asyncio.create_task(refresh())
        archiving = asyncio.create_task(archive.run())
        fleet = asyncio.gather(*jobs)
        try:
            done, _ = await asyncio.wait([metadata, archiving, fleet, feeds, monitoring, *consumers], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            metadata.cancel()
            archiving.cancel()
            monitoring.cancel()
            network.stop.set()
            await feeds
            for task in consumers:
                task.cancel()
            await asyncio.gather(*consumers, return_exceptions=True)
            for runner in runners:
                mailbox = mailboxes[runner.market.symbol]
                while (event := mailbox.pop()) is not None:
                    if event.channel == "tradesPerps":
                        handle(runner,event)
            fleet.cancel()
            await asyncio.gather(metadata, archiving, fleet, monitoring, return_exceptions=True)
            await archive.flush()
    finally:
        await asyncio.to_thread(writer.close)



async def graceful(config, directory, seconds):
    task = asyncio.create_task(serve(config, directory, seconds))
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        pass


def main():
    from .fleet_report import output_report, print_status, sweep, audit_initial
    from .market import utc
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config/strategy.yaml"))
    parser.add_argument("--rewards", type=Path, default=Path("config/rewards.yaml"))
    parser.add_argument("--directory", type=Path, default=Path("data/fleet"))
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--seconds", type=float)
    commands.add_parser("status")
    audit = commands.add_parser("audit-first")
    audit.add_argument("--start", type=utc, required=True)
    audit.add_argument("--end", type=utc, required=True)
    playback = commands.add_parser("replay")
    playback.add_argument("--market", required=True)
    playback.add_argument("--start", type=utc, required=True)
    playback.add_argument("--end", type=utc, required=True)
    legacy = commands.add_parser("archive-legacy")
    legacy.add_argument("--start", type=utc, required=True)
    legacy.add_argument("--end", type=utc, required=True)
    report = commands.add_parser("report")
    report.add_argument("--day", type=date.fromisoformat)
    report.add_argument("--hours", type=float)
    report.add_argument("--output", type=Path, default=Path("data/reports"))
    maintenance = commands.add_parser("maintain")
    maintenance.add_argument("--output", type=Path, default=Path("data/reports"))
    args = parser.parse_args()
    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(JSONFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[stream])
    if args.command == "run":
        if args.seconds is not None and not 0 < args.seconds < float("inf"):
            parser.error("invalid duration")
        asyncio.run(graceful(Config(args.config, args.rewards), args.directory, args.seconds))
    elif args.command == "status":
        print_status(args.directory)
    elif args.command == "audit-first":
        print(json.dumps(audit_initial(args.directory, args.start, args.end), indent=2))
    elif args.command == "replay":
        if args.start >= args.end or args.end-args.start > timedelta(hours=24):
            parser.error("replay window must be positive and at most 24 hours")
        for row in replay(args.directory.parent/"parquet", args.market, args.start, args.end):
            print(json.dumps(row, default=str, separators=(",", ":")))
    elif args.command == "archive-legacy":
        if args.start >= args.end:
            parser.error("legacy archive requires a positive window")
        print(backfill(args.directory, args.start, args.end))
    elif args.command == "report":
        now = utc_now()
        if args.hours is not None:
            if args.day or not 0 < args.hours <= 48:
                parser.error("use --day or --hours (0,48]")
            output_report(args.directory, now-timedelta(hours=args.hours), now, args.output, "rolling")
        else:
            day = args.day or now.date() - timedelta(days=1)
            start = datetime.combine(day, time.min, UTC)
            output_report(args.directory, start, start+timedelta(days=1), args.output, day.isoformat())
    else:
        sweep(args.directory, args.output, utc_now())


if __name__ == "__main__":
    main()
