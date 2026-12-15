from __future__ import annotations

import asyncio
import functools
import logging
import threading
from dataclasses import dataclass, field
from typing import Any

import pytest

from tool_budget import (
    LIMITS,
    ApprovalRequired,
    BudgetCheck,
    BudgetExceeded,
    BudgetGate,
    MemoryStore,
    ToolRule,
    UsageStore,
)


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


def run(gate: BudgetGate, n: int, ctx: Ctx | None = None) -> list[Any]:
    """Check and record n calls, like tooljigi does for allowed (or approved) calls."""
    results = []
    for i in range(n):
        c = ctx or Ctx(args={"i": i})
        results.append(gate.check(c))
        gate.record(c, Outcome())
    return results


def test_stages_warn_ask_deny(caplog: pytest.LogCaptureFixture) -> None:
    warned: list[tuple[str, float]] = []
    gate = BudgetGate(session_max_calls=10, on_warning=lambda ctx, label, f: warned.append((label, f)))
    with caplog.at_level(logging.WARNING, "tool_budget"):
        results = run(gate, 10)
    assert results[:7] == [None] * 7
    assert [r and r["verdict"] for r in results[7:]] == [None, "ask", "ask"]
    assert results[9]["reason"] == "budget_nearly_used:session_max_calls (100%)"
    assert warned == [("session_max_calls", 0.8)]
    assert "80%" in caplog.text
    assert gate.check(Ctx()) == {"verdict": "deny", "reason": "budget_exceeded:session_max_calls (10/10)"}
    assert gate.check(Ctx(session="s2")) is None
    assert gate.check(Ctx(phase="list")) is None


def test_ask_stage_can_be_off_and_warning_hook_errors_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    def boom(*args: Any) -> None:
        raise RuntimeError("hook")

    gate = BudgetGate(session_max_calls=5, ask_at=None, warn_at=0.5, on_warning=boom)
    assert run(gate, 5) == [None] * 5
    assert "on_warning failed" in caplog.text
    assert gate.check(Ctx())["verdict"] == "deny"  # type: ignore[index]


def test_user_limits_span_sessions_and_anonymous_bucket() -> None:
    gate = BudgetGate(user_max_calls=2, ask_at=None)
    run(gate, 1, Ctx(session="a"))
    run(gate, 1, Ctx(session="b"))
    assert gate.check(Ctx(session="c"))["reason"].startswith("budget_exceeded:user_max_calls")  # type: ignore[index]
    anon = Ctx(principal=None, session=None)
    run(gate, 2, anon)
    assert gate.check(Ctx(principal=Principal(id=None), session="z"))["verdict"] == "deny"  # type: ignore[index]


def test_cost_and_tool_rules() -> None:
    gate = BudgetGate(
        session_max_cost=1.0,
        default_cost=0.1,
        ask_at=None,
        tools={"web": {"cost": 0.4, "session_max_calls": 5}, "fetch": ToolRule(user_max_calls=1)},
    )
    run(gate, 2, Ctx(tool="web"))
    assert gate.check(Ctx(tool="web"))["reason"] == "budget_exceeded:session_max_cost (0.8/1)"  # type: ignore[index]
    assert gate.check(Ctx(tool="other")) is None
    run(gate, 1, Ctx(tool="fetch"))
    assert gate.check(Ctx(tool="fetch", session="s9"))["reason"].startswith("budget_exceeded:fetch.user_max_calls")  # type: ignore[index]
    assert gate.usage(session="s1") == {"calls": 3, "cost": pytest.approx(0.9), "tokens": 0}

    capped = BudgetGate(tools={"web": {"session_max_calls": 1}})
    run(capped, 1, Ctx(tool="web"))
    assert capped.check(Ctx(tool="web"))["reason"].startswith("budget_exceeded:web.session_max_calls")  # type: ignore[index]


def test_tokens_and_add_usage() -> None:
    gate = BudgetGate(session_max_tokens=1000, user_max_cost=2, ask_at=None, missing_ids="shared")
    gate.add_usage(tokens=999, session="s1", user="u1")
    assert gate.check(Ctx()) is None
    gate.add_usage(tokens=1, session="s1")
    assert gate.check(Ctx())["reason"] == "budget_exceeded:session_max_tokens (1000/1000)"  # type: ignore[index]
    gate.add_usage(cost=2.5)
    assert gate.check(Ctx(principal=None, session="x"))["reason"].startswith("budget_exceeded:user_max_cost")  # type: ignore[index]
    with pytest.raises(ValueError, match="tokens"):
        gate.add_usage(tokens=-1)
    with pytest.raises(ValueError, match="whole"):
        gate.add_usage(tokens=1.5)  # type: ignore[arg-type]


def test_repeat_detection() -> None:
    gate = BudgetGate(repeat_limit=3)
    same = Ctx(args={"q": "x", "page": 1})
    assert run(gate, 3, same) == [None] * 3
    assert gate.check(Ctx(args={"page": 1, "q": "x"})) == {
        "verdict": "deny",
        "reason": "repeated_call:search (3 identical calls)",
    }
    assert gate.check(Ctx(args={"q": "y"})) is None
    assert gate.check(Ctx(args=None)) is None
    assert gate.check(Ctx(args={"obj": object()})) is None


def test_roles_override_limits() -> None:
    gate = BudgetGate(
        session_max_calls=2,
        ask_at=None,
        roles={"admin": {"session_max_calls": 100}, "guest": {"session_max_calls": 1}, "ops": {"user_max_calls": 5}},
    )
    run(gate, 1, Ctx(principal=Principal(roles=("guest",))))
    assert gate.check(Ctx(principal=Principal(roles=("guest",))))["verdict"] == "deny"  # type: ignore[index]
    assert gate.check(Ctx(principal=Principal(roles=("guest", "admin")))) is None
    assert gate.check(Ctx(principal=Principal(roles=("ops",)))) is None


def test_failures_can_be_left_out() -> None:
    gate = BudgetGate(session_max_calls=1, ask_at=None, count_failures=False)
    gate.record(Ctx(), Outcome(ok=False))
    gate.record(Ctx(phase="list"), Outcome())
    assert gate.check(Ctx()) is None
    gate.record(Ctx(), Outcome())
    assert gate.check(Ctx())["verdict"] == "deny"  # type: ignore[index]


def test_usage_and_reset() -> None:
    gate = BudgetGate(session_max_calls=1, repeat_limit=1, ask_at=None)
    run(gate, 1, Ctx())
    assert gate.usage(user="u1")["calls"] == 1
    gate.reset(session="s1")
    assert gate.check(Ctx(principal=Principal(id="other"))) is None
    gate.reset(user="u1")
    assert gate.usage(user="u1")["calls"] == 0
    for bad in ({}, {"session": "a", "user": "b"}):
        with pytest.raises(ValueError, match="exactly one"):
            gate.usage(**bad)


def test_config_validation() -> None:
    gate = BudgetGate.from_config(
        {
            "session_max_calls": 50,
            "repeat_limit": 3,
            "tools": {"web": {"cost": 0.01}},
            "roles": {"admin": {"session_max_calls": 200}},
        }
    )
    assert gate.config_section == "budget" and gate.name == "budget"
    bad: list[tuple[dict[str, Any], str]] = [
        ({"session_max_call": 1}, "unknown key"),
        ({"session_max_calls": -1}, ">= 0"),
        ({"session_max_calls": True}, ">= 0"),
        ({"session_max_calls": float("inf")}, ">= 0"),
        ({"session_max_calls": 1.5}, "whole"),
        ({"warn_at": 0}, "between"),
        ({"warn_at": 0.9, "ask_at": 0.5}, "lower"),
        ({"tools": {"web": {"price": 1}}}, "unknown key"),
        ({"roles": {"admin": {"max": 1}}}, "unknown key"),
    ]
    for section, message in bad:
        with pytest.raises(ValueError, match=message):
            BudgetGate.from_config(section)
    with pytest.raises(TypeError, match="table"):
        BudgetGate(tools={"web": 3})  # type: ignore[dict-item]
    with pytest.raises(TypeError, match="table"):
        BudgetGate(roles={"admin": 3})  # type: ignore[dict-item]
    with pytest.raises(TypeError, match="on_warning"):
        BudgetGate(on_warning="x")  # type: ignore[arg-type]
    assert set(LIMITS) == {
        "session_max_calls",
        "session_max_cost",
        "session_max_tokens",
        "user_max_calls",
        "user_max_cost",
        "user_max_tokens",
    }


def test_store_protocol_and_threads() -> None:
    store = MemoryStore()
    assert isinstance(store, UsageStore)
    gate = BudgetGate(store=store)
    workers = [
        threading.Thread(target=lambda: [gate.record_call("t", session="s") for _ in range(100)]) for _ in range(4)
    ]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    assert gate.usage(session="s")["calls"] == 400


def test_standalone_check_and_record() -> None:
    gate = BudgetGate(session_max_calls=2, warn_at=0.5, ask_at=1.0)
    assert gate.check_call("t", session="s") == BudgetCheck("allow", "within_budget")
    gate.record_call("t", session="s")
    assert gate.check_call("t", session="s").verdict == "ask"
    gate.record_call("t", session="s", ok=False)
    assert gate.check_call("t", session="s", user="u", roles=["x"]).verdict == "deny"


def test_limit_decorator_sync() -> None:
    gate = BudgetGate(session_max_calls=2, repeat_limit=5, ask_at=1.0, missing_ids="shared")

    class Service:
        @gate.limit(name="svc.find")
        def find(self, q: str, page: int = 1) -> str:
            if q == "boom":
                raise KeyError(q)
            return q

    svc = Service()
    with gate.scope(session="s", user="u", roles=["viewer"]):
        assert svc.find("a") == "a"
        with pytest.raises(ApprovalRequired) as asked:
            svc.find("b")
        assert asked.value.reason.startswith("budget_nearly_used")
    assert gate.usage(session="s")["calls"] == 1

    strict = BudgetGate(session_max_calls=2, ask_at=None, missing_ids="shared")

    @strict.limit
    def boom() -> None:
        raise KeyError("x")

    with pytest.raises(KeyError):
        boom()
    with pytest.raises(KeyError):
        boom()
    with pytest.raises(BudgetExceeded):
        boom()
    with pytest.raises(ValueError, match="name="):
        gate.limit(functools.partial(print))


def test_limit_decorator_async() -> None:
    gate = BudgetGate(session_max_calls=1, ask_at=None)

    @gate.limit
    async def fetch(url: str) -> str:
        return url

    async def main() -> None:
        with gate.scope(session="s"):
            assert await fetch("x") == "x"
            with pytest.raises(BudgetExceeded):
                await fetch("y")

    asyncio.run(main())


# ----------------------------------------------------------- admit (tooljigi 0.3+)


@dataclass
class RunOutcome:
    ok: bool = True
    ran: bool = True


def test_check_has_no_side_effects() -> None:
    warned: list[str] = []
    gate = BudgetGate(session_max_calls=10, on_warning=lambda ctx, label, f: warned.append(label))
    for _ in range(8):
        gate.record_call("search", session="s1", user="u1")
    for _ in range(5):
        gate.check(Ctx())
    assert warned == ["session_max_calls"]  # from the 8th record, never from check
    assert gate.usage(session="s1")["calls"] == 8


def test_concurrent_calls_cannot_pass_a_limit_together() -> None:
    gate = BudgetGate(session_max_calls=10, ask_at=None)
    admitted: list[Any] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        for i in range(5):
            ctx = Ctx(args={"i": threading.get_ident(), "n": i})
            if gate.check(ctx) is None and gate.admit(ctx) is None:
                with lock:
                    admitted.append(ctx)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(admitted) == 10
    assert gate.usage(session="s1")["calls"] == 10
    for ctx in admitted:
        gate.record(ctx, RunOutcome())
    assert gate.usage(session="s1")["calls"] == 10  # admitted calls are not counted twice


def test_admit_denies_and_rolls_back() -> None:
    gate = BudgetGate(session_max_calls=1, user_max_cost=5, default_cost=3, ask_at=None)
    first = Ctx()
    assert gate.admit(first) is None
    assert gate.admit(Ctx()) == {"verdict": "deny", "reason": "budget_exceeded:session_max_calls (1/1)"}
    assert gate.usage(session="s1") == {"calls": 1, "cost": 3, "tokens": 0}
    other = Ctx(session="s2")
    assert gate.admit(other) == {"verdict": "deny", "reason": "budget_exceeded:user_max_cost (3/5)"}
    assert gate.usage(user="u1")["cost"] == 3


def test_admit_checks_tokens_and_repeats() -> None:
    gate = BudgetGate(session_max_tokens=10, repeat_limit=2, ask_at=None)
    same = {"q": "x"}
    assert gate.admit(Ctx(args=same)) is None
    assert gate.admit(Ctx(args=same)) is None
    assert gate.admit(Ctx(args=same)) == {"verdict": "deny", "reason": "repeated_call:search (2 identical calls)"}
    gate.add_usage(tokens=10, session="s1")
    assert gate.admit(Ctx(args={"q": "y"})) == {
        "verdict": "deny",
        "reason": "budget_exceeded:session_max_tokens (10/10)",
    }
    assert gate.admit(Ctx(phase="list")) is None


def test_record_releases_calls_that_did_not_run_or_failed() -> None:
    gate = BudgetGate(session_max_calls=5, count_failures=False)
    stopped, failed, done = Ctx(), Ctx(), Ctx()
    for ctx in (stopped, failed, done):
        assert gate.admit(ctx) is None
    assert gate.usage(session="s1")["calls"] == 3
    gate.record(stopped, RunOutcome(ok=False, ran=False))
    gate.record(failed, RunOutcome(ok=False))
    gate.record(done, RunOutcome())
    assert gate.usage(session="s1")["calls"] == 1
    counting = BudgetGate(session_max_calls=5)
    failing = Ctx()
    counting.admit(failing)
    counting.record(failing, RunOutcome(ok=False))
    assert counting.usage(session="s1")["calls"] == 1


def test_admit_warns_after_counting() -> None:
    warned: list[tuple[str, float]] = []
    gate = BudgetGate(session_max_calls=10, on_warning=lambda ctx, label, f: warned.append((label, f)))
    for i in range(10):
        ctx = Ctx(args={"i": i})
        if gate.check(ctx) is None or i >= 8:
            assert gate.admit(ctx) is None
    assert warned == [("session_max_calls", 0.8)]
    never_ask = BudgetGate(
        session_max_calls=2, warn_at=0.5, ask_at=None, on_warning=lambda c, label, f: warned.append((label, f))
    )
    never_ask.admit(Ctx())
    assert warned[-1] == ("session_max_calls", 0.5)


def test_scopes_of_two_gates_are_independent() -> None:
    a = BudgetGate(session_max_calls=1, ask_at=None)
    b = BudgetGate(session_max_calls=1, ask_at=None)

    @a.limit
    def fa() -> None:
        return None

    @b.limit
    def fb() -> None:
        return None

    with a.scope(session="x"), b.scope(session="y"):
        fa()
        fb()
    assert a.usage(session="x")["calls"] == 1 and a.usage(session="y")["calls"] == 0
    assert b.usage(session="y")["calls"] == 1
