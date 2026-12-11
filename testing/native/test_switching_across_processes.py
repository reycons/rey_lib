"""I1 (#2654): the inherited switching contract over two Processes, and a Step moved between them.

Extends ``PartSwitchContract`` (N1, #2649) -- inherited, not copied -- to a Workflow of TWO
Processes, for every kind of part (step, group, nested group, Process, Workflow), and to the
same Workflow after a Step has been moved from one Process to the other.

Approved statements the expectations follow, and nothing else:

* #2200 (S1 "Off sets every descendant Off; On sets every descendant On ... recursive through
  nested containers; ... a container's On/Off/Partial is derived from its children; previous
  descendant settings are not preserved"; S2 "a child change makes each ancestor reassess
  upward, siblings untouched; an upward change never triggers downward propagation").
  Siblings include the other Process and everything it holds.
* #2199 (the container contract: a container owns its members, and member editing -- add,
  remove, move of steps) as #1325/#2217 state a step move across Processes: the step itself is
  moved; the Workflow-wide containment follows it.

#2519 is listed on the row as applicable; its approved text concerns the applicable path, and
states nothing used here (recorded, not asserted).

NOT STATED, so not asserted: the notification count of a move; the state of a Process emptied
by a move (the model refuses an empty container, as N1 records).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from rey_lib.workflow.workflow import Workflow
from rey_lib.workflow.workflow_process import WorkflowProcess

from native.fixtures import Notifications, WorkflowFixture
from native.test_switching_contract import (ContractContainer, ContractStep,
                                            PartSwitchContract)


class TwoProcessFixture(WorkflowFixture):
    """The F1 fixture (one Application), building a Workflow of two Processes."""

    def two_processes(self, first: list[Any], second: list[Any]
                      ) -> tuple[Workflow, Notifications]:
        """A Workflow of the Processes ``p`` and ``q`` holding the two paths, observed once."""
        processes = [WorkflowProcess(name=name, application=self.application, config={},
                                     path=list(path))
                     for name, path in (("p", first), ("q", second))]
        workflow = Workflow(workflow_id=1, name="wf", enabled=True, config={},
                            processes=processes, control=SimpleNamespace(),
                            runtime=SimpleNamespace(), log=SimpleNamespace(), run_id=1)
        notifications = Notifications()
        workflow.observe(notifications)
        return workflow, notifications


class TwoProcessTopology:
    """The Workflow every test works on, with its real parts and its reference model.

    wf > [p > [outer > [inner > [a, b(Off)], c], f], q > [other > [d, e], g, h(Off)]]
    """

    def __init__(self) -> None:
        """Build the real Workflow through its constructors, and the model beside it."""
        fixture = TwoProcessFixture(*"abcdefgh")
        steps = {name: fixture.step(name, enabled=name not in "bh") for name in "abcdefgh"}
        inner = fixture.group("inner", steps["a"], steps["b"])
        outer = fixture.group("outer", inner, steps["c"])
        other = fixture.group("other", steps["d"], steps["e"])
        self.workflow, self.notifications = fixture.two_processes(
            [outer, steps["f"]], [other, steps["g"], steps["h"]])
        first, second = self.workflow.processes
        self.real: dict[str, Any] = {"wf": self.workflow, "p": first, "q": second,
                                     "outer": outer, "inner": inner, "other": other, **steps}
        leaf = {name: ContractStep(name, on=name not in "bh") for name in "abcdefgh"}
        model_inner = ContractContainer("inner", leaf["a"], leaf["b"])
        model_outer = ContractContainer("outer", model_inner, leaf["c"])
        model_other = ContractContainer("other", leaf["d"], leaf["e"])
        self.model_p = ContractContainer("p", model_outer, leaf["f"])
        self.model_q = ContractContainer("q", model_other, leaf["g"], leaf["h"])
        self.model = ContractContainer("wf", self.model_p, self.model_q)

    def mismatches(self) -> list[str]:
        """Every part whose stated behaviour differs from the contract, named."""
        return [f"{name}: {difference}" for name, part in self.real.items()
                for difference in self.model.find(name).differences(part)]

    def move_step_f_to_the_second_process(self) -> None:
        """Move step ``f`` from ``p`` to the head of ``q`` through the Workflow's public move,
        and move it in the model: the same step, now held by ``q``."""
        first, second = self.workflow.processes
        self.workflow.move_step_to_process("f", first, second, 0)
        moved = self.model_p.held.pop()
        self.model_q.held.insert(0, moved)

    def states(self, names: str) -> dict[str, tuple[bool, str]]:
        """The (setting, state) every named step states now."""
        return {name: (self.real[name].enabled, self.real[name].switch_state) for name in names}


class TwoProcesses:
    """A case that works on the Workflow of two Processes: it states how it is made, once."""

    @pytest.fixture()
    def subject(self) -> TwoProcessTopology:
        """A fresh Workflow of two Processes, with its model."""
        return TwoProcessTopology()


class TwoProcessContract(TwoProcesses, PartSwitchContract):
    """The inherited switching contract, over the Workflow of two Processes."""


class TestFirstProcessSwitch(TwoProcessContract):
    """The first Process, beside a second."""

    part_name = "p"


class TestSecondProcessSwitch(TwoProcessContract):
    """The second Process, beside a first."""

    part_name = "q"


class TestSecondProcessGroupSwitch(TwoProcessContract):
    """A group of the second Process."""

    part_name = "other"


class TestSecondProcessStepSwitch(TwoProcessContract):
    """A step of a group of the second Process."""

    part_name = "d"


class TestSecondProcessOwnStepSwitch(TwoProcessContract):
    """A step held by the second Process itself."""

    part_name = "g"


class TestFirstProcessNestedGroupSwitch(TwoProcessContract):
    """A group two levels down, in the first Process."""

    part_name = "inner"


class TestTwoProcessWorkflowSwitch(TwoProcessContract):
    """The Workflow holding two Processes."""

    part_name = "wf"


class TestOneProcessDoesNotTouchTheOther(TwoProcesses):
    """S2: siblings untouched. Another Process, and all it holds, is a sibling."""

    OTHER = {"p": "degh", "q": "abcf"}

    @pytest.mark.parametrize("switched", ["p", "q"])
    @pytest.mark.parametrize("value", [False, True])
    def test_switching_a_process_leaves_the_other_process_exactly_as_it_was(
            self, subject: TwoProcessTopology, switched: str, value: bool) -> None:
        """Every step of the other Process keeps its setting and its state; so does the Process."""
        other = "q" if switched == "p" else "p"
        names = self.OTHER[switched]
        before = subject.states(names)
        before_other = subject.real[other].switch_state

        subject.real[switched].set_enabled(value)

        assert subject.states(names) == before
        assert subject.real[other].switch_state == before_other

    def test_the_workflow_is_partial_while_its_processes_differ(
            self, subject: TwoProcessTopology) -> None:
        """S1: derived from its children -- one Process Off, the other On, is Partial."""
        subject.real["p"].set_enabled(False)
        subject.real["q"].set_enabled(True)

        assert subject.real["p"].switch_state == "off"
        assert subject.real["q"].switch_state == "on"
        assert subject.real["wf"].switch_state == "partial"

    def test_a_step_switched_in_one_process_reassesses_only_its_own_ancestors(
            self, subject: TwoProcessTopology) -> None:
        """S2: the step's containers reassess upward; the other Process is not one of them."""
        subject.real["q"].set_enabled(False)
        before_p = subject.states("abcf")

        subject.real["d"].set_enabled(True)

        assert subject.real["other"].switch_state == "partial"
        assert subject.real["q"].switch_state == "partial"
        assert subject.states("abcf") == before_p
        assert subject.real["wf"].switch_state == "partial"


class MovedStepContract(PartSwitchContract):
    """The inherited switching contract, after step ``f`` moved from ``p`` to ``q``."""

    @pytest.fixture()
    def subject(self) -> TwoProcessTopology:
        """A fresh Workflow of two Processes, with ``f`` moved to the second, and its model."""
        topology = TwoProcessTopology()
        topology.move_step_f_to_the_second_process()
        return topology


class TestMovedStepSwitch(MovedStepContract):
    """The step that moved."""

    part_name = "f"


class TestFirstProcessAfterTheMoveSwitch(MovedStepContract):
    """The Process that lost the step: switching it no longer reaches the step."""

    part_name = "p"


class TestSecondProcessAfterTheMoveSwitch(MovedStepContract):
    """The Process that took the step: switching it reaches the step."""

    part_name = "q"


class TestWorkflowAfterTheMoveSwitch(MovedStepContract):
    """The Workflow, whose Processes now hold different steps."""

    part_name = "wf"


class TestAMovedStepIsTheSameStepInItsNewProcess(TwoProcesses):
    """#2199, #1325/#2217: a move moves the step itself, and every ancestor reassesses (S2)."""

    def test_the_step_itself_is_held_by_the_destination_and_no_longer_by_the_source(
            self, subject: TwoProcessTopology) -> None:
        """Held once, by the destination, which is now its container."""
        step = subject.real["f"]
        first, second = subject.workflow.processes

        subject.move_step_f_to_the_second_process()

        assert any(one is step for one in second.contained)
        assert not any(one is step for one in first.contained)
        assert step.container is second

    def test_the_step_keeps_its_own_setting_and_both_processes_reassess(
            self, subject: TwoProcessTopology) -> None:
        """A move is not a switch (S2, no downward propagation): the step keeps its setting; the
        Processes state what they now hold."""
        subject.real["f"].set_enabled(False)
        subject.model.find("f").switch(False)
        setting = subject.real["f"].enabled

        subject.move_step_f_to_the_second_process()

        assert subject.real["f"].enabled is setting
        assert subject.mismatches() == []

    def test_a_process_left_without_a_step_that_was_its_only_off_member_reassesses(
            self, subject: TwoProcessTopology) -> None:
        """Moving the one Off step out of a Process makes that Process On (derived, S1)."""
        subject.real["f"].set_enabled(False)
        subject.real["outer"].set_enabled(True)
        assert subject.real["p"].switch_state == "partial"

        subject.move_step_f_to_the_second_process()

        assert subject.real["p"].switch_state == "on"
        assert subject.real["q"].switch_state == "partial"
