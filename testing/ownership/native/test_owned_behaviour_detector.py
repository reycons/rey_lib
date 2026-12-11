"""Contract cases from CI-16, C5-1 through C5-11 and failure #219."""

from pathlib import Path

import pytest
from astroid import MANAGER

from native.ownership_detector import ApprovedOwnership, OwnedBehaviourDetector


class TestOwnershipContracts:
    @pytest.mark.parametrize("variant", ["different", "same_and_unrelated", "stub"])
    def test_explicit_inheritance_detects_any_local_declaration(
        self, tmp_path, monkeypatch, variant,
    ):
        monkeypatch.syspath_prepend(str(tmp_path))
        MANAGER.clear_cache()
        body = {"different": "return 2", "same_and_unrelated": "return 1", "stub": "pass"}[variant]
        (tmp_path / "c5_contract.py").write_text(
            "class Owner:\n    def total(self): return 1\n"
            "class Between(Owner): pass\n"
            f"class Child(Between):\n    def total(self): {body}\n"
            "class Unrelated:\n    def total(self): return 1\n",
        )
        detector = OwnedBehaviourDetector(tmp_path)
        contract = ApprovedOwnership("total", "c5_contract.Owner", "#2521 analogue",
                                     must_inherit=("c5_contract.Child",))
        verdict = detector.verdict([contract])
        assert [(v.owner, v.classes, v.source) for v in verdict.violations] == [
            (contract.owner, contract.must_inherit, contract.source),
        ]
        assert not verdict.passed

    def test_authorized_specialization_can_pass_the_complete_verdict(self, tmp_path, monkeypatch):
        monkeypatch.syspath_prepend(str(tmp_path))
        MANAGER.clear_cache()
        (tmp_path / "c5_allowed.py").write_text(
            "class Owner:\n    def total(self): return 1\n"
            "class Child(Owner):\n    def total(self): return 1\n",
        )
        detector = OwnedBehaviourDetector(tmp_path)
        approved = ApprovedOwnership("total", "c5_allowed.Owner", "approved specialization",
                                     specializations=("c5_allowed.Child",))
        assert detector.verdict([approved]).passed

    def test_approved_owner_must_supply_the_effective_inherited_method(self, tmp_path, monkeypatch):
        monkeypatch.syspath_prepend(str(tmp_path))
        MANAGER.clear_cache()
        source = (
            "class Owner:\n    def total(self): return 1\n"
            "class Other:\n    def total(self): return 2\n"
            "class Child(Other, Owner): pass\n"
        )
        fixture = {}
        exec(source, fixture)
        assert fixture["Child"]().total() == 2
        (tmp_path / "c5_mro.py").write_text(source)
        contract = ApprovedOwnership(
            "total", "c5_mro.Owner", "must inherit approved method", must_inherit=("c5_mro.Child",),
        )
        verdict = OwnedBehaviourDetector(tmp_path).verdict([contract])
        assert [item.classes for item in verdict.violations] == [contract.must_inherit]
        assert not verdict.passed

    @pytest.mark.parametrize("body", [
        "return super().total() + 1",
        "return __class__.amount(self) + 1",
        "return self.__amount() + 1",
    ], ids=["super", "class-bound", "private-name"])
    def test_uncertain_same_text_requires_review_even_with_different_behavior(
        self, tmp_path, monkeypatch, body,
    ):
        monkeypatch.syspath_prepend(str(tmp_path))
        MANAGER.clear_cache()
        source = (
            "class Base:\n    def total(self): return 10\n"
            "class Owner(Base):\n"
            "    def amount(self): return 10\n"
            "    def __amount(self): return 10\n"
            f"    def total(self): {body}\n"
            "class Child(Owner):\n"
            "    def amount(self): return 11\n"
            "    def __amount(self): return 11\n"
            f"    def total(self): {body}\n"
        )
        fixture = {}
        exec(source, fixture)  # Local test fixture only, independent native Python oracle.
        instance = fixture["Child"]()
        assert (fixture["Owner"].total(instance), instance.total()) == (11, 12)
        (tmp_path / "c5_uncertain.py").write_text(source)
        detector = OwnedBehaviourDetector(tmp_path)
        verdict = detector.verdict([
            ApprovedOwnership("total", "c5_uncertain.Owner", "owner only"),
        ])
        assert verdict.violations == ()
        assert [item.classes for item in verdict.reviews] == [("c5_uncertain.Child",)]
        assert not verdict.passed

    def test_absent_contract_cannot_certify_advisory_candidates(self, tmp_path, monkeypatch):
        monkeypatch.syspath_prepend(str(tmp_path))
        MANAGER.clear_cache()
        (tmp_path / "c5_candidates.py").write_text(
            "class Base:\n    def identity(self): return id(self)\n"
            "class Near(Base):\n    def available(self): return True\n"
            "class Far(Base):\n    def available(self): return True\n",
        )
        detector = OwnedBehaviourDetector(tmp_path)
        candidate, = [item for item in detector.candidates() if item.method == "available"]
        assert candidate.ancestor == "c5_candidates.Base"
        assert candidate.classes == ("c5_candidates.Far", "c5_candidates.Near")
        assert not detector.verdict([]).passed
        identity = ApprovedOwnership("identity", "c5_candidates.Base", "identity only")
        assert detector.verdict([identity]).passed

    def test_bridge_cannot_create_a_common_ancestor_for_all_classes(self, tmp_path, monkeypatch):
        monkeypatch.syspath_prepend(str(tmp_path))
        MANAGER.clear_cache()
        (tmp_path / "c5_bridge.py").write_text(
            "class A: pass\nclass B: pass\n"
            "class Left(A):\n    def run(self): return 1\n"
            "class Bridge(A, B):\n    def run(self): return 1\n"
            "class Right(B):\n    def run(self): return 1\n",
        )
        assert {(one.ancestor, one.classes) for one in OwnedBehaviourDetector(tmp_path).candidates()} == {
            ("c5_bridge.A", ("c5_bridge.Bridge", "c5_bridge.Left")),
            ("c5_bridge.B", ("c5_bridge.Bridge", "c5_bridge.Right")),
        }


class TestAstroidIdentity:
    @pytest.mark.parametrize("declaration, base", [
        ("from c5_remote import Owner", "Owner"),
        ("from c5_remote import Owner as Imported", "Imported"),
        ("import c5_remote", "c5_remote.Owner"),
        ("import c5_remote as remote", "remote.Owner"),
    ], ids=["bare", "bare-alias", "qualified", "qualified-alias"])
    def test_resolved_external_owner_does_not_capture_scanned_names(
        self, tmp_path, monkeypatch, declaration, base,
    ):
        scan = tmp_path / "scan"
        outside = tmp_path / "outside"
        scan.mkdir()
        outside.mkdir()
        monkeypatch.syspath_prepend(str(outside))
        monkeypatch.syspath_prepend(str(scan))
        MANAGER.clear_cache()
        (outside / "c5_remote.py").write_text("class Owner:\n    def total(self): return 11\n")
        (scan / "c5_local.py").write_text("class Owner:\n    def total(self): return 1\n")
        (scan / "c5_parts.py").write_text(
            f"{declaration}\nclass Child({base}):\n    def total(self): return 2\n",
        )
        detector = OwnedBehaviourDetector(scan)
        owner = ApprovedOwnership("total", "c5_local.Owner", "local owner")
        assert detector.verdict([owner]).passed
        invalid = ApprovedOwnership("total", owner.owner, "wrong ancestry",
                                    must_inherit=("c5_parts.Child",))
        with pytest.raises(ValueError, match="descendant"):
            detector.verdict([invalid])

    @pytest.mark.parametrize("declaration, base", [
        ("from .owner import Owner", "Owner"),
        ("from .owner import Owner as Imported", "Imported"),
        ("from . import owner", "owner.Owner"),
    ], ids=["relative-bare", "relative-alias", "relative-qualified"])
    def test_real_imports_reach_the_declared_module_owner(self, tmp_path, monkeypatch,
                                                         declaration, base):
        pkg = tmp_path / "c5_internal"
        pkg.mkdir()
        (pkg / "__init__.py").touch()
        (pkg / "owner.py").write_text("class Owner:\n    def total(self): return 1\n")
        (pkg / "parts.py").write_text(
            f"{declaration}\nclass Child({base}):\n    def total(self): return 2\n",
        )
        monkeypatch.syspath_prepend(str(tmp_path))
        MANAGER.clear_cache()
        contract = ApprovedOwnership("total", "c5_internal.owner.Owner", "within the scan",
                                     must_inherit=("c5_internal.parts.Child",))
        verdict = OwnedBehaviourDetector(pkg).verdict([contract])
        assert [item.classes for item in verdict.violations] == [contract.must_inherit]

    @pytest.mark.parametrize("base", ["Missing", "alias.Owner", "Imported", "Intermediate"])
    def test_unresolved_relevant_identity_blocks_without_inventing_lineage(
        self, tmp_path, monkeypatch, base,
    ):
        monkeypatch.syspath_prepend(str(tmp_path))
        MANAGER.clear_cache()
        (tmp_path / "c5_unknown.py").write_text(
            "from missing_c5_dependency import Owner as Imported\n"
            "class Owner:\n    def total(self): return 1\n"
            "class Intermediate(Missing): pass\n"
            f"class Child({base}):\n    def total(self): return 2\n",
        )
        detector = OwnedBehaviourDetector(tmp_path)
        contract = ApprovedOwnership("total", "c5_unknown.Owner", "approved owner")
        verdict = detector.verdict([contract])
        assert verdict.violations == ()
        assert "c5_unknown.Child" in verdict.unresolved
        assert not verdict.passed

    def test_unresolved_identity_blocks_a_named_inheritance_requirement(self, tmp_path, monkeypatch):
        monkeypatch.syspath_prepend(str(tmp_path))
        MANAGER.clear_cache()
        (tmp_path / "c5_partial.py").write_text(
            "class Owner:\n    def total(self): return 1\n"
            "class Child(Owner, Missing):\n    def total(self): return 2\n",
        )
        contract = ApprovedOwnership("total", "c5_partial.Owner", "explicit requirement",
                                     must_inherit=("c5_partial.Child",))
        verdict = OwnedBehaviourDetector(tmp_path).verdict([contract])
        assert verdict.violations == ()
        assert verdict.unresolved == ("c5_partial.Child",)
        assert not verdict.passed

    def test_unknown_approved_reference_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.syspath_prepend(str(tmp_path))
        (tmp_path / "c5_present.py").write_text("class Owner:\n    def total(self): return 1\n")
        MANAGER.clear_cache()
        detector = OwnedBehaviourDetector(tmp_path)
        with pytest.raises(ValueError, match="outside the analysed classes"):
            detector.verdict([ApprovedOwnership("total", "other.Owner", "wrong owner")])

    def test_same_class_name_in_two_scanned_modules_has_two_identities(self, tmp_path, monkeypatch):
        monkeypatch.syspath_prepend(str(tmp_path))
        MANAGER.clear_cache()
        (tmp_path / "c5_first.py").write_text("class Owner:\n    def total(self): return 1\n")
        (tmp_path / "c5_second.py").write_text("class Owner:\n    def total(self): return 2\n")
        (tmp_path / "c5_descendant.py").write_text(
            "from c5_second import Owner\nclass Child(Owner):\n    def total(self): return 3\n",
        )
        detector = OwnedBehaviourDetector(tmp_path)
        assert detector.verdict([ApprovedOwnership("total", "c5_first.Owner", "first")]).passed
        second = ApprovedOwnership("total", "c5_second.Owner", "second",
                                    must_inherit=("c5_descendant.Child",))
        verdict = detector.verdict([second])
        assert [item.owner for item in verdict.violations] == ["c5_second.Owner"]

    def test_ambiguous_base_is_an_unresolved_identity(self, tmp_path, monkeypatch):
        monkeypatch.syspath_prepend(str(tmp_path))
        MANAGER.clear_cache()
        (tmp_path / "c5_ambiguous.py").write_text(
            "class Owner:\n    def total(self): return 1\n"
            "class Other: pass\n"
            "if unknown_runtime_condition:\n    Base = Owner\nelse:\n    Base = Other\n"
            "class Child(Base):\n    def total(self): return 2\n",
        )
        contract = ApprovedOwnership("total", "c5_ambiguous.Owner", "approved owner")
        verdict = OwnedBehaviourDetector(tmp_path).verdict([contract])
        assert verdict.unresolved == ("c5_ambiguous.Child",)
        assert verdict.violations == ()
        assert not verdict.passed


class TestCI16History:
    @pytest.mark.parametrize("revision", ["before", "after"])
    def test_historical_ci16_uses_the_approved_owner(self, monkeypatch, revision):
        root = Path(__file__).resolve().parents[1] / "archives" / revision
        monkeypatch.syspath_prepend(str(root))
        MANAGER.clear_cache()
        contract = ApprovedOwnership(
            "fields",
            "rey_lib.workflow.workflow_step.WorkflowPart",
            "Rey #2521 / CI-16",
            must_inherit=(
                "rey_lib.workflow.workflow.Workflow",
                "rey_lib.workflow.workflow_process.WorkflowProcess",
                "rey_lib.workflow.workflow_step.WorkflowStep",
            ),
        )
        verdict = OwnedBehaviourDetector(root / "rey_lib/workflow").verdict([contract])
        if revision == "before":
            assert [(item.method, item.classes) for item in verdict.violations] == [
                ("fields", contract.must_inherit),
            ]
            assert not verdict.passed
        else:
            assert verdict.passed, verdict
