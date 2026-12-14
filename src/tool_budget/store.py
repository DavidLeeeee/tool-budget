"""Where usage is counted. The default lives in memory; implement :class:`UsageStore` for Redis, a database, ..."""

from __future__ import annotations

import threading
from typing import Protocol, runtime_checkable


@runtime_checkable
class UsageStore(Protocol):
    """Counters keyed by strings. ``add`` must be atomic."""

    def get(self, key: str) -> float: ...

    def add(self, key: str, amount: float) -> float: ...

    def delete_prefix(self, prefix: str) -> None: ...


class MemoryStore:
    """Thread-safe in-memory counters. They live as long as the process."""

    def __init__(self) -> None:
        self._values: dict[str, float] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> float:
        with self._lock:
            return self._values.get(key, 0.0)

    def add(self, key: str, amount: float) -> float:
        with self._lock:
            value = self._values.get(key, 0.0) + amount
            self._values[key] = value
            return value

    def delete_prefix(self, prefix: str) -> None:
        with self._lock:
            for key in [k for k in self._values if k.startswith(prefix)]:
                del self._values[key]
