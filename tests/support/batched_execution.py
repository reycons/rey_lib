"""What a bulk insert reaches in a stand-in adapter, now that it executes through run (#1688).

DatabaseTable.bulk_insert asks the adapter to build the provider's bulk statement --
the statement, its parameter rows and a batch size -- and executes it through
DatabaseQuery.run. A stand-in that records rows answers the build with
``built_rows`` and the execution with ``executes_batches``.
"""

from __future__ import annotations

from typing import Any


def built_rows(rows: Any) -> tuple[str, list[Any], int]:
    """A stand-in provider's bulk statement: its rows, travelling as one batch."""
    rows = list(rows)
    return "built bulk statement", rows, max(1, len(rows))


def executes_batches(self: Any, _conn: Any, _statement: Any, *, params: Any, limit: Any,
                     result_mode: str, commit: bool, offset: Any, order_by: Any,
                     filters: Any, read_only: bool, inserted_key: bool,
                     batch_size: Any) -> list:
    """DatabaseQuery.run's dispatch for a batch: executed, nothing collected."""
    return []
