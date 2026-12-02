"""#1552 S2: the Map's behaviour is unchanged by the ownership refactoring.

Every scenario drives a map through the same gestures and records what it answers --
its projections, its inspections, the focus after each gesture. The golden file is
written from the code before S2 (``python -m tests.test_map_s2_equivalence --write``)
and S2 must reproduce it exactly: same inputs, same outputs, same interactions.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

from rey_lib.errors.error_utils import AppError, ConfigError
from rey_lib.inferred_architecture.readings import ReadingCommon

GOLDEN = Path(__file__).parent / "golden" / "map_s2_equivalence.json"


def _snapshot(value: Any) -> Any:
    """A JSON-stable copy of what the map answered."""
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def _record(held: Any, steps: list[tuple[str, Callable[[Any], Any]]]) -> list[Any]:
    """Each gesture's answer and the projection, inspection and focus after it."""
    answers = []
    for name, step in [("open", lambda one: None), *steps]:
        try:
            answer = step(held)
        except (AppError, ConfigError) as refused:  # a refusal is behaviour too
            answer = {"refused": type(refused).__name__, "message": str(refused)}
        answers.append({"step": name, "answer": _snapshot(answer),
                        "projection": _snapshot(held.projection()),
                        "inspect": _snapshot(held.inspect())})
    return answers


def _architecture() -> list[Any]:
    from tests.test_object_map import _architecture as build

    return _record(build(), [
        ("area", lambda held: held.focus(level="area", area_id=10)),
        ("click claim", lambda held: held.click("claim:1")),
        ("click relationship", lambda held: held.click("relationship:1:2")),
        ("object", lambda held: held.double_click("claim:1")),
        ("open claim", lambda held: held.context_click("claim:1")),
        ("clear", lambda held: held.click(None)),
    ])


def _flows() -> list[Any]:
    from tests.test_object_map import _with_flows

    return _record(_with_flows(), [
        ("flow reading", lambda held: held.focus(reading="flow")),
        ("application", lambda held: held.double_click("application:example")),
        ("flow", lambda held: held.focus(reading="flow", flow="example")),
        ("click step", lambda held: held.click("control:100:call")),
        ("open step", lambda held: held.context_click("control:100:call")),
        ("back to objects", lambda held: held.focus(reading="object")),
    ])


def _schema() -> list[Any]:
    from types import SimpleNamespace

    from tests.test_object_map import _schema as build

    # A Control whose lineage read answers nothing: every table an ER panel, opened empty.
    control = SimpleNamespace(object_map_column_lineage=lambda *_: {
        "columns": [], "transforms": [], "edges": [], "upstream": [], "downstream": []})
    return _record(build(control=control), [
        ("toggle open", lambda held: held.click("toggle:table:run")),
        ("hide links", lambda held: held.click("links:table:run")),
        ("hide relations", lambda held: held.click("relations:table:run")),
        ("neighbours", lambda held: held.click("neighbours:table:run")),
        # A press on a box's header is its box's (#1646: the Console map box sends it).
        ("click header", lambda held: held.click("table:run")),
        ("click key", lambda held: held.click("fk:run_log:run_log_run_fk:0")),
        ("hide tables", lambda held: held.focus(hidden_object_types=["table"])),
    ])


#: The db:31 expression the baseline was recorded with (#1552), before the functional
#: fixture gave db:31 a genuine transformation (#1521): the scenario's input is pinned.
_BASELINE_DB31_EXPRESSION = "b.name"


def _lineage(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    from tests.test_object_map_column_lineage import FOCUS, TRANSFORMS, _map

    # Same inputs as the baseline: only db:31's expression, in each read that states it.
    for one in [*TRANSFORMS, *FOCUS["nodes"]]:
        if one["id"] == "db:31":
            monkeypatch.setitem(one, "expression", _BASELINE_DB31_EXPRESSION)
    held, _ = _map()
    return _record(held, [
        ("table", lambda one: one.focus(table="books")),
        ("open", lambda one: one.focus(table="books", opened=["books", "db:4"])),
        ("transforms", lambda one: one.focus(table="books", opened=["books", "db:4"],
                                             lineage="transforms")),
        ("click column", lambda one: one.click("db:22")),
        ("explain column", lambda one: one.explain_member("db:22")),
        ("column lineage", lambda one: one.column_lineage()),
        ("click line", lambda one: one.click("reference:41")),
        ("column focus", lambda one: one.double_click("db:22")),
    ])


def _context(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    from tests.test_table_map_context import _index, _python_context

    held, _ = _index(monkeypatch, _python_context())
    held._control.object_map_column_lineage = lambda *_: {
        "columns": [], "transforms": [], "edges": [], "upstream": [], "downstream": []}
    return _record(held, [
        ("context", lambda one: one.double_click("table:run")),
        ("generations", lambda one: one.focus(table="run", hidden_generations=[])),
        ("open class", lambda one: one.click("toggle:symbol:10")),
        ("click member", lambda one: one.click("symbol:11")),
        ("explain member", lambda one: one.explain_member("symbol:11")),
        ("open member", lambda one: one.context_click("symbol:11")),
        ("open header", lambda one: one.context_click("symbol:10")),
        ("click pill", lambda one: one.click("pill:bridge:1:2")),
    ])


def _scenarios(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Every scenario's recorded behaviour."""
    return {"architecture": _architecture(), "flows": _flows(), "schema": _schema(),
            "lineage": _lineage(monkeypatch), "context": _context(monkeypatch)}


@pytest.mark.parametrize("name", ["architecture", "flows", "schema", "lineage", "context"])
def test_the_map_behaves_as_before_s2(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Same inputs, same outputs, same interactions (#1552)."""
    golden = json.loads(GOLDEN.read_text())
    expected = golden[name]
    # Approved post-S2 changes are stated here; the historical file is immutable.
    if name == "flows":  # #1577: call-site text is canonical Content.
        from rey_lib.content import Content
        for step in expected:
            for row in (step["projection"].get("details") or {}).get("rows", []):
                if row[0] == "Call site":
                    row[1] = Content("Call site", row[1], "python").projection()["content"]
    if name == "architecture":  # #1702 (user approval 2026-11-26): a logical object's details
        # are its held object's -- an absent text fact reads as its "" -- for these four only.
        for step in expected:
            for row in (step["projection"].get("details") or {}).get("rows", []):
                if row[0] in ("Why", "Kind", "Public seam", "Must not bypass") and row[1] is None:
                    row[1] = ""
    if name in ("schema", "lineage", "context"):  # #1654 (user ruling 2026-11-28): a box is
        # titled by its object's own name, its qualified name on hover -- a presentation
        # change only; identity, relationships and behaviour are compared as recorded.
        for step in expected:
            for node in step["projection"].get("nodes", []):
                qualified = node.get("title")
                if isinstance(qualified, str) and "." in qualified:
                    node["title"] = qualified.rsplit(".", 1)[1]
                    hint = node.get("hint")
                    node["hint"] = f"{qualified}\n{hint}" if hint else qualified
    if name in ("schema", "lineage", "context"):  # #1720 (user approval 2026-12-01): each reading
        # declares its own map-type label, and the canonical map object states its title -- the
        # subject's name and its map type; a presentation change only, compared as recorded.
        for step in expected:
            projection = step["projection"]
            projection["reading_labels"] = {kind: ReadingCommon.of(kind).LABEL
                                            for kind in projection["reading_labels"]}
            projection["title"] = {"name": projection["subject"]["schema"],
                                   "map_type": ReadingCommon.of("schema").LABEL}
    # #1560/#1561 (published members and their own connections) and #1646 (each box states
    # its content and actions; the Console map box draws its parts) are in the recorded
    # results: #1646 replaced every step after its behavioural equivalence was shown step
    # by step, each box expanded into the parts it draws (/tmp/i1625/s2_equivalence_1646.py).
    assert _scenarios(monkeypatch)[name] == expected


if __name__ == "__main__":
    if sys.argv[1:] != ["--write"]:
        sys.stdout.write("usage: python -m tests.test_map_s2_equivalence --write\n")
        raise SystemExit(2)
    patch = pytest.MonkeyPatch()
    try:
        recorded = _scenarios(patch)
    finally:
        patch.undo()
    GOLDEN.parent.mkdir(exist_ok=True)
    GOLDEN.write_text(json.dumps(recorded, sort_keys=True, indent=1) + "\n")
    sys.stdout.write(f"wrote {GOLDEN}\n")
