# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). Before 1.0, minor versions may contain breaking changes.

## [Unreleased]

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

[Unreleased]: https://github.com/DavidLeeeee/tool-budget/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/DavidLeeeee/tool-budget/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/DavidLeeeee/tool-budget/releases/tag/v0.1.0
