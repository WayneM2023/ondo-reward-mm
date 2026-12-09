import json
import sqlite3
from datetime import datetime
from pathlib import Path
from uuid import uuid4


def encode(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def dump(data):
    return json.dumps(data, default=encode, separators=(",", ":"))


class Store:
    def __init__(self, path: Path, market: str, mode: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, market TEXT NOT NULL,
                source TEXT NOT NULL, kind TEXT NOT NULL, timestamp_utc TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS events_run ON events(run_id,kind,timestamp_utc);
            CREATE TABLE IF NOT EXISTS rewards (
                market TEXT NOT NULL, campaign TEXT NOT NULL, period_start TEXT NOT NULL,
                period_end TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL,
                claim_status TEXT NOT NULL, amount TEXT NOT NULL,
                PRIMARY KEY(market,campaign,period_start,period_end,kind,status)
            );
        """)
        self.run_id, self.market, self.mode = uuid4().hex, market, mode

    def emit(self, kind, now, data, source="paper"):
        self.db.execute(
            "INSERT INTO events(run_id,market,source,kind,timestamp_utc,payload) VALUES (?,?,?,?,?,?)",
            (self.run_id, self.market, source, kind, now.isoformat(), dump(data)),
        )

    def flush(self):
        self.db.commit()

    def close(self):
        self.flush()
        self.db.close()
