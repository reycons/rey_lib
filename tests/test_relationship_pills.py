"""A procedure's or function's relationship line runs through a pill (#1477, #1475).

The existing transform node, inline between the two objects, labelled with what
the relationship does as the index publishes it (the context read's
``operations``). A line whose operations change data -- creating the table, a
write -- is a transform and keeps the transform's icon; a call, a read or a
reference is a relationship, its pill without it. One pill per line, the line
replaced by its two halves. Clicking the pill -- or either half -- selects it and
shows the statements responsible, as the read states them. Column lines and the
lines of any other object are untouched.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from rey_lib.content import Content
from tests.test_object_map_column_lineage import CONTEXT, _Control, _map, _node

SETTLE = {"id": "db:5", "kind": "code", "label": "risk.p_settle",
          "identity": {"schema": "risk", "name": "p_settle", "object_type": "procedure",
                       "signature": "bigint"}}
STAGED = {"id": "db:8", "kind": "table", "label": "staged",
          "identity": {"schema": "pg_temp", "name": "staged", "object_type": "temp",
                       "signature": ""}}
#: The statements as the read states them; their text is whatever the index holds.
WRITE_STATEMENTS = [
    {"path": "2", "ordinal": 2, "statement": "insert", "operation": "insert", "line": 12,
     "text": "the book named by p_name, added"},
    {"path": "3.then.1", "ordinal": 4, "statement": "update", "operation": "update", "line": 15,
     "text": "every book renamed to p_name"},
]
LINES = [
    {"id": "reference:70", "source": "db:5", "target": "db:2", "kind": "write",
     "operations": ["insert", "update"], "statements": WRITE_STATEMENTS},
    {"id": "reference:71", "source": "db:5", "target": "db:1", "kind": "read",
     "operations": ["select"], "statements": [
         {"path": "1", "ordinal": 1, "statement": "select", "operation": "select", "line": 9,
          "text": "the trades counted"}]},
    {"id": "reference:72", "source": "db:5", "target": "db:8", "kind": "derivation_output",
     "operations": ["create"], "statements": []},
    {"id": "reference:73", "source": "db:5", "target": "db:4", "kind": "call",
     "operations": [], "statements": []},
]


def _settling(control: _Control) -> None:
    """The context read with the procedure p_settle and its relationship lines."""
    context = deepcopy(CONTEXT)
    context["nodes"] += [SETTLE, STAGED]
    context["edges"] += deepcopy(LINES)
    control.object_map_table_context = lambda *_: [context]


def _projected() -> tuple[Any, dict[str, Any]]:
    held, control = _map()
    _settling(control)
    held.focus(table="books")
    return held, held.projection()


def _pill(projected: dict[str, Any], line: str) -> dict[str, Any]:
    return _node(projected, f"pill:{line}")


def test_a_write_is_a_transform_pill_labelled_with_its_operations() -> None:
    _, projected = _projected()

    pill = _pill(projected, "reference:70")
    assert (pill["kind"], pill["label"], pill.get("role")) == ("transform", "INSERT · UPDATE", None)
    ends = {e["id"]: (e["source"], e["target"]) for e in projected["edges"]
            if e["id"].startswith("reference:70")}
    # One pill, the line's two halves through it -- no second connection.
    assert ends == {"reference:70:to-pill": ("db:5", "pill:reference:70"),
                    "reference:70:from-pill": ("pill:reference:70", "table:books")}


def test_creating_a_table_is_a_transform_pill_naming_what_it_creates() -> None:
    _, projected = _projected()

    pill = _pill(projected, "reference:72")
    assert (pill["kind"], pill.get("role")) == ("transform", None)
    assert pill["label"].split() == ["CREATE", "TABLE"]


def test_a_call_and_a_read_are_relationship_pills() -> None:
    _, projected = _projected()

    assert (_pill(projected, "reference:71")["label"],
            _pill(projected, "reference:71")["role"]) == ("SELECT", "relationship")
    assert (_pill(projected, "reference:73")["label"],
            _pill(projected, "reference:73")["role"]) == ("CALL", "relationship")


def test_lines_of_no_procedure_or_function_have_no_pill() -> None:
    _, projected = _projected()

    # The view's read of books and the foreign key between tables stay lines.
    ids = {e["id"] for e in projected["edges"]}
    assert {"reference:60", "reference:61"} <= ids
    assert not any(n["id"] in ("pill:reference:60", "pill:reference:61")
                   for n in projected["nodes"])


def test_clicking_a_pill_or_its_line_shows_the_statements_responsible() -> None:
    held, _ = _projected()

    held.click("pill:reference:70")
    rows = held.projection()["details"]["rows"]
    assert rows[:3] == [["Relationship", "INSERT · UPDATE"], ["Source", "risk.p_settle"],
                        ["Target", "risk.books"]]
    # Its operation in its name (#1577); a statement whose provider states no language
    # stays its text -- nothing here decides one.
    assert rows[3:] == [["Statement 2 · line 12 · INSERT", WRITE_STATEMENTS[0]["text"]],
                        ["Statement 3.then.1 · line 15 · UPDATE", WRITE_STATEMENTS[1]["text"]]]
    held.click("reference:70:from-pill")
    assert held._selected == "pill:reference:70"


def test_a_statement_is_content_in_the_language_its_provider_read_it_in(monkeypatch) -> None:
    """#1577: a statement's text is Content in the language the read states for it --
    the provider's, never decided here -- for the shared viewer to draw."""
    for one, language in zip(WRITE_STATEMENTS, ("sql", "text")):
        monkeypatch.setitem(one, "language", language)
    held, _ = _projected()

    held.click("pill:reference:70")
    rows = held.projection()["details"]["rows"]
    assert rows[3:] == [
        ["Statement 2 · line 12 · INSERT",
         Content("Statement 2 · line 12 · INSERT", WRITE_STATEMENTS[0]["text"], "sql")
         .projection()["content"]],
        ["Statement 3.then.1 · line 15 · UPDATE",
         Content("Statement 3.then.1 · line 15 · UPDATE", WRITE_STATEMENTS[1]["text"], "text")
         .projection()["content"]]]


def test_a_pill_hides_with_its_objects_relationships() -> None:
    held, _ = _projected()
    held.focus(table="books", hidden_relationships=["db:5"])

    projected = held.projection()

    # p_settle's pills and their lines go; another object's pill stays.
    mine = {line["id"] for line in LINES}
    assert not any(n["id"][len("pill:"):] in mine for n in projected["nodes"])
    assert not any(e["id"].split(":to-pill")[0].split(":from-pill")[0] in mine
                   for e in projected["edges"])
    assert any(n["id"] == "pill:reference:62" for n in projected["nodes"])
