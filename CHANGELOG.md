# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). Before 1.0, minor versions may contain breaking changes.

## [Unreleased]

## [0.1.0] - 2026-12-14

### Added

- `BudgetGate`: call, cost and token limits per session and per user, per-tool costs and caps, role overrides.
- Loop detection: the same tool with the same arguments more than `repeat_limit` times in a session.
- Stages: warning from `warn_at` (80%), `ask` from `ask_at` (90%), deny above 100%.
- `add_usage()` for model tokens and cost, `usage()`, `reset()`.
- Standalone use without tooljigi: `check_call()`, `record_call()`, `scope()` and the `@limit` decorator.
- `UsageStore` protocol with a thread-safe in-memory default.

[Unreleased]: https://github.com/DavidLeeeee/tool-budget/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/DavidLeeeee/tool-budget/releases/tag/v0.1.0
