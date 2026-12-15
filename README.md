# tool-budget

**Budgets for AI agent tool calls.** Limit calls, cost and tokens per session and per user, catch loops (the same call again and again), and slow down before the limit: warn at 80%, ask a human at 90%, deny above 100%. Zero runtime dependencies.

[![PyPI](https://img.shields.io/pypi/v/tool-budget)](https://pypi.org/project/tool-budget/)
[![Python](https://img.shields.io/pypi/pyversions/tool-budget)](https://pypi.org/project/tool-budget/)
![Dependencies: 0](https://img.shields.io/badge/dependencies-0-brightgreen)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

```bash
pip install tool-budget
```

Part of the [tooljigi](https://github.com/DavidLeeeee/tooljigi) family; works on its own.

## Quick start

```python
from tool_budget import BudgetGate, BudgetExceeded

budget = BudgetGate(
    session_max_calls=50,
    session_max_cost=2.0,                 # in your currency
    repeat_limit=3,                       # 4th identical call in a session is denied
    tools={"web_search": {"cost": 0.01}, "send_email": {"session_max_calls": 5}},
)

@budget.limit                             # check before, count after
def web_search(query: str) -> str: ...

with budget.scope(session="chat-42", user="alice"):
    web_search("zero dependency python")  # raises BudgetExceeded / ApprovalRequired when over
```

Model usage comes from your LLM client, not from tools; report it so token and cost limits see it:

```python
budget.add_usage(tokens=1834, cost=0.004, session="chat-42", user="alice")
```

## Limits

| Setting | Meaning |
| --- | --- |
| `session_max_calls` / `user_max_calls` | tool calls per session / per user |
| `session_max_cost` / `user_max_cost` | sum of tool `cost` + `add_usage(cost=)` |
| `session_max_tokens` / `user_max_tokens` | sum of `add_usage(tokens=)` |
| `repeat_limit` | identical calls (same tool, same arguments) allowed per session |
| `tools.<name>.cost` / `default_cost` | cost of one call |
| `tools.<name>.session_max_calls` / `user_max_calls` | caps for one tool |
| `roles.<role>.<limit>` | replaces the default for callers holding that role (it may be lower, to restrict a role); if several of a caller's roles set the same limit, the highest wins; roles without an override do not count |
| `user_window` | seconds (e.g. `86400`): the `user_*` limits count per window (fixed windows on the UTC clock) instead of forever |
| `warn_at` (0.8) / `ask_at` (0.9, `None` = never ask) | the stages before 100% |
| `missing_ids` (`"deny"`) | a call without the id a limit needs: `"deny"` it, or `"shared"` (one bucket for every such call) |

Reasons: `budget_exceeded:<limit> (<used>/<limit>)` (deny), `budget_nearly_used:<limit> (<percent>%)` (`ask`), `repeated_call:<tool> (<n> identical calls)` (deny), `budget_no_session` / `budget_no_user` (deny: a session or user limit applies, but the call has no such id).

**A missing id is denied, not shared.** If a session limit or `repeat_limit` applies and the call has no session id, or a user limit applies and the caller has no id, the call is denied: one shared bucket would let any caller use up everyone's budget. `missing_ids = "shared"` restores the shared bucket for single-user tools. The session id must come from your server (with tooljigi: the LangGraph `thread_id`, or `session_from=` in an adapter); a client that can choose its session id can start new sessions, so pair session limits with `user_*` limits. Ids are escaped in counter keys, so no session, user or tool name can reach another counter. `repeat_limit` counts the same tool with the same arguments in any key order (also when tooljigi passes them as a read-only mapping); it must be at least 1.

## With tooljigi

```toml
# tooljigi.toml
[budget]
session_max_calls = 50
repeat_limit = 3

[budget.tools.web_search]
cost = 0.01

[budget.roles.admin]
session_max_calls = 200
```

```python
from tooljigi import Jigi
from tool_budget import BudgetGate

jigi = Jigi.from_file("tooljigi.toml", gates=[..., BudgetGate])
```

The gate never grants access by itself (it abstains or restricts). Its `ask` goes to your approver, for example [tool-approve](https://github.com/DavidLeeeee/tool-approve). Warnings go to the `tool_budget` logger and to `on_warning=` when a call is counted (`check` itself never has side effects).

## Notes

- With tooljigi 0.3+ (and with `@limit`), a call is counted right before it runs (`admit`): the counters are increased first and checked after, so calls running at the same moment cannot pass a limit together (with a store whose `add` is atomic, like the default one or Redis `INCRBYFLOAT`). With an older tooljigi, usage is counted after each call (`record`) and concurrent calls can pass a limit by a few.
- The default store lives in memory, per process. For several processes on one machine use `SQLiteStore("usage.sqlite")` (`store = "usage.sqlite"` in `[budget]`; standard library, atomic). For several machines use `RedisStore(redis.Redis(...))` (your own client; tool-budget does not depend on redis; optional `key_ttl`), or implement `UsageStore` (`get`, atomic `add`, `delete_prefix`, optionally `delete_idle`) on a database. Windows need nothing more from a store: each window is a new set of counters, and past ones are swept like idle sessions.
- Session counters (and repeat detection) are forgotten after `session_idle_ttl` seconds without a call (default 24 h, `None` keeps them): a long-running server does not grow without end. User totals are kept; reset them with `reset(user=...)`, for example from a nightly job.
- `count_failures=False` stops counting calls that raised.

OWASP Top 10 for Agentic Applications: **ASI08** (cascading failures: runaway loops) and **ASI02** (tool misuse: costly APIs).

## Stability

From 1.0.0 this package follows [Semantic Versioning](https://semver.org/). The public API is everything exported in `__all__`, plus the `[budget]` section and the `UsageStore` protocol. Breaking changes come only in a new major version; something to be removed first warns (`DeprecationWarning`) for at least one minor release. Security fixes go to the latest minor release, and for six months to the one before it (see [SECURITY.md](SECURITY.md)). Reason codes (the part of a reason before `:` or ` (`) are part of the API; the details after them are not.

## License

[Apache-2.0](LICENSE)
