"""Venture dispatcher: picks tasks from the local Markdown board and runs them through Claude Code.

Deterministic by design: board polling, git, limits and logs are plain code,
so polling never spends model quota.
"""

__version__ = "0.1.0"
