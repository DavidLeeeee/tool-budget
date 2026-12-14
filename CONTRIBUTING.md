# Contributing

```bash
uv sync
uv run coverage run -m pytest && uv run coverage report --fail-under=100
uv run ruff check src tests examples && uv run ruff format src tests examples
uv run mypy
```

- **No runtime dependencies.** The package imports only the standard library; CI fails otherwise.
- **Fail closed.** Every path that can fail must end in the safe answer (deny, or an error the caller sees).
- **Works alone.** tool-budget never imports tooljigi or another gate package. It connects to tooljigi only
  through the [Tool Call Decision Spec](https://github.com/DavidLeeeee/tooljigi/blob/main/spec/decision-spec.md).
- **Security fixes start with a failing test.**

New features: please open an issue first. Security issues: see [SECURITY.md](SECURITY.md).
