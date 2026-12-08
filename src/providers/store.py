"""Multi-cloud cache persistence provider: SQLite (local), Firestore (GCP), DynamoDB (AWS)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

DEFAULT_TTL_SECONDS = 6 * 60 * 60  # 6 hours
DEFAULT_DB_PATH = Path("data/cache.db")
DEFAULT_FIRESTORE_COLLECTION = "nba_gm_cache"
DEFAULT_DYNAMODB_TABLE = "nba_gm_cache"


class CacheStore(Protocol):
    """Protocol for read-through cache backends."""

    def get(self, key: str) -> Any | None: ...

    def set(self, key: str, value: Any, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None: ...

    def delete(self, key: str) -> None: ...


class SQLiteCacheStore:
    """Local SQLite cache store with per-key TTL expiration."""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self._is_memory = str(self.db_path) == ":memory:"
        self._memory_conn: sqlite3.Connection | None = None
        if self._is_memory:
            self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        if self._memory_conn is not None:
            return self._memory_conn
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


class FirestoreCacheStore:
    """GCP Firestore Native cache backend with TTL timestamp field (`expires_at`)."""

    def __init__(
        self,
        collection_name: str | None = None,
        project_id: str | None = None,
        client: Any | None = None,
    ) -> None:
        if client is None:
            from google.cloud import firestore

            project = project_id or os.getenv("GCP_PROJECT_ID")
            client = firestore.Client(project=project) if project else firestore.Client()
        self._client = client
        self._collection = client.collection(
            collection_name or os.getenv("FIRESTORE_COLLECTION", DEFAULT_FIRESTORE_COLLECTION)
        )

    @staticmethod
    def _doc_id(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    def get(self, key: str) -> Any | None:
        """Retrieve a cached value from Firestore if present and not expired."""
        doc = self._collection.document(self._doc_id(key)).get()
        if not doc.exists:
            return None
        data = doc.to_dict() or {}
        expires_at = data.get("expires_at")
        if expires_at is not None:
            now = datetime.now(UTC)
            exp_dt = expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=UTC)
            if exp_dt <= now:
                self.delete(key)
                return None
        raw_value = data.get("value")
        return json.loads(raw_value) if raw_value is not None else None

    def set(self, key: str, value: Any, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        """Store a JSON-serializable value in Firestore with a TTL timestamp."""
        expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
        self._collection.document(self._doc_id(key)).set(
            {
                "key": key,
                "value": json.dumps(value),
                "expires_at": expires_at,
            }
        )

    def delete(self, key: str) -> None:
        """Delete a cached document from Firestore."""
        self._collection.document(self._doc_id(key)).delete()


class DynamoDBCacheStore:
    """AWS DynamoDB cache backend with 6-hour epoch TTL attribute (`expires_at`)."""

    def __init__(
        self,
        table_name: str | None = None,
        region_name: str | None = None,
        table: Any | None = None,
    ) -> None:
        if table is None:
            import boto3

            region = region_name or os.getenv("AWS_REGION", "us-west-2")
            dynamodb = boto3.resource("dynamodb", region_name=region)
            table = dynamodb.Table(
                table_name or os.getenv("DYNAMODB_TABLE", DEFAULT_DYNAMODB_TABLE)
            )
        self._table = table

    def get(self, key: str) -> Any | None:
        """Retrieve a cached value from DynamoDB if present and not expired."""
        response = self._table.get_item(Key={"pk": key})
        item = response.get("Item")
        if not item:
            return None
        expires_at = int(item.get("expires_at", 0))
        if expires_at <= int(time.time()):
            self.delete(key)
            return None
        raw_value = item.get("value")
        return json.loads(raw_value) if raw_value is not None else None

    def set(self, key: str, value: Any, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        """Store a JSON-serializable value in DynamoDB with an epoch TTL attribute."""
        expires_at = int(time.time()) + ttl_seconds
        self._table.put_item(
            Item={
                "pk": key,
                "value": json.dumps(value),
                "expires_at": expires_at,
            }
        )

    def delete(self, key: str) -> None:
        """Delete a cached item from DynamoDB."""
        self._table.delete_item(Key={"pk": key})


def get_store(db_path: str | Path | None = None) -> CacheStore:
    """Factory returning the configured persistence backend."""
    provider = os.getenv("STORE_PROVIDER", "sqlite").lower()
    if provider == "sqlite":
        return SQLiteCacheStore(db_path or DEFAULT_DB_PATH)
    if provider == "firestore":
        return FirestoreCacheStore()
    if provider == "dynamodb":
        return DynamoDBCacheStore()
    raise ValueError(
        f"Unsupported STORE_PROVIDER={provider!r}. "
        "Expected one of: 'sqlite', 'firestore', 'dynamodb'."
    )
