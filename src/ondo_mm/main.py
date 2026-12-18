import argparse
import asyncio
import json
import logging
import signal
from datetime import UTC, datetime
from pathlib import Path

from .config import Config
from .market import market_details
from .notify import TelegramNotify
from .report import import_rewards, write_report
from .runner import Runner
from .storage import Store


class JSONFormatter(logging.Formatter):
    def format(self, record):
        try:
            message = json.loads(record.getMessage())
        except json.JSONDecodeError:
            message = record.getMessage()
        return json.dumps(dict(timestamp_utc=datetime.now(UTC).isoformat(),
                               level=record.levelname, event=message))


async def serve_markets(cfg, stores, mode, duration, notifier):
    started = False
    names = " ".join(store.market for store in stores)
    try:
        runners = []
        for store in stores:
            market = None
            for attempt in range(5):
                try:
                    market = await asyncio.to_thread(market_details, store.market)
                    break
                except OSError:
                    if attempt == 4:
                        raise
                    await asyncio.sleep(2 * (attempt + 1))
            runners.append(Runner(cfg, market, store, paper=mode == "paper", notifier=notifier,
                                   allow_equity_quotes=mode == "paper"))

        async def run_all():
            await asyncio.gather(*(runner.run(duration) for runner in runners))

        loop = asyncio.get_running_loop()
        task = asyncio.create_task(run_all())
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, task.cancel)
            except NotImplementedError:
                break
        started = True
        notifier.send(
            f"Ondo 采集已启动\n{len(stores)} 个市场\n{names}\n模式 {mode}",
            wait=True)
        try:
            await task
        except asyncio.CancelledError:
            pass
        finally:
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.remove_signal_handler(sig)
                except NotImplementedError:
                    break
    finally:
        if started:
            notifier.send(f"Ondo 采集已停止\n{len(stores)} 个市场\n{names}", wait=True)


async def serve(cfg, store, mode, duration, notifier):
    started = False
    try:
        market = await asyncio.to_thread(market_details, store.market)
        runner = Runner(cfg, market, store, paper=mode == "paper", notifier=notifier,
                        allow_equity_quotes=mode == "paper")
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(runner.run(duration))
        # Windows event loops do not implement add_signal_handler. Ctrl+C still
        # cancels the process; a finite --seconds run does not need the handler.
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, task.cancel)
            except NotImplementedError:
                break
        started = True
        notifier.send(
            f"Ondo 采集已启动\n市场 {store.market}\n模式 {mode}\nrun {store.run_id[:8]}",
            wait=True)
        try:
            await task
        except asyncio.CancelledError:
            pass
        finally:
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.remove_signal_handler(sig)
                except NotImplementedError:
                    break
    finally:
        if started:
            notifier.send(
                f"Ondo 采集已停止\n市场 {store.market}\nrun {store.run_id[:8]}",
                wait=True)


def main():
    parser = argparse.ArgumentParser(description="Ondo Perps public collector and paper maker")
    parser.add_argument("--config", type=Path, default=Path("config/strategy.yaml"))
    parser.add_argument("--rewards", type=Path, default=Path("config/rewards.yaml"))
    parser.add_argument("--db", type=Path)
    sub = parser.add_subparsers(dest="command")
    for name in ("collect", "paper"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--seconds", type=float)
        cmd.add_argument("--market", action="append", dest="markets")
    report = sub.add_parser("report")
    report.add_argument("--run")
    report.add_argument("--output", type=Path, default=Path("data/ondo-mm-daily"))
    rewards = sub.add_parser("import-rewards")
    rewards.add_argument("file", type=Path)
    args = parser.parse_args()
    cfg = Config(args.config, args.rewards)
    mode = args.command or "paper"
    duration = getattr(args, "seconds", None)
    if duration is not None and not 0 < duration < float("inf"):
        parser.error("--seconds must be finite and positive")
    handler = logging.StreamHandler()
    handler.setFormatter(JSONFormatter())
    logging.basicConfig(level=cfg.raw["logging"]["level"], handlers=[handler])
    markets = list(dict.fromkeys(getattr(args, "markets", None) or []))
    if len(markets) > 1:
        root = args.db or Path("data/paper")
        if root.suffix:
            root = root.with_suffix("")
        stores = [Store(root / f"{market}.db", market, mode) for market in markets]
        try:
            for store in stores:
                logging.info("run_id=%s mode=%s market=%s", store.run_id, mode, store.market)
            notifier = TelegramNotify.from_env()
            if notifier.enabled:
                logging.info("telegram notifications on, heartbeat %.0f min", notifier.interval / 60)
            else:
                logging.info("telegram notifications off")
            asyncio.run(serve_markets(cfg, stores, mode, duration, notifier))
        finally:
            for store in stores:
                store.close()
        return
    store = Store(args.db or Path(cfg.raw["logging"]["database"]), markets[0] if markets else cfg.raw["market"], mode)
    try:
        if mode == "report":
            write_report(store.db, args.run, args.output)
        elif mode == "import-rewards":
            import_rewards(store.db, args.file)
        else:
            logging.info('run_id=%s mode=%s', store.run_id, mode)
            notifier = TelegramNotify.from_env()
            if notifier.enabled:
                logging.info("telegram notifications on, heartbeat %.0f min", notifier.interval / 60)
            else:
                logging.info("telegram notifications off")
            asyncio.run(serve(cfg, store, mode, duration, notifier))
    finally:
        store.close()


if __name__ == "__main__":
    main()
