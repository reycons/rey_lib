"""A routine's statements: what it does, in its control flow (#1469, #1430).

Each statement of an indexed procedure or function is stated with its position
in the control-flow hierarchy (a path within this routine version), its place in
the statement order as written, its operation type, its text, its line in the
definition and what it reads, writes and calls. Dynamic SQL stays unresolved.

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

from rey_lib.db.postgres_references import (  # noqa: E402
    SQL_FRAGMENT, TEXT_FRAGMENT, Statement, analyse_routine,
)
from rey_lib.viewers.language import APPROVED_TEXT_LANGUAGES  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "routine_statements"
PROCEDURE = (FIXTURES / "settle_procedure.sql").read_text()
FUNCTION = (FIXTURES / "settle_function.sql").read_text()


def _line(definition: str, number: int) -> str:
    """One line of a definition, as written, without its indent or semicolon."""
    return definition.splitlines()[number - 1].strip().rstrip(";")


def _statements(definition: str = PROCEDURE, language: str = "plpgsql") -> dict[str, Statement]:
    """The analysed statements, by path."""
    return {one.path: one for one in analyse_routine(definition, language).statements}


def test_each_statement_has_its_place_order_type_and_line() -> None:
    in_order = sorted(_statements().values(), key=lambda one: one.ordinal)
    # The control-flow hierarchy in the order written: the body's own statements
    # numbered from 1, a branch's under its statement.
    assert [(one.path, one.operation, one.line) for one in in_order] == [
        ("1", "if", 7),
        ("1.then.1", "raise", 8),
        ("1.elsif.1", "elsif", 9),
        ("1.elsif.1.1", "return", 10),
        ("1.else.1", "select", 12),
        ("2", "for", 14),
        ("2.loop.1", "update", 15),
        ("3", "case", 17),
        ("3.when.1", "when", 18),
        ("3.when.1.1", "delete", 19),
        ("3.else.1", "insert", 21),
        ("4", "call", 23),
        ("5", "perform", 24),
        ("6", "execute", 25),
        ("7", "assign", 26),
        ("exception.1", "exception", None),
        ("exception.1.1", "insert", 29),
    ]
    assert [one.ordinal for one in in_order] == list(range(1, 18))


def test_each_statement_states_its_text() -> None:
    statements = _statements()
    # The condition a branch tests; the SQL a statement runs, as written -- less a
    # SELECT's INTO target, which is the routine's variable and not SQL.
    assert statements["1"].expression == "p_batch IS NULL"
    assert statements["1.elsif.1"].expression == "p_batch < 0"
    assert statements["1.else.1"].expression.split() == (
        _line(PROCEDURE, 12).replace("INTO v_count ", "").split())
    assert statements["2.loop.1"].expression == _line(PROCEDURE, 15)
    assert statements["exception.1"].expression == "WHEN unique_violation"
    assert statements["1.then.1"].expression == "A batch is required"
    # A statement with no text of its own is named by what it is.
    assert statements["1.elsif.1.1"].expression == "RETURN"


def test_each_statement_states_the_language_of_its_own_text() -> None:
    """#1577: the provider names each fragment's own language -- never its routine's
    (this one is plpgsql): what libpg_query read as SQL, and a handler's conditions,
    are SQL; a RAISE message and a bare keyword are text."""
    statements = _statements()
    for path in ("1", "1.elsif.1", "1.else.1", "2.loop.1", "exception.1"):
        assert statements[path].language == SQL_FRAGMENT, path
    for path in ("1.then.1", "1.elsif.1.1"):
        assert statements[path].language == TEXT_FRAGMENT, path


def test_the_fragment_languages_are_the_shared_viewers() -> None:
    """#1577: what the provider names is a language the shared viewers draw."""
    assert {SQL_FRAGMENT, TEXT_FRAGMENT} <= APPROVED_TEXT_LANGUAGES


def test_each_statement_states_what_it_reads_writes_and_calls() -> None:
    statements = _statements()
    assert statements["1.else.1"].reads == {"app.trade"}
    assert statements["2.loop.1"].writes == {"app.position"}
    assert statements["2.loop.1"].reads == set()
    assert statements["3.when.1.1"].writes == {"app.pending"}
    assert statements["3.else.1"].writes == {"app.settled"}
    assert statements["4"].calls == {"app.p_notify"}
    assert statements["5"].calls == {"app.f_touch"}
    assert statements["7"].calls == {"app.f_count"}
    assert statements["exception.1.1"].writes == {"app.failure"}


def test_dynamic_sql_stays_unresolved_on_its_statement_and_its_routine() -> None:
    analysis = analyse_routine(PROCEDURE, "plpgsql")
    executed = next(one for one in analysis.statements if one.path == "6")
    assert executed.gaps == ["dynamic EXECUTE: target not statically determinable"]
    assert executed.writes == set()
    assert analysis.status == "partial"
    assert "dynamic EXECUTE: target not statically determinable" in analysis.gaps


def test_a_sql_routine_states_its_statements_in_order() -> None:
    statements = _statements(FUNCTION, "sql")
    assert [(one.path, one.ordinal, one.operation, one.line) for one in statements.values()] == [
        ("1", 1, "update", 5), ("2", 2, "select", 6)]
    assert statements["1"].writes == {"app.position"}
    assert statements["2"].reads == {"app.position"}
    assert statements["2"].expression == _line(FUNCTION, 6)
    # A SQL-language routine's statements are SQL (#1577).
    assert {one.language for one in statements.values()} == {SQL_FRAGMENT}


def test_statements_are_staged_as_members_of_their_routine_with_their_own_references() -> None:
    from rey_lib.db.postgres_utils import _statement_rows

    origin = ("app", "p_settle", "procedure", "bigint")
    trade = {"schema": "app", "name": "trade", "object_type": "table", "signature": ""}
    members, observations = _statement_rows(
        {"definition_hash": "h"}, origin, analyse_routine(PROCEDURE, "plpgsql"),
        {("app", "trade"): [trade]})
    selected = next(row for row in members if row["member_name"] == "1.else.1")
    assert (selected["member_kind"], selected["ordinal"], selected["member_mode"],
            selected["source_line"]) == ("statement", 5, "select", 12)
    # Each staged with the language of its own text (#1577).
    assert selected["language"] == SQL_FRAGMENT
    assert next(row for row in members
                if row["member_name"] == "1.then.1")["language"] == TEXT_FRAGMENT
    assert next(row for row in members
                if row["member_name"] == "exception.1")["source_line"] is None
    read = next(row for row in observations if row["observed_target"] == "app.trade")
    # Observed in the statement, resolved as the routine's own references are.
    assert (read["from_member_kind"], read["from_member_name"], read["from_ordinal"],
            read["reference_kind"], read["resolution"], read["to_object_name"],
            read["statement_ordinal"], read["source_line"]) == (
        "statement", "1.else.1", 5, "read", "exact", "trade", 5, 12)
    # Not in this scan: named, unresolved, still from the statement.
    pending = next(row for row in observations if row["observed_target"] == "app.pending")
    assert (pending["from_member_name"], pending["resolution"]) == ("3.when.1.1", "unresolved")
    # Dynamic SQL: an unresolved gap from its statement.
    gap = next(row for row in observations if row["evidence"] == "analysis_gap")
    assert (gap["from_member_name"], gap["resolution"], gap["observed_target"]) == (
        "6", "unresolved", "dynamic EXECUTE: target not statically determinable")


def test_an_unreadable_body_states_no_statements() -> None:
    analysis = analyse_routine((FIXTURES / "unreadable_procedure.sql").read_text(), "plpgsql")
    assert analysis.status == "unparsed"
    assert analysis.statements == []
