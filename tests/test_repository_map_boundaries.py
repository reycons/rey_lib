"""Focused tests for deterministic architecture-boundary guards.

Contract: rey_repository_map_generator.sgc.yaml (INC-005).
"""

from __future__ import annotations

import ast
from pathlib import Path

from rey_lib.repository_map import boundaries
from rey_lib.repository_map.boundaries import check_architecture_boundaries
from rey_lib.repository_map.records import (
    EDGE_KIND_CALL,
    EDGE_KIND_GLOBAL_REFERENCE,
    BoundaryRule,
    EntryPointRecord,
    FileRecord,
    GlobalPublicationRecord,
    DispatcherRecord,
    DispatcherRule,
    PresenceRule,
    PublicationRule,
    ReferenceEdge,
    ScanRules,
    ViolationRecord,
)
from rey_lib.repository_map.writer import build_repository_map


def _rules(**overrides) -> ScanRules:
    """Return scan rules carrying only the policy under test."""
    defaults = dict(
        ignored_directory_names=frozenset(),
        ignored_path_globs=(),
        language_by_extension={},
        generated_path_globs=(),
        vendor_path_globs=(),
        test_path_globs=(),
    )
    defaults.update(overrides)
    return ScanRules(**defaults)


# Test keyword to the configuration section the family is declared under.
_FAMILY_KEYS = {
    "boundary_rules": "architecture_rules",
    "publication_rules": "publication_rules",
    "presence_rules": "presence_rules",
    "dispatcher_rules": "dispatcher_rules",
}


def _check(**kwargs):
    """Evaluate policy through the one authority."""
    rule_sets = {
        _FAMILY_KEYS[key]: kwargs.pop(key) for key in list(kwargs) if key in _FAMILY_KEYS
    }
    return check_architecture_boundaries(_rules(rule_sets=rule_sets), **kwargs)


ROUTING_RULE = BoundaryRule(
    rule_id="presentation_routing_via_coordinator",
    forbidden_target_globs=("*ReyEmbeddedHost.mount", "*dispatchViewerRequest"),
    allowed_path_globs=("frontend/src/presentation_coordinator/*",),
    scope_path_globs=("frontend/src/*", "static/js/*"),
)


def _edge(path: str, target: str, kind: str = EDGE_KIND_CALL, line: int = 10) -> ReferenceEdge:
    """Return one reference edge."""
    return ReferenceEdge(
        source_path=path,
        source_line=line,
        source_column=4,
        from_id=f"file:{path}",
        to=target,
        edge_kind=kind,
        evidence="call_expression",
    )


def test_a_forbidden_reference_in_either_root_is_caught() -> None:
    """AC-007: static/js fails the same check as frontend/src."""
    references = [
        _edge("frontend/src/panels/info_panel.ts", "ReyEmbeddedHost.mount"),
        _edge("static/js/object_window.js", "window.ReyEmbeddedHost.mount",
              EDGE_KIND_GLOBAL_REFERENCE),
    ]

    violations = _check(boundary_rules=(ROUTING_RULE,), references=references)

    assert [v.source_path for v in violations] == [
        "frontend/src/panels/info_panel.ts",
        "static/js/object_window.js",
    ]


def test_an_owner_may_reach_the_mechanism_it_owns() -> None:
    """The sanctioned owner is exempt; everyone else is not."""
    references = [
        _edge("frontend/src/presentation_coordinator/index.ts", "ReyEmbeddedHost.mount"),
    ]

    assert _check(boundary_rules=(ROUTING_RULE,), references=references) == []


def test_a_reference_outside_scope_is_not_a_violation() -> None:
    """A rule guards the roots it declares, not the whole repository."""
    references = [_edge("tools/scratch/demo.ts", "ReyEmbeddedHost.mount")]

    assert _check(boundary_rules=(ROUTING_RULE,), references=references) == []


def test_an_unrelated_reference_is_not_a_violation() -> None:
    """Only forbidden targets offend; the guard is not a keyword search."""
    references = [_edge("frontend/src/panels/info_panel.ts", "ReyEmbeddedHost.register")]

    assert _check(boundary_rules=(ROUTING_RULE,), references=references) == []


def test_a_rule_with_no_scope_guards_nothing() -> None:
    """An unscoped rule fails closed to guarding nothing, not everything."""
    unscoped = BoundaryRule(
        rule_id="unscoped",
        forbidden_target_globs=("*anything*",),
    )

    assert _check(boundary_rules=(unscoped,), references=[_edge("a.ts", "anything")]) == []


def test_edge_kinds_narrow_a_rule(tmp_path: Path) -> None:
    """A rule may apply to one kind of reference only."""
    rule = BoundaryRule(
        rule_id="imports_only",
        forbidden_target_globs=("*legacy*",),
        scope_path_globs=("frontend/src/*",),
        edge_kinds=("import",),
    )
    frontend = tmp_path / "frontend/src"
    frontend.mkdir(parents=True)
    (frontend / "a.js").write_text(
        'import { old } from "./legacy_helper";\nlegacy_helper();\n', encoding="utf-8",
    )
    (frontend / "legacy_helper.js").write_text("export const old = 1;\n", encoding="utf-8")
    rules = _rules(language_by_extension={".js": "JavaScript"},
                   rule_sets={"architecture_rules": (rule,)})
    records = build_repository_map(tmp_path, rules, None).records

    assert {(record["edge_kind"], record["to"]) for record in records
            if record["record_type"] == "dependency_edge"} >= {
        ("import", "./legacy_helper.old"), ("call", "legacy_helper"),
    }
    assert [(record["edge_kind"], record["callee"], record["source_line"])
            for record in records if record["record_type"] == "architecture_violation"] == [
        ("import", "./legacy_helper.old", 1),
    ]


def test_a_violation_carries_caller_callee_kind_and_location(tmp_path: Path) -> None:
    """REQ-092: every violation is checkable against source."""
    source = tmp_path / "static/js/object_window.js"
    source.parent.mkdir(parents=True)
    source.write_text("\n" * 61 + "window.ReyEmbeddedHost.mount();\n", encoding="utf-8")
    rules = _rules(language_by_extension={".js": "JavaScript"},
                   rule_sets={"architecture_rules": (ROUTING_RULE,)})
    records = build_repository_map(tmp_path, rules, None).records
    record, = [record for record in records if record["record_type"] == "architecture_violation"]
    edge, = [record for record in records if record["record_type"] == "dependency_edge"]

    assert record["rule_id"] == "presentation_routing_via_coordinator"
    assert record["caller"] == record["source_path"] == "static/js/object_window.js"
    assert record["callee"] == "window.ReyEmbeddedHost.mount"
    assert record["source_line"] == 62
    assert record["record_id"] == "violation:presentation_routing_via_coordinator:static/js/object_window.js:62:0"
    assert record["edge_kind"] == EDGE_KIND_GLOBAL_REFERENCE
    assert record["evidence_record_ids"] == [edge["record_id"]]


def test_guards_are_deterministically_ordered() -> None:
    """Two runs agree, sorted by rule, path and line."""
    references = [
        _edge("static/js/b.js", "ReyEmbeddedHost.mount", line=5),
        _edge("frontend/src/a.ts", "ReyEmbeddedHost.mount", line=9),
    ]

    first = _check(boundary_rules=(ROUTING_RULE,), references=references)
    second = _check(boundary_rules=(ROUTING_RULE,), references=references)

    assert first == second
    assert [v.source_path for v in first] == ["frontend/src/a.ts", "static/js/b.js"]


def test_a_comment_cannot_be_an_offender(tmp_path: Path) -> None:
    """Guards run over parsed references, so commented text yields no edge.

    The mechanism this replaces matched file text, where a commented-out call
    reads exactly like a real one.
    """
    source = tmp_path / "static/js/object_window.js"
    source.parent.mkdir(parents=True)
    source.write_text(
        "// window.ReyEmbeddedHost.mount();\nwindow.ReyEmbeddedHost.mount();\n",
        encoding="utf-8",
    )
    rules = _rules(language_by_extension={".js": "JavaScript"},
                   rule_sets={"architecture_rules": (ROUTING_RULE,)})
    records = build_repository_map(tmp_path, rules, None).records

    assert [(record["source_line"], record["callee"]) for record in records
            if record["record_type"] == "architecture_violation"] == [
        (2, "window.ReyEmbeddedHost.mount"),
    ]


PUBLICATION_RULE = PublicationRule(
    rule_id="viewer_mechanism_not_publicly_reachable",
    forbidden_global_globs=("window.ReyViewerDispatch*",),
    scope_path_globs=("frontend/src/*",),
)

PRESENCE_RULE = PresenceRule(
    rule_id="generic_ui_namespace_stays_deleted",
    forbidden_path_globs=("static/js/components/*",),
    forbidden_entry_point_globs=("*components/widgets.js*",),
)


def _publication(path: str, name: str) -> GlobalPublicationRecord:
    """Return one global publication."""
    return GlobalPublicationRecord(
        source_path=path,
        source_line=7,
        source_column=0,
        global_name=name,
        implementation="{}",
    )


def _file(path: str) -> FileRecord:
    """Return one inventoried file."""
    return FileRecord(
        path=path,
        language="JavaScript",
        size_bytes=1,
        # These fixtures are about structure, not bytes; the hash is a
        # fixed stand-in so it never becomes an incidental variable.
        content_hash="0" * 64,
        is_generated=False,
        is_vendor=False,
        is_test=False,
    )


def test_publishing_a_forbidden_global_is_a_violation() -> None:
    """A mechanism reached through one entry point stays off the global surface."""
    publications = [
        _publication("frontend/src/viewer_dispatch/index.ts", "window.ReyViewerDispatch")
    ]

    violations = _check(publication_rules=(PUBLICATION_RULE,), publications=publications)

    assert [v.rule_id for v in violations] == ["viewer_mechanism_not_publicly_reachable"]
    assert violations[0].callee == "window.ReyViewerDispatch"


def test_an_unrelated_publication_is_allowed() -> None:
    """Only the named globals are forbidden."""
    publications = [_publication("frontend/src/tree/index.ts", "window.ReyTree")]

    assert _check(publication_rules=(PUBLICATION_RULE,), publications=publications) == []


def test_a_deleted_namespace_reappearing_is_a_violation() -> None:
    """Absence is a structural fact the inventory answers directly."""
    files = [_file("static/js/components/widgets.js")]

    violations = _check(presence_rules=(PRESENCE_RULE,), files=files)

    assert [v.source_path for v in violations] == ["static/js/components/widgets.js"]
    # A file-level violation has no meaningful line.
    assert violations[0].source_line == 0


def test_a_template_loading_a_deleted_namespace_is_a_violation() -> None:
    """Nothing may load what was deleted, even if the file is gone."""
    entry_points = [
        EntryPointRecord(
            source_path="templates/index.html",
            source_line=12,
            source_column=2,
            entry_point_kind="classic_script",
            target="/static/js/components/widgets.js",
            window_or_host="templates/index.html",
        )
    ]

    violations = _check(presence_rules=(PRESENCE_RULE,), entry_points=entry_points)

    assert [v.source_line for v in violations] == [12]
    assert violations[0].caller == "templates/index.html"


def test_all_three_rule_families_answer_one_call() -> None:
    """One authority, asked once, covers references, publications and presence."""
    violations = _check(
        boundary_rules=(ROUTING_RULE,),
        publication_rules=(PUBLICATION_RULE,),
        presence_rules=(PRESENCE_RULE,),
        references=[_edge("static/js/a.js", "ReyEmbeddedHost.mount")],
        publications=[_publication("frontend/src/x/index.ts", "window.ReyViewerDispatch")],
        files=[_file("static/js/components/widgets.js")],
    )

    assert {v.rule_id for v in violations} == {
        "presentation_routing_via_coordinator",
        "viewer_mechanism_not_publicly_reachable",
        "generic_ui_namespace_stays_deleted",
    }


DISPATCH_RULE = DispatcherRule(
    rule_id="action_registry_holds_no_dispatch",
    forbidden_vocabulary_globs=("*",),
    scope_path_globs=("frontend/src/action_registry/*",),
)


def _dispatcher(path: str, vocabulary: str, branches: int = 3) -> DispatcherRecord:
    """Return one dispatcher fact."""
    return DispatcherRecord(
        source_path=path,
        source_line=12,
        source_column=2,
        symbol="resolve",
        vocabulary=vocabulary,
        branch_count=branches,
        branch_values=tuple(str(index) for index in range(branches)),
    )


def test_a_dispatcher_in_a_forbidden_place_is_a_violation() -> None:
    """Adding a named thing must not mean editing routing code."""
    dispatchers = [_dispatcher("frontend/src/action_registry/registry.ts", "action.id")]

    violations = _check(dispatcher_rules=(DISPATCH_RULE,), dispatchers=dispatchers)

    assert [v.rule_id for v in violations] == ["action_registry_holds_no_dispatch"]
    assert violations[0].callee == "action.id"
    assert violations[0].edge_kind == "dispatch"


def test_the_same_dispatcher_elsewhere_is_not_a_violation() -> None:
    """Scope decides where a decision point may live."""
    dispatchers = [_dispatcher("frontend/src/tree_client/TreeClient.ts", "action.id")]

    assert _check(dispatcher_rules=(DISPATCH_RULE,), dispatchers=dispatchers) == []


def test_a_central_owner_may_hold_the_decision() -> None:
    """A vocabulary can be legitimate in exactly one place."""
    rule = DispatcherRule(
        rule_id="node_type_decided_centrally",
        forbidden_vocabulary_globs=("node_type", "node.type"),
        allowed_path_globs=("frontend/src/tree_client/*",),
        scope_path_globs=("frontend/src/*",),
    )
    dispatchers = [
        _dispatcher("frontend/src/tree_client/TreeClient.ts", "node_type"),
        _dispatcher("frontend/src/panels/info_panel.ts", "node_type"),
    ]

    violations = _check(dispatcher_rules=(rule,), dispatchers=dispatchers)

    assert [v.source_path for v in violations] == ["frontend/src/panels/info_panel.ts"]


def test_minimum_branch_count_narrows_a_rule(tmp_path: Path) -> None:
    """A rule can target wide dispatch without flagging a two-way choice."""
    rule = DispatcherRule(
        rule_id="wide_dispatch_only",
        forbidden_vocabulary_globs=("*",),
        scope_path_globs=("frontend/src/*",),
        minimum_branch_count=5,
    )
    frontend = tmp_path / "frontend/src"
    frontend.mkdir(parents=True)
    for count in (4, 5):
        cases = "\n".join(f"case '{value}': return {value};" for value in range(count))
        (frontend / f"choice{count}.js").write_text(
            f"function pick(kind) {{ switch (kind) {{\n{cases}\n}} }}\n", encoding="utf-8",
        )
    rules = _rules(language_by_extension={".js": "JavaScript"},
                   rule_sets={"dispatcher_rules": (rule,)})
    records = build_repository_map(tmp_path, rules, None).records

    assert [(record["source_path"], record["branch_count"]) for record in records
            if record["record_type"] == "dispatcher"] == [
        ("frontend/src/choice4.js", 4), ("frontend/src/choice5.js", 5),
    ]
    assert [record["source_path"] for record in records
            if record["record_type"] == "architecture_violation"] == ["frontend/src/choice5.js"]


def test_policy_decides_the_vocabulary_not_the_scanner() -> None:
    """node_type is only objectionable because a rule says so."""
    dispatchers = [_dispatcher("frontend/src/panels/info_panel.ts", "node_type")]

    assert _check(dispatcher_rules=(), dispatchers=dispatchers) == []


def test_a_fifth_family_needs_only_an_implementation_and_a_registration(tmp_path, monkeypatch) -> None:
    """The extension cost is the whole point of the registry.

    Nothing central names a family: this adds one without touching the
    evaluator, the loader, or ScanRules.
    """
    from rey_lib.repository_map.rule_families import RULE_FAMILIES, Evidence, RuleFamily

    def build(entries):
        """Read the new family's entries."""
        return tuple(entry["rule_id"] for entry in entries)

    def evaluate(rules, evidence: Evidence):
        """Flag an extracted call when the fixture rule is declared."""
        return [
            ViolationRecord(
                source_path=record.source_path,
                source_line=record.source_line,
                source_column=record.source_column,
                rule_id=rule_id,
                caller=record.source_path,
                callee=record.to,
                edge_kind=record.edge_kind,
                evidence_record_ids=(record.record_id,),
            )
            for rule_id in rules
            for record in evidence.references
            if record.edge_kind == EDGE_KIND_CALL
        ]

    family = RuleFamily("fixture_rules", build, evaluate)
    families = (*RULE_FAMILIES, family)
    parsed = {"fixture_rules": [{"rule_id": "fixture_rule"}],
              "language_by_extension": {".js": "JavaScript"}}
    (tmp_path / "a.js").write_text("work();\n", encoding="utf-8")

    # Loading goes through the registry, so the new family loads unchanged.
    loaded = ScanRules.from_mapping(parsed, families)
    assert loaded.rules_for("fixture_rules") == ("fixture_rule",)
    assert loaded.declares_any_policy is True

    # Evaluation goes through the registry too.
    monkeypatch.setattr(boundaries, "RULE_FAMILIES", families)
    records = build_repository_map(tmp_path, loaded, None).records
    assert [(record["rule_id"], record["caller"], record["callee"]) for record in records
            if record["record_type"] == "architecture_violation"] == [("fixture_rule", "a.js", "work")]


def test_no_central_module_names_a_concrete_family(tmp_path: Path) -> None:
    """The evaluator and the loader iterate; they do not enumerate."""
    from rey_lib.repository_map.rule_families import RULE_FAMILIES

    root = Path(boundaries.__file__).parent
    family_keys = {family.config_key for family in RULE_FAMILIES}
    for name in ("boundaries.py", "records.py"):
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        literals = {node.value for node in ast.walk(tree)
                    if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        assert family_keys.isdisjoint(literals), name

    (tmp_path / "removed.js").write_text("retired();\n", encoding="utf-8")
    loaded = ScanRules.from_mapping({
        "presence_rules": [{"rule_id": "stay_removed", "forbidden_path_globs": ["removed.js"],
                            "forbidden_entry_point_globs": []}],
        "language_by_extension": {".js": "JavaScript"},
    }, RULE_FAMILIES)
    records = build_repository_map(tmp_path, loaded, None).records
    assert [(record["rule_id"], record["callee"]) for record in records
            if record["record_type"] == "architecture_violation"] == [("stay_removed", "removed.js")]
