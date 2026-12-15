"""BudgetGate: call, cost and token limits per session and user, with loop detection."""

from __future__ import annotations

import functools
import hashlib
import inspect
import itertools
import json
import logging
import math
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal, TypeVar, cast

from tool_budget.store import MemoryStore, SQLiteStore, UsageStore

logger = logging.getLogger("tool_budget")
F = TypeVar("F", bound=Callable[..., Any])

LIMITS = (
    "session_max_calls",
    "session_max_cost",
    "session_max_tokens",
    "user_max_calls",
    "user_max_cost",
    "user_max_tokens",
)
_INT_LIMITS = frozenset({"session_max_calls", "session_max_tokens", "user_max_calls", "user_max_tokens"})
_TOOL_KEYS = frozenset({"cost", "session_max_calls", "user_max_calls"})
_TOP_KEYS = frozenset(
    {
        *LIMITS,
        "repeat_limit",
        "warn_at",
        "ask_at",
        "default_cost",
        "count_failures",
        "tools",
        "roles",
        "store",
        "session_idle_ttl",
        "user_window",
        "missing_ids",
    }
)
_SWEEP_EVERY = 60.0
_SEP = "\x1f"
_ANON = "\x00anonymous"
WarningHook = Callable[[Any, str, float], object]
Increment = tuple[str, float]

# One module-level ContextVar for every BudgetGate (the Python docs advise against one per
# instance: a context keeps each alive). Each gate owns one key in the mapping it holds.
_SCOPES: ContextVar[Mapping[int, Any]] = ContextVar("tool_budget_scopes", default=MappingProxyType({}))
_KEYS = itertools.count()


class BudgetError(Exception):
    """Raised by :meth:`BudgetGate.limit` when a call may not run."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class BudgetExceeded(BudgetError):
    """A limit is used up, or the same call repeats too often."""


class ApprovalRequired(BudgetError):
    """Nearly at a limit: the call needs a human's approval (``ask``)."""


@dataclass(frozen=True, slots=True)
class ToolRule:
    """Per-tool settings: the cost of one call and optional per-tool call caps."""

    cost: float | None = None
    session_max_calls: int | None = None
    user_max_calls: int | None = None


@dataclass(frozen=True, slots=True)
class BudgetCheck:
    """Result of :meth:`BudgetGate.check_call`."""

    verdict: Literal["allow", "ask", "deny"]
    reason: str


@dataclass(frozen=True, slots=True)
class _Principal:
    id: str | None
    roles: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Ctx:
    tool: str
    args: Mapping[str, Any] | None
    principal: _Principal | None
    session: str | None
    phase: str = "call"


@dataclass(frozen=True, slots=True)
class _Outcome:
    ok: bool


def _number(where: str, value: object, *, integer: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{where} must be a number >= 0, got {value!r}")
    if integer and not float(value).is_integer():
        raise ValueError(f"{where} must be a whole number, got {value!r}")
    return value


def _optional(where: str, value: object, *, integer: bool = False) -> Any:
    return None if value is None else _number(where, value, integer=integer)


def _fraction(where: str, value: object) -> float:
    number = _number(where, value)
    if not 0 < number <= 1:
        raise ValueError(f"{where} must be between 0 (exclusive) and 1, got {value!r}")
    return number


def _check_keys(where: str, section: Mapping[str, Any], allowed: frozenset[str]) -> None:
    unknown = sorted(set(section) - allowed)
    if unknown:
        raise ValueError(f"{where}: unknown key(s) {unknown}; known: {sorted(allowed)}")


def _plain(value: Any, depth: int = 0) -> Any:
    """JSON containers for any mapping or sequence, so a read-only view hashes like a dict."""
    if depth > 50:
        return "<too deep>"
    if isinstance(value, Mapping):
        return {str(k): _plain(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v, depth + 1) for v in value]
    if isinstance(value, set | frozenset):
        return sorted((_plain(v, depth + 1) for v in value), key=repr)
    return value


def _args_digest(args: Mapping[str, Any] | None) -> str:
    """The same arguments in any key order, as a dict or a read-only mapping, give the same digest."""
    text = json.dumps(_plain(args or {}), sort_keys=True, separators=(",", ":"), default=repr)
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _id(value: str) -> str:
    """A session, user or tool name as one key part: ``%``, the separator, ``@`` and NUL are
    escaped, so no id can reach into another counter (``a<SEP>calls`` is not user ``a``)."""
    if not any(c in value for c in "%@\x00" + _SEP):
        return value
    return value.replace("%", "%25").replace(_SEP, "%1F").replace("@", "%40").replace("\x00", "%00")


def _key(*parts: str) -> str:
    return _SEP.join(parts)


def _fmt(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


class BudgetGate:
    """A gate that stops runaway agents.

    * **Limits** per session and per user: number of calls, cost, tokens.
    * **Per tool:** the cost of one call and optional call caps.
    * **Loops:** the same tool with the same arguments more than ``repeat_limit`` times in a session.
    * **Stages:** from ``warn_at`` of a limit a warning is logged, from ``ask_at`` the call needs
      approval (``ask``), above 100% it is denied.

    :meth:`check` only reads. With tooljigi 0.3+ a call is counted in :meth:`admit`, right before
    it runs, by adding first and then checking the new totals (rolled back if over a limit), so
    calls running at the same time cannot all slip under a limit. :meth:`record` then keeps or
    releases that count. With a combiner that has no ``admit`` step the call is counted in
    :meth:`record`, as before.

    A call with no session id is denied (``budget_no_session``) when a session limit or
    ``repeat_limit`` applies to it, and a caller with no user id is denied (``budget_no_user``)
    when a user limit applies: otherwise every such call would share one bucket, so one caller
    could use up everyone's budget. ``missing_ids="shared"`` restores the shared bucket.

    A role override replaces the default limit for callers holding that role (it may be lower,
    to restrict a role); when several of a caller's roles override the same limit, the highest
    wins. Roles without an override do not count. ``user_window`` (seconds, e.g. 86400) makes
    the ``user_*`` limits apply per window (fixed windows on the wall clock) instead of forever.
    """

    name = "budget"
    config_section = "budget"

    def __init__(
        self,
        *,
        session_max_calls: int | None = None,
        session_max_cost: float | None = None,
        session_max_tokens: int | None = None,
        user_max_calls: int | None = None,
        user_max_cost: float | None = None,
        user_max_tokens: int | None = None,
        repeat_limit: int | None = None,
        warn_at: float = 0.8,
        ask_at: float | None = 0.9,
        default_cost: float = 0.0,
        count_failures: bool = True,
        tools: Mapping[str, ToolRule | Mapping[str, Any]] | None = None,
        roles: Mapping[str, Mapping[str, Any]] | None = None,
        store: UsageStore | None = None,
        on_warning: WarningHook | None = None,
        session_idle_ttl: float | None = 86400.0,
        user_window: float | None = None,
        missing_ids: str = "deny",
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        given = locals()
        self._limits: dict[str, float | None] = {
            name: _optional(name, given[name], integer=name in _INT_LIMITS) for name in LIMITS
        }
        self._repeat_limit = None if repeat_limit is None else int(_number("repeat_limit", repeat_limit, integer=True))
        if self._repeat_limit == 0:
            raise ValueError("repeat_limit must be at least 1 (leave it out to allow any number of repeats)")
        self._warn_at = _fraction("warn_at", warn_at)
        self._ask_at = None if ask_at is None else _fraction("ask_at", ask_at)
        if self._ask_at is not None and self._ask_at < self._warn_at:
            raise ValueError("ask_at must not be lower than warn_at")
        self._default_cost = _number("default_cost", default_cost)
        self._count_failures = bool(count_failures)
        self._tools = {name: self._tool_rule(name, rule) for name, rule in (tools or {}).items()}
        self._roles = {role: self._role_limits(role, values) for role, values in (roles or {}).items()}
        self._store: UsageStore = store if store is not None else MemoryStore()
        if on_warning is not None and not callable(on_warning):
            raise TypeError("on_warning must be callable")
        self._on_warning = on_warning
        if session_idle_ttl is not None:
            _number("session_idle_ttl", session_idle_ttl)
        self._session_idle_ttl = session_idle_ttl
        if user_window is not None and _number("user_window", user_window) < 1:
            raise ValueError("user_window must be at least 1 second")
        self._user_window = user_window
        if missing_ids not in ("deny", "shared"):
            raise ValueError(f"missing_ids must be 'deny' or 'shared', got {missing_ids!r}")
        self._shared_missing = missing_ids == "shared"
        self._wall_clock = wall_clock
        self._clock = clock
        self._last_sweep = clock()
        self._sweep_lock = threading.Lock()
        self._key = next(_KEYS)
        self._admitted: dict[int, tuple[Increment, ...]] = {}
        self._admitted_lock = threading.Lock()

    @staticmethod
    def _tool_rule(name: str, rule: ToolRule | Mapping[str, Any]) -> ToolRule:
        if isinstance(rule, ToolRule):
            values: Mapping[str, Any] = {k: getattr(rule, k) for k in _TOOL_KEYS}
        elif isinstance(rule, Mapping):
            _check_keys(f"[budget.tools.{name}]", rule, _TOOL_KEYS)
            values = rule
        else:
            raise TypeError(f"tools[{name!r}] must be a table")
        where = f"budget.tools.{name}"
        return ToolRule(
            cost=_optional(f"{where}.cost", values.get("cost")),
            session_max_calls=_optional(f"{where}.session_max_calls", values.get("session_max_calls"), integer=True),
            user_max_calls=_optional(f"{where}.user_max_calls", values.get("user_max_calls"), integer=True),
        )

    @staticmethod
    def _role_limits(role: str, values: Mapping[str, Any]) -> dict[str, float]:
        if not isinstance(values, Mapping):
            raise TypeError(f"roles[{role!r}] must be a table")
        _check_keys(f"[budget.roles.{role}]", values, frozenset(LIMITS))
        return {k: _number(f"budget.roles.{role}.{k}", v, integer=k in _INT_LIMITS) for k, v in values.items()}

    @classmethod
    def from_config(cls, section: Mapping[str, Any], **kwargs: Any) -> BudgetGate:
        """Build from the ``[budget]`` section of tooljigi.toml (or any mapping)."""
        _check_keys("[budget]", section, _TOP_KEYS)
        options = dict(section)
        if isinstance(options.get("store"), str):
            options["store"] = SQLiteStore(options["store"])
        return cls(**options, **kwargs)

    # ------------------------------------------------------------------ helpers

    def _limits_for(self, roles: Iterable[str]) -> dict[str, float | None]:
        limits = dict(self._limits)
        overrides = [self._roles[r] for r in roles if r in self._roles]
        for name in LIMITS:
            values = [o[name] for o in overrides if name in o]
            if values:
                limits[name] = max(values)
        return limits

    @staticmethod
    def _who(ctx: Any) -> tuple[str, str, tuple[str, ...]]:
        session = getattr(ctx, "session", None)
        principal = getattr(ctx, "principal", None)
        user = getattr(principal, "id", None)
        roles = tuple(str(r) for r in (getattr(principal, "roles", None) or ()))
        return (
            _id(session) if isinstance(session, str) and session else _ANON,
            _id(user) if isinstance(user, str) and user else _ANON,
            roles,
        )

    def _user(self, user: str) -> tuple[str, str]:
        """Scope and id of a user's counters: with ``user_window``, a new bucket every window."""
        if self._user_window is None:
            return "u", user
        return "w", f"{int(self._wall_clock() // self._user_window)}@{user}"

    def _cost(self, tool: str) -> float:
        rule = self._tools.get(tool)
        return rule.cost if rule is not None and rule.cost is not None else self._default_cost

    def _warn(self, ctx: Any, label: str, fraction: float) -> None:
        logger.warning("tool_budget: %s at %d%% (tool %r)", label, round(fraction * 100), getattr(ctx, "tool", None))
        if self._on_warning is not None:
            try:
                self._on_warning(ctx, label, fraction)
            except Exception:
                logger.exception("tool_budget: on_warning failed")

    def _limit_checks(self, ctx: Any) -> tuple[str, str, list[tuple[str, str, float, float | None]]]:
        """(tool, session) and every limit as (label, counter key, what one call adds, limit)."""
        tool = str(getattr(ctx, "tool", ""))
        session, user, roles = self._who(ctx)
        scope, uid = self._user(user)
        limits = self._limits_for(roles)
        cost = self._cost(tool)
        checks: list[tuple[str, str, float, float | None]] = [
            ("session_max_calls", _key("s", session, "calls"), 1, limits["session_max_calls"]),
            ("session_max_cost", _key("s", session, "cost"), cost, limits["session_max_cost"]),
            ("session_max_tokens", _key("s", session, "tokens"), 0, limits["session_max_tokens"]),
            ("user_max_calls", _key(scope, uid, "calls"), 1, limits["user_max_calls"]),
            ("user_max_cost", _key(scope, uid, "cost"), cost, limits["user_max_cost"]),
            ("user_max_tokens", _key(scope, uid, "tokens"), 0, limits["user_max_tokens"]),
        ]
        rule = self._tools.get(tool)
        if rule is not None:
            name = _id(tool)
            checks.append((f"{tool}.session_max_calls", _key("s", session, "tool", name), 1, rule.session_max_calls))
            checks.append((f"{tool}.user_max_calls", _key(scope, uid, "tool", name), 1, rule.user_max_calls))
        return tool, session, checks

    def _missing(self, ctx: Any, checks: list[tuple[str, str, float, float | None]]) -> str | None:
        """``budget_no_session`` / ``budget_no_user`` if a limit applies to an id the call lacks."""
        if self._shared_missing:
            return None
        session, user, _ = self._who(ctx)
        limited = {label.rsplit(".", 1)[-1].split("_", 1)[0] for label, _, _, limit in checks if limit is not None}
        if session == _ANON and ("session" in limited or self._repeat_limit is not None):
            return "budget_no_session"
        if user == _ANON and "user" in limited:
            return "budget_no_user"
        return None

    def _increments(self, ctx: Any) -> tuple[Increment, ...]:
        """The counters one finished call adds to."""
        tool = str(getattr(ctx, "tool", ""))
        session, user, _ = self._who(ctx)
        scope, uid = self._user(user)
        name = _id(tool)
        cost = self._cost(tool)
        adds: list[Increment] = [(_key("s", session, "calls"), 1), (_key(scope, uid, "calls"), 1)]
        if cost:
            adds += [(_key("s", session, "cost"), cost), (_key(scope, uid, "cost"), cost)]
        adds += [
            (_key("s", session, "tool", name), 1),
            (_key(scope, uid, "tool", name), 1),
            (_key("r", session, name, _args_digest(getattr(ctx, "args", None))), 1),
        ]
        return tuple(adds)

    def _worst(
        self, checks: list[tuple[str, str, float, float | None]], value: Callable[[str], float]
    ) -> tuple[float, str]:
        worst, label = 0.0, ""
        for name, key, add, limit in checks:
            if limit:
                fraction = value(key) / limit if add else 0.0
                if fraction > worst:
                    worst, label = fraction, name
        return worst, label

    def sweep(self) -> int:
        """Forget the counters of sessions idle for ``session_idle_ttl`` seconds (done every minute
        while calls are counted). Needs a store with ``delete_idle`` (both built-in stores have it)."""
        delete_idle = getattr(self._store, "delete_idle", None)
        if not callable(delete_idle):
            return 0
        removed = 0
        if self._session_idle_ttl is not None:
            for scope in ("s", "r"):
                removed += int(delete_idle(scope + _SEP, self._session_idle_ttl))
        if self._user_window is not None:  # buckets of past windows are idle once their window ended
            removed += int(delete_idle("w" + _SEP, self._user_window))
        return removed

    def _maybe_sweep(self) -> None:
        now = self._clock()
        if now - self._last_sweep < _SWEEP_EVERY or not self._sweep_lock.acquire(blocking=False):
            return
        try:
            self._last_sweep = now
            self.sweep()
        except Exception:
            logger.exception("tool_budget: forgetting idle sessions failed")
        finally:
            self._sweep_lock.release()

    def _warn_if_near(self, ctx: Any) -> None:
        """Warn once usage (counted already) reaches ``warn_at`` but not yet the ``ask`` stage."""
        _, _, checks = self._limit_checks(ctx)
        worst, label = self._worst(checks, self._store.get)
        if worst >= self._warn_at and (self._ask_at is None or worst < self._ask_at) and worst <= 1:
            self._warn(ctx, label, worst)

    # --------------------------------------------------------------- gate API

    def check(self, ctx: Any) -> dict[str, str] | None:
        """Gate contract: ``None`` (within budget), ``ask`` (nearly used) or ``deny``. Only reads."""
        if getattr(ctx, "phase", "call") != "call":
            return None
        tool, session, checks = self._limit_checks(ctx)
        missing = self._missing(ctx, checks)
        if missing is not None:
            return {"verdict": "deny", "reason": missing}
        get = self._store.get
        worst, worst_label = 0.0, ""
        for label, key, add, limit in checks:
            if limit is None:
                continue
            used = get(key)
            after = used + add
            if after > limit or (add == 0 and used >= limit):
                return {"verdict": "deny", "reason": f"budget_exceeded:{label} ({_fmt(used)}/{_fmt(limit)})"}
            fraction = after / limit if limit else 1.0
            if fraction > worst:
                worst, worst_label = fraction, label

        if self._repeat_limit is not None:
            seen = get(_key("r", session, _id(tool), _args_digest(getattr(ctx, "args", None))))
            if seen >= self._repeat_limit:
                return {"verdict": "deny", "reason": f"repeated_call:{tool} ({_fmt(seen)} identical calls)"}

        if self._ask_at is not None and worst >= self._ask_at:
            return {"verdict": "ask", "reason": f"budget_nearly_used:{worst_label} ({round(worst * 100)}%)"}
        return None

    def admit(self, ctx: Any) -> dict[str, str] | None:
        """Gate contract (tooljigi 0.3+): count the call right before it runs, atomically.

        Every counter is increased first and the new totals are checked afterwards; if one is
        over its limit the increases are taken back and the call is denied. With an atomic
        ``UsageStore.add`` (the default store, Redis ``INCRBYFLOAT``, ...) calls running at the
        same time can never push usage past a limit together.
        """
        if getattr(ctx, "phase", "call") != "call":
            return None
        tool, _, checks = self._limit_checks(ctx)
        missing = self._missing(ctx, checks)
        if missing is not None:
            return {"verdict": "deny", "reason": missing}
        increments = self._increments(ctx)
        totals: dict[str, float] = {}
        done: list[Increment] = []
        for key, amount in increments:
            totals[key] = self._store.add(key, amount)
            done.append((key, amount))

        def total(key: str) -> float:
            return totals[key] if key in totals else self._store.get(key)

        problem: str | None = None
        for label, key, add, limit in checks:
            if limit is None:
                continue
            value = total(key)
            if (add and value > limit) or (not add and value >= limit):
                problem = f"budget_exceeded:{label} ({_fmt(value - add)}/{_fmt(limit)})"
                break
        if problem is None and self._repeat_limit is not None:
            seen = totals[increments[-1][0]]
            if seen > self._repeat_limit:
                problem = f"repeated_call:{tool} ({_fmt(seen - 1)} identical calls)"
        if problem is not None:
            for key, amount in done:
                self._store.add(key, -amount)
            return {"verdict": "deny", "reason": problem}
        with self._admitted_lock:
            self._admitted[id(ctx)] = increments
        self._maybe_sweep()
        worst, label = self._worst(checks, total)
        if worst >= self._warn_at and (self._ask_at is None or worst < self._ask_at):
            self._warn(ctx, label, worst)
        return None

    def record(self, ctx: Any, outcome: Any) -> None:
        """Gate contract: keep the count of a finished call (or release it if the call did not run)."""
        if getattr(ctx, "phase", "call") != "call":
            return
        with self._admitted_lock:
            admitted = self._admitted.pop(id(ctx), None)
        ok = getattr(outcome, "ok", True)
        if admitted is not None:
            if getattr(outcome, "ran", True) is False or (not self._count_failures and not ok):
                for key, amount in admitted:
                    self._store.add(key, -amount)
            return
        if not self._count_failures and not ok:
            return
        for key, amount in self._increments(ctx):
            self._store.add(key, amount)
        self._maybe_sweep()
        self._warn_if_near(ctx)

    # ------------------------------------------------------------- usage API

    def add_usage(
        self, *, tokens: int = 0, cost: float = 0.0, session: str | None = None, user: str | None = None
    ) -> None:
        """Count model usage (tokens, money) that did not come from a tool call."""
        tokens = int(_number("tokens", tokens, integer=True))
        cost = _number("cost", cost)
        for scope, ident in (("s", _id(session) if session else _ANON), self._user(_id(user) if user else _ANON)):
            if tokens:
                self._store.add(_key(scope, ident, "tokens"), tokens)
            if cost:
                self._store.add(_key(scope, ident, "cost"), cost)

    def usage(self, *, session: str | None = None, user: str | None = None) -> dict[str, float]:
        """Current counters for one session or one user."""
        if (session is None) == (user is None):
            raise ValueError("pass exactly one of session= or user=")
        scope, ident = ("s", _id(session)) if session is not None else self._user(_id(str(user)))
        return {name: self._store.get(_key(scope, ident, name)) for name in ("calls", "cost", "tokens")}

    def reset(self, *, session: str | None = None, user: str | None = None) -> None:
        """Forget the usage of one session and/or one user."""
        if session is not None:
            self._store.delete_prefix(_key("s", _id(session)) + _SEP)
            self._store.delete_prefix(_key("r", _id(session)) + _SEP)
        if user is not None:
            self._store.delete_prefix(_key("u", _id(user)) + _SEP)
            if self._user_window is not None:
                self._store.delete_prefix(_key(*self._user(_id(user))) + _SEP)

    # -------------------------------------------------------- standalone API

    def _ctx(
        self, tool: str, args: Mapping[str, Any] | None, session: str | None, user: str | None, roles: Iterable[str]
    ) -> _Ctx:
        return _Ctx(tool, args, _Principal(user, tuple(roles)), session)

    def check_call(
        self,
        tool: str,
        args: Mapping[str, Any] | None = None,
        *,
        session: str | None = None,
        user: str | None = None,
        roles: Iterable[str] = (),
    ) -> BudgetCheck:
        """Check one call without tooljigi."""
        result = self.check(self._ctx(tool, args, session, user, roles))
        if result is None:
            return BudgetCheck("allow", "within_budget")
        return BudgetCheck(cast(Literal["ask", "deny"], result["verdict"]), result["reason"])

    def record_call(
        self,
        tool: str,
        args: Mapping[str, Any] | None = None,
        *,
        session: str | None = None,
        user: str | None = None,
        ok: bool = True,
    ) -> None:
        """Count one call without tooljigi."""
        self.record(self._ctx(tool, args, session, user, ()), _Outcome(ok))

    @contextmanager
    def scope(
        self, *, session: str | None = None, user: str | None = None, roles: Iterable[str] = ()
    ) -> Iterator[None]:
        """Who is calling, for functions decorated with :meth:`limit`."""
        token = _SCOPES.set(
            MappingProxyType({**_SCOPES.get(), self._key: _Ctx("", None, _Principal(user, tuple(roles)), session)})
        )
        try:
            yield
        finally:
            _SCOPES.reset(token)

    def limit(self, func: F | None = None, /, *, name: str | None = None) -> Any:
        """Decorator: check the budget before the call and count it after.

        Raises :class:`BudgetExceeded` or :class:`ApprovalRequired` instead of running.
        """
        if func is None:
            return lambda f: self._wrap(f, name)
        return self._wrap(func, name)

    def _before(self, tool: str, signature: inspect.Signature, args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Ctx:
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        values = {k: v for k, v in bound.arguments.items() if k not in ("self", "cls")}
        scope: _Ctx | None = _SCOPES.get().get(self._key)
        principal = scope.principal if scope is not None else None
        ctx = _Ctx(tool, values, principal, scope.session if scope is not None else None)
        result = self.check(ctx) or self.admit(ctx)
        if result is not None:
            error = ApprovalRequired if result["verdict"] == "ask" else BudgetExceeded
            raise error(result["reason"])
        return ctx

    def _wrap(self, func: F, name: str | None) -> F:
        tool = name if name is not None else getattr(func, "__name__", None)
        if not isinstance(tool, str) or not tool:
            raise ValueError("cannot tell the tool name; pass name=")
        signature = inspect.signature(func)

        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                ctx = self._before(tool, signature, args, kwargs)
                ok = False
                try:
                    result = await func(*args, **kwargs)
                    ok = True
                    return result
                finally:
                    self.record(ctx, _Outcome(ok))

            return cast(F, async_wrapper)

        @functools.wraps(func)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            ctx = self._before(tool, signature, args, kwargs)
            ok = False
            try:
                result = func(*args, **kwargs)
                ok = True
                return result
            finally:
                self.record(ctx, _Outcome(ok))

        return cast(F, sync_wrapper)
