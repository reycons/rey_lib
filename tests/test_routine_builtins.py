"""A call to a function PostgreSQL supplies is ``builtin``, not unresolved (#1469, #1430).

Which functions PostgreSQL supplies is read from ``pg_catalog`` when the index is
built -- never a list kept in code; here it is handed in as that read would. A
built-in call has no node or edge; ``unresolved`` is left meaning an application
object the index could not bind. Every observation keeps its kind -- call, read,
write -- whether or not it resolved.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip(
    "pglast",
    reason="routine-body analysis needs the rey_lib[db_references] extra",
)

from rey_lib.db.postgres_references import analyse_routine  # noqa: E402
from rey_lib.db.postgres_utils import _statement_rows, _target  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "routine_statements"
#: As _builtin_functions would read them from this server's pg_catalog.
CATALOG = frozenset({"count", "max", "now"})


def test_a_function_pg_catalog_holds_is_builtin_written_bare_or_qualified() -> None:
    assert _target("count", {}, "call", CATALOG)["resolution"] == "builtin"
    assert _target("pg_catalog.count", {}, "call", CATALOG)["resolution"] == "builtin"


def test_anything_else_keeps_its_resolution() -> None:
    # An application function of the same name in its own schema is not built in.
    assert _target("app.count", {}, "call", CATALOG)["resolution"] == "unresolved"
    # Only calls: a relation named like a function is a relation.
    assert _target("count", {}, "read", CATALOG)["resolution"] == "unresolved"
    assert _target("app.f_missing", {}, "call", CATALOG)["resolution"] == "unresolved"
    known = {("app", "f_count"): [{"schema": "app", "name": "f_count",
                                   "object_type": "function", "signature": ""}]}
    assert _target("app.f_count", known, "call", CATALOG)["resolution"] == "exact"


def test_a_statement_states_builtin_and_unresolved_calls_apart_with_their_kind() -> None:
    analysis = analyse_routine((FIXTURES / "trace_procedure.sql").read_text(), "plpgsql")
    _members, observations = _statement_rows(
        {"definition_hash": "h", "parameters": []}, ("app", "p_trace", "procedure", ""),
        analysis, {}, CATALOG)
    calls = {(one["observed_target"], one["resolution"], one["reference_kind"],
              one["to_object_name"]) for one in observations
             if one["reference_kind"] == "call" and one["evidence"] == "routine_definition"}
    assert calls == {("count", "builtin", "call", ""),
                     ("app.p_fill", "unresolved", "call", "")}
    # An unresolved read keeps its kind as well.
    assert ("app.trade", "unresolved", "read") in {
        (one["observed_target"], one["resolution"], one["reference_kind"])
        for one in observations}
