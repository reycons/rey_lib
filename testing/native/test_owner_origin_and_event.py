"""F3 (#2652): every owner on the path is told the origin and the event, by identity.

Approved statements the expectations follow, and nothing else:

* #2325 -- a part reports a change to its immediate owner, the container holding it; the
  ``origin`` (the part the change is of) and the ``event`` (the execution event that part
  stated, None for an edit) are passed on UNCHANGED by each owner; each owner reports as
  ``member`` the immediate member it was told by.
* #2316 -- a switch is reported once, by the part switched (the members it sets are not each
  reported).
* #2509 -- a group that settles states its own ``Group <name>: <state>``.
* #2542 -- a terminal state is reported once.
* The row (#2652: "child-before-parent, once, origin kept on the way up") and #2509: at every
  owner that is told them, the terminal events of the parts below it arrive child before parent
  (Codex finding F3-ORDER, Saved Query #1848).

The owners are the real Group, Process and Workflow, each recording what it is told
(``RecordingOwner``); the origin is compared with ``is`` at every owner; nothing is replaced
in place. Not publicly observable, recorded as a gap: the origin as the Workflow tells its
display observers (``observer.changed(workflow, event)`` carries the event only); the origin
is observed where the Workflow is told it, by its last owner.

The path: Workflow > Process > outer > inner > step a.
"""

from __future__ import annotations

from typing import Any

import pytest

from native.recording_owners import RecordingFixture


class Chain:
    """The path of owners the tests are about: one recording owner at each level."""

    def __init__(self, control: Any = None, log: Any = None) -> None:
        """Build Workflow > Process > outer > inner > step a, through the constructors."""
        fixture = RecordingFixture("a", "b")
        self.step = fixture.step("a")
        self.inner = fixture.group("inner", self.step)
        self.outer = fixture.group("outer", self.inner)
        self.workflow, self.observed = fixture.workflow(self.outer, control=control, log=log)
        self.process = self.workflow.processes[0]

    def owners_above(self, part: Any) -> list[tuple[Any, Any]]:
        """Each owner above ``part``, nearest first, with the immediate member it holds on
        the path: the containment the parts themselves state (``container``)."""
        pairs = []
        member = part
        while member.container is not None:
            pairs.append((member.container, member))
            member = member.container
        return pairs

    def owners(self) -> list[Any]:
        """Every recording owner on the path."""
        return [self.inner, self.outer, self.process, self.workflow]

    def terminal_events(self) -> list[tuple[Any, str]]:
        """The terminal events a directed path states, each with the part that states it, in
        the order of the approved requirement: child before parent (#2652 row, #2509, #2542)."""
        return [(self.step, "Step a: SUCCEEDED"), (self.inner, "Group inner: SUCCEEDED"),
                (self.outer, "Group outer: SUCCEEDED")]

    def is_above(self, owner: Any, part: Any) -> bool:
        """Whether ``owner`` is one of the owners above ``part`` (it is told what ``part`` states)."""
        return any(one is owner for one, _member in self.owners_above(part))


class TestEveryOwnerIsToldTheOriginOfAnEdit:
    """A switch is one edit of the part switched: each owner above is told it, once, unchanged."""

    @pytest.fixture()
    def chain(self) -> Chain:
        """A fresh chain of owners."""
        return Chain()

    @pytest.mark.parametrize("switched", ["step", "inner", "outer", "process"])
    def test_each_owner_above_is_told_the_part_switched_as_origin_with_no_event(
            self, chain: Chain, switched: str) -> None:
        """Told once by the member below it on the path, with the switched part as origin."""
        part = getattr(chain, switched)

        part.set_enabled(False)

        for owner, member in chain.owners_above(part):
            assert owner.differences([(member, part, None)]) == []

    @pytest.mark.parametrize("switched", ["inner", "outer", "process"])
    def test_no_owner_that_is_not_above_the_part_switched_is_told_anything(
            self, chain: Chain, switched: str) -> None:
        """The members a container sets are not each reported (#2316): nothing is told to the
        part itself or to anything below it."""
        part = getattr(chain, switched)
        above = {id(owner) for owner, _member in chain.owners_above(part)}

        part.set_enabled(False)

        assert [one for one in chain.owners() if id(one) not in above and one.told] == []

    def test_the_display_observer_is_told_the_switch_once(self, chain: Chain) -> None:
        """The one report reaches the Workflow display observer once, as no event (#2316)."""
        chain.outer.set_enabled(False)

        assert chain.observed.told == [None]


class TestEveryOwnerIsToldTheOriginOfAnExecutionEvent:
    """A step or group event keeps its origin and its words through every owner above (#2325)."""

    @pytest.fixture()
    def directed(self, tmp_path: Any) -> Chain:
        """The chain, directed to the end through the repository recording control and run log."""
        from tests.conftest import make_db_run_log
        from tests.support.workflow_runs import RecordingControl

        chain = Chain(control=RecordingControl(), log=make_db_run_log(tmp_path))
        chain.workflow.direct()
        return chain

    def test_the_steps_event_reaches_every_owner_with_the_step_as_origin(
            self, directed: Chain) -> None:
        """Each owner is told the step event once, by the member below it, step a as origin."""
        for owner, member in directed.owners_above(directed.step):
            told = [one for one in owner.told_executions() if one.event == "Step a: SUCCEEDED"]
            assert len(told) == 1
            assert told[0].differs_from(member, directed.step, "Step a: SUCCEEDED") == []

    def test_every_owner_is_told_the_terminal_events_child_before_parent(
            self, directed: Chain) -> None:
        """At each owner above the step, the terminal events it is told are exactly those of the
        parts below it, in the order child before parent (Step a, then Group inner, then Group
        outer), each once, by the member below it, with the part that states it as origin. Count,
        member, origin and wording are checked together with the order, so no owner is told the
        event of a parent before that of its child."""
        wordings = [wording for _part, wording in directed.terminal_events()]
        for owner, member in directed.owners_above(directed.step):
            expected = [(member, part, wording) for part, wording in directed.terminal_events()
                        if directed.is_above(owner, part)]
            observed = [one for one in owner.told_executions() if one.event in wordings]
            assert [one.event for one in observed] == [wording for _m, _p, wording in expected]
            assert [one.differs_from(*one_expected)
                    for one, one_expected in zip(observed, expected)] == [[]] * len(expected)

    @pytest.mark.parametrize("group, wording", [("inner", "Group inner: SUCCEEDED"),
                                                ("outer", "Group outer: SUCCEEDED")])
    def test_a_groups_own_event_reaches_every_owner_above_it_with_the_group_as_origin(
            self, directed: Chain, group: str, wording: str) -> None:
        """The group states its own event once (#2509, #2542); each owner above is told it once."""
        stated = getattr(directed, group)
        for owner, member in directed.owners_above(stated):
            told = [one for one in owner.told_executions() if one.event == wording]
            assert len(told) == 1
            assert told[0].differs_from(member, stated, wording) == []
