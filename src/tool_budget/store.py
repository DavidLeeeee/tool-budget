"""Where usage is counted. The default lives in memory; SQLiteStore is shared by the processes of one machine.

For several machines implement :class:`UsageStore` on Redis or a database: ``add`` must be atomic
(Redis ``INCRBYFLOAT``, SQL ``UPDATE ... SET value = value + ?``).
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Protocol, runtime_checkable

__all__ = ["SEPARATOR", "MemoryStore", "RedisStore", "SQLiteStore", "UsageStore"]

SEPARATOR = "\x1f"
"""Separates the parts of a counter key: ``scope SEP id SEP name ...``."""


@runtime_checkable
class UsageStore(Protocol):
    """Counters keyed by strings. ``add`` must be atomic.

    Optionally a store has ``delete_idle(prefix, idle_seconds) -> int``: delete the counters of
    every group under ``prefix`` (a session, ``prefix + id + SEPARATOR``) none of whose counters
    changed for ``idle_seconds``. BudgetGate calls it to forget finished sessions.
    """

    def get(self, key: str) -> float: ...

    def add(self, key: str, amount: float) -> float: ...

    def delete_prefix(self, prefix: str) -> None: ...


def _group(key: str, prefix: str) -> str:
    rest = key[len(prefix) :]
    cut = rest.find(SEPARATOR)
    return prefix + (rest if cut == -1 else rest[:cut])


class MemoryStore:
    """Thread-safe in-memory counters. They live as long as the process."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._values: dict[str, float] = {}
        self._touched: dict[str, float] = {}
        self._lock = threading.Lock()
        self._clock = clock

    def get(self, key: str) -> float:
        with self._lock:
            return self._values.get(key, 0.0)

    def add(self, key: str, amount: float) -> float:
        with self._lock:
            value = self._values.get(key, 0.0) + amount
            self._values[key] = value
            self._touched[key] = self._clock()
            return value

    def delete_prefix(self, prefix: str) -> None:
        with self._lock:
            for key in [k for k in self._values if k.startswith(prefix)]:
                del self._values[key]
                self._touched.pop(key, None)

    def delete_idle(self, prefix: str, idle_seconds: float) -> int:
        with self._lock:
            limit = self._clock() - idle_seconds
            newest: dict[str, float] = {}
            for key, touched in self._touched.items():
                if key.startswith(prefix):
                    group = _group(key, prefix)
                    newest[group] = max(newest.get(group, touched), touched)
            idle = {group for group, touched in newest.items() if touched < limit}
            doomed = [k for k in self._values if k.startswith(prefix) and _group(k, prefix) in idle]
            for key in doomed:
                del self._values[key]
                self._touched.pop(key, None)
            return len(doomed)

    def __len__(self) -> int:
        with self._lock:
            return len(self._values)


class SQLiteStore:
    """Counters in a SQLite file, shared by every process on one machine (standard library only).

    ``add`` is one atomic ``UPSERT``, so BudgetGate's admit step stays exact across processes.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS usage (key TEXT PRIMARY KEY, value REAL NOT NULL, updated REAL NOT NULL)"
            )

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.execute("PRAGMA busy_timeout = 30000")
        return db

    def get(self, key: str) -> float:
        with closing(self._connect()) as db:
            row = db.execute("SELECT value FROM usage WHERE key = ?", (key,)).fetchone()
        return float(row[0]) if row is not None else 0.0

    def add(self, key: str, amount: float) -> float:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    "INSERT INTO usage (key, value, updated) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = value + excluded.value, updated = excluded.updated",
                    (key, amount, time.time()),
                )
                (value,) = db.execute("SELECT value FROM usage WHERE key = ?", (key,)).fetchone()
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return float(value)

    def delete_prefix(self, prefix: str) -> None:
        with closing(self._connect()) as db:
            db.execute("DELETE FROM usage WHERE substr(key, 1, ?) = ?", (len(prefix), prefix))

    def delete_idle(self, prefix: str, idle_seconds: float) -> int:
        limit = time.time() - idle_seconds
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT key, updated FROM usage WHERE substr(key, 1, ?) = ?", (len(prefix), prefix)
            ).fetchall()
            newest: dict[str, float] = {}
            for key, updated in rows:
                group = _group(key, prefix)
                newest[group] = max(newest.get(group, updated), updated)
            doomed = [key for key, _ in rows if newest[_group(key, prefix)] < limit]
            db.executemany("DELETE FROM usage WHERE key = ?", [(k,) for k in doomed])
            db.execute("COMMIT")
        return len(doomed)


def _glob_escape(text: str) -> str:
    """Escape Redis glob characters, so a prefix matches only itself."""
    return "".join("\\" + c if c in "*?[]\\" else c for c in text)


class RedisStore:
    """Counters in Redis, shared by every machine. Pass your own client (``redis.Redis(...)``):
    tool-budget does not depend on the redis package.

    ``add`` is ``INCRBYFLOAT`` (atomic). Keys are prefixed with ``namespace``. ``key_ttl``
    (seconds) lets Redis drop a counter not changed for that long; set it well above
    ``session_idle_ttl`` and ``user_window`` (user totals without a window then also expire),
    or leave it out and run :meth:`BudgetGate.reset` yourself.
    """

    def __init__(self, client: object, *, namespace: str = "tool-budget:", key_ttl: float | None = None) -> None:
        for method in ("get", "incrbyfloat", "scan_iter", "delete"):
            if not callable(getattr(client, method, None)):
                raise TypeError(f"client needs a {method}() method (a redis.Redis client)")
        if key_ttl is not None and key_ttl < 1:
            raise ValueError("key_ttl must be at least 1 second")
        self._client: object = client
        self._namespace = namespace
        self._ttl = None if key_ttl is None else int(key_ttl)

    def get(self, key: str) -> float:
        value = self._client.get(self._namespace + key)  # type: ignore[attr-defined]
        return float(value) if value is not None else 0.0

    def add(self, key: str, amount: float) -> float:
        full = self._namespace + key
        value = float(self._client.incrbyfloat(full, amount))  # type: ignore[attr-defined]
        if self._ttl is not None:
            self._client.expire(full, self._ttl)  # type: ignore[attr-defined]
        return value

    def delete_prefix(self, prefix: str) -> None:
        pattern = _glob_escape(self._namespace + prefix) + "*"
        keys = list(self._client.scan_iter(match=pattern))  # type: ignore[attr-defined]
        if keys:
            self._client.delete(*keys)  # type: ignore[attr-defined]
