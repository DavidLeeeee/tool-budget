"""Stages before a limit, and a loop that gets stopped."""

from tool_budget import ApprovalRequired, BudgetExceeded, BudgetGate

budget = BudgetGate(session_max_calls=10, repeat_limit=3)


@budget.limit
def search(query: str) -> str:
    return f"results for {query}"


with budget.scope(session="chat-1", user="alice"):
    for i in range(12):
        query = "same question" if i < 5 else f"question {i}"
        try:
            search(query)
            print(f"call {i + 1:2}: ok")
        except ApprovalRequired as exc:
            print(f"call {i + 1:2}: needs approval ({exc.reason})")
        except BudgetExceeded as exc:
            print(f"call {i + 1:2}: denied ({exc.reason})")

print(budget.usage(session="chat-1"))
