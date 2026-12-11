"""Workflow object-oriented contract tests (#2329 execution, #2330 failure; wrapper #2299).

Each test builds real Workflow objects through their public constructors and observes
them through their public interface: their common properties, ``direct``, ``select``,
``set_enabled``, the events their Workflow tells its observers, and what they log. The
fixtures only declare parts and the implementations their steps run; nothing in them
sequences, admits or settles anything -- the objects do that themselves.
"""

from __future__ import annotations

import logging
import sys
import threading

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional

import pytest

from tests.conftest import make_db_run_log
from tests.support.workflow_runs import RecordingControl

from rey_lib.config.applications import Application, ApplicationOperation
from rey_lib.errors.error_utils import AppError
from rey_lib.run.run import FAILED, NOT_RUN, SKIPPED, SUCCEEDED
from rey_lib.workflow.workflow import Workflow
from rey_lib.workflow.workflow_process import (WorkflowContainer, WorkflowProcess,
                                               WorkflowStepGroup)
from rey_lib.workflow.workflow_step import FROM, ONLY, PENDING, TO, WorkflowPart, WorkflowStep

_SCHEMA = "https://json-schema.org/draft/2020-12/schema"

#: The twelve common properties every WorkflowPart exposes (Phase 1 gate, #2299).
_COMMON_PROPERTIES = ("parent", "children", "has_children", "children_states",
                      "participating", "run_boundary", "state", "enabled", "blocked",
                      "active", "settled", "successful")


class _Calls:
    """What the steps' implementations were called for, in call order."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.names: list[str] = []

    def record(self, name: str) -> None:
        """Note that the step ``name`` executed."""
        with self._lock:
            self.names.append(name)


class _Events:
    """A Workflow observer: every notification it is told, events only."""

    def __init__(self) -> None:
        self.events: list[str] = []

    def changed(self, _workflow: Any, notification: Optional[str] = None) -> None:
        """Keep the event, when the change is one."""
        if notification is not None:
            self.events.append(notification)


class _RecordingProcess(WorkflowProcess):
    """A real Process that also keeps what its parts report to it (#2325) through its public
    ``member_changed``, then takes it as it always does."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.told: list[tuple[Any, Any, Optional[str]]] = []

    def member_changed(self, member: Any, origin: Any, event: Optional[str]) -> None:
        """Keep the report, then handle it as a Process does."""
        self.told.append((member, origin, event))
        super().member_changed(member, origin, event)


class _RecordingWorkflow(Workflow):
    """A real Workflow that also keeps what its Processes report to it (#2325) through its
    public ``member_changed``, then takes it as it always does."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.told: list[tuple[Any, Any, Optional[str]]] = []

    def member_changed(self, member: Any, origin: Any, event: Optional[str]) -> None:
        """Keep the report, then handle it as a Workflow does."""
        self.told.append((member, origin, event))
        super().member_changed(member, origin, event)


class _Build:
    """Declares one Workflow's parts. It sequences nothing: the objects run themselves."""

    def __init__(self, tmp_path: Path) -> None:
        self.calls = _Calls()
        self._tmp_path = tmp_path
        self._ordinal = 0
        self._implementations: dict[str, Callable[..., Any]] = {}
        self._operations: list[ApplicationOperation] = []
        self.application: Optional[Application] = None

    def _operation(self, name: str, implementation: Callable[..., Any],
                   required: tuple[str, ...] = ()) -> None:
        """Publish operation ``name`` with ``implementation``; ``required`` settings."""
        contract: dict[str, Any] = {"$schema": _SCHEMA, "type": "object"}
        if required:
            contract["required"] = list(required)
        self._operations.append(ApplicationOperation(name=name, contract_definition=contract))
        self._implementations[name] = implementation

    def step(self, step_id: str, *, fails: bool = False, refuses: bool = False,
             always_run: bool = False, enabled: bool = True, apply_only: bool = False,
             skips: bool = False,
             during: Optional[Callable[[Any], None]] = None) -> WorkflowStep:
        """A step that records its execution, and fails, skips or is refused when told to;
        ``during`` is told its Run while it executes."""
        calls = self.calls

        def implementation(_ctx: Any, _log: Any, _settings: Any, run: Any, _step: Any) -> Any:
            calls.record(step_id)
            if during is not None:
                during(run)
            if fails:
                raise RuntimeError(f"{step_id} failed")
            if skips:
                return SimpleNamespace(status="skipped", detail="skipped")

        self._operation(step_id, implementation, required=("needed",) if refuses else ())
        self.application = Application(
            name="app", workflow_operations=tuple(self._operations),
            approved_implementations=dict(self._implementations))
        self._ordinal += 1
        return WorkflowStep(id=step_id, process_name="p", label=step_id, ordinal=self._ordinal,
                            application=self.application, operation_name=step_id,
                            settings={}, always_run=always_run, enabled=enabled,
                            apply_only=apply_only)

    def workflow(self, *path: Any, name: str = "wf", enabled: bool = True,
                 config: Optional[dict[str, Any]] = None) -> tuple[Workflow, _Events]:
        """A Workflow of one process holding ``path``, with an event observer."""
        process = WorkflowProcess(name="p", application=self.application, config={},
                                  path=list(path))
        workflow = Workflow(workflow_id=1, name=name, enabled=enabled, config=config or {},
                            processes=[process], control=RecordingControl(),
                            runtime=SimpleNamespace(),
                            log=make_db_run_log(self._tmp_path), run_id=1)
        events = _Events()
        workflow.observe(events)
        return workflow, events

    def recorded(self, *path: Any) -> tuple[_RecordingWorkflow, _RecordingProcess, _Events]:
        """A recording Workflow of one recording process holding ``path``, with an event
        observer: the owners themselves keep what their parts report to them."""
        process = _RecordingProcess(name="p", application=self.application, config={},
                                    path=list(path))
        workflow = _RecordingWorkflow(workflow_id=1, name="wf", enabled=True, config={},
                                      processes=[process], control=RecordingControl(),
                                      runtime=SimpleNamespace(),
                                      log=make_db_run_log(self._tmp_path), run_id=1)
        events = _Events()
        workflow.observe(events)
        return workflow, process, events


@pytest.fixture()
def build(tmp_path: Path) -> _Build:
    """Declares the parts of one Workflow."""
    return _Build(tmp_path)


def _states(*parts: Any) -> list[str]:
    """Each part's own state."""
    return [part.state for part in parts]


# --- Common properties and inherited behaviour -----------------------------------------


def test_every_part_exposes_the_common_properties_and_the_one_state_table(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[b])
    workflow, _events = build.workflow(a, group)
    process = workflow.processes[0]

    # What each part states of itself before anything has run (#2300, #2302): its owner, its
    # own members in order and their states; the same ordinary values for the rest. The
    # approved text does not say what a step with no members takes part in, so only the
    # containers' ``participating`` is stated.
    ordinary = {"run_boundary": None, "state": PENDING, "enabled": True, "blocked": False,
                "active": False, "settled": False, "successful": False}
    stated = {"parent", "children", "has_children", "children_states", "participating"}
    assert stated | set(ordinary) == set(_COMMON_PROPERTIES)
    shape = ((workflow, None, (process,), (PENDING,), (process,)),
             (process, workflow, (a, group), (PENDING, PENDING), (a, group)),
             (group, process, (b,), (PENDING,), (b,)),
             (a, process, (), (), None))
    for part, owner, members, member_states, taking_part in shape:
        assert isinstance(part, WorkflowPart)
        assert {name: getattr(part, name) for name in ordinary} == ordinary
        assert part.parent is owner
        assert part.children == members and part.has_children == bool(members)
        assert part.children_states == member_states
        if taking_part is not None:
            assert part.participating == taking_part
        assert part.state_table is WorkflowPart.state_table


def test_parent_and_children_state_the_containment(build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[b])
    workflow, _events = build.workflow(a, group)
    process = workflow.processes[0]

    assert workflow.parent is None
    assert process.parent is workflow
    assert a.parent is process and group.parent is process and b.parent is group
    assert process.children == (a, group) and group.children == (b,)
    assert process.has_children and not a.has_children
    assert process.children_states == (PENDING, PENDING)


def test_every_part_states_its_containment_and_its_held_groups_through_its_members(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[b])
    workflow, _events = build.workflow(a, group)
    process = workflow.processes[0]

    assert a.containment() == [] and a.held_groups == ()
    assert workflow.containment() == [(workflow.key, process.key), (process.key, a.key),
                                      (process.key, group.key), (group.key, b.key)]
    assert workflow.held_groups == process.held_groups == group.held_groups == (group,)
    # One implementation, inherited from the part: no class below it states its own.
    for owner in (WorkflowContainer, Workflow, WorkflowProcess, WorkflowStepGroup, WorkflowStep):
        assert "containment" not in vars(owner)
    for owner in (WorkflowContainer, Workflow, WorkflowProcess, WorkflowStep):
        assert "held_groups" not in vars(owner)


def test_every_part_answers_its_application_instance_as_its_container_answers_it(
        build: _Build) -> None:
    a, b, loose = build.step("a"), build.step("b"), build.step("c")
    group = WorkflowStepGroup(name="g", members=[b])
    workflow, _events = build.workflow(a, group)
    process = workflow.processes[0]

    assert a.process is process and group.process is process and b.process is process
    assert group.application_process is process
    assert loose.process is None and workflow.process is None
    for owner in (WorkflowStepGroup, WorkflowStep):
        assert "process" not in vars(owner)


def test_every_part_states_its_subject_through_its_workflow_and_names_itself(
        build: _Build) -> None:
    a, b, loose = build.step("a"), build.step("b"), build.step("c")
    group = WorkflowStepGroup(name="g", members=[b])
    workflow, _events = build.workflow(a, group)
    process = workflow.processes[0]
    subject = {"kind": "workflow", "workflow_id": 1}

    assert workflow.subject_reference() == subject
    assert a.subject_reference() == {"kind": "workflow_step", "workflow": subject, "id": "a"}
    assert b.subject_reference() == {"kind": "workflow_step", "workflow": subject, "id": "b"}
    assert group.subject_reference() == {"kind": "workflow_step_group", "workflow": subject,
                                         "name": "g"}
    assert process.subject_reference() == {"kind": "workflow_process", "workflow": subject,
                                           "name": "p"}
    assert list(a.subject_reference()) == ["kind", "workflow", "id"]
    assert list(group.subject_reference()) == ["kind", "workflow", "name"]
    assert loose.subject_reference() == {"kind": "workflow_step", "workflow": None, "id": "c"}


# --- Step execution and state transitions ----------------------------------------------


def test_a_step_moves_from_pending_to_its_outcome(build: _Build) -> None:
    a = build.step("a")
    workflow, _events = build.workflow(a)

    assert a.state == PENDING and not a.settled
    assert workflow.direct() == SUCCEEDED
    assert a.state == SUCCEEDED and a.settled and a.successful and not a.active
    assert build.calls.names == ["a"]


# --- Container state derivation ---------------------------------------------------------


def test_containers_derive_their_state_from_their_members(build: _Build) -> None:
    a, b, c = build.step("a"), build.step("b", fails=True), build.step("c")
    good = WorkflowStepGroup(name="good", members=[a])
    bad = WorkflowStepGroup(name="bad", mode="parallel", members=[b, c])
    workflow, _events = build.workflow(good, bad)

    workflow.direct()

    assert good.state == SUCCEEDED
    assert bad.state == FAILED
    assert workflow.processes[0].state == FAILED
    assert workflow.state == FAILED


# --- Sequential and parallel execution --------------------------------------------------


def test_sequential_members_execute_in_order(build: _Build) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    workflow, _events = build.workflow(a, b, c)

    assert workflow.direct() == SUCCEEDED
    assert build.calls.names == ["a", "b", "c"]


def test_a_sequential_failure_blocks_what_follows_unless_it_always_runs(
        build: _Build) -> None:
    a, b = build.step("a", fails=True), build.step("b")
    c = build.step("c", always_run=True)
    workflow, _events = build.workflow(a, b, c)

    assert workflow.direct() == FAILED
    assert build.calls.names == ["a", "c"]
    assert _states(a, b, c) == [FAILED, NOT_RUN, SUCCEEDED]
    assert b.blocked and c.blocked and not a.blocked


def test_parallel_members_all_execute_and_none_blocks_another(build: _Build) -> None:
    # Each member waits, while it executes, for the other two to be executing as well: they
    # pass only if all three run at once (a member that blocked another would leave the
    # barrier broken, and every waiting member would fail).
    barrier = threading.Barrier(3)
    together: Callable[[Any], None] = lambda _run: barrier.wait(timeout=5)  # noqa: E731
    a = build.step("a", fails=True, during=together)
    b, c = build.step("b", during=together), build.step("c", during=together)
    group = WorkflowStepGroup(name="g", mode="parallel", members=[a, b, c])
    workflow, _events = build.workflow(group)

    assert workflow.direct() == FAILED
    assert barrier.broken is False
    assert sorted(build.calls.names) == ["a", "b", "c"]
    assert _states(a, b, c) == [FAILED, SUCCEEDED, SUCCEEDED]
    assert not any(one.blocked for one in (a, b, c))


def test_a_parallel_group_reports_its_terminal_state_once_under_concurrent_delivery(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", mode="parallel", members=[a, b])
    workflow, events = build.workflow(group)
    barrier = threading.Barrier(2)

    class _Together:
        """An observer that holds each Step's terminal report until both have arrived."""

        def changed(self, _workflow: Any, notification: Optional[str] = None) -> None:
            """Wait for the sibling Step before letting a Step's terminal report go on."""
            if notification is not None and notification.startswith("Step "):
                barrier.wait(timeout=10)

    workflow.observe(_Together())

    assert workflow.direct() == SUCCEEDED
    assert events.events.count("Group g: SUCCEEDED") == 1


def test_a_group_reports_each_terminal_state_it_reaches_in_each_run(build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", mode="sequential", members=[a, b])
    workflow, events = build.workflow(group)

    assert workflow.direct() == SUCCEEDED
    assert workflow.direct() == SUCCEEDED

    assert events.events.count("Group g: SUCCEEDED") == 2


# --- Nested containers ------------------------------------------------------------------


def test_nested_groups_execute_their_own_members_by_their_own_modes(build: _Build) -> None:
    # The outer group runs ``a`` and the inner group together: ``a`` waits, while executing,
    # for ``b`` to be executing. The inner group runs its members one after the other: while
    # ``b`` executes it gives ``c`` a moment to start, and ``c`` must not have. ``d`` follows
    # the whole outer group.
    b_executing, c_executing = threading.Event(), threading.Event()
    seen: dict[str, bool] = {}
    a = build.step("a", during=lambda _run: seen.update(a_saw_b=b_executing.wait(timeout=5)))
    b = build.step("b", during=lambda _run: (
        b_executing.set(), seen.update(c_overlapped_b=c_executing.wait(timeout=0.3))))
    c = build.step("c", during=lambda _run: c_executing.set())
    d = build.step("d", during=lambda _run: seen.update(
        outer_settled_before_d=outer.settled and a.settled and inner.settled))
    inner = WorkflowStepGroup(name="inner", mode="sequential", members=[b, c])
    outer = WorkflowStepGroup(name="outer", mode="parallel", members=[a, inner])
    workflow, _events = build.workflow(outer, d)

    assert workflow.direct() == SUCCEEDED
    assert seen == {"a_saw_b": True, "c_overlapped_b": False, "outer_settled_before_d": True}
    names = build.calls.names
    assert sorted(names) == ["a", "b", "c", "d"]
    assert names.index("b") < names.index("c") < names.index("d")
    assert names.index("a") < names.index("d")
    assert inner.parent is outer and inner.state == SUCCEEDED and outer.state == SUCCEEDED


# --- Run boundaries and participation ---------------------------------------------------


def test_a_selection_states_each_parts_run_boundary(build: _Build) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    workflow, _events = build.workflow(a, b, c)

    workflow.select(step="b")
    assert [one.run_boundary for one in (a, b, c)] == [None, ONLY, None]
    workflow.select(from_step="b")
    assert [one.run_boundary for one in (a, b, c)] == [None, FROM, None]
    workflow.select(to_step="b")
    assert [one.run_boundary for one in (a, b, c)] == [None, TO, None]
    workflow.select(from_step="b", to_step="b")
    assert b.run_boundary == ONLY
    workflow.select()
    assert [one.run_boundary for one in (a, b, c)] == [None, None, None]


def test_a_partial_direction_runs_only_its_participating_parts(build: _Build) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    workflow, _events = build.workflow(a, b, c)

    assert workflow.direct(from_step="b") == SUCCEEDED
    assert build.calls.names == ["b", "c"]
    process = workflow.processes[0]
    assert process.participating == (b, c)
    assert a.state == PENDING and _states(b, c) == [SUCCEEDED, SUCCEEDED]
    assert process.state == SUCCEEDED


# --- Enabled and blocked ----------------------------------------------------------------


def test_an_off_step_is_not_executed_and_settles_not_run(build: _Build) -> None:
    a, b = build.step("a"), build.step("b", enabled=False)
    workflow, _events = build.workflow(a, b)

    assert workflow.direct() == SUCCEEDED
    assert build.calls.names == ["a"]
    assert not b.enabled and b.state == NOT_RUN and b.settled


def test_switching_a_container_switches_everything_it_holds_recursively(build: _Build) -> None:
    a, b, c = build.step("a"), build.step("b", enabled=False), build.step("c")
    inner = WorkflowStepGroup(name="inner", members=[a, b])
    outer = WorkflowStepGroup(name="outer", members=[inner, c])
    workflow, _events = build.workflow(outer)

    outer.set_enabled(False)
    assert not any(one.enabled for one in (outer, inner, a, b, c))
    outer.set_enabled(True)
    # What each held before is not preserved: b was Off and is On again.
    assert all(one.enabled for one in (outer, inner, a, b, c))
    workflow.set_enabled(False)
    assert not any(one.enabled for one in (workflow, workflow.processes[0], outer, inner,
                                           a, b, c))
    workflow.set_enabled(True)
    assert all(one.enabled for one in (workflow, workflow.processes[0], outer, inner, a, b, c))


def test_pressing_a_partial_container_switches_it_and_everything_it_holds_on(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b", enabled=False)
    group = WorkflowStepGroup(name="g", members=[a, b])
    _workflow, _events = build.workflow(group)

    assert group.switch_state == "partial"
    pressed = group.switch_action()["command"]["arguments"]["enabled"]
    assert pressed is True
    group.set_enabled(pressed)
    assert group.switch_state == "on" and a.enabled and b.enabled


def test_a_member_switched_afterwards_is_independent_and_its_container_derives_its_state(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[a, b])
    _workflow, _events = build.workflow(group)

    group.set_enabled(False)
    assert group.switch_state == "off"
    a.set_enabled(True)
    assert group.switch_state == "partial" and group.enabled and not b.enabled
    b.set_enabled(True)
    assert group.switch_state == "on"
    a.set_enabled(False)
    b.set_enabled(False)
    assert group.switch_state == "off" and not group.enabled


def test_a_direction_executes_the_steps_each_switch_leaves_on(build: _Build) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    held = WorkflowStepGroup(name="held", members=[a, b])
    free = WorkflowStepGroup(name="free", members=[c])
    workflow, _events = build.workflow(held, free)

    held.set_enabled(False)
    assert workflow.direct() == SUCCEEDED
    assert build.calls.names == ["c"]
    assert [a.state, b.state, c.state] == [NOT_RUN, NOT_RUN, SUCCEEDED]
    held.set_enabled(True)
    b.set_enabled(False)
    assert workflow.direct() == SUCCEEDED
    assert build.calls.names == ["c", "a", "c"]
    assert b.state == NOT_RUN


def test_a_workflow_switched_off_directs_no_step(build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    workflow, _events = build.workflow(a, b)

    workflow.set_enabled(False)

    assert workflow.direct() is None
    assert build.calls.names == [] and not a.enabled and not b.enabled


def test_saving_states_each_objects_setting_and_reopening_restores_each_member(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b", enabled=False)
    inner = WorkflowStepGroup(name="inner", members=[a, b])
    outer = WorkflowStepGroup(name="outer", members=[inner])
    workflow, _events = build.workflow(outer)

    saved = workflow.persisted(True)
    group = saved["processes"][0]["steps"][0]
    assert [entry["enabled"] for entry in group["steps"][0]["steps"]] == [True, False]
    reopened = WorkflowStepGroup.hydrate(group, application=build.application,
                                         workflow=workflow)
    assert [one.enabled for one in reopened.held_steps] == [True, False]
    assert reopened.switch_state == "partial"
    # A container's own entry never overwrites what its members state.
    stated = {**group, "enabled": False}
    assert [one.enabled for one in WorkflowStepGroup.hydrate(
        stated, application=build.application, workflow=workflow).held_steps] == [True, False]
    outer.set_enabled(False)
    again = workflow.persisted(True)["processes"][0]["steps"][0]
    assert again["enabled"] is False
    assert [one.enabled for one in WorkflowStepGroup.hydrate(
        again, application=build.application, workflow=workflow).held_steps] == [False, False]


# --- Failure, refusal and termination ---------------------------------------------------


def test_a_refusal_ends_the_direction_and_settles_what_was_not_reached(
        build: _Build) -> None:
    a, b, c = build.step("a"), build.step("b", refuses=True), build.step("c")
    group = WorkflowStepGroup(name="g", members=[a, b, c])
    workflow, events = build.workflow(group)

    with pytest.raises(AppError):
        workflow.direct()
    assert build.calls.names == ["a"]
    assert _states(a, b, c) == [SUCCEEDED, FAILED, NOT_RUN]
    assert b.refused
    assert group.state == FAILED and group.settled
    assert "Group g: FAILED" in events.events
    assert "Step c: NOT RUN" in events.events


def test_a_failed_step_fails_the_direction(build: _Build) -> None:
    a = build.step("a", fails=True)
    workflow, events = build.workflow(a)

    assert workflow.direct() == FAILED
    assert workflow.run_state == FAILED
    assert events.events[-1] == "Workflow state: FAILED"


# --- Repeated execution -----------------------------------------------------------------


def test_a_repeated_direction_starts_again_from_pending(build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    workflow, events = build.workflow(a, b)

    assert workflow.direct() == SUCCEEDED
    assert workflow.direct() == SUCCEEDED
    assert build.calls.names == ["a", "b", "a", "b"]
    assert _states(a, b) == [SUCCEEDED, SUCCEEDED]
    assert events.events.count("Step a: SUCCEEDED") == 2


# --- Notifications and logging ----------------------------------------------------------


def test_each_settled_step_and_group_is_reported_to_the_observers(build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[b])
    workflow, events = build.workflow(a, group)

    workflow.direct()

    assert events.events == ["Workflow state: RUNNING", "Step a: SUCCEEDED",
                             "Step b: SUCCEEDED", "Group g: SUCCEEDED",
                             "Workflow state: SUCCEEDED"]


def test_steps_and_groups_log_their_own_events(build: _Build,
                                                caplog: pytest.LogCaptureFixture) -> None:
    a = build.step("a")
    group = WorkflowStepGroup(name="g", members=[a])
    workflow, _events = build.workflow(group)

    with caplog.at_level(logging.INFO):
        workflow.direct()

    messages = [record.getMessage() for record in caplog.records]
    assert messages == ["Step a: RUNNING", "Step a: SUCCEEDED", "Group g: SUCCEEDED"]


def test_an_edit_after_a_run_is_not_reported_as_an_execution_event(build: _Build) -> None:
    a = build.step("a")
    group = WorkflowStepGroup(name="g", members=[a])
    workflow, events = build.workflow(group)
    workflow.direct()
    reported = list(events.events)
    notices: list[Optional[str]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda _told, notification=None: notices.append(notification)))

    group.set_enabled(False)

    assert notices == [None]
    assert events.events == reported


# --- Run selection (#2343) ---------------------------------------------------------------


def test_while_a_direction_runs_its_own_selection_is_the_run_boundary(build: _Build) -> None:
    seen: dict[str, Any] = {}
    a = build.step("a")
    b = build.step("b", during=lambda _run: seen.update(a=a.run_boundary, b=b.run_boundary))
    c = build.step("c")
    workflow, _events = build.workflow(a, b, c)
    workflow.select(step="a")

    workflow.direct(from_step="b")

    assert seen == {"a": None, "b": FROM}
    assert build.calls.names == ["b", "c"]
    assert workflow.run_action()["command"] == {"command": "direct", "step": "a"}


def test_a_new_selection_replaces_the_executed_direction(build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    workflow, _events = build.workflow(a, b)
    workflow.direct(step="b")
    assert b.run_boundary == ONLY

    workflow.select(to_step="a")

    assert a.run_boundary == TO and b.run_boundary is None
    assert workflow.processes[0].participating == (a,)


def test_the_first_running_notification_states_the_requested_selection(
        build: _Build) -> None:
    seen: list[tuple[bool, bool, Optional[str]]] = []
    a, b = build.step("a"), build.step("b")
    workflow, _events = build.workflow(a, b)

    def probe(told: Workflow, notification: Optional[str] = None) -> None:
        """Keep the path and boundary the Workflow states as it announces RUNNING."""
        if notification == "Workflow state: RUNNING":
            seen.append((told.on_path(a), told.on_path(b), b.run_boundary))

    workflow.observe(SimpleNamespace(changed=probe))

    workflow.direct(step="b")

    assert seen == [(False, True, ONLY)]


# --- Edit reports (#2501, #2502) -----------------------------------------------------------


def test_a_group_mode_edit_is_reported_through_its_owner_by_the_group(build: _Build) -> None:
    group = WorkflowStepGroup(name="g", members=[build.step("a")])
    workflow, process, events = build.recorded(group)
    notified: list[Optional[str]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda _told, notification=None: notified.append(notification)))

    group.update("mode", "parallel")

    assert group.mode == "parallel"
    assert process.told == [(group, group, None)]
    assert notified == [None]
    assert events.events == []


def test_a_step_switch_is_reported_through_its_owner_by_the_step(build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[b])
    workflow, process, events = build.recorded(a, group)
    notified: list[Optional[str]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda _told, notification=None: notified.append(notification)))

    a.set_enabled(False)

    assert not a.enabled
    assert process.told == [(a, a, None)]
    assert notified == [None]
    assert events.events == []

    # A step held by a group is reported by the group to the process, passed on as of the
    # step itself (#2325): the member is the group, the origin the step.
    process.told.clear()
    workflow.told.clear()
    b.set_enabled(False)

    assert not b.enabled
    assert process.told == [(group, b, None)]
    assert workflow.told == [(process, b, None)]
    assert notified == [None, None]
    assert events.events == []


def test_a_refused_step_switch_changes_and_reports_nothing(build: _Build) -> None:
    a = build.step("a")
    workflow, _events = build.workflow(a)
    notified: list[Optional[str]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda _told, notification=None: notified.append(notification)))

    with pytest.raises(AppError):
        a.set_enabled("maybe")

    assert a.enabled and notified == []


# --- Current Run association (#2339) -----------------------------------------------------


def test_each_direction_gives_a_released_step_its_own_current_run(build: _Build) -> None:
    a = build.step("a")
    workflow, _events = build.workflow(a)

    workflow.direct()
    first = a.current_run
    workflow.direct()

    assert first is not None and a.current_run is not None
    assert a.current_run is not first


def test_a_step_creating_no_run_exposes_no_previous_run(build: _Build) -> None:
    a, b = build.step("a", refuses=True), build.step("b")
    workflow, _events = build.workflow(a, b)
    # A previous direction gave the step its own Run: its settings meet the operation's
    # contract, so it is not refused and runs. A later direction in which the step is
    # refused (its settings no longer meet the contract) creates no Run for it, and must
    # not show the Run of the one before.
    a.settings = {"needed": 1}
    assert workflow.direct() == SUCCEEDED
    previous = a.current_run
    assert previous is not None and b.current_run is not None
    a.settings = {}

    with pytest.raises(AppError):
        workflow.direct()

    assert a.current_run is None and a.current_run is not previous
    assert b.current_run is None


# --- Execution inputs (#2340, #2341) -----------------------------------------------------


def test_the_steps_of_one_direction_share_its_data_and_metadata(build: _Build) -> None:
    read: list[tuple[Any, Any, Any]] = []

    def write(run: Any) -> None:
        run.data["count"] = run.data.get("count", 0) + 1
        run.metadata["written"] = True

    a = build.step("a", during=write)
    b = build.step("b", during=lambda run: read.append(
        (run.data.get("count"), run.metadata.get("written"), run.metadata.get("seed"))))
    workflow, _events = build.workflow(a, b)

    workflow.direct(metadata={"seed": 1})
    workflow.direct()

    assert read == [(1, True, 1), (1, True, None)]
    assert a.current_run.parent_run_id == workflow.run_id


# --- The edit refusal while a direction runs is the Workflow's alone (#2512) -------------


def test_an_attached_step_is_refused_an_edit_by_its_workflow_while_it_directs(
        build: _Build) -> None:
    refusals: list[str] = []

    def attempt(_run: Any) -> None:
        with pytest.raises(AppError) as refused:
            a.set_enabled(False)
        refusals.append(str(refused.value))

    a = build.step("a", during=attempt)
    workflow, _events = build.workflow(a)

    workflow.direct()

    assert refusals == ["workflow 'wf' cannot be edited while it runs."]
    assert a.enabled is True
    a.set_enabled(False)
    assert a.enabled is False


def test_a_detached_step_remains_editable(build: _Build) -> None:
    a = build.step("a")

    a.set_enabled(False)

    assert a.workflow is None
    assert a.enabled is False


def test_a_step_states_no_directing_check_of_its_own(build: _Build, tmp_path: Path) -> None:
    """The refusal of an edit while a direction runs is its Workflow's alone (#2512): a step
    of the Workflow that directs is refused with that Workflow's own statement, and a step of
    a Workflow that does not direct is edited as it always was, at the same moment. (The
    absence of a member named for a step's own check is a structural statement for the C
    rules, not a behaviour: it is no longer asserted here.)"""
    (tmp_path / "other").mkdir()
    elsewhere = _Build(tmp_path / "other")
    x = elsewhere.step("x")
    other, _events = elsewhere.workflow(x, name="other")
    seen: dict[str, Any] = {}

    def attempt(_run: Any) -> None:
        with pytest.raises(AppError) as refused:
            a.set_enabled(False)
        seen["refusal"] = str(refused.value)
        x.set_enabled(False)
        seen["other_step_enabled"] = x.enabled

    a = build.step("a", during=attempt)
    workflow, _events = build.workflow(a)

    workflow.direct()

    assert seen == {"refusal": "workflow 'wf' cannot be edited while it runs.",
                    "other_step_enabled": False}
    assert other.directing is False and a.enabled is True


# --- Relationship state (#2344) ----------------------------------------------------------


def _lit_lines(workflow: Workflow) -> dict[tuple[str, str], Optional[str]]:
    """Each lit execution line, by its ends, with the state the Workflow states for it."""
    return {(line["source"], line["target"]): line.get("state")
            for line in workflow.relationships()
            if line["kind"] == "precedes" and line.get("on_path")}


def test_lit_lines_state_their_steps_own_execution_state(build: _Build) -> None:
    a, b, c = build.step("a", fails=True), build.step("b"), build.step("c")
    workflow, _events = build.workflow(a, b, c)

    workflow.direct()

    lines = _lit_lines(workflow)
    assert lines[(workflow.key, a.key)] == FAILED
    assert lines[(a.key, b.key)] == NOT_RUN
    assert lines[(b.key, c.key)] == NOT_RUN


def test_selecting_a_path_highlights_it_without_replacing_execution_state(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    workflow, _events = build.workflow(a, b)
    workflow.direct()

    workflow.select(step="a")

    lines = _lit_lines(workflow)
    assert lines == {(workflow.key, a.key): SUCCEEDED}
    assert workflow.on_path(a) and not workflow.on_path(b)


# --- State table integrity (#2347) -------------------------------------------------------


def test_the_state_table_and_its_classifications_cannot_be_changed(build: _Build) -> None:
    a = build.step("a")
    _workflow, _events = build.workflow(a)
    table = a.state_table

    with pytest.raises(TypeError):
        table[PENDING] = {"active": True, "settled": True, "successful": True}  # type: ignore[index]
    with pytest.raises(TypeError):
        table[SUCCEEDED]["successful"] = False  # type: ignore[index]
    for classes in table.values():
        with pytest.raises(TypeError):
            classes["settled"] = True  # type: ignore[index]

    # The whole table as the owner approved it (#2300: state -> active / settled / successful),
    # no state added, dropped or reclassified.
    approved = {"PENDING": (False, False, False), "QUEUED": (False, False, False),
                "RUNNING": (True, False, False), "WAITING": (False, False, False),
                "PAUSED": (False, False, False), "RETRYING": (True, False, False),
                "SUCCEEDED": (False, True, True), "FAILED": (False, True, False),
                "SKIPPED": (False, True, False), NOT_RUN: (False, True, False),
                "CANCELLED": (False, True, False), "TIMED_OUT": (False, True, False)}
    assert {state: dict(classes) for state, classes in table.items()} == {
        state: {"active": active, "settled": settled, "successful": successful}
        for state, (active, settled, successful) in approved.items()}
    assert a.state_table is WorkflowPart.state_table


# --- Identifier integrity (#2507) -----------------------------------------------------------


def _workflow_of(tmp_path: Path, *processes: WorkflowProcess) -> Workflow:
    """A Workflow holding ``processes``, built through its public constructor."""
    return Workflow(workflow_id=1, name="wf", enabled=True, config={},
                    processes=list(processes), control=RecordingControl(),
                    runtime=SimpleNamespace(), log=make_db_run_log(tmp_path), run_id=1)


def _process(build: _Build, name: str, *path: Any) -> WorkflowProcess:
    """One Application instance holding ``path``, through its public constructor."""
    return WorkflowProcess(name=name, application=build.application, config={}, path=list(path))


def test_two_steps_of_one_id_are_refused_where_the_workflow_is_built(build: _Build) -> None:
    first, second = build.step("x"), build.step("x")
    first.label, second.label = "first", "second"

    with pytest.raises(AppError, match="'x'"):
        build.workflow(first, second)

    # Nothing was held: the refusal came before either step was given to a container.
    assert first.container is None and second.container is None


def test_a_step_and_a_group_of_one_name_are_refused_in_one_workflow(build: _Build) -> None:
    inside = build.step("g")
    outside = build.step("g")

    with pytest.raises(AppError, match="'g'"):
        WorkflowStepGroup(name="g", members=[inside])
    group = WorkflowStepGroup(name="g", members=[build.step("a")])
    with pytest.raises(AppError, match="'g'"):
        build.workflow(group, outside)

    assert inside.container is None and outside.container is None and group.container is None


def test_one_identifier_names_one_part_across_the_processes_of_a_workflow(
        build: _Build, tmp_path: Path) -> None:
    # Each process is of the Application that approved the step it holds (#2539).
    first = build.step("a")
    one = _process(build, "p1", first)
    second = build.step("a")
    other = _process(build, "p2", second)

    with pytest.raises(AppError, match="'a'"):
        _workflow_of(tmp_path, one, other)
    with pytest.raises(AppError, match="'p1'"):
        _workflow_of(tmp_path, one, _process(build, "p1"))

    # Each process still holds its own step; neither was taken into a Workflow.
    assert first.container is one and second.container is other
    assert one.container is None and other.container is None


def test_a_hydrated_workflow_refuses_a_second_part_of_one_identifier(
        build: _Build, tmp_path: Path) -> None:
    build.step("a"), build.step("b")

    def entry(name: str) -> dict[str, Any]:
        """The definition entry of one step of the operation of the same name."""
        return {"name": name, "operation": name, "process_name": "p", "label": "",
                "settings": {}, "apply_only": False, "always_run": False, "enabled": True}

    def hydrated(*processes: dict[str, Any]) -> Workflow:
        """The Workflow its definition states, through its own hydration."""
        return Workflow.hydrate(
            {"enabled": True, "config": None, "processes": list(processes)},
            workflow_id=1, name="wf", applications=[build.application],
            control=RecordingControl(), runtime=SimpleNamespace(),
            log=make_db_run_log(tmp_path), run_id=1)

    def process(name: str, *steps: dict[str, Any]) -> dict[str, Any]:
        """The definition entry of one Application instance holding ``steps``."""
        return {"name": name, "application": "app", "enabled": True, "config": None,
                "steps": list(steps)}

    with pytest.raises(AppError, match="'a'"):
        hydrated(process("p1", entry("a"), entry("a")))
    with pytest.raises(AppError, match="'a'"):
        hydrated(process("p1", entry("a")), process("p2", entry("a")))
    with pytest.raises(AppError, match="'a'"):
        hydrated(process("p1", {"type": "group", "name": "a", "mode": "sequential",
                                "enabled": True, "steps": [entry("b")]}, entry("a")))

    workflow = hydrated(process("p1", entry("a")), process("p2", entry("b")))
    assert list(workflow.steps) == ["a", "b"]
    first, second = workflow.processes
    a, b = workflow.steps.values()
    before = workflow.configured_definition()
    duplicate = WorkflowStep(id="a", process_name="p2", label="duplicate", ordinal=1,
                             application=second.application, operation_name="a", settings={})

    with pytest.raises(AppError, match="already has a step or group 'a'"):
        second.place(duplicate)

    assert workflow.configured_definition() == before
    assert workflow.processes[0] is first and workflow.processes[1] is second
    assert workflow.steps["a"] is a and workflow.steps["b"] is b
    assert first.contained[0] is a and second.contained[0] is b
    assert first.container is workflow and second.container is workflow
    assert a.container is first and b.container is second and duplicate.container is None


def test_a_refused_edit_leaves_the_parts_and_the_workflows_view_of_them_unchanged(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[a])
    workflow, _events = build.workflow(group, b)
    process = workflow.processes[0]
    before = (process.contained, group.contained, dict(workflow.steps))
    same_id, same_group = build.step("b"), WorkflowStepGroup(name="a")
    nested = WorkflowStepGroup(name="n", members=[build.step("g")])

    with pytest.raises(AppError, match="'b'"):
        group.insert(same_id, 0)
    with pytest.raises(AppError, match="'a'"):
        process.place(same_group)
    with pytest.raises(AppError, match="'g'"):
        process.place(nested)
    with pytest.raises(AppError, match="already has a step or group 'a'"):
        process.add_step("a", "a")

    assert (process.contained, group.contained, dict(workflow.steps)) == before
    assert same_id.container is None and same_group.container is None
    assert nested.container is None
    assert workflow.steps["a"] is a and workflow.step_named("b") is b


# --- A refused joint path leaves every member as it was (#2540) ----------------------------


def test_a_process_refused_for_a_step_another_container_holds_leaves_every_step_as_it_was(
        build: _Build) -> None:
    free, held = build.step("free"), build.step("held")
    first = _process(build, "first", held)

    with pytest.raises(AppError, match="'held' already belongs to process 'first'"):
        _process(build, "second", free, held)

    assert free.container is None
    assert held.container is first and first.contained == (held,)


def test_a_process_refused_for_a_step_of_another_application_leaves_every_step_as_it_was(
        build: _Build, tmp_path: Path) -> None:
    free = build.step("free")
    foreign = _Build(tmp_path).step("foreign")

    with pytest.raises(AppError, match="does not publish step 'foreign'"):
        _process(build, "second", free, foreign)

    assert free.container is None and foreign.container is None


def test_a_process_refused_for_two_members_of_one_name_leaves_every_step_as_it_was(
        build: _Build) -> None:
    free, twin = build.step("same"), build.step("same")

    with pytest.raises(AppError, match="cannot hold two members named 'same'"):
        _process(build, "second", free, twin)

    assert free.container is None and twin.container is None


def test_a_process_refused_for_an_entry_that_is_no_member_leaves_every_step_as_it_was(
        build: _Build) -> None:
    free = build.step("free")

    with pytest.raises((AppError, AttributeError)):
        _process(build, "second", free, "not a member")

    assert free.container is None


def test_a_group_refused_for_a_step_another_container_holds_leaves_every_step_as_it_was(
        build: _Build) -> None:
    free, held = build.step("free"), build.step("held")
    first = _process(build, "first", held)

    with pytest.raises(AppError, match="'held' already belongs to process 'first'"):
        WorkflowStepGroup(name="g", members=[free, held])

    assert free.container is None
    assert held.container is first and first.contained == (held,)


def test_two_overlapping_constructions_for_one_step_leave_no_step_held_by_a_refused_one(
        build: _Build, monkeypatch: pytest.MonkeyPatch) -> None:
    free, shared = build.step("free"), build.step("shared")
    holding, resume = threading.Event(), threading.Event()
    held_by = WorkflowStep.held_by

    def pausing(step: WorkflowStep, container: Any) -> None:
        """Hold the first construction just before it holds ``shared`` until released."""
        if step is shared and threading.current_thread().name == "first":
            holding.set()
            resume.wait(timeout=10)
        held_by(step, container)

    monkeypatch.setattr(WorkflowStep, "held_by", pausing)
    outcomes: dict[str, Any] = {}

    def construct(label: str, *path: Any) -> None:
        """One public construction as its own caller, keeping how it ended."""
        try:
            outcomes[label] = _process(build, label, *path)
        except AppError as exc:
            outcomes[label] = exc

    first = threading.Thread(target=construct, args=("first", free, shared), name="first")
    second = threading.Thread(target=construct, args=("second", shared), name="second")
    first.start()
    assert holding.wait(timeout=10), "the first construction never reached its holds"
    second.start()
    # A construction that waits behind the first has not finished when this gives up on it.
    second.join(timeout=1)
    resume.set()
    first.join(timeout=10)
    second.join(timeout=10)

    assert not first.is_alive() and not second.is_alive()
    built = [one for one in outcomes.values() if isinstance(one, WorkflowProcess)]
    # The first construction was inside the one adoption every container shares when the
    # second asked (#2540): it is the one that holds its steps, and the second is refused,
    # whole, for the step the first holds -- no step is held by a refused construction.
    assert sorted(outcomes) == ["first", "second"]
    assert isinstance(outcomes["first"], WorkflowProcess)
    assert isinstance(outcomes["second"], AppError)
    assert outcomes["first"].contained == (free, shared)
    assert free.container is outcomes["first"] and shared.container is outcomes["first"]
    assert all(member.container is built[0] for member in built[0].contained)


# --- A step is accepted only by a process of the Application that approved it (#2539) ------


def test_a_step_is_refused_by_a_process_of_another_application_that_shares_its_operation(
) -> None:
    operation = ApplicationOperation(
        name="shared", contract_definition={"$schema": _SCHEMA, "type": "object"})
    first, other = (
        Application(name=name, workflow_operations=(operation,),
                    approved_implementations={"shared": lambda *_: None})
        for name in ("first", "other"))
    step = WorkflowStep(id="x", process_name="p", label="x", ordinal=1, application=first,
                        operation_name="shared", settings={})

    with pytest.raises(AppError, match="'other'.*does not approve step 'x''s implementation"):
        WorkflowProcess(name="of_other", application=other, config={}, path=[step])
    assert step.container is None

    accepted = WorkflowProcess(name="of_first", application=first, config={}, path=[step])
    assert step.container is accepted


def test_a_step_refused_for_the_approval_of_another_application_leaves_every_step_as_it_was(
) -> None:
    operation = ApplicationOperation(
        name="shared", contract_definition={"$schema": _SCHEMA, "type": "object"})
    first, other = (
        Application(name=name, workflow_operations=(operation,),
                    approved_implementations={"shared": lambda *_: None})
        for name in ("first", "other"))
    free = WorkflowStep(id="free", process_name="p", label="free", ordinal=1,
                        application=other, operation_name="shared", settings={})
    foreign = WorkflowStep(id="foreign", process_name="p", label="foreign", ordinal=2,
                           application=first, operation_name="shared", settings={})

    with pytest.raises(AppError, match="does not approve step 'foreign''s implementation"):
        WorkflowProcess(name="of_other", application=other, config={}, path=[free, foreign])

    assert free.container is None and foreign.container is None


class _Configured:
    """An operation the Application approves as a class: the step makes it once and runs it
    (#2035)."""

    def __init__(self, step: Any) -> None:
        self.step = step

    def run(self, *_args: Any) -> None:
        """What the step executes."""


class _Another(_Configured):
    """Another Application's class for the operation they both publish."""


def test_a_step_whose_application_approves_a_class_is_accepted_by_a_process_of_it() -> None:
    operation = ApplicationOperation(
        name="shared", contract_definition={"$schema": _SCHEMA, "type": "object"})
    first = Application(name="first", workflow_operations=(operation,),
                        approved_implementations={"shared": _Configured})
    step = WorkflowStep(id="x", process_name="p", label="x", ordinal=1, application=first,
                        operation_name="shared", settings={})

    process = WorkflowProcess(name="of_first", application=first, config={}, path=[step])

    assert isinstance(step.configured_object, _Configured)
    assert step.container is process


def test_a_step_whose_application_approves_a_class_is_refused_by_a_process_of_another(
) -> None:
    operation = ApplicationOperation(
        name="shared", contract_definition={"$schema": _SCHEMA, "type": "object"})
    first = Application(name="first", workflow_operations=(operation,),
                        approved_implementations={"shared": _Configured})
    other = Application(name="other", workflow_operations=(operation,),
                        approved_implementations={"shared": _Another})
    step = WorkflowStep(id="x", process_name="p", label="x", ordinal=1, application=first,
                        operation_name="shared", settings={})

    with pytest.raises(AppError, match="does not approve step 'x''s implementation"):
        WorkflowProcess(name="of_other", application=other, config={}, path=[step])

    assert step.container is None


def _shared_callable(*_args: Any) -> None:
    """One callable two Applications approve for the one operation they publish."""


def test_a_step_is_refused_by_a_process_of_an_application_that_shares_operation_and_callable(
) -> None:
    operation = ApplicationOperation(
        name="shared", contract_definition={"$schema": _SCHEMA, "type": "object"})
    first, other = (
        Application(name=name, workflow_operations=(operation,),
                    approved_implementations={"shared": _shared_callable})
        for name in ("first", "other"))
    step = WorkflowStep(id="x", process_name="p", label="x", ordinal=1, application=first,
                        operation_name="shared", settings={})

    with pytest.raises(AppError, match="'other'.*not the application 'first'.*step 'x'"):
        WorkflowProcess(name="of_other", application=other, config={}, path=[step])
    assert step.container is None

    accepted = WorkflowProcess(name="of_first", application=first, config={}, path=[step])
    assert step.container is accepted


def test_a_step_nested_in_groups_is_refused_by_a_process_of_another_application(
) -> None:
    operation = ApplicationOperation(
        name="shared", contract_definition={"$schema": _SCHEMA, "type": "object"})
    first = Application(name="first", workflow_operations=(operation,),
                        approved_implementations={"shared": _shared_callable})
    other = Application(name="other", workflow_operations=(operation,),
                        approved_implementations={"shared": lambda *_: None})
    step = WorkflowStep(id="x", process_name="p", label="x", ordinal=1, application=first,
                        operation_name="shared", settings={})
    inner = WorkflowStepGroup(name="inner", members=[step])
    outer = WorkflowStepGroup(name="outer", members=[inner])

    with pytest.raises(AppError, match="'other'.*step 'x'"):
        WorkflowProcess(name="of_other", application=other, config={}, path=[outer])

    assert outer.container is None and inner.container is outer and step.container is inner
    assert outer.contained == (inner,) and inner.contained == (step,)


def test_a_step_nested_in_groups_is_refused_with_a_shared_callable_too() -> None:
    operation = ApplicationOperation(
        name="shared", contract_definition={"$schema": _SCHEMA, "type": "object"})
    first, other = (
        Application(name=name, workflow_operations=(operation,),
                    approved_implementations={"shared": _shared_callable})
        for name in ("first", "other"))
    free = WorkflowStep(id="free", process_name="p", label="free", ordinal=1,
                        application=other, operation_name="shared", settings={})
    foreign = WorkflowStep(id="foreign", process_name="p", label="foreign", ordinal=2,
                           application=first, operation_name="shared", settings={})
    group = WorkflowStepGroup(name="group", members=[foreign])

    with pytest.raises(AppError, match="step 'foreign'"):
        WorkflowProcess(name="of_other", application=other, config={}, path=[free, group])

    assert free.container is None and group.container is None and foreign.container is group


def test_groups_of_steps_of_the_application_are_accepted_for_function_and_class_alike(
        tmp_path: Path) -> None:
    operation = ApplicationOperation(
        name="shared", contract_definition={"$schema": _SCHEMA, "type": "object"})
    calls: list[tuple[Any, WorkflowStep]] = []

    def record(_ctx: Any, _log: Any, _settings: Any, run: Any, step: WorkflowStep) -> None:
        calls.append((run, step))

    class Configured(_Configured):
        def run(self, ctx: Any, log: Any, settings: Any, run: Any, step: WorkflowStep) -> None:
            assert step is self.step
            record(ctx, log, settings, run, step)

    for approved in (record, Configured):
        calls.clear()
        first = Application(name="first", workflow_operations=(operation,),
                            approved_implementations={"shared": approved})
        step = WorkflowStep(id="x", process_name="p", label="x", ordinal=1, application=first,
                            operation_name="shared", settings={})
        outer = WorkflowStepGroup(name="outer", members=[WorkflowStepGroup(
            name="inner", members=[step])])

        process = WorkflowProcess(name="of_first", application=first, config={}, path=[outer])
        control = RecordingControl()
        workflow = Workflow(workflow_id=1, name="wf", enabled=True, config={}, processes=[process],
                            control=control, runtime=SimpleNamespace(),
                            log=make_db_run_log(tmp_path), run_id=42)

        assert outer.container is process and step.container.container is outer
        assert workflow.direct() == SUCCEEDED
        assert len(calls) == 1 and calls[0][0] is step.current_run and calls[0][1] is step
        assert step.operation is operation and step.process.application is first
        row, = control.rows
        assert (row["app_name"], row["subject_id"], row["parent_run_id"]) == ("first", "x", 42)
        assert row["run_id"] == step.current_run.run_id
        assert control.finished == {row["run_id"]: SUCCEEDED}


def test_valid_edits_keep_the_workflows_view_of_its_parts_in_step(
        build: _Build, tmp_path: Path) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    one, other = _process(build, "p1", a, b), _process(build, "p2", c)
    workflow = _workflow_of(tmp_path, one, other)

    # Its identifier is free once its step is let go, and the step may be held again.
    one.remove_step("a")
    assert list(workflow.steps) == ["b", "c"]
    one.place(a)
    workflow.move_step_to_process("b", one, other, 0)
    workflow.renumber()

    assert list(workflow.steps) == ["a", "b", "c"]
    assert [one.id for one in workflow.steps.values()] == ["a", "b", "c"]
    assert b.container is other and workflow.steps["b"] is b
    workflow.direct()
    assert build.calls.names == ["a", "b", "c"]


# --- A taken name is refused where the container holds the member (#2516) ------------------


def test_an_added_step_or_group_of_a_taken_name_is_refused_by_the_container_holding_it(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[a])
    workflow, _events = build.workflow(group, b)
    process = workflow.processes[0]
    before = (process.contained, group.contained, dict(workflow.steps),
              [(one.member_name, one.ordinal) for one in (*workflow.held_steps,
                                                           *workflow.held_groups)])

    # A name a nested part has, one of its own siblings has, and one another container has.
    with pytest.raises(AppError, match="workflow 'wf' already has a step or group 'a'"):
        process.add_step("a", "a")
    with pytest.raises(AppError, match="workflow 'wf' already has a step or group 'a'"):
        process.add_group("a")
    with pytest.raises(AppError, match="cannot hold two members named 'b'"):
        process.add_step("b", "b")
    with pytest.raises(AppError, match="cannot hold two members named 'g'"):
        process.add_group("g")
    with pytest.raises(AppError, match="workflow 'wf' already has a step or group 'b'"):
        group.add_step("a", "b")

    assert (process.contained, group.contained, dict(workflow.steps),
            [(one.member_name, one.ordinal) for one in (*workflow.held_steps,
                                                         *workflow.held_groups)]) == before
    assert a.container is group and b.container is process and group.container is process

    # A name that is free is held as before.
    added = process.add_step("b", "c")
    assert added.container is process and workflow.steps["c"] is added


def test_an_added_process_of_a_taken_name_is_refused_by_its_workflow_holding_it(
        build: _Build, tmp_path: Path) -> None:
    first = _process(build, "p1", build.step("a"))
    workflow = Workflow(workflow_id=1, name="wf", enabled=True, config={}, processes=[first],
                        control=RecordingControl(), runtime=SimpleNamespace(),
                        log=make_db_run_log(tmp_path), run_id=1,
                        applications=[build.application])
    before = (workflow.processes, dict(workflow.steps),
              [(one.name, one.ordinal) for one in workflow.processes])

    with pytest.raises(AppError, match="workflow 'wf' cannot hold two members named 'p1'"):
        workflow.add_process("app", "p1")

    assert (workflow.processes, dict(workflow.steps),
            [(one.name, one.ordinal) for one in workflow.processes]) == before
    assert first.container is workflow

    # A name that is free is held as before.
    second = workflow.add_process("app", "p2")
    assert workflow.processes == (first, second) and second.container is workflow


def test_a_blank_name_is_refused_before_any_part_is_made(
        build: _Build, tmp_path: Path) -> None:
    a = build.step("a")
    process = _process(build, "p1", a)
    workflow = Workflow(workflow_id=1, name="wf", enabled=True, config={}, processes=[process],
                        control=RecordingControl(), runtime=SimpleNamespace(),
                        log=make_db_run_log(tmp_path), run_id=1,
                        applications=[build.application])

    constructors = {part.__init__.__code__: part.__name__
                    for part in (WorkflowStep, WorkflowStepGroup, WorkflowProcess)}
    constructed: list[str] = []

    def observe_construction(frame: Any, event: str, _value: Any) -> None:
        if event == "call" and frame.f_code in constructors:
            constructed.append(constructors[frame.f_code])

    previous = sys.getprofile()
    sys.setprofile(observe_construction)
    try:
        with pytest.raises(AppError, match="needs a name"):
            process.add_step("a", " ")
        with pytest.raises(AppError, match="needs a name"):
            process.add_group("")
        with pytest.raises(AppError, match="a new process needs a name"):
            workflow.add_process("app", " ")
    finally:
        sys.setprofile(previous)

    assert constructed == []
    assert process.contained == (a,) and workflow.processes == (process,)


# --- A container numbers the Workflow as it holds its members (#2514) ----------------------


def test_a_container_numbers_the_workflow_as_it_holds_its_members(build: _Build) -> None:
    a, b, c, d = build.step("a"), build.step("b"), build.step("c"), build.step("d")
    group = WorkflowStepGroup(name="g", members=[b])
    workflow, _events = build.workflow(a, group)
    process = workflow.processes[0]
    assert [(one.member_name, one.ordinal) for one in sorted(
        (*workflow.held_steps, *workflow.held_groups), key=lambda part: part.ordinal)] == [
        ("a", 1), ("g", 2), ("b", 3)]

    # Each of these holds, or lets go, directly: nothing asks the Workflow to renumber.
    process.place(c, after="a")
    assert [(one.member_name, one.ordinal) for one in sorted(
        (*workflow.held_steps, *workflow.held_groups), key=lambda part: part.ordinal)] == [
        ("a", 1), ("c", 2), ("g", 3), ("b", 4)]
    group.insert(d, 0)
    assert [(one.member_name, one.ordinal) for one in sorted(
        (*workflow.held_steps, *workflow.held_groups), key=lambda part: part.ordinal)] == [
        ("a", 1), ("c", 2), ("g", 3), ("d", 4), ("b", 5)]
    process.move("g", 0)
    assert [(one.member_name, one.ordinal) for one in sorted(
        (*workflow.held_steps, *workflow.held_groups), key=lambda part: part.ordinal)] == [
        ("g", 1), ("d", 2), ("b", 3), ("a", 4), ("c", 5)]
    process.take(c)
    assert [(one.member_name, one.ordinal) for one in sorted(
        (*workflow.held_steps, *workflow.held_groups), key=lambda part: part.ordinal)] == [
        ("g", 1), ("d", 2), ("b", 3), ("a", 4)]


def test_a_workflow_numbers_the_parts_it_is_built_with_as_it_holds_them(
        build: _Build, tmp_path: Path) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    group = WorkflowStepGroup(name="g", members=[b])
    one, two = _process(build, "p1", a, group), _process(build, "p2", c)

    # Held by no Workflow, a part holds the number it was given.
    assert (a.ordinal, group.ordinal, b.ordinal, c.ordinal) == (1, 0, 2, 3)

    workflow = _workflow_of(tmp_path, one, two)

    assert (one.ordinal, two.ordinal) == (1, 2)
    assert (a.ordinal, group.ordinal, b.ordinal, c.ordinal) == (1, 2, 3, 4)
    assert list(workflow.steps) == ["a", "b", "c"]


def test_a_step_and_a_group_take_their_number_through_the_one_inherited_member(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[b])

    assert WorkflowStep.number is WorkflowPart.number
    assert WorkflowStepGroup.number is WorkflowPart.number
    assert WorkflowStep.number_members is WorkflowPart.number_members
    assert WorkflowContainer.number_members is WorkflowPart.number_members
    assert a.number(4) == 5 and a.ordinal == 5
    assert group.number(0) == 2 and (group.ordinal, b.ordinal) == (1, 2)


def test_every_edit_still_tells_the_observers_once_with_the_order_restated(
        build: _Build, tmp_path: Path) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    build.step("d")
    group = WorkflowStepGroup(name="g", members=[b])
    one, two = _process(build, "p1", a, group), _process(build, "p2", c)
    workflow = Workflow(workflow_id=1, name="wf", enabled=True, config={},
                        processes=[one, two], control=RecordingControl(),
                        runtime=SimpleNamespace(), log=make_db_run_log(tmp_path), run_id=1,
                        applications=[build.application])
    told: list[Optional[str]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda _workflow, notification=None: told.append(notification)))

    edits = (
        (lambda: one.add_step("d", "d"), [("a", 1), ("g", 2), ("b", 3), ("d", 4), ("c", 5)]),
        (lambda: one.remove_step("d"), [("a", 1), ("g", 2), ("b", 3), ("c", 4)]),
        (lambda: one.move_step("a", 1), [("g", 1), ("b", 2), ("a", 3), ("c", 4)]),
        (lambda: one.add_group("h"), [("g", 1), ("b", 2), ("a", 3), ("h", 4), ("c", 5)]),
        (lambda: one.move_group("h", 0), [("h", 1), ("g", 2), ("b", 3), ("a", 4), ("c", 5)]),
        (lambda: one.remove_group("h"), [("g", 1), ("b", 2), ("a", 3), ("c", 4)]),
        (lambda: workflow.move_step_to_process("a", one, two, 0),
         [("g", 1), ("b", 2), ("a", 3), ("c", 4)]),
        (lambda: workflow.add_process("app", "p3"), [("g", 1), ("b", 2), ("a", 3), ("c", 4)]),
        (lambda: workflow.move_process("p3", 0), [("g", 1), ("b", 2), ("a", 3), ("c", 4)]),
        (lambda: workflow.remove_process("p3"), [("g", 1), ("b", 2), ("a", 3), ("c", 4)]),
    )
    for edit, expected in edits:
        before = len(told)
        edit()
        assert len(told) - before == 1
        assert [(part.member_name, part.ordinal) for part in sorted(
            (*workflow.held_steps, *workflow.held_groups), key=lambda held: held.ordinal)] \
            == expected


# --- A structural edit is reported by the container that changed (#2515) -------------------


def test_a_structural_edit_is_reported_through_its_owners_by_the_container_that_changed(
        build: _Build) -> None:
    build.step("d")
    group = WorkflowStepGroup(name="g", members=[build.step("a")])
    workflow, process, _events = build.recorded(group)
    notified: list[Optional[str]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda _told, notification=None: notified.append(notification)))

    group.add_step("d", "d")

    assert process.told == [(group, group, None)]
    assert workflow.told == [(process, group, None)]
    assert notified == [None]

    process.told.clear()
    workflow.told.clear()
    process.remove_group("g")

    assert process.told == []
    assert workflow.told == [(process, process, None)]
    assert notified == [None, None]


def test_the_workflow_reports_its_own_structural_edit_at_the_root_and_renumber_reports_none(
        build: _Build, tmp_path: Path) -> None:
    one = _process(build, "p1", build.step("a"))
    workflow = Workflow(workflow_id=1, name="wf", enabled=True, config={},
                        processes=[one], control=RecordingControl(),
                        runtime=SimpleNamespace(), log=make_db_run_log(tmp_path), run_id=1,
                        applications=[build.application])
    notified: list[Optional[str]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda _told, notification=None: notified.append(notification)))

    workflow.renumber()

    assert notified == []

    workflow.add_process("app", "p2")

    assert notified == [None]


def test_a_removal_tells_the_observers_after_the_focus_it_leaves_is_reset(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    workflow, _events = build.workflow(a, b)
    process = workflow.processes[0]
    workflow.focused_step, workflow.focused_process = a, process
    seen: list[tuple[Any, tuple[str, ...]]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda told, notification=None: seen.append(
            (told.focused_step, tuple(told.steps)))))

    process.remove_step("a")

    assert seen == [(None, ("b",))]


def test_a_step_moved_between_processes_is_reported_once_and_as_held_by_its_destination(
        build: _Build, tmp_path: Path) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    one, two = _process(build, "p1", a, b), _process(build, "p2", c)
    workflow = Workflow(workflow_id=1, name="wf", enabled=True, config={},
                        processes=[one, two], control=RecordingControl(),
                        runtime=SimpleNamespace(), log=make_db_run_log(tmp_path), run_id=1,
                        applications=[build.application])
    seen: list[tuple[str, list[tuple[str, int]]]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda told, notification=None: seen.append(
            (a.process.name, [(part.member_name, part.ordinal) for part in sorted(
                told.held_steps, key=lambda held: held.ordinal)]))))

    workflow.move_step_to_process("a", one, two, 0)

    assert seen == [("p2", [("b", 1), ("a", 2), ("c", 3)])]


def test_a_refused_structural_edit_reports_nothing(build: _Build) -> None:
    build.step("d")
    workflow, _events = build.workflow(build.step("a"))
    process = workflow.processes[0]
    notified: list[Optional[str]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda _told, notification=None: notified.append(notification)))
    # The topology as its owner states it: the Workflow's working definition -- its processes
    # and each process's steps in order; equal definitions are the same working state.
    topology = workflow.configured_definition()

    for refused in (lambda: process.add_step("d", "a"),
                    lambda: process.remove_step("missing"),
                    lambda: process.move_step("a", 5),
                    lambda: workflow.add_process("app", ""),
                    lambda: workflow.move_step_to_process("a", process, process, 0)):
        with pytest.raises(AppError):
            refused()
        # Each refusal leaves the topology as it was, not only unannounced.
        assert workflow.configured_definition() == topology

    assert notified == []

    process.add_step("d", "new")

    assert notified == [None]
    assert [step["name"] for step in workflow.configured_definition()["processes"][0]["steps"]] \
        == ["a", "new"]


# --- A complete structural operation is stated once, by its owner (#2513) ----------------


def test_every_structural_operation_completes_once_through_the_one_inherited_member(
        build: _Build, tmp_path: Path) -> None:
    build.step("d")
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    one = _RecordingProcess(name="p1", application=build.application, config={}, path=[a, b])
    two = _RecordingProcess(name="p2", application=build.application, config={}, path=[c])
    workflow = _RecordingWorkflow(workflow_id=1, name="wf", enabled=True, config={},
                                  processes=[one, two], control=RecordingControl(),
                                  runtime=SimpleNamespace(), log=make_db_run_log(tmp_path),
                                  run_id=1, applications=[build.application])
    notified: list[Optional[str]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda _told, notification=None: notified.append(notification)))

    # A Process completing its own operation reports it once to the Workflow, as of itself
    # (#2325); the Workflow completing its own is told to the display directly: no owner
    # above it reports, and no part below reports at all. Exactly one display notification.
    operations = (
        (one, lambda: one.add_step("d", "x")),
        (one, lambda: one.move_step("x", 0)),
        (one, lambda: one.add_group("g")),
        (one, lambda: one.move_group("g", 0)),
        (one, lambda: one.remove_group("g")),
        (one, lambda: one.remove_step("x")),
        (workflow, lambda: workflow.add_process("app", "p3")),
        (workflow, lambda: workflow.move_process("p3", 0)),
        (workflow, lambda: workflow.move_step_to_process("a", one, two, 0)),
        (workflow, lambda: workflow.remove_process("p3")),
    )
    for owner, operate in operations:
        workflow.told.clear()
        one.told.clear()
        two.told.clear()
        notified.clear()

        operate()

        assert workflow.told == ([] if owner is workflow else [(owner, owner, None)])
        assert one.told == [] and two.told == []
        assert notified == [None]


def test_a_structural_primitive_reports_nothing_until_its_operation_completes(
        build: _Build, tmp_path: Path) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    one, two = _process(build, "p1", a, b), _process(build, "p2", c)
    workflow = Workflow(workflow_id=1, name="wf", enabled=True, config={},
                        processes=[one, two], control=RecordingControl(),
                        runtime=SimpleNamespace(), log=make_db_run_log(tmp_path), run_id=1,
                        applications=[build.application])
    notified: list[Optional[str]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda _told, notification=None: notified.append(notification)))

    two.insert(one.take(a), 0)

    assert notified == []
    assert [(part.member_name, part.ordinal) for part in sorted(
        workflow.held_steps, key=lambda held: held.ordinal)] == [
            ("b", 1), ("a", 2), ("c", 3)]


def test_removing_the_focused_process_resets_its_focus_before_the_one_report(
        build: _Build, tmp_path: Path) -> None:
    a, c = build.step("a"), build.step("c")
    one, two = _process(build, "p1", a), _process(build, "p2", c)
    workflow = Workflow(workflow_id=1, name="wf", enabled=True, config={},
                        processes=[one, two], control=RecordingControl(),
                        runtime=SimpleNamespace(), log=make_db_run_log(tmp_path), run_id=1,
                        applications=[build.application])
    workflow.focused_process, workflow.focused_step = one, a
    seen: list[tuple[Any, Any]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda told, notification=None: seen.append(
            (told.focused_process, told.focused_step))))

    workflow.remove_process("p1")

    assert seen == [(None, None)]


# --- The applicable path follows the Workflow it names (#2519) ---------------------------


def test_a_selection_follows_the_workflow_as_it_is_edited(build: _Build) -> None:
    build.step("d")
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    workflow, _events = build.workflow(a, b, c)
    process = workflow.processes[0]

    workflow.select(from_step="b")

    assert [workflow.on_path(one) for one in (a, b, c)] == [False, True, True]

    added = process.add_step("d", "new")

    assert workflow.on_path(added) is True

    process.move_step("c", 0)

    assert [workflow.on_path(one) for one in (a, b, c, added)] == [False, True, False, True]


def test_a_selection_an_edit_leaves_unresolvable_is_cleared_and_reported_once(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    workflow, _events = build.workflow(a, b)
    process = workflow.processes[0]
    workflow.select(step="a")
    seen: list[dict[str, Any]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda told, notification=None: seen.append(told.run_action()["command"])))

    process.remove_step("a")

    assert seen == [{"command": "direct"}]
    assert workflow.on_path(b) is True


def test_a_group_mode_edit_that_leaves_a_range_empty_clears_it_and_reports_once(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[a, b])
    workflow, _events = build.workflow(group)
    workflow.select(from_step="a", to_step="b")
    seen: list[dict[str, Any]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda told, notification=None: seen.append(told.run_action()["command"])))

    group.update("mode", "parallel")

    assert seen == [{"command": "direct"}]
    assert [workflow.on_path(one) for one in (a, b)] == [True, True]


def test_a_direction_refused_for_its_selection_leaves_the_valid_selection_as_it_was(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    workflow, _events = build.workflow(a, b)
    workflow.select(step="a")

    with pytest.raises(AppError):
        workflow.direct(step="missing")

    assert workflow.run_action()["command"] == {"command": "direct", "step": "a"}
    assert [workflow.on_path(one) for one in (a, b)] == [True, False]


def test_a_direction_refused_as_a_run_leaves_the_valid_selection_as_it_was(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    workflow, _events = build.workflow(a, b)
    workflow.select(step="a")
    workflow.set_enabled(False)

    assert workflow.direct() is None

    assert workflow.run_action()["command"] == {"command": "direct", "step": "a"}
    assert workflow.path_selections("a")[2]["pressed"] is True
    assert workflow.run_boundary_of(a) is not None
    assert workflow.run_boundary_of(b) is None


# --- Explanation, inclusion and settings stated once by their owners (#2523) -------------


def test_every_part_is_explained_by_its_own_kind_and_name_beside_what_only_it_states(
        build: _Build) -> None:
    a = build.step("a")
    group = WorkflowStepGroup(name="g", members=[a])
    workflow, _events = build.workflow(group)
    process = workflow.processes[0]

    assert workflow.explained() == {"member_kind": "workflow", "label": workflow.name}
    assert process.explained() == {"member_kind": "process", "label": process.name,
                                   "application": process.application.name,
                                   "ordinal": process.ordinal}
    assert group.explained() == {"member_kind": "group", "label": "g", "mode": group.mode,
                                 "ordinal": group.ordinal}
    assert a.explained() == {"member_kind": "step", "label": "a",
                             "operation": a.operation.name, "ordinal": a.ordinal}
    assert workflow.explain(group.key)["identity"]["member_kind"] == group.member_kind


def test_a_step_states_that_it_is_included_and_every_container_follows_its_steps(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[a])
    workflow, _events = build.workflow(group, b)
    process = workflow.processes[0]

    assert [part.included for part in (a, b, group, process, workflow)] == [True] * 5

    a.set_enabled(False)

    assert a.included is False
    assert a.projection()["included"] is False
    assert group.domain_read()["included"] is False
    assert process.included is True

    b.set_enabled(False)

    assert process.projection()["included"] is False
    assert workflow.projection(SimpleNamespace())["included"] is False


def test_each_part_states_its_settings_as_configured_beside_resolved_and_detached(
        build: _Build) -> None:
    a = build.step("a")
    workflow, _events = build.workflow(a)
    process = workflow.processes[0]
    a.configured_settings, a.settings = {"s": "{x}"}, {"s": "one"}
    process.configured_config, process.config = {"p": "{y}"}, {"p": "two"}
    workflow.configured_config, workflow.config = {"w": "{z}"}, {"w": "three"}

    stated = {"step": a.configured_and_resolved(), "process": process.configured_and_resolved(),
              "workflow": workflow.configured_and_resolved()}

    assert stated == {"step": {"configured": {"s": "{x}"}, "resolved": {"s": "one"}},
                      "process": {"configured": {"p": "{y}"}, "resolved": {"p": "two"}},
                      "workflow": {"configured": {"w": "{z}"}, "resolved": {"w": "three"}}}
    assert a.projection()["settings"] == stated["step"]
    assert process.projection()["config"] == stated["process"]
    assert workflow.projection(SimpleNamespace())["config"] == stated["workflow"]
    # What is stated is detached: changing it changes neither the configured nor the
    # resolved values the part holds.
    for part, held in ((a, "settings"), (process, "config"), (workflow, "config")):
        said = part.configured_and_resolved()
        said["configured"]["s"] = said["resolved"]["s"] = "changed"
        assert "changed" not in str(getattr(part, held)) + str(
            getattr(part, f"configured_{held}"))


# --- The relationships a Workflow states, composed from what its parts state (#2524) -----


def test_the_relationships_join_every_line_of_the_whole_and_light_those_of_the_path(
        build: _Build) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    workflow, _events = build.workflow(a, b, c)
    b.set_enabled(False)

    held = workflow.relationships()
    precedes = [edge for edge in held if edge["kind"] == "precedes"]

    assert [(edge["source"], edge["target"], edge["on_path"]) for edge in precedes] == [
        (workflow.key, a.key, True), (a.key, b.key, False), (b.key, c.key, False),
        (a.key, c.key, True)]
    assert [edge["state"] for edge in precedes if edge["on_path"]] == [a.state, c.state]
    assert all("state" not in edge for edge in precedes if not edge["on_path"])
    process = workflow.processes[0]
    # The whole is the containment as the structure states it: the Workflow holds its
    # Process, the Process each of its steps, in order -- written out, not recomputed.
    assert [(edge["source"], edge["target"]) for edge in held if edge["kind"] == "contains"] \
        == [(workflow.key, process.key), (process.key, a.key), (process.key, b.key),
            (process.key, c.key)]
    assert all(edge["on_path"] is False for edge in held if edge["kind"] == "contains")


def test_the_relationships_are_composed_by_the_workflow_without_nested_functions() -> None:
    """A structural statement (rule 104), not a behaviour: the C rules (rey-nested-function,
    rey-lambda) are its enforcement across the estate (#2667); this keeps the one statement
    of #2524 about ``relationships`` in force where it was made, on what the method defines,
    read from its syntax tree and not from its compiled constants."""
    import ast
    import inspect
    import textwrap

    method = ast.parse(textwrap.dedent(inspect.getsource(Workflow.relationships))).body[0]

    defined = [type(one).__name__ for one in ast.walk(method) if one is not method
               and isinstance(one, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda,
                                    ast.ClassDef))]

    assert defined == []


def test_every_part_projects_the_keys_it_has_always_published(build: _Build) -> None:
    a = build.step("a")
    group = WorkflowStepGroup(name="g", members=[a])
    workflow, _events = build.workflow(group)
    process = workflow.processes[0]
    common = {"subject_reference", "enabled", "switch_state", "included", "on_path", "form"}

    shown = {
        "step": set(a.projection()),
        "group": set(group.projection()),
        "process": set(process.projection()),
        "workflow": set(workflow.projection(SimpleNamespace())),
    }

    assert shown["step"] == common | {
        "ordinal", "id", "container", "operation", "settings", "facts", "fields",
        "apply_only", "always_run", "state", "run_id"}
    assert shown["group"] == common | {
        "name", "ordinal", "mode", "state", "process", "members", "container",
        "mode_hint", "expanded"}
    assert shown["process"] == common | {
        "ordinal", "name", "container", "application", "application_icon", "config",
        "facts", "fields", "steps"}
    assert shown["workflow"] == common | {
        "name", "title", "config", "facts", "fields", "actions", "relationships",
        "groups", "state", "focus", "processes"}


def test_every_part_shows_what_all_parts_show_as_the_one_inherited_projection_states_it(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[a])
    workflow, _events = build.workflow(group, b)
    process = workflow.processes[0]
    a.set_enabled(False)

    # What every part shows, as stated and not as any implementation computes it: whom it
    # is (the subject reference), its On/Off as its members make it (#2200: a step is what
    # it was switched to; a container is Off when all its members are Off, Partial when
    # they differ), whether it is included (a step that is Off is not; a container is while
    # a step it holds is) and whether it is on the applicable path (#2519: no selection, so
    # every included part is, and a part that is not included is not).
    expected = (
        (a, "workflow_step", {"enabled": False, "switch_state": "off",
                              "included": False, "on_path": False}),
        (group, "workflow_step_group", {"enabled": False, "switch_state": "off",
                                        "included": False, "on_path": False}),
        (process, "workflow_process", {"switch_state": "partial",
                                       "included": True, "on_path": True}),
        (workflow, "workflow", {"switch_state": "partial",
                                "included": True, "on_path": True}))
    for part, kind, stated in expected:
        shown = (workflow.projection(SimpleNamespace()) if part is workflow
                 else part.projection())

        assert {"subject_reference", "enabled", "switch_state", "included", "on_path",
                "form"} <= set(shown)
        assert shown["subject_reference"]["kind"] == kind
        assert {key: shown[key] for key in stated} == stated
        assert isinstance(shown["form"], list) and shown["form"]


# --- The held selection stays coherent with the structure it names (#2508) ---------------


def test_the_removal_of_the_selected_step_leaves_no_run_to_it_and_no_failing_boundary(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    workflow, _events = build.workflow(a, b)
    process = workflow.processes[0]
    workflow.select(step="a")

    process.remove_step("a")

    assert workflow.run_action()["command"] == {"command": "direct"}
    assert b.run_boundary is None
    assert workflow.on_path(b) is True
    assert workflow.path_selections("b")[2]["pressed"] is False


@pytest.mark.parametrize("edit", ["add", "remove", "move_in"])
def test_a_selected_group_reflects_the_members_its_owner_edits(build: _Build,
                                                                edit: str) -> None:
    build.step("d")
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    group = WorkflowStepGroup(name="g", members=[a, b])
    workflow, _events = build.workflow(group, c)
    process = workflow.processes[0]
    workflow.select(step="g")
    assert [workflow.on_path(one) for one in (a, b, c)] == [True, True, False]

    if edit == "add":
        added = group.add_step("d", "n")
        expected = {a: True, b: True, c: False, added: True}
    elif edit == "remove":
        group.remove_step("a")
        expected = {b: True, c: False}
    else:
        group.move_in(process, "c", 0)
        expected = {a: True, b: True, c: True}

    assert {one: workflow.on_path(one) for one in expected} == expected
    assert workflow.run_action()["command"] == {"command": "direct", "step": "g"}
    assert all(one.run_boundary is None for one in expected)


def test_a_selected_group_removed_by_its_owner_is_cleared(build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[a])
    workflow, _events = build.workflow(group, b)
    workflow.select(from_step="g")

    workflow.processes[0].remove_group("g")

    assert workflow.run_action()["command"] == {"command": "direct"}
    assert b.run_boundary is None
    assert workflow.on_path(b) is True


@pytest.mark.parametrize("edit", ["add", "remove", "move"])
def test_a_selected_process_reflects_the_members_its_owner_edits(build: _Build,
                                                                  edit: str) -> None:
    build.step("d")
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    one, two = _process(build, "p1", a, b), _process(build, "p2", c)
    workflow = Workflow(workflow_id=1, name="wf", enabled=True, config={},
                        processes=[one, two], control=RecordingControl(),
                        runtime=SimpleNamespace(), log=make_db_run_log(build._tmp_path),
                        run_id=1, applications=[build.application])
    workflow.select(step="p1")
    assert [workflow.on_path(x) for x in (a, b, c)] == [True, True, False]

    if edit == "add":
        added = one.add_step("d", "n")
        expected = {a: True, b: True, c: False, added: True}
    elif edit == "remove":
        one.remove_step("a")
        expected = {b: True, c: False}
    else:
        one.move_step("b", 0)
        expected = {a: True, b: True, c: False}

    assert {x: workflow.on_path(x) for x in expected} == expected
    assert workflow.run_action()["command"] == {"command": "direct", "step": "p1"}
    assert all(x.run_boundary is None for x in expected)


def test_a_selected_process_removed_by_its_workflow_is_cleared(build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    one, two = _process(build, "p1", a), _process(build, "p2", b)
    workflow = Workflow(workflow_id=1, name="wf", enabled=True, config={},
                        processes=[one, two], control=RecordingControl(),
                        runtime=SimpleNamespace(), log=make_db_run_log(build._tmp_path),
                        run_id=1, applications=[build.application])
    workflow.select(to_step="p2")

    workflow.remove_process("p2")

    assert workflow.run_action()["command"] == {"command": "direct"}
    assert a.run_boundary is None
    assert workflow.on_path(a) is True


def test_a_selection_that_still_resolves_keeps_its_part_through_a_move(build: _Build) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    workflow, _events = build.workflow(a, b, c)
    process = workflow.processes[0]
    workflow.select(step="b")

    process.move_step("b", 0)
    process.move_step("c", 0)

    assert workflow.run_action()["command"] == {"command": "direct", "step": "b"}
    assert [workflow.on_path(one) for one in (a, b, c)] == [False, True, False]
    assert [one.run_boundary for one in (a, b, c)] == [None, ONLY, None]


def test_a_step_moved_to_another_process_keeps_its_selection_and_the_numbering(
        build: _Build) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    one, two = _process(build, "p1", a, b), _process(build, "p2", c)
    workflow = Workflow(workflow_id=1, name="wf", enabled=True, config={},
                        processes=[one, two], control=RecordingControl(),
                        runtime=SimpleNamespace(), log=make_db_run_log(build._tmp_path),
                        run_id=1, applications=[build.application])
    workflow.select(step="a")

    workflow.move_step_to_process("a", one, two, 0)

    assert workflow.run_action()["command"] == {"command": "direct", "step": "a"}
    assert [workflow.on_path(x) for x in (a, b, c)] == [True, False, False]
    assert [x.run_boundary for x in (a, b, c)] == [ONLY, None, None]
    assert [x.ordinal for x in (b, a, c)] == [1, 2, 3]


def test_a_process_selection_follows_a_step_moved_out_of_it(build: _Build) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    one, two = _process(build, "p1", a, b), _process(build, "p2", c)
    workflow = Workflow(workflow_id=1, name="wf", enabled=True, config={},
                        processes=[one, two], control=RecordingControl(),
                        runtime=SimpleNamespace(), log=make_db_run_log(build._tmp_path),
                        run_id=1, applications=[build.application])
    workflow.select(step="p1")

    workflow.move_step_to_process("a", one, two, 0)

    assert [workflow.on_path(x) for x in (a, b, c)] == [False, True, False]
    assert workflow.run_action()["command"] == {"command": "direct", "step": "p1"}


def test_an_edit_refused_while_a_direction_runs_leaves_the_selection_as_it_was(
        build: _Build) -> None:
    refusals: list[str] = []

    def attempt(_run: Any) -> None:
        for edit in (lambda: process.remove_step("c"), lambda: process.move_step("c", 0)):
            with pytest.raises(AppError) as refused:
                edit()
            refusals.append(str(refused.value))

    a, b = build.step("a"), build.step("b", during=attempt)
    c = build.step("c")
    workflow, _events = build.workflow(a, b, c)
    process = workflow.processes[0]
    workflow.select(step="a")

    workflow.direct(from_step="b")

    assert refusals == ["workflow 'wf' cannot be edited while it runs."] * 2
    assert workflow.run_action()["command"] == {"command": "direct", "step": "a"}
    assert [x.ordinal for x in (a, b, c)] == [1, 2, 3]


# --- Each Group reports its terminal outcome once, after the Group it holds (#2509) ------


@pytest.mark.parametrize("mode", ["sequential", "parallel"])
def test_a_nested_group_reports_its_outcome_once_and_after_the_group_it_holds(
        build: _Build, mode: str) -> None:
    leaf = build.step("leaf")
    inner = WorkflowStepGroup(name="inner", mode=mode, members=[leaf])
    outer = WorkflowStepGroup(name="outer", mode=mode, members=[inner])
    workflow, events = build.workflow(outer)

    workflow.direct()

    assert [one for one in events.events if one.startswith(("Step ", "Group "))] == [
        "Step leaf: SUCCEEDED", "Group inner: SUCCEEDED", "Group outer: SUCCEEDED"]


def test_a_nested_group_around_a_failing_leaf_reports_each_failure_once(build: _Build) -> None:
    leaf = build.step("leaf", fails=True)
    inner = WorkflowStepGroup(name="inner", members=[leaf])
    outer = WorkflowStepGroup(name="outer", members=[inner])
    workflow, events = build.workflow(outer)

    workflow.direct()

    assert [one for one in events.events if one.startswith(("Step ", "Group "))] == [
        "Step leaf: FAILED", "Group inner: FAILED", "Group outer: FAILED"]


def test_a_group_holding_several_leaves_reports_once_when_the_last_settles(
        build: _Build) -> None:
    one, two = build.step("one"), build.step("two")
    inner = WorkflowStepGroup(name="inner", members=[one, two])
    outer = WorkflowStepGroup(name="outer", members=[inner])
    workflow, events = build.workflow(outer)

    workflow.direct()

    assert [e for e in events.events if e.startswith(("Step ", "Group "))] == [
        "Step one: SUCCEEDED", "Step two: SUCCEEDED",
        "Group inner: SUCCEEDED", "Group outer: SUCCEEDED"]


def test_every_level_of_nested_groups_reports_once_in_the_order_of_containment(
        build: _Build) -> None:
    leaf = build.step("leaf")
    innermost = WorkflowStepGroup(name="innermost", members=[leaf])
    middle = WorkflowStepGroup(name="middle", members=[innermost])
    outer = WorkflowStepGroup(name="outer", members=[middle])
    workflow, events = build.workflow(outer)

    workflow.direct()

    assert [one for one in events.events if one.startswith(("Step ", "Group "))] == [
        "Step leaf: SUCCEEDED", "Group innermost: SUCCEEDED", "Group middle: SUCCEEDED",
        "Group outer: SUCCEEDED"]


def test_termination_settlement_reports_each_group_once_in_the_order_of_containment(
        build: _Build) -> None:
    a, b, c = build.step("a", fails=True), build.step("b"), build.step("c")
    inner = WorkflowStepGroup(name="inner", members=[a, b])
    held = WorkflowStepGroup(name="held", members=[WorkflowStepGroup(name="deep", members=[c])])
    outer = WorkflowStepGroup(name="outer", members=[inner, held])
    workflow, events = build.workflow(outer)

    workflow.direct()

    assert [one for one in events.events if one.startswith(("Step ", "Group "))] == [
        "Step a: FAILED", "Step b: NOT RUN", "Group inner: FAILED", "Step c: NOT RUN",
        "Group deep: NOT RUN", "Group held: NOT RUN", "Group outer: FAILED"]


def test_a_nested_group_whose_settlement_settles_its_owner_reports_each_once(
        build: _Build) -> None:
    a, b = build.step("a", fails=True), build.step("b")
    inner = WorkflowStepGroup(name="inner", members=[a, b])
    outer = WorkflowStepGroup(name="outer", members=[inner])
    workflow, events = build.workflow(outer)

    workflow.direct()

    assert [one for one in events.events if one.startswith(("Step ", "Group "))] == [
        "Step a: FAILED", "Step b: NOT RUN", "Group inner: FAILED", "Group outer: FAILED"]


def test_a_single_level_group_reports_as_it_always_did(build: _Build) -> None:
    a, b = build.step("a"), build.step("b")
    group = WorkflowStepGroup(name="g", members=[a, b])
    workflow, events = build.workflow(group)

    workflow.direct()

    assert events.events == ["Workflow state: RUNNING", "Step a: SUCCEEDED",
                             "Step b: SUCCEEDED", "Group g: SUCCEEDED",
                             "Workflow state: SUCCEEDED"]


def test_each_group_logs_its_outcome_once(build: _Build,
                                          caplog: pytest.LogCaptureFixture) -> None:
    leaf = build.step("leaf")
    inner = WorkflowStepGroup(name="inner", members=[leaf])
    outer = WorkflowStepGroup(name="outer", members=[inner])
    workflow, _events = build.workflow(outer)

    with caplog.at_level(logging.INFO):
        workflow.direct()

    logged = [record.getMessage() for record in caplog.records]
    assert logged.count("Group inner: SUCCEEDED") == 1
    assert logged.count("Group outer: SUCCEEDED") == 1


def test_one_container_switch_is_one_workflow_notification(build: _Build) -> None:
    a, b, c = build.step("a"), build.step("b"), build.step("c")
    inner = WorkflowStepGroup(name="inner", members=[a, b])
    outer = WorkflowStepGroup(name="outer", members=[inner, c])
    workflow, _events = build.workflow(outer)
    seen: list[Optional[str]] = []
    workflow.observe(SimpleNamespace(
        changed=lambda _told, notification=None: seen.append(notification)))

    # A switch sets every member it holds, nested ones included, and reports once.
    outer.set_enabled(False)
    assert seen == [None] and not any(one.enabled for one in (outer, inner, a, b, c))
    outer.set_enabled(True)
    workflow.set_enabled(False)
    assert seen == [None, None, None] and not any(one.enabled for one in (inner, a, b, c))


# --- One reading of On/Off for every part (#2517) ----------------------------------------


def test_every_part_reads_an_on_off_as_one_part_reads_it_and_refuses_what_is_no_boolean(
        build: _Build, tmp_path: Path) -> None:
    build.step("a")
    application = build.application
    parts = (
        ("step", "s", lambda enabled: WorkflowStep(
            id="s", process_name="p", label="s", ordinal=0, application=application,
            operation_name="a", settings={}, enabled=enabled)),
        ("group", "g", lambda enabled: WorkflowStepGroup(name="g", enabled=enabled)),
        ("process", "p", lambda enabled: WorkflowProcess(
            name="p", application=application, config={}, enabled=enabled)),
        ("workflow", "wf", lambda enabled: Workflow(
            workflow_id=1, name="wf", enabled=enabled, config={}, processes=[],
            control=RecordingControl(), runtime=SimpleNamespace(),
            log=make_db_run_log(tmp_path), run_id=1)),
    )

    for kind, name, make in parts:
        assert make(" False ").enabled is False
        assert make("TRUE").enabled is True
        for refused in (1, 0, None, "maybe", ""):
            with pytest.raises(AppError, match=f"{kind} '{name}': enabled must be a boolean"):
                make(refused)


def test_a_container_refuses_an_on_off_that_is_no_boolean_whenever_it_is_set(
        build: _Build) -> None:
    group = WorkflowStepGroup(name="g")

    group.enabled = "false"

    assert group.enabled is False
    with pytest.raises(AppError, match="group 'g': enabled must be a boolean"):
        group.enabled = "maybe"
    assert group.enabled is False


def test_a_hydrated_workflow_refuses_an_on_off_that_is_no_boolean_instead_of_converting_it(
        build: _Build, tmp_path: Path) -> None:
    build.step("a")

    for refused in (1, 0, None, "maybe"):
        with pytest.raises(AppError, match="workflow 'wf': enabled must be a boolean"):
            Workflow.hydrate({"enabled": refused, "processes": []}, workflow_id=1, name="wf",
                             applications=[build.application], control=RecordingControl(),
                             runtime=SimpleNamespace(), log=make_db_run_log(tmp_path),
                             run_id=1)
    workflow = Workflow.hydrate({"enabled": False, "processes": []}, workflow_id=1, name="wf",
                                applications=[build.application], control=RecordingControl(),
                                runtime=SimpleNamespace(), log=make_db_run_log(tmp_path),
                                run_id=1)
    assert workflow.enabled is False


# --- One statement that a definition entry is an object (#2520) --------------------------


def test_every_part_inherits_the_one_statement_that_a_definition_entry_is_an_object(
        build: _Build) -> None:
    classes = (WorkflowStep, WorkflowStepGroup, WorkflowProcess, Workflow)

    for part in classes:
        assert "require_object" not in vars(part)
        assert part.require_object.__func__ is WorkflowStep.require_object.__func__
        part.require_object({})
        with pytest.raises(AppError):
            part.require_object([])


def test_the_three_consumers_refuse_what_is_no_object_in_the_one_wording(
        build: _Build, tmp_path: Path) -> None:
    workflow, _events = build.workflow(build.step("a"))
    process = workflow.processes[0]

    for entry in ("text", ["a"], None, 3):
        said = (f"definition entry {entry!r} is not an object: a definition entry "
                f"must be an object.")
        with pytest.raises(AppError) as hydrate:
            Workflow.hydrate(entry, workflow_id=1, name="wf", applications=[build.application],
                             control=RecordingControl(), runtime=SimpleNamespace(),
                             log=make_db_run_log(tmp_path), run_id=1)
        with pytest.raises(AppError) as member_of_workflow:
            workflow.member_from(entry)
        with pytest.raises(AppError) as member_of_path:
            process.member_from(entry, application=build.application, workflow=workflow)
        assert said in str(hydrate.value)
        assert said in str(member_of_workflow.value)
        assert said in str(member_of_path.value)


def test_a_definition_entry_that_is_an_object_is_still_made_into_its_member(
        build: _Build) -> None:
    workflow, _events = build.workflow(build.step("a"))
    process = workflow.processes[0]
    entry = process.persisted(identified=False)["steps"][0]

    member = process.member_from(entry, application=build.application, workflow=workflow)

    assert isinstance(member, WorkflowStep)
    assert member.member_name == "a" and member.operation.name == "a"
    assert member.persisted(identified=False) == entry


# --- One statement of a part's fields (#2521) ---------------------------------------------


def test_the_fields_of_every_part_are_one_inherited_statement_over_its_own_form(
        build: _Build) -> None:
    workflow, _events = build.workflow(build.step("a"))
    process = workflow.processes[0]
    step = next(iter(workflow.steps.values()))

    # Each part states the fields of its own form (#2521): these, in this order, with the
    # values the part has.
    stated = (
        (workflow, [("workflow.name", "wf"), ("workflow.enabled", "true"),
                    ("workflow.processors", "4")]),
        (process, [("process.enabled", "true"), ("process.name", "p"),
                   ("process.ordinal", "1"), ("process.application", "app")]),
        (step, [("step.enabled", "true"), ("step.name", "a"), ("step.label", "a"),
                ("step.ordinal", "1"), ("step.apply_only", "false"),
                ("step.always_run", "false")]))
    for part, fields in stated:
        assert "fields" not in vars(type(part))
        assert type(part).fields is WorkflowStep.fields
        assert [(one["name"], one["value"]) for one in part.fields()] == fields
    assert workflow.projection(SimpleNamespace())["fields"] == workflow.fields()


# --- The direction's outcome is the Workflow's own state (#2500) ----------------------------


def _completions(workflow: Workflow) -> list[str]:
    """The status of each RUN_COMPLETE record the Workflow's log holds."""
    return [str(one.get("status")) for one in workflow.log.records()
            if str(one.get("record_type") or "").upper() == "RUN_COMPLETE"]


def _reports_its_own_state(workflow: Workflow, outcome: Optional[str]) -> bool:
    """Whether the direction's outcome, the lifecycle it left and the Workflow's derived
    state are one."""
    return outcome == workflow.run_state == workflow.state


def test_a_selected_step_that_is_off_is_not_run_and_the_direction_says_so(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b", enabled=False)
    workflow, events = build.workflow(a, b)

    outcome = workflow.direct(step="b")

    assert outcome == NOT_RUN and _reports_its_own_state(workflow, outcome)
    assert build.calls.names == []
    assert b.state == NOT_RUN and a.state == PENDING
    assert events.events[-1] == "Workflow state: NOT RUN"
    assert _completions(workflow) == ["not run"]


def test_a_selected_apply_only_step_in_a_dry_run_is_not_run_but_a_broader_direction_succeeds(
        build: _Build) -> None:
    a, b = build.step("a"), build.step("b", apply_only=True)
    workflow, _events = build.workflow(a, b, config={"execution": {"dry_run": True}})

    outcome = workflow.direct(step="b", apply=False)

    assert outcome == NOT_RUN and _reports_its_own_state(workflow, outcome)
    assert build.calls.names == [] and b.state == NOT_RUN

    # A broader direction: what is eligible runs, the rest is held back, and it succeeds.
    outcome = workflow.direct(apply=False)

    assert outcome == SUCCEEDED and _reports_its_own_state(workflow, outcome)
    assert build.calls.names == ["a"] and _states(a, b) == [SUCCEEDED, NOT_RUN]
    assert _completions(workflow) == ["not run", "success"]


def test_a_selected_group_of_off_steps_is_not_run(build: _Build) -> None:
    a, b, c = build.step("a"), build.step("b", enabled=False), build.step("c", enabled=False)
    group = WorkflowStepGroup(name="g", members=[b, c])
    workflow, _events = build.workflow(a, group)

    outcome = workflow.direct(step="g")

    assert outcome == NOT_RUN and _reports_its_own_state(workflow, outcome)
    assert build.calls.names == []
    assert group.state == NOT_RUN and _states(b, c) == [NOT_RUN, NOT_RUN]
    assert _completions(workflow) == ["not run"]


def test_a_broader_direction_succeeds_while_a_step_is_held_back(build: _Build) -> None:
    a, b = build.step("a"), build.step("b", enabled=False)
    workflow, _events = build.workflow(a, b)

    outcome = workflow.direct()

    assert outcome == SUCCEEDED and _reports_its_own_state(workflow, outcome)
    assert build.calls.names == ["a"] and _states(a, b) == [SUCCEEDED, NOT_RUN]
    assert _completions(workflow) == ["success"]


def test_an_enabled_workflow_whose_steps_are_all_held_back_is_not_run(build: _Build) -> None:
    a, b = build.step("a", apply_only=True), build.step("b", apply_only=True)
    workflow, events = build.workflow(a, b, config={"execution": {"dry_run": True}})

    outcome = workflow.direct(apply=False)

    assert workflow.enabled and outcome == NOT_RUN and _reports_its_own_state(workflow, outcome)
    assert build.calls.names == [] and _states(a, b) == [NOT_RUN, NOT_RUN]
    assert events.events[0] == "Workflow state: RUNNING"
    assert events.events[-1] == "Workflow state: NOT RUN"
    assert _completions(workflow) == ["not run"]


def test_a_workflow_holding_no_step_is_not_run(build: _Build) -> None:
    build.step("a")
    workflow, events = build.workflow()

    outcome = workflow.direct()

    assert outcome == NOT_RUN and _reports_its_own_state(workflow, outcome)
    assert events.events == ["Workflow state: RUNNING", "Workflow state: NOT RUN"]
    assert _completions(workflow) == ["not run"]


def test_a_direction_whose_steps_all_skip_is_skipped_and_never_translated(
        build: _Build) -> None:
    a, b = build.step("a", skips=True), build.step("b", skips=True)
    workflow, events = build.workflow(a, b)

    outcome = workflow.direct()

    assert outcome == SKIPPED and _reports_its_own_state(workflow, outcome)
    assert build.calls.names == ["a", "b"] and _states(a, b) == [SKIPPED, SKIPPED]
    assert events.events[-1] == "Workflow state: SKIPPED"
    assert _completions(workflow) == ["skipped"]


def test_skipped_and_held_back_steps_together_are_not_run(build: _Build) -> None:
    a, b = build.step("a", skips=True), build.step("b", enabled=False)
    workflow, _events = build.workflow(a, b)

    outcome = workflow.direct()

    assert outcome == NOT_RUN and _reports_its_own_state(workflow, outcome)
    assert _states(a, b) == [SKIPPED, NOT_RUN] and _completions(workflow) == ["not run"]


def test_a_failure_still_fails_the_direction_with_its_evidence_beside_held_back_steps(
        build: _Build) -> None:
    a, b = build.step("a", fails=True), build.step("b", enabled=False)
    workflow, _events = build.workflow(a, b)

    outcome = workflow.direct()

    assert outcome == FAILED and _reports_its_own_state(workflow, outcome)
    assert _states(a, b) == [FAILED, NOT_RUN]
    assert _completions(workflow) == ["failed"]
    complete = next(one for one in workflow.log.records()
                    if str(one.get("record_type") or "").upper() == "RUN_COMPLETE")
    assert complete.get("failed_step_id") == "a" and complete.get("failure_record_id")


def test_a_selector_that_cannot_be_resolved_ends_failed_with_no_running_before_it(
        build: _Build) -> None:
    a = build.step("a")
    workflow, events = build.workflow(a)

    with pytest.raises(AppError, match="no step matches identifier 'nope'"):
        workflow.direct(step="nope")

    assert events.events == ["Workflow state: FAILED"]
    assert workflow.run_state == FAILED and build.calls.names == []
    assert a.state == PENDING


def test_an_off_workflow_holding_no_step_that_is_on_is_refused_and_stays_idle(
        build: _Build) -> None:
    a = build.step("a", enabled=False)
    workflow, events = build.workflow(a, enabled=False)

    outcome = workflow.direct()

    assert outcome is None and workflow.run_state == "IDLE"
    assert "Workflow state: RUNNING" not in events.events
    assert build.calls.names == [] and a.state == PENDING
    assert _completions(workflow) == ["refused"]
