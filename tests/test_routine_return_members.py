"""A function's returned columns are its RETURN members, and a star is expanded (#1481).

A function returning whole rows of a table, view or composite type returns that
type's columns: the structure of its result, stated as RETURN members in the
type's order -- never as OUT parameters, which describe its parameter interface.
``*`` and ``alias.*`` over a relation the index holds stand for each of its
columns, each its own derivation, so every source column connects to the return
member it becomes; over a relation the index cannot resolve, the star stays a gap.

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

from rey_lib.db.postgres_references import analyse_routine  # noqa: E402
from rey_lib.db.postgres_utils import _DerivationBinder, _relation_columns  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "routine_statements"
VIEW = {"oid": 1, "schema": "app", "name": "trade_vw", "object_type": "view",
        "definition_hash": "", "definition": "",
        "columns": [{"name": name, "ordinal": ordinal, "data_type": "text"}
                    for ordinal, name in enumerate(("trade_id", "book_id", "amount"), start=1)]}
ROUTINE: dict[str, Any] = {
    "schema": "app", "name": "f_trade_get", "object_type": "function", "signature": "bigint",
    "definition_hash": "h", "return_type_kind": "composite", "returns_set": True,
    "parameters": [{"member_name": "p_book", "ordinal": 1, "data_type": "bigint",
                    "member_mode": "IN", "has_default": False}],
    "returns": [{"member_name": name, "ordinal": ordinal, "data_type": "text"}
                for ordinal, name in enumerate(("trade_id", "book_id", "amount"), start=1)],
}


def _bound(fixture: str) -> tuple[Any, list[dict[str, Any]], int]:
    analysis = analyse_routine((FIXTURES / fixture).read_text(), "sql", None,
                               _relation_columns([VIEW]))
    scope = {("app", "trade_vw"): [{"schema": "app", "name": "trade_vw",
                                    "object_type": "view", "signature": ""}]}
    _members, observations, gaps = _DerivationBinder(scope, [VIEW]).bind(
        ROUTINE, analysis, "routine_definition", ROUTINE["parameters"])
    return analysis, observations, gaps


def test_an_aliased_star_is_each_column_of_its_relation() -> None:
    analysis, _observations, _gaps = _bound("row_returning_function.sql")
    returned = [one for one in analysis.derivations if one.output_kind == "return"]
    assert [(one.output_position, one.inputs[0].observed) for one in returned] == [
        (1, "v.trade_id"), (2, "v.book_id"), (3, "v.amount")]
    assert not any("columns not established" in gap for gap in analysis.derivation_gaps)


def test_each_source_column_connects_to_the_return_member_it_becomes() -> None:
    _analysis, observations, gaps = _bound("row_returning_function.sql")
    flows: dict[str, dict[str, str]] = {}
    for one in observations:
        if one["resolution"] == "exact" and one["reference_kind"] in (
                "derivation_input", "derivation_output"):
            flows.setdefault(one["from_member_name"], {})[one["reference_kind"]] = (
                f"{one['to_member_kind']}:{one['to_member_name']}")
    assert {(flow.get("derivation_input"), flow.get("derivation_output"))
            for flow in flows.values() if "derivation_output" in flow} == {
        ("column:trade_id", "return:trade_id"), ("column:book_id", "return:book_id"),
        ("column:amount", "return:amount")}
    # Never an OUT parameter: none of the outputs is a parameter.
    assert not any(one["to_member_kind"] == "parameter" and one["reference_kind"]
                   == "derivation_output" for one in observations)
    assert gaps == 0


def test_the_function_panel_shows_its_return_members_as_its_outputs() -> None:
    from tests.test_object_map_column_lineage import _map

    held, control = _map()
    lineage = control.object_map_column_lineage

    def read(catalog: str, provider: str, opened: list[tuple[str, str, str]],
             selected: int | None) -> dict[str, Any]:
        answer = lineage(catalog, provider, opened, selected)
        function = [
            {"id": "db:41", "schema": "risk", "name": "book_total", "object_type": "function",
             "column": "p_book", "data_type": "bigint", "ordinal": 1, "mode": "IN",
             "member_kind": "parameter"},
            {"id": "db:42", "schema": "risk", "name": "book_total", "object_type": "function",
             "column": "book_id", "data_type": "bigint", "ordinal": 1, "mode": "",
             "member_kind": "return"},
            {"id": "db:43", "schema": "risk", "name": "book_total", "object_type": "function",
             "column": "total", "data_type": "numeric", "ordinal": 2, "mode": "",
             "member_kind": "return"},
        ]
        return {**answer, "columns": answer["columns"] + [
            one for one in function if ("risk", "book_total", "function") in set(opened)]}

    control.object_map_column_lineage = read
    held.focus(table="books", opened=["db:4"])

    rows = sorted((n for n in held.projection()["nodes"] if n.get("parent") == "db:4"
                   and n["kind"] in ("group", "column")), key=lambda n: n["ordinal"])

    assert [(n["kind"], n["label"]) for n in rows] == [
        ("group", "Inputs"), ("column", "p_book"),
        ("group", "Outputs"), ("column", "book_id"), ("column", "total")]
    assert all(n.get("member_kind") == "return" for n in rows[-2:])


def test_a_star_over_a_relation_the_index_cannot_resolve_stays_a_gap() -> None:
    analysis, _observations, _gaps = _bound("unknown_star_function.sql")
    assert any("columns not established" in gap for gap in analysis.derivation_gaps)
