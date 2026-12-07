"""A value is traced through a routine's variables in its order and control flow
(#1469, #1430).

A declared variable is a member of its routine; a parameter keeps its parameter
member. A statement that assigns one -- :=, INTO, GET DIAGNOSTICS, a FOR loop, a
CALL's OUT / INOUT argument -- is ``derivation_output`` to it; a statement that
uses one is ``derivation_input`` from it, once per assignment that can REACH that
use, its ``statement_ordinal`` that assignment (0: the initial value). A later
assignment never reaches an earlier use; branches and loops may give several.

The definitions are fixture files: the subject is what the parser reads, and the
parser needs no connection.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip(
    "pglast",
    reason="routine-body analysis needs the rey_lib[db_references] extra",
)

from rey_lib.db.postgres_references import Variable, analyse_routine  # noqa: E402
from rey_lib.db.postgres_utils import _statement_rows  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "routine_statements"
TRACE_TEXT = (FIXTURES / "trace_procedure.sql").read_text()


def _fill_gives_back(written: str) -> dict[int, str]:
    """app.p_fill(IN n integer, INOUT total numeric)."""
    return {2: "INOUT"} if written == "app.p_fill" else {}


TRACE = analyse_routine(TRACE_TEXT, "plpgsql", _fill_gives_back)
PATHS = analyse_routine((FIXTURES / "paths_procedure.sql").read_text(), "plpgsql")


def _by_path(analysis) -> dict:
    return {one.path: one for one in analysis.statements}


def _ordinal(analysis, path: str) -> int:
    return _by_path(analysis)[path].ordinal


def test_a_declared_variable_is_stated_with_its_type_line_and_default() -> None:
    lines = TRACE_TEXT.splitlines()
    line = next(number for number, text in enumerate(lines, start=1) if "v_count integer" in text)
    assert TRACE.declared == [
        Variable("v_count", 1, "int4", line, "0"),
        Variable("v_rec", 2, "record", line + 1, ""),
        Variable("v_rows", 3, "int4", line + 2, ""),
    ]


def test_every_kind_of_assignment_is_stated() -> None:
    statements = _by_path(TRACE)
    assert statements["1"].assigns == {"v_count"}            # SELECT ... INTO
    assert statements["2.then.1"].assigns == {"v_count"}     # :=
    assert statements["3"].assigns == {"v_rec"}              # FOR ... IN query
    assert statements["4"].assigns == {"v_rows"}             # GET DIAGNOSTICS
    assert statements["5"].assigns == {"o_total"}            # CALL's INOUT argument
    assert statements["2"].assigns == set()


def test_a_use_is_reached_only_by_the_assignments_that_can_reach_it() -> None:
    statements = _by_path(TRACE)
    at = lambda path: _ordinal(TRACE, path)  # noqa: E731
    assert statements["1"].uses == {"p_id": {0}}
    # Before the IF reassigns it, only the SELECT's value.
    assert statements["2"].uses == {"v_count": {at("1")}}
    assert statements["2.else.1"].uses == {"v_count": {at("1")}}
    # Either branch; the FOR's query is evaluated once, before its body reassigns.
    assert statements["3"].uses == {"v_count": {at("2.then.1"), at("2.else.1")}}
    # In the body: either branch, or the body's own previous pass.
    assert statements["3.loop.1"].uses == {
        "v_count": {at("2.then.1"), at("2.else.1"), at("3.loop.2")}, "v_rec": {at("3")}}
    assert statements["5"].uses == {"v_rows": {at("4")}, "o_total": {0}}
    assert statements["6"].uses == {
        "o_total": {at("5")}, "v_count": {at("2.then.1"), at("2.else.1"), at("3.loop.2")}}


def test_a_path_that_ends_brings_nothing_onward() -> None:
    statements = _by_path(PATHS)
    at = lambda path: _ordinal(PATHS, path)  # noqa: E731
    # The THEN branch RETURNs: its assignment reaches nothing after the IF.
    assert statements["2"].uses == {"v_a": {0}}
    # A loop body sees the value it came in with and its own previous pass;
    # after the loop, only what EXIT left with.
    assert statements["3.loop.1"].uses == {"v_a": {0, at("3.loop.1")}}
    assert statements["3.loop.2"].uses == {"v_a": {at("3.loop.1")}}
    assert statements["4.2"].uses == {"v_a": {at("4.1")}}
    # A handler may see any value its block held.
    assert statements["4.exception.1.1"].uses == {"v_a": {at("3.loop.1"), at("4.1")}}
    assert statements["5"].uses == {"v_a": {at("3.loop.1"), at("4.1")}}


def test_a_name_declared_again_in_a_nested_block_is_not_traced_and_says_so() -> None:
    statements = _by_path(PATHS)
    assert statements["6.1"].uses == {}
    assert statements["6.1"].gaps == ["variable v_a: declared again in a nested block, not traced"]
    assert [one.name for one in PATHS.declared] == ["v_a"]


def test_a_column_derivation_reads_and_fills_variables_by_reaching_assignment() -> None:
    from rey_lib.db.postgres_utils import _DerivationBinder

    trade = {"schema": "app", "name": "trade", "object_type": "table", "signature": ""}
    position = {**trade, "name": "position"}
    relations = [
        {**trade, "columns": [{"name": "account_id", "ordinal": 1, "data_type": "bigint"},
                              {"name": "trade_id", "ordinal": 2, "data_type": "bigint"},
                              {"name": "n", "ordinal": 3, "data_type": "integer"}]},
        {**position, "columns": [{"name": "qty", "ordinal": 1, "data_type": "integer"},
                                 {"name": "trade_id", "ordinal": 2, "data_type": "bigint"}]},
    ]
    binder = _DerivationBinder({("app", "trade"): [trade], ("app", "position"): [position]},
                               relations)
    owner = {"schema": "app", "name": "p_trace", "object_type": "procedure",
             "signature": "bigint, numeric", "definition_hash": "h"}
    _members, observations, _gaps = binder.bind(owner, TRACE, "routine_definition", [
        {"member_name": "p_id", "ordinal": 1, "member_mode": "IN", "data_type": "bigint"},
        {"member_name": "o_total", "ordinal": 2, "member_mode": "INOUT",
         "data_type": "numeric"}])
    at = lambda path: _ordinal(TRACE, path)  # noqa: E731
    # SELECT count(*) INTO v_count: assigned at its statement.
    assert {(one["to_member_name"], one["statement_ordinal"]) for one in observations
            if one["reference_kind"] == "derivation_output"
            and one["to_member_kind"] == "variable"} == {("v_count", at("1"))}
    # qty = v_count in the loop: only the assignments that reach it.
    qty = next(one["from_member_name"] for one in observations
               if one["reference_kind"] == "derivation_output"
               and one["to_member_name"] == "qty")
    assert sorted(one["statement_ordinal"] for one in observations
                  if one["from_member_name"] == qty and one["to_member_kind"] == "variable") == [
        at("2.then.1"), at("2.else.1"), at("3.loop.2")]


def test_values_are_staged_as_derivations_to_and_from_the_member() -> None:
    routine = {"definition_hash": "h", "parameters": [
        {"member_name": "p_id", "ordinal": 1, "member_mode": "IN"},
        {"member_name": "o_total", "ordinal": 2, "member_mode": "INOUT"}]}
    members, observations = _statement_rows(
        routine, ("app", "p_trace", "procedure", "bigint, numeric"), TRACE, {})
    assert [(one["member_name"], one["ordinal"], one["data_type"], one["expression"])
            for one in members if one["member_kind"] == "variable"] == [
        ("v_count", 1, "int4", "0"), ("v_rec", 2, "record", None), ("v_rows", 3, "int4", None)]
    flows = {(one["from_member_name"], one["reference_kind"], one["to_member_kind"],
              one["to_member_name"], one["statement_ordinal"]) for one in observations
             if one["to_member_kind"] in ("variable", "parameter")}
    at = lambda path: _ordinal(TRACE, path)  # noqa: E731
    assert ("1", "derivation_output", "variable", "v_count", at("1")) in flows
    assert ("2", "derivation_input", "variable", "v_count", at("1")) in flows
    assert ("5", "derivation_output", "parameter", "o_total", at("5")) in flows
    assert ("5", "derivation_input", "parameter", "o_total", 0) in flows
    assert ("6", "derivation_input", "parameter", "o_total", at("5")) in flows
    # No use is said to come from an assignment that cannot reach it.
    assert ("2", "derivation_input", "variable", "v_count", at("3.loop.2")) not in flows
    row = next(one for one in observations if one["from_member_name"] == "2"
               and one["to_member_name"] == "v_count")
    assert (row["resolution"], row["to_object_name"], row["evidence"]) == (
        "exact", "p_trace", "routine_definition")


# The parse library leaves out an integer field whose value is zero; the first
# parameter is datum 0, so every reference to it arrives without its varno (#2506).
INTO_TEXT = (FIXTURES / "first_parameter_procedure.sql").read_text()
ASSIGNED_TEXT = (FIXTURES / "first_parameter_assigned_procedure.sql").read_text()
NONZERO_TEXT = (FIXTURES / "second_parameter_procedure.sql").read_text()


def test_returning_into_the_first_parameter_is_an_assignment_of_it() -> None:
    analysis = analyse_routine(INTO_TEXT, "plpgsql")
    assert analysis.status != "unparsed"
    statements = _by_path(analysis)
    assert statements["1"].assigns == {"p_first"}
    assert statements["1"].uses == {}
    assert {"p_first", "p_second"} <= analysis.variables


def test_direct_assignment_of_the_first_parameter_is_an_assignment_of_it() -> None:
    analysis = analyse_routine(ASSIGNED_TEXT, "plpgsql")
    assert analysis.status != "unparsed"
    statements = _by_path(analysis)
    at = lambda path: _ordinal(analysis, path)  # noqa: E731
    assert statements["1"].assigns == {"p_first"}
    assert statements["1"].uses == {}
    # Only the assignment before it reaches each use, never the initial value.
    assert statements["2"].uses == {"p_first": {at("1")}}
    assert statements["3"].assigns == {"p_first"}
    assert statements["3"].uses == {"p_first": {at("1")}, "p_second": {at("2")}}


def test_an_explicit_nonzero_varno_is_read_as_given() -> None:
    analysis = analyse_routine(NONZERO_TEXT, "plpgsql")
    assert analysis.status != "unparsed"
    statements = _by_path(analysis)
    at = lambda path: _ordinal(analysis, path)  # noqa: E731
    assert statements["1"].assigns == {"p_second"}                # RETURNING INTO, varno 1
    assert statements["1"].uses == {"p_first": {0}}
    assert statements["2"].assigns == {"p_third"}                 # :=, varno 2
    assert statements["2"].uses == {"p_second": {at("1")}}
    assert statements["3"].assigns == {"p_second", "p_third"}     # one INTO, varnos 1 and 2


def test_one_into_naming_the_first_and_a_later_parameter_assigns_both() -> None:
    analysis = analyse_routine(INTO_TEXT, "plpgsql")
    statements = _by_path(analysis)
    assert statements["3"].assigns == {"p_first", "p_second"}
    at = lambda path: _ordinal(analysis, path)  # noqa: E731
    assert statements["4"].uses == {"p_first": {at("3")}, "p_second": {at("3")}}
