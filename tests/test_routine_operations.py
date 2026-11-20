"""Each reference keeps the operation it performs on its target (#1469, #1430).

A read is a ``select`` or a ``lock``; a write an ``insert``, ``update``,
``delete``, ``truncate``, ``merge`` or ``drop``. Every operation is kept where it
is written: one statement may perform several on the same object (ON CONFLICT
DO UPDATE inserts and updates; a locking SELECT selects and locks), a
data-modifying WITH performs its own, and a routine's reference keeps every
operation its body performs on that object.

The definition is a fixture file: the subject is what the parser reads, and the
parser needs no connection.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip(
    "pglast",
    reason="routine-body analysis needs the rey_lib[db_references] extra",
)

from rey_lib.db.postgres_references import analyse_routine  # noqa: E402
from rey_lib.db.postgres_utils import _observation, _statement_rows  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "routine_statements"
OPERATE = analyse_routine((FIXTURES / "operations_procedure.sql").read_text(), "plpgsql")
STATEMENTS = {one.path: one for one in OPERATE.statements}


def _scope(*names: str) -> dict[tuple[str, str], list[dict[str, str]]]:
    """The snapshot's tables by (schema, name)."""
    return {("app", name): [{"schema": "app", "name": name, "object_type": "table",
                             "signature": ""}] for name in names}


def test_a_locking_select_selects_and_locks_only_what_it_locks() -> None:
    assert STATEMENTS["1"].operations == {
        ("app.account", "select"), ("app.account", "lock"), ("app.ledger", "select")}
    assert STATEMENTS["1"].reads == {"app.account", "app.ledger"}


def test_a_data_modifying_with_states_its_own_operation() -> None:
    assert (STATEMENTS["2"].operation, STATEMENTS["2"].operations) == (
        "select", {("app.account", "insert")})
    assert STATEMENTS["2"].writes == {"app.account"}


def test_on_conflict_do_update_inserts_and_updates() -> None:
    assert STATEMENTS["3"].operations == {("app.balance", "insert"), ("app.balance", "update")}
    assert STATEMENTS["4"].operations == {("app.audit", "insert")}


def test_lock_truncate_merge_delete_and_drop() -> None:
    assert STATEMENTS["5"].operations == {("app.ledger", "lock")}
    assert STATEMENTS["5"].reads == {"app.ledger"}
    assert STATEMENTS["6"].operations == {("app.scratch", "truncate")}
    assert STATEMENTS["7"].operations == {("app.balance", "merge"), ("app.ledger", "select")}
    assert STATEMENTS["8"].operations == {("app.ledger", "delete")}
    assert STATEMENTS["9"].operations == {("app.scratch", "drop")}
    assert (STATEMENTS["10"].operations, STATEMENTS["10"].writes) == (
        {("work_area", "drop")}, {"work_area"})


def test_a_relation_both_read_and_written_keeps_its_read() -> None:
    # Read in statements 1 and 7, locked in 1 and 5, deleted in 8.
    assert "app.ledger" in OPERATE.reads
    assert "app.ledger" in OPERATE.writes
    assert {op for name, op in OPERATE.operations if name == "app.ledger"} == {
        "select", "lock", "delete"}


def test_each_statement_observation_states_its_operation() -> None:
    _members, observations = _statement_rows(
        {"definition_hash": "h"}, ("app", "p_operate", "procedure", "bigint"), OPERATE,
        _scope("account", "ledger", "balance", "audit", "scratch"))
    stated = {(one["from_member_name"], one["reference_kind"], one["to_object_name"],
               one["operation"]) for one in observations if one["from_member_name"] in ("1", "3")}
    assert stated == {
        ("1", "read", "account", "select"), ("1", "read", "account", "lock"),
        ("1", "read", "ledger", "select"),
        ("3", "write", "balance", "insert"), ("3", "write", "balance", "update"),
    }


def test_an_observation_that_is_not_an_operation_states_none() -> None:
    row: dict[str, Any] = _observation(("app", "p", "procedure", ""), None, "call", "h",
                                       fact_source="parsed", evidence="analysis_gap",
                                       observed_target="dynamic")
    assert row["operation"] == ""
