"""S2 (#2658): the sequences of S1, observed by a recording owner, not by a count.

S1 (``test_switching_sequences``) checks the number of display notifications a switch tells. This
machine is S1 with the Workflow built as F3's ``RecordingWorkflow`` (and its first Process as a
``RecordingProcess``): the real owners, each recording what it is told through the public
``member_changed(member, origin, event)`` (#2325) before taking it as it always did.

Parts the machine adds through the public edits are made by the Workflow itself
(``hydrate``), so they are the plain classes; every report they make still reaches the root,
which is a recording owner, so the origin of every change is observed there by identity. The
origin is not publicly observable at the display observers (they are told the event only; F3
records the gap).

Approved statements the expectations follow, and nothing else (the model is N1, as in S1):
#2634 / #2200 S3 (one completed container switch is one Workflow notification; a step is bounded
to at most one, S4); #2325 (the origin is the part the change is of, passed on unchanged; the
event is None for an edit); #2316 (a switch is one report, made by the part switched).

For every switch of a part below the root: exactly the reports the Workflow was told for it are
(a) as many as the display observer was told, (b) all of the part switched, by identity, with no
event, and (c) in the count the model allows. A switch of the Workflow itself is told to its
display observers directly: no owner above reports it.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from hypothesis import settings

from native.fixtures import Notifications
from native.recording_owners import RecordingProcess, RecordingWorkflow
from native.test_switching_contract import ContractContainer
from native.test_switching_sequences import (EditingAndSwitchingMachine, SequenceFixture,
                                             SequenceWorld)


class RecordedSequenceWorld(SequenceWorld):
    """S1's world, whose Workflow and first Process are recording owners."""

    def __init__(self) -> None:
        """A Workflow of one empty recording Process ``p``, observed once, and its model."""
        fixture = SequenceFixture()
        self.application = fixture.application
        first = RecordingProcess(name="p", application=self.application, config={}, path=[])
        self.workflow = RecordingWorkflow(
            workflow_id=1, name="wf", enabled=True, config={}, processes=[first],
            control=SimpleNamespace(), runtime=SimpleNamespace(), log=SimpleNamespace(),
            run_id=1, applications=[self.application])
        self.notifications = Notifications()
        self.workflow.observe(self.notifications)
        self.real: dict[str, Any] = {"wf": self.workflow, "p": first}
        self.model = ContractContainer("wf", ContractContainer("p"))
        self.history: list[str] = []
        self.counter = 0

    def switch(self, name: str, value: bool) -> None:
        """Switch as S1 does, then check what the root was told, one report at a time."""
        told_before = len(self.workflow.told)
        observed_before = self.notifications.count
        super().switch(name, value)
        reports = self.workflow.told[told_before:]
        observed = self.notifications.count - observed_before
        part = self.real[name]
        if part is self.workflow:
            assert reports == [], f"{self.history[-1]}: the Workflow was told {len(reports)}"
            return
        assert len(reports) == observed, (
            f"{self.history[-1]}: the Workflow was told {len(reports)} reports, its display "
            f"{observed} notifications")
        holding = part
        while holding.container is not self.workflow:
            holding = holding.container
        for report in reports:
            assert report.differs_from(holding, part, None) == [], (
                f"{self.history[-1]}: told {report.differs_from(holding, part, None)}")


class RecordedSequencesMachine(EditingAndSwitchingMachine):
    """S1's machine over the recording world."""

    def __init__(self) -> None:
        """A fresh recording world per generated sequence."""
        super().__init__()
        self.world = RecordedSequenceWorld()


class TestAGroupInAGroupIsObservedAtTheRoot:
    """The sequence the generator may take long to reach, run on purpose (Claude 207 review of
    #2658: a group that does not pass on a member's report went undetected by a derandomized run).

    p > outer > inner, with a step in each. Every part is switched to the value it does not have,
    innermost first; the recorded world asserts after each switch that the root was told what the
    display was told, once, by the part switched, with no event (#2325, #2200 S3, #2634)."""

    def test_every_part_is_switched_off_and_on_in_order_innermost_first(self) -> None:
        """Each switch below the inner group is reported through two groups and the Process."""
        world = RecordedSequenceWorld()
        groups = world.start_with_a_group_in_a_group()
        steps = sorted(name for name in world.real if name.startswith("s"))
        for name in [*reversed(groups), *steps, "p", "wf"]:
            world.switch(name, False)
            world.switch(name, True)
        assert world.mismatches() == []

    def test_the_root_is_told_once_by_a_switch_of_the_inner_group(self) -> None:
        """One report reaches the Workflow, the one the inner group made."""
        world = RecordedSequenceWorld()
        inner = world.start_with_a_group_in_a_group()[1]
        before = len(world.workflow.told)
        world.switch(inner, False)
        assert len(world.workflow.told) - before == 1


RecordedSequencesMachine.TestCase.settings = settings(
    max_examples=200, stateful_step_count=25, deadline=None, database=None, derandomize=True)
TestRecordedSequences = RecordedSequencesMachine.TestCase
