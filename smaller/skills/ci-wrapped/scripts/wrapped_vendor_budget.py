
"""rest_allocation from ci-speedup request_estimate.py (public starslingdev/skills, see VENDORED.json)."""

REST_BUDGET_DEFAULT_DIVISOR = 2
REST_BUDGET_ACCEPTED_RESERVE = 1


def rest_allocation(remaining: int, *, accepted: bool) -> int:
    """Core requests the data pass may plan to spend out of `remaining`."""
    remaining = max(0, remaining)
    if accepted:
        return max(0, remaining - REST_BUDGET_ACCEPTED_RESERVE)
    return remaining // REST_BUDGET_DEFAULT_DIVISOR

