import argparse
import asyncio
import json
import logging
import signal
from datetime import UTC, datetime
from pathlib import Path

from .config import Config
from .market import market_details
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


async def serve(cfg, store, mode, duration):
    market = await asyncio.to_thread(market_details, store.market)
    runner = Runner(cfg, market, store, paper=mode == "paper")
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(runner.run(duration))
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


def main():
    parser = argparse.ArgumentParser(description="Ondo Perps public collector and paper maker")
    parser.add_argument("--config", type=Path, default=Path("config/strategy.yaml"))
    parser.add_argument("--rewards", type=Path, default=Path("config/rewards.yaml"))
    parser.add_argument("--db", type=Path)
    sub = parser.add_subparsers(dest="command")
    for name in ("collect", "paper"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--seconds", type=float)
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
    store = Store(args.db or Path(cfg.raw["logging"]["database"]), cfg.raw["market"], mode)
    try:
        if mode == "report":
            write_report(store.db, args.run, args.output)
        elif mode == "import-rewards":
            import_rewards(store.db, args.file)
        else:
            logging.info('run_id=%s mode=%s', store.run_id, mode)
            asyncio.run(serve(cfg, store, mode, duration))
    finally:
        store.close()


if __name__ == "__main__":
    main()
