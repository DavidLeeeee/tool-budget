"""tool-budget: call, cost and token limits for AI agent tools, with loop detection. Zero dependencies."""

from tool_budget._version import __version__
from tool_budget.budget import (
    LIMITS,
    ApprovalRequired,
    BudgetCheck,
    BudgetError,
    BudgetExceeded,
    BudgetGate,
    ToolRule,
)
from tool_budget.store import MemoryStore, RedisStore, SQLiteStore, UsageStore

__all__ = [
    "LIMITS",
    "ApprovalRequired",
    "BudgetCheck",
    "BudgetError",
    "BudgetExceeded",
    "BudgetGate",
    "MemoryStore",
    "RedisStore",
    "SQLiteStore",
    "ToolRule",
    "UsageStore",
    "__version__",
]
