"""I3 (#2656): a switch during and after a direction, limited to what the owner has stated.

Approved statements the expectations follow, and nothing else:

* #2512 (CI-2) and its independent review #2535 (PASS): the Workflow owns the refusal of an edit
  while it directs; an attached Step delegates to it (``set_enabled`` is refused while its
  Workflow directs); a detached Step remains editable. The row's own scope: assert the refusal
  and the preservation of state only -- no error wording.
* #2200 S1 (the inherited switching contract) for a switch AFTER a direction: nothing in S1 makes
  a switch depend on whether a direction has run; the contract is inherited unchanged over a
  Workflow that has been directed to its end.

MISSING STATEMENTS (listed, so nothing is asserted from them; recorded on row #2656):
M1 -- the wording of the refusal (no wording authority); M2 -- whether a refused switch tells
the Workflow observers, and how many times; M3 -- what a switch does when it arrives from
ANOTHER thread while a direction runs (the host answers operate commands on pool threads; the
approved statements state the refusal, not its behaviour under a race); M4 -- whether a switch
is refused between the end of one direction and the start of the next (only "while it
directs" and "after" under S1 are stated); M5 -- the effect of a switch on a step that has
already run, on its run state.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import pytest

from rey_lib.config.applications import Application, ApplicationOperation
from rey_lib.errors.error_utils import AppError
from tests.conftest import make_db_run_log
from tests.support.workflow_runs import RecordingControl

from native.fixtures import WorkflowFixture
from native.test_switching_contract import ContractContainer, ContractStep, PartSwitchContract

_SCHEMA = "https://json-schema.org/draft/2020-12/schema"
NAMES = ("a", "b", "c", "d", "e", "f", "inner", "outer", "other", "p", "wf")


class Attempt:
    """What one attempt to switch a part Off, made while a direction runs, saw and met."""

    def __init__(self, target: str) -> None:
        """The part, by name, the attempt is made on; nothing attempted yet."""
        self.target = target
        self.parts: dict[str, Any] = {}
        self.workflow: Optional[Any] = None
        self.attempted = 0
        self.saw_directing: Optional[bool] = None
        self.outcome: Optional[BaseException] = None
        self.before: dict[str, tuple[bool, str]] = {}
        self.after: dict[str, tuple[bool, str]] = {}

    def snapshot(self) -> dict[str, tuple[bool, str]]:
        """The (setting, state) every part states now."""
        return {name: (part.enabled, part.switch_state) for name, part in self.parts.items()}

    def __call__(self, *_arguments: Any) -> None:
        """The operation every step performs: the first one to run makes the attempt."""
        self.attempted += 1
        if self.attempted > 1:
            return
        self.saw_directing = self.workflow.directing
        self.before = self.snapshot()
        try:
            self.parts[self.target].set_enabled(False)
        except AppError as refusal:
            self.outcome = refusal
        self.after = self.snapshot()


class AttemptingFixture(WorkflowFixture):
    """The F1 fixture (one Application), whose every step performs ``attempt``."""

    def __init__(self, attempt: Attempt, *step_ids: str) -> None:
        """Build the one Application so that each step id is performed by ``attempt``."""
        super().__init__(*step_ids)
        self.application = Application(
            name="app",
            workflow_operations=tuple(
                ApplicationOperation(name=one,
                                     contract_definition={"$schema": _SCHEMA, "type": "object"})
                for one in step_ids),
            approved_implementations={one: attempt for one in step_ids})


class DirectedWorkflow:
    """wf > p > [outer > [inner > [a, b(Off)], c], other > [d, e], f], directed once.

    The attempt to switch ``target`` Off is made by the first step the direction performs.
    """

    def __init__(self, target: str, where: Path) -> None:
        """Build through the constructors, then direct the Workflow to its end."""
        self.attempt = Attempt(target)
        fixture = AttemptingFixture(self.attempt, *"abcdef")
        steps = {name: fixture.step(name, enabled=name != "b") for name in "abcdef"}
        inner = fixture.group("inner", steps["a"], steps["b"])
        outer = fixture.group("outer", inner, steps["c"])
        other = fixture.group("other", steps["d"], steps["e"])
        self.workflow, _told = fixture.workflow(
            outer, other, steps["f"], control=RecordingControl(), log=make_db_run_log(where))
        self.attempt.workflow = self.workflow
        self.attempt.parts = {"wf": self.workflow, "p": self.workflow.processes[0],
                              "outer": outer, "inner": inner, "other": other, **steps}
        self.settled = self.workflow.direct()


class TestAnEditDuringADirectionIsRefused:
    """#2512, #2535: the Workflow refuses an edit of a part while it directs."""

    @pytest.fixture(params=["a", "c", "inner", "other", "p", "wf"])
    def directed(self, request: pytest.FixtureRequest, tmp_path: Path) -> DirectedWorkflow:
        """A Workflow directed once, with a switch of the named part attempted during it."""
        return DirectedWorkflow(request.param, tmp_path)

    def test_the_attempt_is_made_while_the_workflow_directs(
            self, directed: DirectedWorkflow) -> None:
        """The precondition: the Workflow states that it is directing when the attempt is made."""
        assert directed.attempt.saw_directing is True

    def test_the_switch_is_refused_with_an_apperror(self, directed: DirectedWorkflow) -> None:
        """Refused: an AppError, whatever its wording."""
        assert isinstance(directed.attempt.outcome, AppError)

    def test_every_part_keeps_its_setting_and_its_state(self, directed: DirectedWorkflow) -> None:
        """Nothing changed by the refused switch: every part states what it stated before."""
        assert directed.attempt.after == directed.attempt.before

    def test_the_direction_is_not_stopped_by_the_attempt(self, directed: DirectedWorkflow) -> None:
        """The direction ends as a direction does: it answers, and the Workflow no longer
        directs."""
        assert directed.settled is not None
        assert directed.workflow.directing is False


class TestADetachedStepRemainsEditable:
    """#2512, #2535: a step no Workflow holds is edited as it always was."""

    def test_a_detached_step_is_switched(self) -> None:
        """No Workflow, no refusal."""
        step = WorkflowFixture("a").step("a")

        step.set_enabled(False)

        assert step.enabled is False
        assert step.switch_state == "off"


class DirectedTopology:
    """The N1 topology, after one complete direction.

    wf > p > [outer > [inner > [a, b(Off)], c], other > [d, e], f]; the model beside it is the
    N1 reference model: a direction changes no part's setting.
    """

    def __init__(self, where: Path) -> None:
        """Build through the constructors, direct the Workflow to its end, and build the model."""
        fixture = WorkflowFixture(*"abcdef")
        steps = {name: fixture.step(name, enabled=name != "b") for name in "abcdef"}
        inner = fixture.group("inner", steps["a"], steps["b"])
        outer = fixture.group("outer", inner, steps["c"])
        other = fixture.group("other", steps["d"], steps["e"])
        self.workflow, self.notifications = fixture.workflow(
            outer, other, steps["f"], control=RecordingControl(), log=make_db_run_log(where))
        self.real: dict[str, Any] = {
            "wf": self.workflow, "p": self.workflow.processes[0], "outer": outer,
            "inner": inner, "other": other, **steps}
        leaf = {name: ContractStep(name, on=name != "b") for name in "abcdef"}
        model_inner = ContractContainer("inner", leaf["a"], leaf["b"])
        model_outer = ContractContainer("outer", model_inner, leaf["c"])
        model_other = ContractContainer("other", leaf["d"], leaf["e"])
        model_p = ContractContainer("p", model_outer, model_other, leaf["f"])
        self.model = ContractContainer("wf", model_p)
        self.directed = self.workflow.direct()

    def mismatches(self) -> list[str]:
        """Every part whose stated behaviour differs from the contract, named."""
        return [f"{name}: {difference}" for name, part in self.real.items()
                for difference in self.model.find(name).differences(part)]


class AfterADirectionContract(PartSwitchContract):
    """The inherited switching contract (S1), over a Workflow that has been directed."""

    @pytest.fixture()
    def subject(self, tmp_path: Path) -> DirectedTopology:
        """A fresh Workflow, directed once, with its model."""
        topology = DirectedTopology(tmp_path)
        assert topology.directed is not None
        return topology

    def test_the_direction_changed_no_setting(self, subject: DirectedTopology) -> None:
        """The precondition: the model, which states the settings, still describes every part."""
        assert subject.mismatches() == []


class TestAStepSwitchAfterADirection(AfterADirectionContract):
    """A step of a group."""

    part_name = "d"


class TestAGroupSwitchAfterADirection(AfterADirectionContract):
    """A group holding a group."""

    part_name = "outer"


class TestAProcessSwitchAfterADirection(AfterADirectionContract):
    """The Process."""

    part_name = "p"


class TestAWorkflowSwitchAfterADirection(AfterADirectionContract):
    """The Workflow."""

    part_name = "wf"
