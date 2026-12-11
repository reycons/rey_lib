"""Isolated fixtures for the Workflow switching and notification measurements.

Everything here only DECLARES parts and records what the objects tell their observers.
Nothing sequences, switches or settles anything: the Workflow objects do that.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional

from rey_lib.config.applications import Application, ApplicationOperation
from rey_lib.workflow.workflow import Workflow
from rey_lib.workflow.workflow_process import WorkflowProcess, WorkflowStepGroup
from rey_lib.workflow.workflow_step import WorkflowStep

_SCHEMA = "https://json-schema.org/draft/2020-12/schema"


class Notifications:
    """A Workflow observer: every notification it is told, in order."""

    def __init__(self) -> None:
        """Start with nothing told."""
        self.told: list[Optional[str]] = []

    def changed(self, _workflow: Any, notification: Optional[str] = None) -> None:
        """Keep one notification."""
        self.told.append(notification)

    @property
    def count(self) -> int:
        """How many notifications have been told."""
        return len(self.told)


class WorkflowFixture:
    """Declares the parts of one Workflow, and builds it through its public constructors.

    The fixture owns the Workflow's ONE Application (#2539): it is built once, here, from
    the step ids the Workflow will hold, and every Step and the Process are given that same
    object. An Application is immutable and answers only the operations it was built with,
    so the ids are declared when the fixture is made.
    """

    def __init__(self, *step_ids: str) -> None:
        """Build the one Application that publishes and approves ``step_ids``."""
        self.application: Application = Application(
            name="app",
            workflow_operations=tuple(
                ApplicationOperation(name=one,
                                     contract_definition={"$schema": _SCHEMA, "type": "object"})
                for one in step_ids),
            approved_implementations={one: (lambda *_args: None) for one in step_ids})
        self._ordinal = 0

    def step(self, step_id: str, *, enabled: bool = True) -> WorkflowStep:
        """A step of the one application, switched as told."""
        self._ordinal += 1
        return WorkflowStep(id=step_id, process_name="p", label=step_id, ordinal=self._ordinal,
                            application=self.application, operation_name=step_id,
                            settings={}, enabled=enabled)

    def workflow(self, *path: Any, name: str = "wf", control: Any = None,
                 log: Any = None) -> tuple[Workflow, Notifications]:
        """A Workflow of one process holding ``path``, observed by one Notifications.

        ``control`` and ``log`` are given where the test directs the Workflow, which needs
        the repository's own recording control and run log; switching needs neither.
        """
        process = WorkflowProcess(name="p", application=self.application, config={},
                                  path=list(path))
        workflow = Workflow(workflow_id=1, name=name, enabled=True, config={},
                            processes=[process],
                            control=control if control is not None else SimpleNamespace(),
                            runtime=SimpleNamespace(),
                            log=log if log is not None else SimpleNamespace(), run_id=1)
        notifications = Notifications()
        workflow.observe(notifications)
        return workflow, notifications

    def group(self, name: str, *members: Any) -> WorkflowStepGroup:
        """A step group holding ``members``."""
        return WorkflowStepGroup(name=name, members=list(members))
