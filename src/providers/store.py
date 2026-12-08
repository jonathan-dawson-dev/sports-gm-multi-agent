"""Multi-cloud cache persistence provider with local SQLite 6-hour TTL backend."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Protocol

DEFAULT_TTL_SECONDS = 6 * 60 * 60  # 6 hours
DEFAULT_DB_PATH = Path("data/cache.db")


class CacheStore(Protocol):
    """Protocol for read-through cache backends."""

    def get(self, key: str) -> Any | None: ...

    def set(self, key: str, value: Any, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None: ...

    def delete(self, key: str) -> None: ...


class SQLiteCacheStore:
    """Local SQLite cache store with per-key TTL expiration."""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cache (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.commit()

    def get(self, key: str) -> Any | None:
        """Retrieve a cached value if present and not expired."""
        now = time.time()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value, expires_at FROM cache WHERE key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            raw_value, expires_at = row
            if expires_at <= now:
                conn.execute("DELETE FROM cache WHERE key = ?", (key,))
                conn.commit()
                return None
            return json.loads(raw_value)

    def set(self, key: str, value: Any, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        """Store a JSON-serializable value with a TTL in seconds (default 6 hours)."""
        expires_at = time.time() + ttl_seconds
        payload = json.dumps(value)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cache (key, value, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    expires_at = excluded.expires_at
                """,
                (key, payload, expires_at),
            )
            conn.commit()

    def delete(self, key: str) -> None:
        """Delete a cached entry by key."""
        with self._connect() as conn:
            conn.execute("DELETE FROM cache WHERE key = ?", (key,))
            conn.commit()

    def clear_expired(self) -> int:
        """Remove all expired entries and return the number of rows deleted."""
        now = time.time()
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM cache WHERE expires_at <= ?", (now,))
            conn.commit()
            return cursor.rowcount


def get_store(db_path: str | Path | None = None) -> CacheStore:
    """Factory returning the configured persistence backend."""
    provider = os.getenv("STORE_PROVIDER", "sqlite").lower()
    if provider == "sqlite":
        return SQLiteCacheStore(db_path or DEFAULT_DB_PATH)
    raise NotImplementedError(
        f"STORE_PROVIDER={provider!r} is not implemented in local mode; use 'sqlite'."
    )
