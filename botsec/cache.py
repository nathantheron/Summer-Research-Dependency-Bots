"""SQLite key-value cache so re-runs don't repeat API calls.

Every entry records when it was fetched (UTC), because advisory data and bot
PRs change over time.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Cache:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS kv ("
            " ns TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,"
            " fetched_at TEXT NOT NULL, PRIMARY KEY (ns, key))"
        )
        self.db.commit()

    def get(self, ns: str, key: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT value, fetched_at FROM kv WHERE ns=? AND key=?", (ns, key)).fetchone()
        if row is None:
            return None
        return {"value": json.loads(row[0]), "fetched_at": row[1]}

    def put(self, ns: str, key: str, value: Any) -> str:
        fetched_at = utc_now()
        self.db.execute(
            "INSERT OR REPLACE INTO kv (ns, key, value, fetched_at) VALUES (?, ?, ?, ?)",
            (ns, key, json.dumps(value), fetched_at),
        )
        self.db.commit()
        return fetched_at

    def close(self) -> None:
        self.db.close()
