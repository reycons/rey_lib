"""S1 (#2657): sequences of structural edits interleaved with switches, over generated shapes.

The Hypothesis machine BUILDS the Workflow it checks, through the public edits only, from a
Workflow of one empty Process: it adds Processes, nested groups and steps, removes them, moves
steps between Processes, and switches any part, in any order. So the sequences include empty
containers, several Processes and nested groups.

Approved statements the expectations follow (the reference model is N1, #2649, unchanged):

* #2200 S1/S2 -- what a switch sets, and what each container derives and reassesses.
* #2634 S3/S4 -- one completed container switch is one Workflow notification; no duplicate
  notification (a step is bounded to at most one).
* #2199 -- containers own their members: an added part is held by the container it was added
  to, at the end; a removed part, and what it held, is no longer held; a moved step is held by
  its destination only (#1325, #2217).
* #2519 -- listed on the row; its approved text concerns the applicable path and states nothing
  used here.

NOT STATED, so abstained from, never assumed: the state of an empty container, and so of any
container that holds one (N1 refuses it; this machine skips such parts in the comparison and
bounds the notifications of a switch that reaches one to S4, at most one); the initial setting of
a part that is added (read once from the part, recorded in the model, not asserted); the
notification count of an edit.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional

from hypothesis import event, settings, strategies
from hypothesis.stateful import (RuleBasedStateMachine, initialize, invariant, precondition,
                                 rule)

from rey_lib.config.applications import Application, ApplicationOperation
from rey_lib.workflow.workflow import Workflow
from rey_lib.workflow.workflow_process import WorkflowProcess
from rey_lib.workflow.workflow_step import WorkflowStep

from native.fixtures import Notifications, WorkflowFixture
from native.test_switching_contract import (ContractContainer, ContractStep, NotEstablished)

_SCHEMA = "https://json-schema.org/draft/2020-12/schema"


class SequenceFixture(WorkflowFixture):
    """The F1 fixture (one Application), whose operation publishes a contract sample, so that
    steps can be added by the Workflow public edits."""

    def __init__(self) -> None:
        """Build the one Application publishing the operation ``load``."""
        super().__init__("load")
        self.performed_steps: list[str] = []
        self.application = Application(
            name="app",
            workflow_operations=(ApplicationOperation(
                name="load", contract_definition={"$schema": _SCHEMA, "type": "object"},
                contract_sample={}),),
            approved_implementations={"load": self.performed})

    def performed(self, _ctx: Any, _log: Any, _settings: Any, _run: Any,
                  step: WorkflowStep) -> None:
        """Record the Step whose approved operation actually ran."""
        self.performed_steps.append(step.id)


class SequenceWorld:
    """The real Workflow, built by public edits, and the contract model beside it."""

    def __init__(self, *, control: Any = None, log: Any = None) -> None:
        """A Workflow of one empty Process ``p``, observed once, and its model."""
        self.fixture = SequenceFixture()
        self.application = self.fixture.application
        first = WorkflowProcess(name="p", application=self.application, config={}, path=[])
        self.workflow = Workflow(
            workflow_id=1, name="wf", enabled=True, config={}, processes=[first],
            control=control if control is not None else SimpleNamespace(),
            runtime=SimpleNamespace(), log=log if log is not None else SimpleNamespace(),
            run_id=1, applications=[self.application])
        self.notifications = Notifications()
        self.workflow.observe(self.notifications)
        self.real: dict[str, Any] = {"wf": self.workflow, "p": first}
        self.model = ContractContainer("wf", ContractContainer("p"))
        self.history: list[str] = []
        self.counter = 0

    def fresh(self, kind: str) -> str:
        """A name no part of this Workflow has had."""
        self.counter += 1
        return f"{kind}{self.counter}"

    def containers(self) -> list[str]:
        """The names of the parts a step or group can be added to: Processes and groups."""
        return sorted(name for name, part in self.real.items()
                      if name != "wf" and hasattr(part, "add_step"))

    def processes(self) -> list[str]:
        """The names of the Processes."""
        return sorted(one.member_name for one in self.workflow.processes)

    def steps_held_by_processes(self) -> list[str]:
        """The names of the steps a Process holds itself."""
        return sorted(name for name in self.processes() for held in self.real[name].contained
                      if held.member_kind == "step" for name in [held.member_name])

    def add_step(self, where: str) -> str:
        """Add a step to the container ``where``, in the real part and in the model; its name."""
        name = self.fresh("s")
        step = self.real[where].add_step("load", name)
        self.real[name] = step
        self.model.find(where).held.append(ContractStep(name, on=step.enabled))
        self.history.append(f"{where}.add_step({name})")
        return name

    def add_group(self, where: str) -> str:
        """Add an empty group to the container ``where``, in the real part and in the model; its
        name."""
        name = self.fresh("g")
        self.real[name] = self.real[where].add_group(name)
        self.model.find(where).held.append(ContractContainer(name))
        self.history.append(f"{where}.add_group({name})")
        return name

    def start_with_a_group_in_a_group(self) -> list[str]:
        """Build p > outer > inner, a step in each of them and one in p; the names, outer first.

        A report of a part of ``inner`` reaches the Workflow through two groups and the Process,
        each passing it on (#2325), so each switch below ``inner`` is one a group that does not
        pass reports on shows (#2200 S3, #2634: one completed container switch is one Workflow
        notification)."""
        outer = self.add_group("p")
        inner = self.add_group(outer)
        self.add_step(inner)
        self.add_step(inner)
        self.add_step(outer)
        self.add_step("p")
        return [outer, inner]

    def add_process(self) -> None:
        """Add an empty Process to the Workflow, in the real part and in the model."""
        name = self.fresh("q")
        self.real[name] = self.workflow.add_process("app", name)
        self.model.held.append(ContractContainer(name))
        self.history.append(f"wf.add_process({name})")

    def remove(self, name: str) -> None:
        """Remove the step, group or Process ``name`` and what it holds, in both."""
        part = self.real[name]
        owner = part.container
        if owner is self.workflow:
            self.workflow.remove_process(name)
        elif part.member_kind == "step":
            owner.remove_step(name)
        else:
            owner.remove_group(name)
        gone = [one for one in self.real if self.within(one, name)]
        self.model.find(owner.member_name if owner is not self.workflow else "wf").held.remove(
            self.model.find(name))
        for one in gone:
            del self.real[one]
        self.history.append(f"remove({name})")

    def within(self, name: str, ancestor: str) -> bool:
        """Whether the model part ``name`` is ``ancestor`` or inside it."""
        found = self.model.find(ancestor)
        return found is not None and found.find(name) is not None

    def move_to(self, step: str, destination: str) -> None:
        """Move the Process-held step ``step`` to the head of Process ``destination``."""
        source = self.real[step].container
        self.workflow.move_step_to_process(step, source, self.real[destination], 0)
        moved = self.model.find(step)
        self.model.find(source.member_name).held.remove(moved)
        self.model.find(destination).held.insert(0, moved)
        self.history.append(f"move({step} -> {destination})")

    def switch(self, name: str, value: bool) -> None:
        """Switch ``name`` through its public method; check what it told the Workflow."""
        before = self.notifications.count
        part = self.model.find(name)
        try:
            changed: Optional[bool] = part.switch(value)
        except NotEstablished:
            changed = None
        self.real[name].set_enabled(value)
        told = self.notifications.count - before
        self.history.append(f"{name}.set_enabled({value}) told {told}")
        allowed = range(0, 2) if changed is None else part.allowed_notifications(changed)
        assert told in allowed, f"{self.history[-1]}: allowed {list(allowed)}"
        if changed is None:
            self.resettle_model(name, value)

    def resettle_model(self, name: str, value: bool) -> None:
        """A switch the model abstained from (it reached an empty container): the steps it
        reached are set by S1 all the same, so the model keeps what S1 states of them."""
        for step in self.reachable_steps(self.model.find(name)):
            step.on = value

    def reachable_steps(self, part: Any) -> list[ContractStep]:
        """Every step in or under ``part``, skipping empty containers (they hold none)."""
        if isinstance(part, ContractStep):
            return [part]
        return [step for one in part.held for step in self.reachable_steps(one)]

    def mismatches(self) -> list[str]:
        """Every established part whose stated behaviour differs from the contract, named;
        a part the model abstains from is skipped, as the contract is silent about it."""
        found = []
        for name, part in self.real.items():
            try:
                found.extend(f"{name}: {one}" for one in self.model.find(name).differences(part))
            except NotEstablished:
                continue
        return found

    def shape(self) -> list[str]:
        """What the generated Workflow looks like now, as labels Hypothesis counts."""
        containers = [self.model.find(name) for name in self.real if name != "wf"
                      and self.real[name].member_kind != "step"]
        depth = max([self.depth(one) for one in self.workflow.processes] + [0])
        return [f"processes={len(self.workflow.processes)}", f"group depth={depth}",
                *(["an empty container"] if any(not one.held for one in containers) else []),
                *(["a container holding an empty one"] if any(
                    self.abstains(one) and one.held for one in containers) else [])]

    def depth(self, part: Any) -> int:
        """How many groups deep part nests (a Process is depth 0)."""
        groups = [one for one in part.contained if one.member_kind != "step"]
        return 1 + max(self.depth(one) for one in groups) if groups else 0

    def abstains(self, part: Any) -> bool:
        """Whether the contract is silent about part: it is or holds an empty container."""
        try:
            part.steps()
        except NotEstablished:
            return True
        return False

    def structure_differences(self) -> list[str]:
        """Every container whose members differ, in order, from the ones the edits made."""
        found = []
        for name, part in self.real.items():
            if part.member_kind == "step":
                continue
            held = [one.member_name for one in part.contained]
            if held != [one.name for one in self.model.find(name).held]:
                found.append(f"{name} holds {held}")
        return found


class EditingAndSwitchingMachine(RuleBasedStateMachine):
    """Sequences of edits and switches over a Workflow the machine builds."""

    def __init__(self, *, control: Any = None, log: Any = None) -> None:
        """A fresh world per generated sequence."""
        super().__init__()
        self.world = SequenceWorld(control=control, log=log)

    def pick(self, names: list[str], index: int) -> str:
        """One of ``names``, chosen by ``index``."""
        return names[index % len(names)]

    @initialize()
    def start_from_a_group_in_a_group(self) -> None:
        """Every sequence starts with a group inside a group, so that what it can show does not
        wait for the generator to build one: a switch of a part of the inner group is reported
        through two groups and the Process, each of which must pass it on (#2325)."""
        self.world.start_with_a_group_in_a_group()

    @precondition(lambda self: bool(self.world.containers()))
    @rule(index=strategies.integers(min_value=0, max_value=1000))
    def add_step(self, index: int) -> None:
        """Add a step to any Process or group."""
        self.world.add_step(self.pick(self.world.containers(), index))

    @precondition(lambda self: bool(self.world.containers()))
    @rule(index=strategies.integers(min_value=0, max_value=1000))
    def add_group(self, index: int) -> None:
        """Add an empty group to any Process or group: nested groups arise from this."""
        self.world.add_group(self.pick(self.world.containers(), index))

    @rule()
    def add_process(self) -> None:
        """Add an empty Process."""
        self.world.add_process()

    @precondition(lambda self: len(self.world.real) > 2)
    @rule(index=strategies.integers(min_value=0, max_value=1000))
    def remove_a_part(self, index: int) -> None:
        """Remove any step, group or Process, and what it holds."""
        self.world.remove(self.pick(sorted(set(self.world.real) - {"wf"}), index))

    @precondition(lambda self: len(self.world.processes()) > 1
                  and bool(self.world.steps_held_by_processes()))
    @rule(index=strategies.integers(min_value=0, max_value=1000),
          other=strategies.integers(min_value=0, max_value=1000))
    def move_a_step_to_another_process(self, index: int, other: int) -> None:
        """Move a step held by a Process into another Process."""
        step = self.pick(self.world.steps_held_by_processes(), index)
        owner = self.world.real[step].container.member_name
        destinations = [one for one in self.world.processes() if one != owner]
        self.world.move_to(step, self.pick(destinations, other))

    @rule(index=strategies.integers(min_value=0, max_value=1000), value=strategies.booleans())
    def switch(self, index: int, value: bool) -> None:
        """Switch any part On or Off."""
        self.world.switch(self.pick(sorted(self.world.real), index), value)

    @invariant()
    def every_established_part_states_what_the_contract_states(self) -> None:
        """After every step: each part the contract speaks of states what it states."""
        for label in self.world.shape():
            event(label)
        assert self.world.mismatches() == [], f"after {self.world.history}"

    @invariant()
    def every_container_holds_what_the_edits_made_it_hold(self) -> None:
        """After every step: the containment is what the edits stated (#2199)."""
        assert self.world.structure_differences() == [], f"after {self.world.history}"


class TestAGroupInAGroupPassesOnWhatItsMembersReport:
    """The sequence the generator may take long to reach, run on purpose (Claude 207 review of
    #2657: a group that does not pass on a member's report went undetected by a derandomized run).

    p > outer > inner, with a step in each. Each switch is made to the value the part does not
    have, so it changes something and #2200 S3 / #2634 require exactly one Workflow notification
    for a container switch; the world asserts the count against the model of N1 after each."""

    def world_in_its_start(self) -> tuple[SequenceWorld, list[str]]:
        """The start shape, and the names of its two groups."""
        world = SequenceWorld()
        return world, world.start_with_a_group_in_a_group()

    def test_every_part_is_switched_off_and_on_in_order_innermost_first(self) -> None:
        """Innermost first: each switch is reported through the groups above it."""
        world, groups = self.world_in_its_start()
        steps = sorted(name for name in world.real if name.startswith("s"))
        for name in [*reversed(groups), *steps, "p", "wf"]:
            world.switch(name, False)
            world.switch(name, True)
        assert world.mismatches() == []

    def test_a_step_of_the_inner_group_is_told_to_the_workflow_through_both_groups(self) -> None:
        """A step switch tells the Workflow at most once (S4); a container switch exactly
        once. The inner group's switch is the one that crosses two groups."""
        world, groups = self.world_in_its_start()
        before = world.notifications.count
        world.switch(groups[1], False)
        assert world.notifications.count - before == 1


EditingAndSwitchingMachine.TestCase.settings = settings(
    max_examples=200, stateful_step_count=25, deadline=None, database=None, derandomize=True)
TestEditingAndSwitchingSequences = EditingAndSwitchingMachine.TestCase
