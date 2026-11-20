"""Tables a routine creates are in the index like any table (#1469, #1430).

A create statement is a workflow from the objects its query reads to the table it
creates. A created table the database model already holds is that table,
replaced; one it does not hold is one ``temp`` object, whichever routines create
it, so the creating routine and every routine using it bind to the same object.
Its columns are the create statement's; columns it does not state are the one
member ``all_columns``.

The definitions are fixture files: the subject is what the parser reads, and the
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

from rey_lib.db.postgres_references import (  # noqa: E402
    ALL_COLUMNS, CreatedTable, RoutineAnalysis, analyse_routine,
)
from rey_lib.db.postgres_utils import (  # noqa: E402
    _created_tables, _DerivationBinder, _statement_rows, _target,
)

FIXTURES = Path(__file__).parent / "fixtures" / "routine_statements"
STAGE = analyse_routine((FIXTURES / "stage_procedure.sql").read_text(), "plpgsql")
SETTLE = analyse_routine((FIXTURES / "settle_staged_procedure.sql").read_text(), "plpgsql")


def _table(name: str, *columns: str) -> dict[str, Any]:
    """A relation of the database model, as the catalog reads it."""
    return {"oid": 1, "schema": "app", "name": name, "object_type": "table",
            "definition_hash": "", "definition": "",
            "columns": [{"name": column, "ordinal": ordinal, "data_type": "text"}
                        for ordinal, column in enumerate(columns, start=1)]}


def _model() -> list[dict[str, Any]]:
    """The model the fixtures run against, with the tables the routines create."""
    relations = [
        _table("trade", "trade_id", "quantity", "price", "batch_id"),
        _table("late_trade", "trade_id", "amount"),
        _table("trade_copy", "trade_id"),
        _table("settled", "trade_id", "amount"),
    ]
    relations.extend(_created_tables(relations, [STAGE, SETTLE], None))
    return relations


def _scope(relations: list[dict[str, Any]]) -> dict[tuple[str, str], list[dict[str, str]]]:
    """The snapshot's objects by (schema, name), as the extractor builds it."""
    in_scope: dict[tuple[str, str], list[dict[str, str]]] = {}
    for one in relations:
        in_scope.setdefault((one["schema"], one["name"]), []).append(
            {"schema": one["schema"], "name": one["name"],
             "object_type": one["object_type"], "signature": ""})
    return in_scope


def test_a_routine_states_the_tables_it_creates_and_their_columns() -> None:
    assert STAGE.created == [
        CreatedTable("pg_temp.staged", ("trade_id", "amount")),
        CreatedTable("app.trade_copy", (ALL_COLUMNS,)),
        CreatedTable("pg_temp.pending", (ALL_COLUMNS, "note")),
    ]


def test_the_creating_statement_creates_and_reads_its_sources_not_its_destination() -> None:
    statements = {one.path: one for one in STAGE.statements}
    assert (statements["1"].operation, statements["1"].creates, statements["1"].reads) == (
        "create_table_as", {"pg_temp.staged"}, {"app.trade"})
    assert statements["2"].writes == {"staged"}
    assert statements["4"].creates == {"pg_temp.pending"}
    assert "pg_temp.staged" not in STAGE.reads


def test_a_select_into_creates_its_destination() -> None:
    analysis = analyse_routine(
        (FIXTURES / "select_into_function.sql").read_text(), "sql")
    assert analysis.created == [CreatedTable("app.trade_copy", ("trade_id",))]
    assert analysis.reads == {"app.trade"}


def test_a_table_not_in_the_model_is_one_temp_object() -> None:
    created = [one for one in _model() if one["object_type"] == "temp"]
    # One object per table; app.trade_copy is in the model, so it is that table.
    assert [(one["schema"], one["name"], [c["name"] for c in one["columns"]])
            for one in created] == [
        ("pg_temp", "pending", [ALL_COLUMNS, "note"]),
        ("pg_temp", "staged", ["trade_id", "amount"]),
    ]


def test_every_routine_using_a_temp_table_binds_to_it() -> None:
    in_scope = _scope(_model())
    staged = {"schema": "pg_temp", "name": "staged", "object_type": "temp",
              "signature": "", "resolution": "exact"}
    assert _target("staged", in_scope, "read") == staged
    assert _target("staged", in_scope, "write") == staged
    # Functions are never looked up among temporary tables.
    assert _target("staged", in_scope, "call")["resolution"] == "unresolved"
    origin = ("app", "p_settle_staged", "procedure", "")
    _members, observations = _statement_rows({"definition_hash": "h"}, origin, SETTLE, in_scope)
    read = next(one for one in observations if one["observed_target"] == "staged")
    assert (read["reference_kind"], read["resolution"], read["to_schema_name"],
            read["to_object_type"]) == ("read", "exact", "pg_temp", "temp")


def test_the_creating_statement_is_the_workflow_output_to_its_table() -> None:
    in_scope = _scope(_model())
    origin = ("app", "p_stage", "procedure", "bigint")
    _members, observations = _statement_rows({"definition_hash": "h"}, origin, STAGE, in_scope)
    outputs = {(one["from_member_name"], one["to_schema_name"], one["to_object_name"],
                one["to_object_type"]) for one in observations
               if one["reference_kind"] == "derivation_output"}
    assert outputs == {("1", "pg_temp", "staged", "temp"), ("3", "app", "trade_copy", "table"),
                       ("4", "pg_temp", "pending", "temp")}


def test_creating_a_table_is_its_create_operation(  # #1477
) -> None:
    statements = {one.path: one for one in STAGE.statements}
    assert ("pg_temp.staged", "create") in statements["1"].operations
    assert ("app.trade_copy", "create") in STAGE.operations
    in_scope = _scope(_model())
    _members, observations = _statement_rows(
        {"definition_hash": "h"}, ("app", "p_stage", "procedure", "bigint"), STAGE, in_scope)
    creating = {(one["from_member_name"], one["to_object_name"], one["operation"])
                for one in observations if one["reference_kind"] == "derivation_output"}
    assert creating == {("1", "staged", "create"), ("3", "trade_copy", "create"),
                        ("4", "pending", "create")}


def test_the_created_columns_are_derived_from_what_the_query_reads() -> None:
    relations = _model()
    binder = _DerivationBinder(_scope(relations), relations)
    owner = {"schema": "app", "name": "p_stage", "object_type": "procedure",
             "signature": "bigint", "definition_hash": "h"}
    _members, observations, _gaps = binder.bind(owner, STAGE, "routine_definition")
    amount = {(one["from_member_name"], one["to_member_name"]) for one in observations
              if one["reference_kind"] == "derivation_output"
              and one["to_object_name"] == "staged" and one["resolution"] == "exact"}
    keys = {key for key, column in amount if column == "amount"}
    assert len(keys) == 2  # the create statement's and the INSERT's
    inputs = {(one["to_object_name"], one["to_member_name"]) for one in observations
              if one["reference_kind"] == "derivation_input"
              and one["from_member_name"] in keys and one["resolution"] == "exact"}
    assert inputs == {("trade", "quantity"), ("trade", "price"), ("late_trade", "amount")}


def test_a_permanent_table_out_of_a_one_schema_scan_is_not_made_temp() -> None:
    other = RoutineAnalysis(status="complete",
                            created=[CreatedTable("other.kept", ("a",)),
                                     CreatedTable("pg_temp.work", ("a",))])
    assert [(one["schema"], one["name"]) for one in _created_tables([], [other], "app")] == [
        ("pg_temp", "work")]
