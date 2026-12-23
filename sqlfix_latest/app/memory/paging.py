"""Read every row of a query. Supabase returns at most 1,000 rows per request and says nothing about the rest."""
from __future__ import annotations

from typing import Any, Callable


def all_rows(build: Callable[[], Any], size: int = 1000) -> list[dict]:
    """``build`` returns a fresh query with a fixed order (normally by id). Blocking: use ``offload`` in async code."""
    rows: list[dict] = []
    while True:
        page = build().range(len(rows), len(rows) + size - 1).execute().data or []
        rows += page
        if len(page) < size:
            return rows
