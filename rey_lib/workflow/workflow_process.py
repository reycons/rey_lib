"""WorkflowProcess -- one Application instantiated in a workflow.

The middle of the workflow object model (backlog 950). A process is one
configured instance of an existing Application: it holds that Application, its
own application configuration as governed for this instance, and groups its
WorkflowStep children -- each a configured instance of one of that
Application's operations. Two processes may instantiate the same Application
with different configuration.

It does not route execution: the Workflow decides when a step can run and
creates its child Run, and the child Run executes the step's operation. A
step that has run stays in ``steps``; its own state says how it ran.

It owns population state, not catalog discovery. The workflow hydrator
materialises the graph from the governed rows and the approved implementation
catalog its caller injects -- as ManifestSource takes its reader -- and each
WorkflowStep arrives already bound to its ApplicationOperation and approved
implementation.

Public API
----------
WorkflowProcess    A configured Application instance and its steps.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from concurrent.futures import Future, InvalidStateError
from copy import deepcopy
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Optional, Sequence

from rey_lib.config.applications import Application
from rey_lib.config.config_namespace import Namespace
from rey_lib.errors.error_utils import AppError
from rey_lib.run.run import FAILED, SUCCEEDED
from rey_lib.workflow.workflow_step import (
    RUNNING, WorkflowStep, definition_section, fixed_field, form_fields, setting_form,
)

if TYPE_CHECKING:
    from rey_lib.workflow.workflow import Workflow

__all__ = ["WorkflowProcess", "WorkflowStepGroup"]

#: A Step Group's execution modes (#2132).
GROUP_MODES = ("sequential", "parallel")


class OnOffContainer(ABC):
    """The one On/Off behaviour every Workflow container shares (#2165, #2168): the
    Workflow, an Application and a Step Group.

    Switching a container sets its own setting and every member's, recursively,
    replacing theirs. A member switched afterwards keeps its own setting, and its
    containers' settings are not changed by it. A container takes part in execution
    while it holds a step that does -- so an Off container never keeps a step that was
    switched On after it from executing.

    Each container states its members (``switched_members``), the steps it holds
    (``held_steps``), how a refusal names it (``switch_label``) and the Workflow it is
    edited within (``_editing``).

    Attributes
    ----------
    enabled : bool
        Its own On/Off.
    """

    enabled: bool

    @property
    @abstractmethod
    def switched_members(self) -> Sequence[Any]:
        """Its immediate members, each switched with it."""

    @property
    @abstractmethod
    def held_steps(self) -> Iterable[WorkflowStep]:
        """Every step it holds, nested ones included."""

    @property
    @abstractmethod
    def switch_label(self) -> str:
        """How a refusal of its switch names it."""

    @abstractmethod
    def _editing(self) -> "Workflow":
        """The Workflow it is edited within, while it may be edited."""

    @property
    def included(self) -> bool:
        """Whether it takes part in execution: it holds a step that does."""
        return any(step.included for step in self.held_steps)

    def set_enabled(self, enabled: Any) -> None:
        """Switch it On or Off, and every member with it, recursively.

        Raises:
            AppError: While its Workflow runs, outside a Workflow, or when ``enabled``
                is not a boolean.
        """
        workflow = self._editing()
        if isinstance(enabled, str) and enabled.strip().lower() in ("true", "false"):
            enabled = enabled.strip().lower() == "true"
        if not isinstance(enabled, bool):
            raise AppError(f"{self.switch_label}: enabled must be a boolean.")
        self.enabled = enabled
        for member in self.switched_members:
            member.set_enabled(enabled)
        workflow.renumber()


class WorkflowStepGroup(OnOffContainer):
    """One ordered position in an Application's path, holding Steps and Step Groups.

    A Step Group belongs to one WorkflowProcess (the Application instance) and
    owns its immediate members in order: Steps of that Application and nested
    Step Groups. It owns how they execute -- ``sequential``, in order, or
    ``parallel``, concurrently within the Workflow's Processors limit -- and its
    own On/Off. Switching it sets every member it holds, nested ones included, to the
    same setting; a member switched afterwards keeps its own (#2165).

    Attributes
    ----------
    name : str
        Its name, unique among the Workflow's steps and groups.
    mode : str
        ``sequential`` or ``parallel``.
    enabled : bool
        Its own On/Off.
    ordinal : int
        Its position, numbered with the steps depth first across the Workflow.
    members : tuple
        Its immediate members, Steps and Step Groups, in order.
    process : WorkflowProcess | None
        The Application instance whose path holds it.
    governed_id : Any
        Its control.workflow_step_group id, None for a group not yet saved.
    """

    def __init__(self, *, name: str, mode: str = "sequential", enabled: bool = True,
                 ordinal: int = 0, members: Sequence[Any] = (),
                 governed_id: Any = None) -> None:
        if not isinstance(name, str) or not name.strip():
            raise AppError("A Workflow step group requires a name.")
        if mode not in GROUP_MODES:
            raise AppError(f"step group '{name}': mode must be sequential or parallel.")
        if not isinstance(enabled, bool):
            raise AppError(f"step group '{name}': enabled must be a boolean.")
        self.name = name
        self.mode = mode
        self.enabled = enabled
        self.ordinal = ordinal
        self.governed_id = governed_id
        self.members: tuple[Any, ...] = tuple(members)
        self.process: Optional["WorkflowProcess"] = None
        #: Its own execution state: PENDING, RUNNING, then SUCCEEDED or FAILED.
        self.state = "PENDING"

    def subject_reference(self) -> dict[str, Any]:
        """This Step Group as a subject (#1955, #2152): its Workflow supplies its identity;
        the group names itself within it -- its name, unique among the Workflow's steps
        and groups."""
        workflow = None if self.process is None else self.process.workflow
        return {"kind": "workflow_step_group",
                "workflow": None if workflow is None else workflow.subject_reference(),
                "name": self.name}

    @property
    def mode_hint(self) -> str:
        """What its execution mode means (#2131), as its projection states it."""
        return {"sequential": "Sequential: Members execute in order.",
                "parallel": "Parallel: Members may execute concurrently."}[self.mode]

    @property
    def steps(self) -> tuple[WorkflowStep, ...]:
        """Every step it holds, nested ones included, in path order."""
        return tuple(step for member in self.members for step in _steps_of(member))

    @property
    def groups(self) -> tuple["WorkflowStepGroup", ...]:
        """Itself and every group nested in it, in path order."""
        return (self, *(group for member in self.members
                        if isinstance(member, WorkflowStepGroup) for group in member.groups))

    # -- its On/Off, as every container switches (OnOffContainer, #2168) ---------

    @property
    def switched_members(self) -> Sequence[Any]:
        """Its immediate members."""
        return self.members

    @property
    def held_steps(self) -> Iterable[WorkflowStep]:
        """Every step it holds."""
        return self.steps

    @property
    def switch_label(self) -> str:
        """How a refusal names it."""
        return f"step group '{self.name}'"

    def update(self, name: str, value: Any) -> None:
        """Edit this group's execution mode; the Workflow's Save persists it."""
        workflow = self._editing()
        if name != "mode":
            raise AppError(f"step group '{self.name}': no setting {name!r}.")
        if value not in GROUP_MODES:
            raise AppError(f"step group '{self.name}': invalid mode {value!r}.")
        self.mode = value
        workflow.renumber()

    def form(self) -> list[dict[str, Any]]:
        """Its On/Off and mode, through the existing object editor."""
        subject = f"group:{self.ordinal}"
        enabled = fixed_field("group.enabled", "On", self.enabled,
                              "Switching it sets every member; a member may then be "
                              "switched on its own.")
        enabled["command"] = {"command": "operate", "object": subject,
                              "operation": "set_enabled", "arguments": {}}
        enabled["value_input"] = "arguments.enabled"
        mode = fixed_field("group.mode", "Execution", self.mode,
                           "Sequential runs members in order; parallel runs them at once.")
        mode.update(control="select", choices=list(GROUP_MODES),
                    command={"command": "operate", "object": subject,
                             "operation": "update", "arguments": {"name": "mode"}},
                    value_input="arguments.value")
        return [definition_section(self.name, [enabled, mode])]

    def projection(self) -> dict[str, Any]:
        """What it is and holds, by the keys the Workflow projects its parts under."""
        return {"subject_reference": self.subject_reference(),
                "name": self.name, "ordinal": self.ordinal, "mode": self.mode,
                "mode_hint": self.mode_hint, "enabled": self.enabled,
                "included": self.included, "state": self.state,
                "process": None if self.process is None else self.process.ordinal,
                "members": [_member_key(member) for member in self.members],
                "form": self.form()}

    # -- its own members (#2132), by the rules its Application path follows --------

    def add_step(self, operation: str, name: str, after: Optional[str] = None) -> WorkflowStep:
        """Add a step of its Application to its members, after ``after`` or at the end."""
        workflow = self._editing()
        step = self.process._new_step(workflow, operation, name)
        _place(self, step, after)
        workflow.adopt(step)
        workflow.renumber()
        return step

    def remove_step(self, name: str) -> None:
        """Remove one of its own member steps from the working definition."""
        workflow = self._editing()
        if isinstance(_named(self, name), WorkflowStepGroup):
            raise AppError(f"step group '{self.name}': '{name}' is a group, not a step.")
        _remove(self, name)
        workflow.renumber()

    def move_step(self, name: str, to: int) -> None:
        """Move one of its own member steps to position ``to`` (0-based)."""
        workflow = self._editing()
        if isinstance(_named(self, name), WorkflowStepGroup):
            raise AppError(f"step group '{self.name}': '{name}' is a group, not a step.")
        _move(self, name, to)
        workflow.renumber()

    def add_group(self, name: str, mode: str = "sequential",
                  after: Optional[str] = None) -> "WorkflowStepGroup":
        """Add an empty nested Step Group to its members, after ``after`` or at the end."""
        workflow = self._editing()
        _free_name(workflow, name, f"step group '{self.name}': a new group")
        group = WorkflowStepGroup(name=name, mode=mode)
        group.process = self.process
        _place(self, group, after)
        workflow.renumber()
        return group

    def remove_group(self, name: str) -> None:
        """Remove one of its own nested groups, with the members it holds."""
        workflow = self._editing()
        if not isinstance(_named(self, name), WorkflowStepGroup):
            raise AppError(f"step group '{self.name}': '{name}' is a step, not a group.")
        _remove(self, name)
        workflow.renumber()

    def move_group(self, name: str, to: int) -> None:
        """Move one of its own nested groups to position ``to`` (0-based)."""
        workflow = self._editing()
        if not isinstance(_named(self, name), WorkflowStepGroup):
            raise AppError(f"step group '{self.name}': '{name}' is a step, not a group.")
        _move(self, name, to)
        workflow.renumber()

    def execute(self, start: Callable[[Any, bool], Future], admitted: Callable[[Any], bool],
                blocked: bool) -> Future:
        """Execute its admitted members as its mode says; a Future of whether any failed.

        The Composite over the Workflow's one bounded executor (#2132): ``start``
        submits a step to that executor, or executes a member group, and answers a
        Future; this group coordinates and holds no worker while it waits.
        ``sequential`` starts each member when the one before it has finished, a
        failure blocking the members after it; ``parallel`` starts them all, a
        failure blocking none of its siblings. ``blocked`` comes from its own
        container. It completes when its admitted members have finished.
        """
        members = [one for one in self.members if admitted(one)]
        self.state = RUNNING
        self._announce()
        if self.mode == "parallel":
            done = _all_of([start(one, blocked) for one in members])
        else:
            done = in_order(members, start, blocked)

        def settle(finished: Future) -> None:
            failed = finished.exception() is not None or bool(finished.result())
            self.state = FAILED if failed else SUCCEEDED
            self._announce()

        done.add_done_callback(settle)
        return done

    def _announce(self) -> None:
        """Tell its Workflow's observers this group changed."""
        workflow = None if self.process is None else self.process.workflow
        if workflow is not None:
            workflow.group_changed(self)

    def _editing(self) -> "Workflow":
        """The Workflow this group is edited within, while it may be edited."""
        if self.process is None or self.process.workflow is None:
            raise AppError(f"step group '{self.name}' belongs to no workflow to edit it in.")
        self.process.workflow.refuse_edit_while_directing()
        return self.process.workflow


def in_order(members: Sequence[Any], start: Callable[[Any, bool], Future],
             blocked: bool) -> Future:
    """Start each member when the one before it has finished; a Future of any failure.

    A sequential container's coordination -- an Application path or a Sequential
    group (#2132): a member that failed blocks those after it, as the Workflow's
    release rule reads ``blocked``. A refusal a member raised ends the sequence and
    is the Future's exception. Nothing waits: each finish starts the next.
    """
    done: Future = Future()

    def advance(index: int, failed: bool) -> None:
        if index >= len(members):
            done.set_result(failed)
            return
        started = start(members[index], blocked or failed)

        def next_member(finished: Future) -> None:
            refusal = finished.exception()
            if refusal is not None:
                done.set_exception(refusal)
                return
            advance(index + 1, failed or bool(finished.result()))

        started.add_done_callback(next_member)

    advance(0, False)
    return done


def _all_of(futures: Sequence[Future]) -> Future:
    """A Future finished when every one of ``futures`` has: whether any failed.

    A Parallel group's completion (#2132). A refusal raised by any member is the
    result once all have finished, as the parallel release always settled.
    """
    done: Future = Future()
    if not futures:
        done.set_result(False)
        return done

    def check(_finished: Future) -> None:
        if not all(one.done() for one in futures):
            return
        refusal = next((one.exception() for one in futures
                        if one.exception() is not None), None)
        try:
            if refusal is not None:
                done.set_exception(refusal)
            else:
                done.set_result(any(bool(one.result()) for one in futures))
        except InvalidStateError:
            # Another member's finish settled it first.
            pass

    for one in futures:
        one.add_done_callback(check)
    return done


def _held(container: Any) -> tuple[Any, ...]:
    """A container's immediate members: an Application path or a group's members."""
    return container.path if isinstance(container, WorkflowProcess) else container.members


def _hold(container: Any, members: Sequence[Any]) -> None:
    """Set a container's immediate members, in order."""
    if isinstance(container, WorkflowProcess):
        container.path = tuple(members)
    else:
        container.members = tuple(members)


def _named(container: Any, name: str) -> Any:
    """The container's immediate member of that name, Step or Step Group.

    Raises:
        AppError: When it holds none; a nested member is its own group's to edit.
    """
    found = next((one for one in _held(container)
                  if (one.name if isinstance(one, WorkflowStepGroup) else one.id) == name),
                 None)
    if found is None:
        raise AppError(f"'{_label(container)}' holds no step or group '{name}'.")
    return found


def _label(container: Any) -> str:
    return container.name


def _free_name(workflow: "Workflow", name: str, what: str) -> None:
    """Refuse a blank name, or one a step or group of the Workflow already has.

    Steps and Step Groups share one namespace: a selection names either (#2132).
    """
    if not str(name or "").strip():
        raise AppError(f"{what} needs a name.")
    if name in workflow.steps or any(one.name == name for one in workflow.groups):
        raise AppError(f"workflow '{workflow.name}' already has a step or group '{name}'.")


def _place(container: Any, member: Any, after: Optional[str]) -> None:
    """Put ``member`` after the immediate member ``after`` names, or at the end."""
    held = list(_held(container))
    landed = len(held) if after is None else held.index(_named(container, after)) + 1
    held.insert(landed, member)
    _hold(container, held)


def _remove(container: Any, name: str) -> Any:
    """Take the immediate member of that name out of the container; it is answered."""
    member = _named(container, name)
    _hold(container, [one for one in _held(container) if one is not member])
    return member


def _move(container: Any, name: str, to: int) -> None:
    """Move the immediate member of that name to position ``to`` (0-based)."""
    member = _named(container, name)
    held = _held(container)
    position = position_at(to, len(held), f"'{_label(container)}': member")
    if held.index(member) == position:
        return
    reordered = [one for one in held if one is not member]
    reordered.insert(position, member)
    _hold(container, reordered)


def _steps_of(member: Any) -> tuple[WorkflowStep, ...]:
    """The steps a path member stands for: itself, or a group's steps in order."""
    return member.steps if isinstance(member, WorkflowStepGroup) else (member,)


def _member_key(member: Any) -> str:
    """A path member's key, as the Workflow projects it: ``step:N`` or ``group:N``."""
    kind = "group" if isinstance(member, WorkflowStepGroup) else "step"
    return f"{kind}:{member.ordinal}"


def position_at(to: Any, count: int, what: str) -> int:
    """``to`` as a 0-based position among ``count`` parts, or a refusal (#1325).

    Raises:
        AppError: When ``to`` is not a whole number naming one of the positions.
    """
    if isinstance(to, bool) or not isinstance(to, int) or not 0 <= to < count:
        raise AppError(f"{what}: no position {to!r} among {count}.")
    return to


class WorkflowProcess(OnOffContainer):
    """One Application instantiated in a workflow, with its configuration and steps.

    Attributes
    ----------
    name : str
        The process's governed name.
    ordinal : int
        The process's position in its workflow.
    application : Application
        The existing Application this process instantiates.
    config : dict | None
        This instance's application configuration as governed; None where the
        governed value is null, kept distinct from an empty mapping.
    steps : tuple[WorkflowStep, ...]
        The process's steps, in the order hydration gives them.
    workflow : Workflow | None
        The Workflow this process belongs to; set by that Workflow when it is
        constructed, None before.
    governed_id : Any
        The governed row this process was hydrated from (control.workflow_process
        id), None for a process built otherwise (backlog 1126).
    enabled : bool
        Its own On/Off (#2165). Switching it sets every member of its path, nested
        ones included; a member switched afterwards keeps its own.
    """

    def __init__(
        self,
        *,
        name: str,
        ordinal: int,
        application: Application,
        config: Optional[Mapping[str, Any]],
        steps: Sequence[WorkflowStep] = (),
        governed_id: Any = None,
        configured_config: Optional[Mapping[str, Any]] = None,
        path: Optional[Sequence[Any]] = None,
        enabled: bool = True,
    ) -> None:
        """Hold the Application instance, its configuration and its steps.

        Parameters
        ----------
        name, ordinal
            The process's governed identity and position.
        governed_id : Any
            The governed row it was hydrated from, where it was.
        application : Application
            The Application this process instantiates.
        config : Mapping[str, Any] | None
            The process's application configuration as governed, resolved. Copied,
            so no other process or caller shares it.
        configured_config : Mapping[str, Any] | None
            The same configuration as governed, its {} expressions intact (#1325);
            None when it was not given apart. Copied; resolution never writes to it.
        steps : Sequence[WorkflowStep]
            The process's steps, each already bound by hydration, when its path
            holds steps only. Each is made this process's own.
        path : Sequence | None
            Its ordered path of Steps and Step Groups (#2132), instead of ``steps``.
        enabled : bool
            Its own On/Off as governed (#2165); On where none is stated.

        Raises
        ------
        AppError
            When a step instantiates an operation this process's Application
            does not publish, or already belongs to another process, or ``enabled``
            is not a boolean.
        """
        if not name:
            raise AppError("a workflow process is missing required 'name'.")
        if not isinstance(enabled, bool):
            raise AppError(f"process '{name}': enabled must be a boolean.")
        self.enabled = enabled
        self.name = name
        self.ordinal = ordinal
        self.governed_id = governed_id
        self.application = application
        self.config: Optional[dict[str, Any]] = (
            None if config is None else deepcopy(dict(config))
        )
        stated = config if configured_config is None else configured_config
        self.configured_config: Optional[dict[str, Any]] = (
            None if stated is None else deepcopy(dict(stated))
        )
        # By identity: a step is bound to the operation object its Application
        # published, so an equal operation another Application publishes is not it.
        published = application.workflow_operations
        self.path: tuple[Any, ...] = tuple(steps if path is None else path)
        for step in self.steps:
            if not any(step.operation is one for one in published):
                raise AppError(
                    f"process '{name}': step '{step.id}' instantiates operation "
                    f"'{step.operation.name}', which application "
                    f"'{application.name}' does not publish."
                )
            if step.process is not None:
                raise AppError(
                    f"process '{name}': step '{step.id}' already belongs to process "
                    f"'{step.process.name}'."
                )
        for step in self.steps:
            step.process = self
        for group in self.groups:
            group.process = self
        self.workflow: Optional["Workflow"] = None

    def subject_reference(self) -> dict[str, Any]:
        """This Application path as a subject (#1955, #2152): its Workflow supplies its
        identity; the process names itself within it by its governed name."""
        return {"kind": "workflow_process",
                "workflow": None if self.workflow is None else self.workflow.subject_reference(),
                "name": self.name}

    @property
    def steps(self) -> tuple[WorkflowStep, ...]:
        """Every step of its path, those in groups included, in path order."""
        return tuple(step for member in self.path for step in _steps_of(member))

    @property
    def groups(self) -> tuple[WorkflowStepGroup, ...]:
        """Every Step Group of its path, nested ones included, in path order."""
        return tuple(group for member in self.path
                     if isinstance(member, WorkflowStepGroup) for group in member.groups)

    # -- its On/Off, as every container switches (OnOffContainer, #2168) ---------

    @property
    def switched_members(self) -> Sequence[Any]:
        """The members of its path."""
        return self.path

    @property
    def held_steps(self) -> Iterable[WorkflowStep]:
        """Every step of its path."""
        return self.steps

    @property
    def switch_label(self) -> str:
        """How a refusal names it."""
        return f"process '{self.name}'"

    # -- editing its steps (#1325) -------------------------------------------

    def add_step(self, operation: str, name: str, after: Optional[str] = None) -> WorkflowStep:
        """Add a step instantiating one of its application's operations.

        Only the working definition changes; it is written when the Workflow is
        saved. The step is bound through the Workflow's approved implementation
        catalog, its settings start from the operation's contract_sample, and
        apply_only and always_run start false. It goes after the step ``after``
        names, which must be one of this process's, or at the end of this
        process's steps; the Workflow-wide order is restated.

        Args:
            operation: The operation, as the application publishes it.
            name: The step's name: not blank, and no other step of the Workflow
                has it.
            after: The step of this process it follows, or None for the end.

        Returns:
            The step added.

        Raises:
            AppError: While the Workflow runs, outside a Workflow, for a blank or
                taken name, an ``after`` this process does not hold, or an
                operation the application does not publish or approve.
        """
        workflow = self._editing()
        step = self._new_step(workflow, operation, name)
        _place(self, step, after)
        workflow.adopt(step)
        workflow.renumber()
        return step

    def _new_step(self, workflow: "Workflow", operation: str, name: str) -> WorkflowStep:
        """A new step of this Application, for this path or one of its groups.

        Raises:
            AppError: For a blank name, a name a step or group already has, or an
                operation the application does not publish or approve.
        """
        _free_name(workflow, name, f"process '{self.name}': a new step")
        published = next((one for one in self.application.workflow_operations
                          if one.name == operation), None)
        sample = deepcopy(dict(published.contract_sample)) if published is not None else {}
        step = WorkflowStep(
            id=name,
            process_name=self.name,
            label="",
            ordinal=0,
            application=self.application,
            operation_name=operation,
            approved=workflow.approved_for(self.application.name),
            settings=sample,
            configured_settings=sample,
            apply_only=False,
            always_run=False,
        )
        step.process = self
        return step

    def remove_step(self, name: str) -> None:
        """Remove one of its own path's steps from the working definition.

        A step held by a Step Group is that group's to remove (#2132). Nothing is
        written.

        Raises:
            AppError: While the Workflow runs, outside a Workflow, or when its path
                holds no step of that name.
        """
        workflow = self._editing()
        _remove(self, self._step_named(name).id)
        workflow.renumber()

    def add_group(self, name: str, mode: str = "sequential",
                  after: Optional[str] = None) -> WorkflowStepGroup:
        """Add an empty Step Group to its own path, after ``after`` or at the end.

        Raises:
            AppError: While the Workflow runs, for a blank or taken name, an invalid
                mode, or an ``after`` its path does not hold.
        """
        workflow = self._editing()
        _free_name(workflow, name, f"process '{self.name}': a new group")
        group = WorkflowStepGroup(name=name, mode=mode)
        group.process = self
        _place(self, group, after)
        workflow.renumber()
        return group

    def remove_group(self, name: str) -> None:
        """Remove one of its own path's groups, with the members it holds."""
        workflow = self._editing()
        _remove(self, self._group_named(name).name)
        workflow.renumber()

    def move_group(self, name: str, to: int) -> None:
        """Move one of its own path's groups to position ``to`` (0-based)."""
        workflow = self._editing()
        _move(self, self._group_named(name).name, to)
        workflow.renumber()

    def _group_named(self, name: str) -> WorkflowStepGroup:
        """The Step Group of that name among its own path members."""
        member = _named(self, name)
        if not isinstance(member, WorkflowStepGroup):
            raise AppError(f"process '{self.name}': '{name}' is a step, not a group.")
        return member

    def move_step(self, name: str, to: int) -> None:
        """Move one of its steps to position ``to`` (0-based) in its own path.

        A step moves within its process only. Moving it where it is changes
        nothing. Nothing is written.

        Raises:
            AppError: While the Workflow runs, outside a Workflow, when this
                process holds no step of that name, or ``to`` names no position.
        """
        workflow = self._editing()
        _move(self, self._step_named(name).id, to)
        workflow.renumber()

    def _step_named(self, name: str) -> WorkflowStep:
        """The step of that name among this process's own path members.

        A step held by a Step Group is that group's to edit (#2132).

        Raises:
            AppError: When it holds none.
        """
        step = next((one for one in self.path
                     if not isinstance(one, WorkflowStepGroup) and one.id == name), None)
        if step is None:
            raise AppError(f"process '{self.name}' holds no step '{name}'.")
        return step

    def _editing(self) -> "Workflow":
        """The Workflow this process is edited within, while it may be edited."""
        if self.workflow is None:
            raise AppError(f"process '{self.name}' belongs to no workflow to edit it in.")
        self.workflow.refuse_edit_while_directing()
        return self.workflow

    def data_source(self, name: str) -> Namespace:
        """One of this process's data sources, by name (backlogs 1032, 1043).

        A data source is part of the process's governed configuration
        (``config.data_sources``), held here as the Workflow's hydration
        resolved it, so its paths are the workflow's paths. A step asks its own
        process; nothing reads the configuration or the runtime context for one.

        Raises:
            AppError: When this process declares no data source of that name.
        """
        return self._named("data_sources", name, "data source")

    def analysis_config(self, name: str) -> Namespace:
        """One of this process's analysis configs, by name (backlog 1005).

        An analysis config is part of the process's governed configuration
        (``config.analysis_configs``), held here as the Workflow's hydration
        resolved it. A step asks its own process; nothing reads the runtime
        context for one.

        Raises:
            AppError: When this process declares no analysis config of that name.
        """
        return self._named("analysis_configs", name, "analysis config")

    def config_section(self, name: str) -> Namespace:
        """The named mapping section of this process's hydrated configuration (#1005).

        Exactly the mapping already held in ``config[name]``, attribute-readable:
        nothing merged, defaulted or interpreted, and read from nowhere else.

        Raises:
            AppError: When this process's configuration has no mapping of that name.
        """
        section = (self.config or {}).get(name)
        if not isinstance(section, Mapping):
            raise AppError(f"process '{self.name}' declares no configuration section '{name}'.")
        return Namespace(dict(section))

    def _named(self, section: str, name: str, kind: str) -> Namespace:
        """The entry named ``name`` in this process's hydrated ``config[section]``.

        The one lookup every named entry of the process's configuration is read
        through, so no two answers drift. Attribute-readable; nothing is copied
        from anywhere but this process's own configuration.
        """
        for entry in (self.config or {}).get(section) or []:
            if isinstance(entry, Mapping) and entry.get("name") == name:
                return Namespace(dict(entry))
        raise AppError(f"process '{self.name}' declares no {kind} '{name}'.")

    def facts(self) -> list[dict[str, str]]:
        """What this process is, as its editor states it (#1325): label and value."""
        return [
            {"label": "Process", "value": self.name},
            {"label": "Application", "value": self.application.name},
        ]

    def fields(self) -> list[dict[str, Any]]:
        """Its On/Off and its application configuration, configured beside resolved (#1325).

        Its On/Off declares its command (#2165). The configuration is shown, not
        edited: no application publishes what a process's configuration may hold
        (backlog application.configuration_layer), so none of its fields declares one.
        """
        return form_fields(self.form())

    def form(self) -> list[dict[str, Any]]:
        """Its settings as its editor presents them (#1325): what the workflow defines
        for this process -- its On/Off edited as a group's is (#2165) -- then its
        application's configuration, shown, not edited."""
        enabled = fixed_field("process.enabled", "On", self.enabled,
                              "Switching it sets every member; a member may then be "
                              "switched on its own.")
        enabled["command"] = {"command": "operate", "object": f"process:{self.ordinal}",
                              "operation": "set_enabled", "arguments": {}}
        enabled["value_input"] = "arguments.enabled"
        return [
            definition_section("Workflow", [
                enabled,
                fixed_field("process.name", "name", self.name, "The process's name in the workflow."),
                fixed_field("process.ordinal", "ordinal", self.ordinal,
                            "Its position in the workflow."),
                fixed_field("process.application", "application", self.application.name,
                            "The application this process instantiates; not changed here."),
            ]),
            definition_section(f"{self.application.name} settings",
                               setting_form(self.configured_config, self.config)),
        ]

    @classmethod
    def hydrate(
        cls,
        rows: Sequence[Mapping[str, Any]],
        *,
        application: Application,
        approved: Mapping[str, Callable[..., Any]],
    ) -> "WorkflowProcess":
        """The process its governed rows state, with its steps (backlog 963).

        ``rows`` are this process's rows of control.workflow_flat_vw, their
        configuration already resolved by the workflow's hydration. A process
        without steps is one row with no step columns, and has no steps.

        Raises:
            AppError: When the rows are empty, or a step or the process is refused.
        """
        if not rows:
            raise AppError("a workflow process was hydrated from no rows.")
        first = rows[0]
        # Its path (#2132): each step row names the group holding it, each group
        # row its parent group; every container lists its members by ordinal.
        held: dict[Any, list[Any]] = {}
        groups: dict[Any, WorkflowStepGroup] = {}
        for row in rows:
            if row.get("workflow_step_group_id") is not None:
                group = WorkflowStepGroup(
                    name=str(row.get("group_name") or ""),
                    mode=str(row.get("group_mode") or ""),
                    enabled=bool(row.get("group_enabled")),
                    ordinal=int(row["group_ordinal"]),
                    governed_id=row["workflow_step_group_id"],
                )
                groups[row["workflow_step_group_id"]] = group
                held.setdefault(row.get("parent_workflow_step_group_id"), []).append(group)
            elif row.get("workflow_step_id") is not None:
                step = WorkflowStep.hydrate(row, application=application, approved=approved)
                held.setdefault(row.get("step_workflow_step_group_id"), []).append(step)
        for governed, group in groups.items():
            group.members = tuple(sorted(held.get(governed, []), key=lambda one: one.ordinal))
        return cls(
            name=str(first.get("process_name") or ""),
            ordinal=int(first["process_ordinal"]),
            governed_id=first.get("workflow_process_id"),
            application=application,
            config=first.get("process_config"),
            configured_config=first.get("configured_process_config"),
            path=sorted(held.get(None, []), key=lambda one: one.ordinal),
            # Its own On/Off (#2165), On where the governed rows state none.
            enabled=bool(first.get("process_enabled", True)),
        )
