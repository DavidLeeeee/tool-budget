"""Re-review fixes: repeat detection through read-only mappings, key injection, windows, Redis."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

import pytest

from tool_budget import BudgetGate, MemoryStore, RedisStore, UsageStore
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


def call(gate: BudgetGate, ctx: Ctx) -> dict[str, str] | None:
    """What tooljigi does: check, admit, run, record."""
    result = gate.check(ctx) or gate.admit(ctx)
    if result is None:
        gate.record(ctx, Outcome())
    return result


# ----------------------------------------------- B1: the same call in another key order or view


def test_repeats_are_found_whatever_the_key_order_or_mapping_type() -> None:
    gate = BudgetGate(repeat_limit=2)
    shapes = [
        {"a": 1, "b": {"c": [1, 2]}},
        MappingProxyType({"b": MappingProxyType({"c": (1, 2)}), "a": 1}),
        {"b": {"c": [1, 2]}, "a": 1},
    ]
    results = [call(gate, Ctx(args=args)) for args in shapes]
    assert results[:2] == [None, None]
    assert results[2] == {"verdict": "deny", "reason": "repeated_call:search (2 identical calls)"}
    sets = BudgetGate(repeat_limit=1)
    assert call(sets, Ctx(args={"s": {3, 1, 2}})) is None
    assert call(sets, Ctx(args={"s": {2, 3, 1}})) is not None
    deep: Any = 1
    for _ in range(60):
        deep = [deep]
    assert call(BudgetGate(repeat_limit=1), Ctx(args={"d": deep})) is None  # too deep: still hashed


# ----------------------------------------------------------- B2: ids cannot reach other counters


def test_ids_with_the_separator_stay_apart() -> None:
    gate = BudgetGate(session_max_calls=1, ask_at=None)
    victim = Ctx(session="victim")
    assert call(gate, victim) is None
    tricky = Ctx(session=f"victim{SEPARATOR}calls")
    assert call(gate, tricky) is None  # its own counter, not the victim's
    gate.reset(session=f"victim{SEPARATOR}calls")
    assert gate.usage(session="victim")["calls"] == 1  # reset did not reach the victim
    for name in ("a%b", "a@b", "a\x00anonymous", "\x00anonymous"):
        assert gate.usage(session=name)["calls"] == 0
    assert call(gate, Ctx(session="\x00anonymous")) is None  # not the anonymous bucket
    assert call(gate, Ctx(session=None)) == {"verdict": "deny", "reason": "budget_no_session"}
    assert gate.usage(session="\x00anonymous")["calls"] == 1


def test_tool_names_are_escaped_too() -> None:
    gate = BudgetGate(tools={f"x{SEPARATOR}y": {"session_max_calls": 1}}, repeat_limit=1, ask_at=None)
    assert call(gate, Ctx(tool=f"x{SEPARATOR}y")) is None
    assert call(gate, Ctx(tool=f"x{SEPARATOR}y")) is not None


# ---------------------------------------------------------------------- B3: repeat_limit = 0


def test_repeat_limit_zero_is_refused() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        BudgetGate(repeat_limit=0)


# ------------------------------------------------------------------------ B4: user windows


def test_user_limits_per_window() -> None:
    now = [86400.0 * 10]
    gate = BudgetGate(user_max_calls=2, user_window=86400, ask_at=None, wall_clock=lambda: now[0])
    assert [call(gate, Ctx(session=f"s{i}")) for i in range(2)] == [None, None]
    assert call(gate, Ctx(session="s3")) is not None
    assert gate.usage(user="u1")["calls"] == 2
    now[0] += 86400  # the next day
    assert gate.usage(user="u1")["calls"] == 0
    assert call(gate, Ctx(session="s4")) is None
    gate.add_usage(tokens=5, user="u1")
    assert gate.usage(user="u1")["tokens"] == 5
    gate.reset(user="u1")
    assert gate.usage(user="u1") == {"calls": 0, "cost": 0, "tokens": 0}
    with pytest.raises(ValueError, match="user_window"):
        BudgetGate(user_window=0.5)


def test_past_windows_are_swept() -> None:
    now = [0.0]
    store = MemoryStore(clock=lambda: now[0])
    gate = BudgetGate(user_max_calls=5, user_window=3600, session_idle_ttl=None, store=store, wall_clock=lambda: now[0])
    call(gate, Ctx())
    before = len(store)
    now[0] = 7300.0  # two windows later
    call(gate, Ctx(session="s2"))
    assert gate.sweep() >= 1 and len(store) < before + 6
    assert BudgetGate(store=object()).sweep() == 0  # type: ignore[arg-type]


def test_window_in_config() -> None:
    gate = BudgetGate.from_config({"user_max_cost": 10, "user_window": 86400})
    assert gate.usage(user="u")["cost"] == 0


# ------------------------------------------------------------------------- Redis (a fake one)


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, float] = {}
        self.ttl: dict[str, int] = {}

    def get(self, key: str) -> bytes | None:
        return None if key not in self.data else str(self.data[key]).encode()

    def incrbyfloat(self, key: str, amount: float) -> float:
        self.data[key] = self.data.get(key, 0.0) + amount
        return self.data[key]

    def expire(self, key: str, seconds: int) -> None:
        self.ttl[key] = seconds

    def scan_iter(self, match: str) -> list[str]:
        pattern = match.replace("\\*", "\x01").replace("\\?", "\x02").replace("\\[", "\x03").replace("\\]", "\x04")
        pattern = pattern.replace("\\\\", "\\")
        keys = []
        for key in self.data:
            plain = key.replace("*", "\x01").replace("?", "\x02").replace("[", "\x03").replace("]", "\x04")
            if fnmatch.fnmatchcase(plain, pattern):
                keys.append(key)
        return keys

    def delete(self, *keys: str) -> None:
        for key in keys:
            self.data.pop(key, None)


def test_redis_store() -> None:
    client = FakeRedis()
    store = RedisStore(client, key_ttl=3600)
    assert isinstance(store, UsageStore)
    assert store.get("a") == 0 and store.add("a", 2) == 2 and store.add("a", 0.5) == 2.5 and store.get("a") == 2.5
    assert client.ttl == {"tool-budget:a": 3600}
    store.add(f"s{SEPARATOR}x*{SEPARATOR}calls", 1)
    store.add(f"s{SEPARATOR}xy{SEPARATOR}calls", 1)
    store.delete_prefix(f"s{SEPARATOR}x*{SEPARATOR}")  # "*" in an id matches only itself
    assert store.get(f"s{SEPARATOR}x*{SEPARATOR}calls") == 0 and store.get(f"s{SEPARATOR}xy{SEPARATOR}calls") == 1
    store.delete_prefix("nothing")
    gate = BudgetGate(session_max_calls=1, ask_at=None, store=RedisStore(FakeRedis()))
    assert call(gate, Ctx()) is None and call(gate, Ctx()) is not None
    with pytest.raises(TypeError, match="redis"):
        RedisStore(object())
    with pytest.raises(ValueError, match="key_ttl"):
        RedisStore(client, key_ttl=0)
    assert RedisStore(client).add("b", 1) == 1 and "tool-budget:b" not in client.ttl


# ------------------------------------------------- 1.0.0: missing ids do not share one bucket


def test_a_missing_session_is_denied_when_a_session_limit_applies() -> None:
    gate = BudgetGate(session_max_calls=5, ask_at=None)
    assert call(gate, Ctx(session=None)) == {"verdict": "deny", "reason": "budget_no_session"}
    assert gate.admit(Ctx(session=None)) == {"verdict": "deny", "reason": "budget_no_session"}
    assert call(gate, Ctx(session="s1")) is None


def test_a_missing_session_is_denied_for_repeat_detection() -> None:
    gate = BudgetGate(repeat_limit=3, ask_at=None)
    assert call(gate, Ctx(session=None)) == {"verdict": "deny", "reason": "budget_no_session"}


def test_a_missing_user_is_denied_when_a_user_limit_applies() -> None:
    gate = BudgetGate(user_max_calls=5, ask_at=None)
    assert call(gate, Ctx(session="s", principal=Principal(None, ()))) == {
        "verdict": "deny",
        "reason": "budget_no_user",
    }
    assert call(gate, Ctx(session="s", principal=None)) == {"verdict": "deny", "reason": "budget_no_user"}
    assert call(gate, Ctx(session="s")) is None


def test_ids_are_not_needed_for_limits_that_do_not_apply() -> None:
    per_tool = BudgetGate(tools={"search": {"user_max_calls": 1}}, ask_at=None)
    assert call(per_tool, Ctx(session=None)) is None  # a user limit only: the session does not matter
    assert call(per_tool, Ctx(tool="other", principal=None)) is None  # no limit for this tool
    assert call(per_tool, Ctx(principal=None)) == {"verdict": "deny", "reason": "budget_no_user"}
    assert call(BudgetGate(ask_at=None), Ctx(session=None, principal=None)) is None


def test_shared_missing_ids_keep_one_bucket() -> None:
    gate = BudgetGate(session_max_calls=1, ask_at=None, missing_ids="shared")
    assert call(gate, Ctx(session=None)) is None
    assert call(gate, Ctx(session=None))["reason"].startswith("budget_exceeded")  # type: ignore[index]
    with pytest.raises(ValueError, match="missing_ids"):
        BudgetGate(missing_ids="maybe")
    assert BudgetGate.from_config({"missing_ids": "shared", "session_max_calls": 1}) is not None
