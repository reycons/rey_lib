"""F1 (#2650): the fixture builds ONE canonical Application per Workflow, and proves it.

EXPECTED BEHAVIOUR is the owner-approved statements below, not the fixture and not the
implementation:

* #2539 (Application ownership): "WorkflowStep keeps the Application it was bound to"
  and "WorkflowProcess holds the Application to which the Run is attributed"; a Step of
  one Application is not accepted by a Process of another. A Workflow built from one
  Application therefore has that one Application in every Step and in its Process.
* #2511 (Application instance answered through the container): "step.process and
  group.process (the same Application instance, None while a part is held by none)":
  every Step and Group of a built Workflow answers the Workflow's one Process.
* F1 / CX-V2: the old step builder "creates one same-named Application per successive
  Step, overwrites the retained reference and constructs the Process with the last
  Application", so it "cannot prove canonical Application identity".

``OneApplicationContract`` is the reusable contract. ``TestOneCanonicalApplication`` holds
the fixture to it for every topology. ``TestTheContractDetectsOneApplicationPerStep`` is the
negative verification: the legacy defect, kept only here, must be detected.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from rey_lib.config.applications import Application, ApplicationOperation
from rey_lib.workflow.workflow_step import WorkflowStep

from native.fixtures import WorkflowFixture

SHAPES = {
    "one step": ("a",),
    "flat steps": ("a", "b", "c"),
    "one group": (("a", "b"),),
    "nested groups": ((("a",), "b"), "c"),
    "mixed": ("a", ("b", ("c", "d")), "e"),
}


class OneApplicationContract:
    """What a Workflow built by a fixture must show about its one Application."""

    fixture_class: type = WorkflowFixture

    def ids_in(self, spec: tuple) -> list[str]:
        """Every step id the topology ``spec`` declares (a str is a step, a tuple a group)."""
        return [one for entry in spec
                for one in ([entry] if isinstance(entry, str) else self.ids_in(entry))]

    def arranged(self, spec: tuple) -> list[Any]:
        """The path of parts ``spec`` describes, built through the fixture."""
        path: list[Any] = []
        for entry in spec:
            if isinstance(entry, str):
                step = self.fixture.step(entry)
                self.steps.append(step)
                path.append(step)
            else:
                members = self.arranged(entry)
                group = self.fixture.group(f"group_{len(self.groups)}", *members)
                self.groups.append(group)
                path.append(group)
        return path

    def build(self, spec: tuple) -> None:
        """Build the Workflow of topology ``spec`` through the fixture's public interface."""
        self.fixture = self.fixture_class(*self.ids_in(spec))
        self.steps: list[WorkflowStep] = []
        self.groups: list[Any] = []
        path = self.arranged(spec)
        self.workflow, _told = self.fixture.workflow(*path)
        self.process = self.workflow.processes[0]

    def assert_steps_hold_the_application(self) -> None:
        """#2539: every Step holds the Application the fixture built."""
        for step in self.steps:
            assert step.application is self.fixture.application, (
                f"step '{step.id}' holds another Application than the fixture's")

    def assert_the_process_holds_the_application(self) -> None:
        """#2539: the Process holds the Application the fixture built."""
        assert self.process.application is self.fixture.application

    def assert_parts_answer_the_one_process(self) -> None:
        """#2511: every Step and Group of the Workflow answers its one Process."""
        for part in [*self.steps, *self.groups]:
            assert part.process is self.process

    def assert_there_is_one_application(self) -> None:
        """F1: the Steps and the Process together hold exactly one Application object."""
        held = [one.application for one in self.steps] + [self.process.application]
        assert len({id(one) for one in held}) == 1, (
            f"{len({id(one) for one in held})} distinct Applications are held")


class TestOneCanonicalApplication(OneApplicationContract):
    """The corrected fixture, for every topology."""

    @pytest.fixture(params=list(SHAPES))
    def built(self, request: pytest.FixtureRequest) -> None:
        """Build the Workflow of one topology."""
        self.build(SHAPES[request.param])

    def test_every_step_holds_the_fixture_application(self, built: None) -> None:
        """Every Step is bound to the one canonical Application."""
        self.assert_steps_hold_the_application()

    def test_the_process_holds_the_fixture_application(self, built: None) -> None:
        """The Process holds the one canonical Application."""
        self.assert_the_process_holds_the_application()

    def test_every_step_and_group_answers_the_one_process(self, built: None) -> None:
        """Every Step and Group answers the Workflow's one Process."""
        self.assert_parts_answer_the_one_process()

    def test_steps_and_process_hold_exactly_one_application(self, built: None) -> None:
        """No second Application object is held anywhere in the Workflow."""
        self.assert_there_is_one_application()


class OneApplicationPerStepFixture(WorkflowFixture):
    """The legacy defect, verbatim in behaviour (CX-V2, fixtures.py:43-58), kept only for the
    negative verification: one same-named Application per successive Step, the retained
    reference overwritten, the Process constructed with the last."""

    def __init__(self, *step_ids: str) -> None:
        """Start with no step built."""
        super().__init__(*step_ids)
        self.built: list[ApplicationOperation] = []
        self.implementations: dict[str, Any] = {}

    def step(self, step_id: str, *, enabled: bool = True) -> WorkflowStep:
        """A step of a NEW Application that also publishes the earlier steps."""
        self.built.append(ApplicationOperation(
            name=step_id,
            contract_definition={"$schema": "https://json-schema.org/draft/2020-12/schema",
                                 "type": "object"}))
        self.implementations[step_id] = lambda *_args: None
        self.application = Application(
            name="app", workflow_operations=tuple(self.built),
            approved_implementations=dict(self.implementations))
        return WorkflowStep(id=step_id, process_name="p", label=step_id, ordinal=len(self.built),
                            application=self.application, operation_name=step_id,
                            settings={}, enabled=enabled)


class ProcessOfAnEqualApplicationFixture(WorkflowFixture):
    """Negative verification of the Process check: the Process is given an Application that
    equals the fixture's (same name, operations and approvals) but is another object."""

    def workflow(self, *path: Any, **kept: Any) -> Any:
        """A Workflow whose Process holds a copy of the canonical Application."""
        canonical = self.application
        self.application = replace(canonical)
        try:
            return super().workflow(*path, **kept)
        finally:
            self.application = canonical


class TestTheContractDetectsAProcessOfAnotherApplication(OneApplicationContract):
    """Negative verification: an equal but different Application in the Process is detected."""

    fixture_class = ProcessOfAnEqualApplicationFixture

    def test_the_process_check_fails_when_the_process_holds_another_application_object(
            self) -> None:
        """Equality is not identity: the Process check fails."""
        self.build(SHAPES["flat steps"])
        self.assert_steps_hold_the_application()
        with pytest.raises(AssertionError):
            self.assert_the_process_holds_the_application()

    def test_the_cardinality_check_fails_when_the_process_holds_another_application_object(
            self) -> None:
        """Two Application objects are held by the Steps and the Process together."""
        self.build(SHAPES["flat steps"])
        with pytest.raises(AssertionError):
            self.assert_there_is_one_application()


class TestTheContractDetectsOneApplicationPerStep(OneApplicationContract):
    """Negative verification: the contract fails on the legacy defect, and only where it must."""

    fixture_class = OneApplicationPerStepFixture

    def test_the_step_check_fails_when_each_step_has_its_own_application(self) -> None:
        """Steps of earlier Applications are not the fixture's Application."""
        self.build(SHAPES["flat steps"])
        with pytest.raises(AssertionError):
            self.assert_steps_hold_the_application()

    def test_the_cardinality_check_fails_when_each_step_has_its_own_application(self) -> None:
        """More than one Application object is held."""
        self.build(SHAPES["flat steps"])
        with pytest.raises(AssertionError):
            self.assert_there_is_one_application()

    def test_the_legacy_defect_escaped_because_the_process_holds_the_last_application(
            self) -> None:
        """Why the old tests could not see it: the Process holds the retained last Application."""
        self.build(SHAPES["flat steps"])
        self.assert_the_process_holds_the_application()
        self.assert_parts_answer_the_one_process()
