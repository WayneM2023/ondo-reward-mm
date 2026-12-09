"""Compressed, timestamped public feed snapshots for offline replay."""
import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .market import utc

CHANNEL = {"book": "depthBooksPerps", "trade": "tradesPerps"}


class Archive:
    def __init__(self, root: Path, interval_seconds=10):
        self.root = root
        self.interval = interval_seconds
        self.last = {}
        self.buffer = []

    def record(self, symbol, channel, payload, received):
        if channel != "tradesPerps":
            key = symbol, channel
            bucket = int(received.timestamp()) // self.interval
            if self.last.get(key) == bucket:
                return
            self.last[key] = bucket
        stamp = payload.get("time") or payload.get("lastUpdatedTime")
        self.buffer.append(dict(market=symbol, channel=channel, received_utc=received,
                                exchange_utc=utc(stamp) if stamp else None,
                                raw_payload=payload))

    async def flush(self):
        rows, self.buffer = self.buffer, []
        if not rows:
            return
        writer = asyncio.create_task(asyncio.to_thread(write_rows, self.root, rows))
        try:
            await asyncio.shield(writer)
        except asyncio.CancelledError:
            await writer
            raise
        except Exception:
            self.buffer[:0] = rows
            raise

    async def run(self):
        while True:
            await asyncio.sleep(60)
            await self.flush()


def write_rows(root, rows):
    import pyarrow as pa
    import pyarrow.parquet as pq

    schema = pa.schema([("market",pa.string()),("channel",pa.string()),
                        ("received_utc",pa.timestamp("us",tz="UTC")),
                        ("exchange_utc",pa.timestamp("us",tz="UTC")),("payload_json",pa.string())])
    hours = {}
    for row in rows:
        t = row["received_utc"]
        if "raw_payload" in row:
            row = {**row, "payload_json": json.dumps(row["raw_payload"], separators=(",", ":"))}
        hours.setdefault((t.date().isoformat(), t.hour), []).append(row)
    for (day, hour), batch in hours.items():
        directory = root/day/f"{hour:02d}"
        directory.mkdir(parents=True, exist_ok=True)
        name = f"{batch[0]['received_utc'].timestamp():.6f}-{uuid4().hex}"
        temporary = directory/f"{name}.tmp"
        pq.write_table(pa.Table.from_pylist(batch, schema=schema), temporary, compression="zstd",
                       compression_level=6, use_dictionary=["market","channel"])
        temporary.rename(directory/f"{name}.parquet")


def replay(root, market, start, end):
    import pyarrow.dataset as ds

    sources = [str(path) for path in sorted(root.glob("*/*/*.parquet"))
               if start.date().isoformat() <= path.parent.parent.name <= end.date().isoformat()]
    if not sources:
        return
    data = ds.dataset(sources, format="parquet")
    condition = (ds.field("market") == market) & (ds.field("received_utc") >= start) & (ds.field("received_utc") < end)
    yield from data.to_table(filter=condition).sort_by("received_utc").to_pylist()


def expire(root, now, days=7):
    cutoff = (now-timedelta(days=days)).replace(minute=0, second=0, microsecond=0)
    for path in root.glob("*/*/*.parquet"):
        hour = datetime.fromisoformat(f"{path.parent.parent.name}T{path.parent.name}:00:00+00:00")
        if hour < cutoff:
            path.unlink()


def backfill(directory, start, end):
    """Preserve pre-archive public summaries and prints without inventing L2."""
    root = directory.parent/"parquet"
    total = 0
    for database in sorted(directory.glob("*.db")):
        rows = []
        with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            for kind, stamp, raw in db.execute(
                "SELECT kind,timestamp_utc,payload FROM events WHERE source='public' AND kind IN ('book','trade') "
                "AND timestamp_utc>=? AND timestamp_utc<? ORDER BY timestamp_utc",
                (start.isoformat(), end.isoformat()),
            ):
                p = json.loads(raw)
                exchange = utc(p.get("exchange_time") or p.get("time") or stamp)
                rows.append(dict(market=database.stem, channel="legacy_"+kind, received_utc=utc(stamp),
                                 exchange_utc=exchange, payload_json=raw))
                if len(rows) >= 2000:
                    write_rows(root, rows)
                    total += len(rows)
                    rows.clear()
            if rows:
                write_rows(root, rows)
                total += len(rows)
    return total
