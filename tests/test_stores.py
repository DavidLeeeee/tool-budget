"""1.0: the SQLite store (several processes) and forgetting idle sessions."""

from __future__ import annotations

import multiprocessing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from tool_budget import BudgetGate, MemoryStore, SQLiteStore, UsageStore
from tool_budget.store import SEPARATOR


@dataclass
class Principal:
    id: str | None = "u1"
    roles: tuple[str, ...] = ()


@dataclass
class Ctx:
    tool: str = "search"
    args: Any = field(default_factory=dict)
    principal: Any = field(default_factory=Principal)
    session: str | None = "s1"
    phase: str = "call"


@dataclass
class Outcome:
    ok: bool = True
    ran: bool = True


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_store_contract(kind: str, tmp_path: Path) -> None:
    store: Any = MemoryStore() if kind == "memory" else SQLiteStore(tmp_path / "usage.sqlite")
    assert isinstance(store, UsageStore)
    assert store.get("a") == 0
    assert store.add("a", 2) == 2 and store.add("a", 0.5) == 2.5 and store.get("a") == 2.5
    store.add(f"s{SEPARATOR}x{SEPARATOR}calls", 1)
    store.add(f"s{SEPARATOR}xy{SEPARATOR}calls", 1)
    store.delete_prefix(f"s{SEPARATOR}x{SEPARATOR}")
    assert store.get(f"s{SEPARATOR}x{SEPARATOR}calls") == 0 and store.get(f"s{SEPARATOR}xy{SEPARATOR}calls") == 1


def test_memory_store_forgets_idle_groups_only() -> None:
    now = {"t": 0.0}
    store = MemoryStore(clock=lambda: now["t"])
    store.add(f"s{SEPARATOR}old{SEPARATOR}calls", 1)
    store.add(f"s{SEPARATOR}busy{SEPARATOR}tokens", 1)
    now["t"] = 100
    store.add(f"s{SEPARATOR}busy{SEPARATOR}calls", 1)  # the busy session stays: one counter is fresh
    store.add(f"u{SEPARATOR}someone{SEPARATOR}calls", 1)
    assert store.delete_idle(f"s{SEPARATOR}", 50) == 1
    assert store.get(f"s{SEPARATOR}busy{SEPARATOR}tokens") == 1 and len(store) == 3


def test_sqlite_store_forgets_idle_groups(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "usage.sqlite")
    store.add(f"s{SEPARATOR}a{SEPARATOR}calls", 1)
    store.add(f"s{SEPARATOR}a", 1)
    assert store.delete_idle(f"s{SEPARATOR}", 3600) == 0
    assert store.delete_idle(f"s{SEPARATOR}", -1) == 2


def test_sqlite_store_rolls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SQLiteStore(tmp_path / "usage.sqlite")
    with pytest.raises(Exception):  # noqa: B017 - a value SQLite cannot bind
        store.add("a", object())  # type: ignore[arg-type]
    assert store.get("a") == 0


def _spend(path: str, n: int) -> int:
    gate = BudgetGate(session_max_calls=50, ask_at=None, store=SQLiteStore(path))
    admitted = 0
    for i in range(n):
        ctx = Ctx(args={"i": i, "pid": multiprocessing.current_process().name})
        if gate.admit(ctx) is None:
            gate.record(ctx, Outcome())
            admitted += 1
    return admitted


def test_limits_hold_across_processes(tmp_path: Path) -> None:
    path = str(tmp_path / "usage.sqlite")
    SQLiteStore(path)
    with multiprocessing.get_context("spawn").Pool(4) as pool:
        admitted = sum(pool.starmap(_spend, [(path, 30)] * 4))
    assert admitted == 50  # 120 attempts from 4 processes, exactly the limit admitted
    assert SQLiteStore(path).get(f"s{SEPARATOR}s1{SEPARATOR}calls") == 50


def test_gate_forgets_idle_sessions(tmp_path: Path) -> None:
    now = {"t": 0.0}
    clock = lambda: now["t"]  # noqa: E731
    store = MemoryStore(clock=clock)
    gate = BudgetGate(session_max_calls=5, repeat_limit=3, store=store, session_idle_ttl=600, clock=clock)
    gate.admit(Ctx(session="old"))
    now["t"] = 30
    gate.admit(Ctx(session="busy"))
    assert gate.usage(session="old")["calls"] == 1
    now["t"] = 700  # more than a minute since the last sweep, "old" idle for 700 s
    gate.admit(Ctx(session="busy", args={"x": 1}))
    assert gate.usage(session="old")["calls"] == 0 and gate.usage(session="busy")["calls"] == 2
    assert gate.usage(user="u1")["calls"] == 3  # user totals are kept
    assert BudgetGate(session_idle_ttl=None).sweep() == 0


def test_store_from_config(tmp_path: Path) -> None:
    gate = BudgetGate.from_config({"store": str(tmp_path / "u.sqlite"), "session_max_calls": 1, "ask_at": None})
    assert gate.admit(Ctx()) is None and gate.admit(Ctx())["verdict"] == "deny"  # type: ignore[index]
    with pytest.raises(ValueError, match="session_idle_ttl"):
        BudgetGate(session_idle_ttl=-1)


def test_sweep_failures_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    class Broken(MemoryStore):
        def delete_idle(self, prefix: str, idle_seconds: float) -> int:
            raise RuntimeError("down")

    now = {"t": 0.0}
    gate = BudgetGate(store=Broken(), clock=lambda: now["t"])
    now["t"] = 61
    gate.record(Ctx(), Outcome())
    assert "forgetting idle sessions failed" in caplog.text
