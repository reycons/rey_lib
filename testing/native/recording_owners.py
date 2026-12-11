"""Recording owners: the real Group, Process and Workflow, each recording what it is told (F3, #2652).

A part reports a change to its immediate owner by calling that owner public
``member_changed(member, origin, event)`` (#2325). These classes are the real owners with ONE
added responsibility, inherited from a single mixin: record what each is told, then be told
it exactly as before (``super().member_changed``). Nothing is replaced in place, and nothing
here decides, passes on or reports anything: the real owners do that.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional

from rey_lib.workflow.workflow import Workflow
from rey_lib.workflow.workflow_process import WorkflowProcess, WorkflowStepGroup

from native.fixtures import Notifications, WorkflowFixture


class Told:
    """One report an owner was told: the member that made it, the origin and the event."""

    def __init__(self, member: Any, origin: Any, event: Optional[str]) -> None:
        """Keep the three things ``member_changed`` carried."""
        self.member = member
        self.origin = origin
        self.event = event

    def differs_from(self, member: Any, origin: Any, event: Optional[str]) -> list[str]:
        """What differs from the report expected: parts by identity, events by value."""
        found = []
        if self.member is not member:
            found.append(f"member {self.member!r} is not {member!r}")
        if self.origin is not origin:
            found.append(f"origin {self.origin!r} is not {origin!r}")
        if self.event != event:
            found.append(f"event {self.event!r} is not {event!r}")
        return found


class RecordingOwner:
    """Mixin for an owner: it records every report it is told, then is told it as it always was."""

    def __init__(self, *arguments: Any, **keywords: Any) -> None:
        """Start with nothing told, then be the owner it is."""
        self.told: list[Told] = []
        super().__init__(*arguments, **keywords)

    def member_changed(self, member: Any, origin: Any, event: Optional[str]) -> None:
        """Record the report, then take it as the real owner does."""
        self.told.append(Told(member, origin, event))
        super().member_changed(member, origin, event)

    def differences(self, expected: list[tuple[Any, Any, Optional[str]]]) -> list[str]:
        """How what it was told differs from ``expected`` (member, origin, event), in order."""
        found = []
        if len(self.told) != len(expected):
            found.append(f"told {len(self.told)} reports, expected {len(expected)}")
        for index, (told, one) in enumerate(zip(self.told, expected)):
            found.extend(f"report {index}: {one_difference}"
                         for one_difference in told.differs_from(*one))
        return found

    def told_executions(self) -> list[Told]:
        """The reports it was told that carry an execution event (not an edit)."""
        return [one for one in self.told if one.event is not None]


class RecordingGroup(RecordingOwner, WorkflowStepGroup):
    """A real step group that records what it is told."""


class RecordingProcess(RecordingOwner, WorkflowProcess):
    """A real process that records what it is told."""


class RecordingWorkflow(RecordingOwner, Workflow):
    """A real Workflow that records what it is told."""


class RecordingFixture(WorkflowFixture):
    """The F1 fixture, building recording owners in place of the plain ones.

    The one Application (#2539), the steps and the observer are the F1 fixture own.
    """

    def group(self, name: str, *members: Any) -> RecordingGroup:
        """A recording step group holding ``members``."""
        return RecordingGroup(name=name, members=list(members))

    def workflow(self, *path: Any, name: str = "wf", control: Any = None,
                 log: Any = None) -> tuple[RecordingWorkflow, Notifications]:
        """A recording Workflow of one recording process holding ``path``, observed once."""
        process = RecordingProcess(name="p", application=self.application, config={},
                                   path=list(path))
        workflow = RecordingWorkflow(
            workflow_id=1, name=name, enabled=True, config={}, processes=[process],
            control=control if control is not None else SimpleNamespace(),
            runtime=SimpleNamespace(), log=log if log is not None else SimpleNamespace(),
            run_id=1)
        notifications = Notifications()
        workflow.observe(notifications)
        return workflow, notifications
