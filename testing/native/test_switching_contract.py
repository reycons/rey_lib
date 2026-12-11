"""The Workflow switching contract (#2200, #2634), tested through public interfaces only.

EXPECTED BEHAVIOUR is the owner-approved contract and nothing else. Each line of the reference
model below cites the approved sentence it states. Where the approved text is silent the model
REFUSES (``NotEstablished``) or does not compare; it never assumes.

APPROVED SENTENCES (rows #2200 and #2634):

* S1 (#2200, APPROVED CONTRACT 2026-12-10): "Off sets every descendant Off; On sets every
  descendant On; clicking a Partial container sets it and every descendant On; recursive
  through nested containers; children can then be switched independently; a container's
  On/Off/Partial is derived from its children; previous descendant settings are not preserved."
* S2 (#2200, OWNER CORRECTION 2026-12-05, restored by S1): "On all children On; Off all children
  Off; Partial mixed or any Partial child; leaf On/Off ... a child change makes each ancestor
  reassess upward, siblings untouched; an upward change never triggers downward propagation."
* S3 (#2200 APPROVED CONTRACT and #2634 acceptance): "one completed container switch = one
  Workflow notification = one host publication"; "one container switch produces one completed
  host projection".
* S4 (#2634, quoting O17): "no duplicate notification mechanism".

NOT STATED, so not asserted (recorded on row #2649):

* the state of an empty container (S1/S2 derive state from children; an empty container has
  none; the earlier "an empty container its own setting" was superseded);
* the configured (own) ``enabled`` of a container beside its derived state (the 2026-12-10
  OWNER DIRECTION that stated it was superseded by S1; S1 states only On/Off/Partial);
* that a switch which changes nothing tells the Workflow once or not at all;
* that a STEP switch tells the Workflow exactly once (S3 states container switches; S4 bounds a
  step to no duplicate).

``PartSwitchContract`` is the reusable base contract: every part kind inherits it once and the
derived classes add only what is specialised. ``SwitchingMachine`` verifies sequences of
switches against the model with Hypothesis stateful testing.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional

import pytest
from hypothesis import settings, strategies
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from native.fixtures import WorkflowFixture


class NotEstablished(Exception):
    """The approved contract does not state this, so the model does not answer it."""


class ContractPart:
    """One part of the reference model: the behaviour a step and a container share (S1, S2)."""

    def __init__(self, name: str) -> None:
        """Name the part."""
        self.name = name

    def steps(self) -> list["ContractStep"]:
        """Every step this part is or holds."""
        raise NotImplementedError

    def switch(self, value: bool) -> bool:
        """S1: set every step this part is or holds; whether anything changed."""
        changed = any(step.on != value for step in self.steps())
        for step in self.steps():
            step.on = value
        return changed

    @property
    def state(self) -> str:
        """S1/S2: On all On, Off all Off, Partial otherwise, over every step it is or holds."""
        on = [step.on for step in self.steps()]
        return "on" if all(on) else "off" if not any(on) else "partial"

    def differences(self, real: Any) -> list[str]:
        """What the real part states that the contract does not."""
        raise NotImplementedError

    def allowed_notifications(self, changed: bool) -> range:
        """How many Workflow notifications one switch of this part may tell."""
        raise NotImplementedError

    def find(self, name: str) -> Optional["ContractPart"]:
        """The part of that name within this one."""
        return self if self.name == name else None


class ContractStep(ContractPart):
    """A leaf: On or Off (S2 "leaf On/Off")."""

    def __init__(self, name: str, on: bool = True) -> None:
        """A step with its own setting."""
        super().__init__(name)
        self.on = on

    def steps(self) -> list["ContractStep"]:
        """A step is its own step."""
        return [self]

    def differences(self, real: Any) -> list[str]:
        """The step's setting and its state are both stated (S2)."""
        found = []
        if real.enabled != self.on:
            found.append(f"enabled {real.enabled} / contract {self.on}")
        if real.switch_state != self.state:
            found.append(f"state {real.switch_state} / contract {self.state}")
        return found

    def allowed_notifications(self, changed: bool) -> range:
        """S4 only: no duplicate, so at most one; exactly-once for a step is not stated."""
        return range(0, 2)


class ContractContainer(ContractPart):
    """A container: its state is derived from what it holds (S1)."""

    def __init__(self, name: str, *held: ContractPart) -> None:
        """A container of parts."""
        super().__init__(name)
        self.held = list(held)

    def steps(self) -> list[ContractStep]:
        """Every step it holds; an empty container has none and the contract is silent."""
        if not self.held:
            raise NotEstablished(
                f"'{self.name}' holds nothing: the state of an empty container is not stated")
        return [step for one in self.held for step in one.steps()]

    def differences(self, real: Any) -> list[str]:
        """Only the derived state is stated (S1); the configured setting is not compared."""
        if real.switch_state != self.state:
            return [f"state {real.switch_state} / contract {self.state}"]
        return []

    def allowed_notifications(self, changed: bool) -> range:
        """S3: a container switch that changed something tells exactly once; none else stated
        beyond S4's no-duplicate bound."""
        return range(1, 2) if changed else range(0, 2)

    def find(self, name: str) -> Optional[ContractPart]:
        """The part of that name within this one."""
        if self.name == name:
            return self
        return next((found for one in self.held
                     if (found := one.find(name)) is not None), None)


class Topology:
    """The Workflow every test works on, with its real parts and its reference model.

    wf > p > [outer > [inner > [a, b(Off)], c], other > [d, e], f]
    """

    def __init__(self) -> None:
        """Build the real Workflow through its constructors, and the model beside it."""
        fixture = WorkflowFixture(*"abcdef")
        steps = {name: fixture.step(name, enabled=name != "b") for name in "abcdef"}
        inner = fixture.group("inner", steps["a"], steps["b"])
        outer = fixture.group("outer", inner, steps["c"])
        other = fixture.group("other", steps["d"], steps["e"])
        self.workflow, self.notifications = fixture.workflow(outer, other, steps["f"])
        self.real: dict[str, Any] = {
            "wf": self.workflow, "p": self.workflow.processes[0], "outer": outer,
            "inner": inner, "other": other, **steps}
        leaf = {name: ContractStep(name, on=name != "b") for name in "abcdef"}
        model_inner = ContractContainer("inner", leaf["a"], leaf["b"])
        model_outer = ContractContainer("outer", model_inner, leaf["c"])
        model_other = ContractContainer("other", leaf["d"], leaf["e"])
        model_p = ContractContainer("p", model_outer, model_other, leaf["f"])
        self.model = ContractContainer("wf", model_p)

    def mismatches(self) -> list[str]:
        """Every part whose stated behaviour differs from the contract, named."""
        return [f"{name}: {difference}" for name, part in self.real.items()
                for difference in self.model.find(name).differences(part)]


class TestTheModelStatesOnlyWhatTheContractStates:
    """N1 (#2649): the reference model refuses or abstains where #2200/#2634 are silent."""

    def test_an_empty_container_has_no_modelled_state(self) -> None:
        """Neither its state nor a switch of it is answered: the contract does not state them."""
        empty = ContractContainer("empty")
        with pytest.raises(NotEstablished, match="empty"):
            empty.state
        with pytest.raises(NotEstablished, match="empty"):
            empty.switch(True)

    def test_a_container_that_holds_only_an_empty_container_is_not_modelled(self) -> None:
        """The silence is not hidden by nesting."""
        with pytest.raises(NotEstablished, match="inner"):
            ContractContainer("outer", ContractContainer("inner")).state

    def test_an_empty_container_is_not_mistaken_for_a_step(self) -> None:
        """The scratch model treated a part that holds nothing as a leaf On or Off."""
        assert not hasattr(ContractContainer("empty"), "on")

    def test_a_containers_configured_setting_is_not_compared_with_its_derived_state(
            self) -> None:
        """S1 states On/Off/Partial; the configured setting of a container is not stated."""
        container = ContractContainer("g", ContractStep("a"))
        assert container.differences(SimpleNamespace(enabled=False, switch_state="on")) == []
        assert container.differences(SimpleNamespace(enabled=True, switch_state="off")) != []

    def test_a_steps_setting_and_state_are_both_compared(self) -> None:
        """S2 "leaf On/Off": the step's own setting is stated."""
        step = ContractStep("a")
        assert step.differences(SimpleNamespace(enabled=True, switch_state="on")) == []
        assert step.differences(SimpleNamespace(enabled=False, switch_state="on")) != []
        assert step.differences(SimpleNamespace(enabled=True, switch_state="off")) != []

    def test_only_a_container_switch_that_changed_something_is_required_to_tell_once(
            self) -> None:
        """S3 for containers; the no-op and the step case are bounded by S4, not required."""
        container = ContractContainer("g", ContractStep("a"))
        assert list(container.allowed_notifications(True)) == [1]
        assert list(container.allowed_notifications(False)) == [0, 1]
        assert list(ContractStep("a").allowed_notifications(True)) == [0, 1]
        assert list(ContractStep("a").allowed_notifications(False)) == [0, 1]


class PartSwitchContract:
    """The contract every kind of part states for its public switch (reusable, inherited).

    Subclasses name the part they exercise; nothing here is repeated per subclass.
    """

    part_name = ""

    @pytest.fixture()
    def subject(self) -> Topology:
        """A fresh Workflow with its model; the part under test is named by the subclass."""
        return Topology()

    def switched(self, topology: Topology, value: bool) -> tuple[int, bool]:
        """Switch the part under test through its public method; what it told, and whether
        the contract says anything changed."""
        part, model = topology.real[self.part_name], topology.model.find(self.part_name)
        before = topology.notifications.count
        part.set_enabled(value)
        changed = model.switch(value)
        return topology.notifications.count - before, changed

    def test_switching_off_sets_the_part_and_everything_it_holds_off(
            self, subject: Topology) -> None:
        """S1: every held step is Off, whatever each held before."""
        self.switched(subject, False)
        assert subject.mismatches() == []

    def test_switching_on_sets_the_part_and_everything_it_holds_on(
            self, subject: Topology) -> None:
        """S1: every held step is On again, the step that was Off included."""
        self.switched(subject, False)
        self.switched(subject, True)
        assert subject.mismatches() == []

    def test_one_switch_is_one_workflow_notification(self, subject: Topology) -> None:
        """S3 for a container (exactly one when it changed something); S4 for a step (never
        more than one). What the model allows is what is asserted."""
        told, changed = self.switched(subject, False)
        allowed = subject.model.find(self.part_name).allowed_notifications(changed)
        assert told in allowed, (
            f"{self.part_name}.set_enabled(False) told {told}, the contract allows "
            f"{list(allowed)}")


class TestStepSwitch(PartSwitchContract):
    """A step: the leaf of the contract."""

    part_name = "d"

    def test_a_step_switched_on_makes_its_containers_on_and_touches_no_sibling(
            self, subject: Topology) -> None:
        """S2: derived containers reassess upward; siblings keep what they were."""
        subject.real["other"].set_enabled(False)
        subject.model.find("other").switch(False)
        subject.real["d"].set_enabled(True)
        subject.model.find("d").switch(True)
        assert subject.mismatches() == []
        assert subject.real["other"].switch_state == "partial"
        assert subject.real["e"].enabled is False


class TestGroupSwitch(PartSwitchContract):
    """A step group: a container nested inside another."""

    part_name = "outer"


class TestNestedGroupSwitch(PartSwitchContract):
    """A group two levels down."""

    part_name = "inner"


class TestProcessSwitch(PartSwitchContract):
    """A process: the container of the whole path."""

    part_name = "p"


class TestWorkflowSwitch(PartSwitchContract):
    """The Workflow: the root container."""

    part_name = "wf"


class SwitchingMachine(RuleBasedStateMachine):
    """Sequences of switches over the whole Workflow, checked against the contract."""

    def __init__(self) -> None:
        """A fresh topology per generated sequence."""
        super().__init__()
        self.topology = Topology()
        self.history: list[str] = []

    @rule(name=strategies.sampled_from(["wf", "p", "outer", "inner", "other", "a", "b", "c",
                                        "d", "e", "f"]),
          value=strategies.booleans())
    def switch(self, name: str, value: bool) -> None:
        """One public switch; it tells what the contract allows for that part."""
        topology = self.topology
        before = topology.notifications.count
        model = topology.model.find(name)
        changed = model.switch(value)
        topology.real[name].set_enabled(value)
        told = topology.notifications.count - before
        self.history.append(f"{name}.set_enabled({value}) told {told}")
        assert told in model.allowed_notifications(changed), (
            f"{self.history[-1]}: allowed {list(model.allowed_notifications(changed))}")

    @invariant()
    def every_part_states_what_the_contract_states(self) -> None:
        """After every step, every part's stated behaviour is the contract's."""
        assert self.topology.mismatches() == [], f"after {self.history}"


SwitchingMachine.TestCase.settings = settings(
    max_examples=60, stateful_step_count=20, deadline=None, database=None)
TestSwitchingSequences = SwitchingMachine.TestCase
