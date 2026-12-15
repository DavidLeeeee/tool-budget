# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). Before 1.0, minor versions may contain breaking changes.

## [Unreleased]

## [1.0.0] - 2026-12-15

### Security

- Calls without a session id (or callers without a user id) shared one anonymous bucket. Behind an
  adapter that sets no session that bucket was the whole server: one caller could use up everyone's
  session budget, and one caller's calls counted as repeats of another's. Such calls are now denied
  when a limit needs the missing id (`budget_no_session`, `budget_no_user`); `missing_ids = "shared"`
  restores the bucket.
- Through tooljigi 0.3 the repeat check hashed arguments with `repr` (tooljigi passed a read-only
  mapping JSON could not encode), so the same call with its keys in another order slipped past
  `repeat_limit`. Arguments are now turned into plain JSON first (tooljigi 1.0 also passes a dict).
- A session, user or tool id containing the key separator could reach another counter
  (`reset(session="victim\x1fcalls")` also cleared session `victim`). Ids are now escaped.

### Added

- `SQLiteStore` (standard library): counters shared by every process on one machine, with an atomic
  upsert; `store = "usage.sqlite"` in `[budget]`. Tested with 4 processes making 120 calls against a
  limit of 50: exactly 50 ran.
- `session_idle_ttl` (default 24 h) and `BudgetGate.sweep()`: counters of sessions without calls for
  that long are forgotten, checked at most once a minute.
- `user_window` (seconds): `user_*` limits per day, hour, ... (fixed windows), on the existing store
  protocol; past windows are swept.
- `RedisStore(client)`: counters shared by several machines (`INCRBYFLOAT`; bring your own redis
  client, optional `key_ttl`).

### Changed

- `repeat_limit = 0` (which denied every call) is refused; leave it out for no limit.
- Docs: a role override replaces the default (it may be lower); the highest of a caller's overrides
  wins. The README said "most generous", which read as if a lower override could not apply.

### Fixed

- Session and repeat-detection counters were never removed, so a long-running server kept growing.

### Stability

From 1.0.0 this package follows Semantic Versioning; see "Stability" in the README. SECURITY.md: the previous minor release also gets security fixes for six months; deprecation and Python support rules are written down. Reason codes are part of the API.

## [0.2.0] - 2026-12-15

### Added

- `BudgetGate.admit(ctx)` (tooljigi 0.3+): the call is counted right before it runs by adding first and
  checking the new totals, rolling back if a limit is passed. Calls running at the same time can no
  longer pass a limit together. `record` keeps the count, or releases it if the call did not run (or
  failed, with `count_failures = false`). The `@limit` decorator uses the same path.

### Changed

- `check` only reads (the spec requires it): the `warn_at` warning and `on_warning` now fire when a call
  is counted (`admit`, or `record` with combiners that have no `admit`), not on every check.
- Scopes of `@limit` use one module-level ContextVar instead of one per gate.

## [0.1.0] - 2026-12-14

### Added

- `BudgetGate`: call, cost and token limits per session and per user, per-tool costs and caps, role overrides.
- Loop detection: the same tool with the same arguments more than `repeat_limit` times in a session.
- Stages: warning from `warn_at` (80%), `ask` from `ask_at` (90%), deny above 100%.
- `add_usage()` for model tokens and cost, `usage()`, `reset()`.
- Standalone use without tooljigi: `check_call()`, `record_call()`, `scope()` and the `@limit` decorator.
- `UsageStore` protocol with a thread-safe in-memory default.

[Unreleased]: https://github.com/DavidLeeeee/tool-budget/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/DavidLeeeee/tool-budget/compare/v0.2.0...v1.0.0
[0.2.0]: https://github.com/DavidLeeeee/tool-budget/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/DavidLeeeee/tool-budget/releases/tag/v0.1.0
