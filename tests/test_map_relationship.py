"""The relationships of one Map own their meaning (#1491, #1482 D3).

Each concrete relationship -- an index reference, a foreign key, one of its column
pairs, a derivation -- owns its canonical identity, its ends, its kind and its
details; never how it is drawn. The Map retains each by its identity.
"""

from __future__ import annotations

import ast
from pathlib import Path

import rey_lib.inferred_architecture as package
from rey_lib.db.database_objects import DatabaseForeignKey, DatabaseObjectIdentity
from rey_lib.inferred_architecture.map_relationship import (
    AreaLink, ArchitectureRelationship, Derivation, ForeignKey, ForeignKeyColumn,
    IndexReference, MapRelationship,
)
from rey_lib.repository_map.indexed_database_object import IndexedDatabaseObject
from tests.test_object_map import _schema


def _key() -> DatabaseForeignKey:
    """control.run_log's key to control.run, over two columns."""
    return DatabaseForeignKey(
        name="run_log_run_fk",
        table=DatabaseObjectIdentity(connection="c", catalog="rey", schema="control",
                                     name="run_log"),
        columns=("run_id", "step"), referenced_schema="control", referenced_table="run",
        referenced_columns=("id", "step"))


def test_an_index_reference_is_the_reads_own_relationship() -> None:
    """Its identity and ends are the read's own ids; its operations say whether it
    changes data (#1477)."""
    writes = IndexReference.read({"id": "reference:7", "source": "db:3", "target": "db:2",
                                  "kind": "write", "operations": ["insert"],
                                  "statements": [{"path": "1", "line": 4}]})
    reads = IndexReference.read({"id": "reference:8", "source": "db:3", "target": "db:2",
                                 "kind": "read", "operations": ["select"]})
    assert writes.identity == ("index_reference", "reference:7")
    assert (writes.source, writes.target) == ("db:3", "db:2")
    assert writes.changes_data and not reads.changes_data
    assert writes.details()["statements"] == [{"path": "1", "line": 4}]


def test_a_foreign_key_and_its_column_pairs_are_identified_canonically() -> None:
    """The key by its table and name; a pair by the key and its two columns -- never a
    drawn id (#1491 Q3)."""
    key = _key()
    assert ForeignKey(key).identity == ("foreign_key", "control", "run_log", "run_log_run_fk")
    assert ForeignKey(key).target == ("control", "run")
    pairs = ForeignKeyColumn.pairs(key)
    assert [one.identity for one in pairs] == [
        ("foreign_key_column", "control", "run_log", "run_log_run_fk", "run_id", "id"),
        ("foreign_key_column", "control", "run_log", "run_log_run_fk", "step", "step")]
    assert (pairs[0].source, pairs[0].target) == (("control", "run_log", "run_id"),
                                                  ("control", "run", "id"))
    assert pairs[1].details() == {"constraint": "run_log_run_fk", "columns": ["step"],
                                  "referenced_columns": ["step"]}


def test_a_derivation_is_the_lineage_reads_own_step() -> None:
    """Its identity is the index's id for the step; its ends the members it joins."""
    step = Derivation.read({"id": "reference:41", "source": "db:22", "target": "db:31",
                            "kind": "derivation_input",
                            "evidence": [{"fact_source": "sql", "resolution": "resolved",
                                          "evidence": "b.name"}]})
    assert step.identity == ("derivation", "reference:41")
    assert (step.source, step.target) == ("db:22", "db:31")
    assert step.details()["reference_kind"] == "derivation_input"


def test_architecture_relationships_are_their_reads_own_relationships() -> None:
    """#1699: a relationship between logical objects and a link between areas, each read
    from its published row -- identity, direction, counts and keys kept -- its ends the
    canonical identities of the objects or areas it joins, never a drawn id."""
    linked = ArchitectureRelationship.read({
        "canonical_object_id": 1, "object_key": "rey_lib:Alpha",
        "linked_canonical_object_id": 3, "linked_object_key": "rey_lib:Gamma",
        "is_direct": False, "entry_count": 2, "entry_code_symbol_ids": [71, 72]})
    link = AreaLink.read({"from_area_id": 10, "from_area_label": "Core", "to_area_id": 20,
                          "to_area_label": "Edge", "relationship_count": 3,
                          "direct_relationship_count": 1})
    assert linked.identity == ("architecture_relationship", 1, 3)
    assert (linked.source, linked.target) == (("canonical_object", 1), ("canonical_object", 3))
    assert linked.details() == {"object_key": "rey_lib:Alpha",
                                "linked_object_key": "rey_lib:Gamma", "is_direct": False,
                                "entry_count": 2, "entry_code_symbol_ids": [71, 72]}
    assert link.identity == ("area_link", 10, 20)
    assert (link.source, link.target) == (("inferred_architecture_area", 10),
                                          ("inferred_architecture_area", 20))
    assert (link.relationship_count, link.direct_relationship_count) == (3, 1)


def test_the_map_retains_one_relationship_per_identity() -> None:
    """A relationship met again is the one the map already holds (#1491 Q4)."""
    held = _schema()
    first = held.hold_relationship(ForeignKey(_key()))
    again = held.hold_relationship(ForeignKey(_key()))
    assert again is first
    assert held.relationship(first.identity) is first
    assert held.relationship(("foreign_key", "control", "run", "none")) is None


def test_every_concrete_relationship_states_the_common_contract() -> None:
    """Identity, ends and details on every concrete relationship."""
    for concrete in (IndexReference, ForeignKey, ForeignKeyColumn, Derivation,
                     ArchitectureRelationship, AreaLink):
        assert issubclass(concrete, MapRelationship)
        for member in ("identity", "source", "target", "details"):
            assert member in concrete.__dict__, (concrete.__name__, member)


def test_an_indexed_member_is_its_objects_and_its_node_is_its_identity() -> None:
    """The index's published member (#1491 Q6): owned by its indexed object, identified
    by its published node, its details what the index publishes of it."""
    owner = IndexedDatabaseObject("risk", "exposure", "view")
    member = owner.member("db:31", "transform", "book_name", expression="b.name",
                          language="sql")
    assert member.owner is owner and member.identity == "db:31"
    assert member.details() == {"member_kind": "transform", "name": "book_name",
                                "object": "risk.exposure", "object_type": "view",
                                "data_type": "", "ordinal": None, "mode": "",
                                "expression": "b.name", "language": "sql"}


def test_the_map_retains_one_member_per_node() -> None:
    """A member met again -- in another read -- is the one the map already holds."""
    held = _schema()
    owner = IndexedDatabaseObject("risk", "books", "table")
    first = held.hold_member(owner.member("db:22", "column", "name", data_type="text"))
    assert held.hold_member(owner.member("db:22", "column", "name")) is first
    assert held.member("db:22") is first and held.member("db:99") is None


def test_a_transforms_role_is_its_members_published_mode() -> None:
    """The role is the member's own (#1491 Q6): never a derivation's, and never read again
    from the read rows once the member is held."""
    from dataclasses import fields

    assert "role" not in {one.name for one in fields(Derivation)}
    assert 'one["role"]' not in (Path(package.__file__).parent / "object_map.py").read_text()


def test_the_relationship_module_depends_on_no_map_module() -> None:
    """It knows neither the map, its readings nor how anything is drawn (#1491 Q1)."""
    tree = ast.parse((Path(package.__file__).parent / "map_relationship.py").read_text())
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    for forbidden in ("object_map", "readings", "map_presentation"):
        assert not any(str(name).endswith(forbidden) for name in imported), forbidden
