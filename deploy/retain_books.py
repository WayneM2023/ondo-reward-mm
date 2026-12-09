"""Keep 24 hours of raw books while preserving paper attribution data."""
import sqlite3
from datetime import UTC, datetime, timedelta

DATABASE = "/var/lib/ondo-reward-mm/data/ondo_mm.db"

if __name__ == "__main__":
    cutoff = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    with sqlite3.connect(DATABASE, timeout=15) as database:
        while True:
            deleted = database.execute(
                """DELETE FROM events WHERE id IN (
                       SELECT id FROM events
                       WHERE source = 'public' AND kind = 'book' AND timestamp_utc < ?
                       LIMIT 1000
                   )""",
                (cutoff,),
            ).rowcount
            database.commit()
            if deleted < 1000:
                break
    print("Raw book retention cutoff", cutoff)
