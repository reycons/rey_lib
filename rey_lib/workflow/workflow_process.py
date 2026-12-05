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
    RUNNING, SWITCH_OFF, SWITCH_ON, SWITCH_PARTIAL, WorkflowPart, WorkflowStep,
    configured_and_resolved, definition_section, fixed_field, form_fields, setting_form,
)

if TYPE_CHECKING:
    from rey_lib.workflow.workflow import Workflow

__all__ = ["WorkflowProcess", "WorkflowStepGroup"]



class WorkflowContainer(WorkflowPart, ABC):
    """The one container contract of a Workflow (#2165, #2199): the Workflow, an
    Application and a Step Group.

    A container owns its immediate members: their order, the structural changes to
    them, their numbering and the propagation of its On/Off. It talks only to its
    immediate members, each of which does the same with its own -- recursion is the
    members' answer, never a walk from outside. Every member knows the container
    holding it (``container``).

    A container states its members (``contained``), stores a new order of them
    (``_hold``), says how a refusal names it (``switch_label``) and the Workflow it is
    edited within (``_editing``).

    ITS ON/OFF STATE IS DERIVED (#2200): On when every member is On, Off when every
    member is Off, Partial otherwise -- a member's own state, a group's included. It is
    reassessed when a member's state or the membership changes, and the change rises to
    its own container; reassessing never switches anything below. Only an explicit
    switch (``set_enabled``) propagates down. An empty container states its own setting.

    Attributes
    ----------
    enabled : bool
        Its own explicit setting: what it was last switched to, or governed as.
    container : WorkflowContainer | None
        The container holding it; None for the Workflow.
    """

    enabled: bool
    _switch_state: Optional[str] = None

    @property
    @abstractmethod
    def contained(self) -> tuple[Any, ...]:
        """Its immediate members, in order."""

    @abstractmethod
    def _hold(self, members: tuple[Any, ...]) -> None:
        """Store exactly ``members`` as its own collection, in that order."""

    def _contain(self, members: Sequence[Any]) -> None:
        """Hold exactly ``members``, in that order, as its own, and reassess its state."""
        self._hold(self._adopt(members))
        self.reassess()

    @property
    @abstractmethod
    def switch_label(self) -> str:
        """How a refusal names it."""

    @abstractmethod
    def _editing(self) -> "Workflow":
        """The Workflow it is edited within, while it may be edited."""

    def _adopt(self, members: Sequence[Any]) -> tuple[Any, ...]:
        """Make each of ``members`` its own: each knows it as its container."""
        for member in members:
            member.container = self
        return tuple(members)

    # -- what it holds, as its members state it -----------------------------------

    @property
    def held_steps(self) -> tuple[WorkflowStep, ...]:
        """Every step it holds, nested ones included, in path order."""
        return tuple(step for member in self.contained for step in member.held_steps)

    @property
    def held_groups(self) -> tuple["WorkflowStepGroup", ...]:
        """Every Step Group it holds, nested ones included, in path order."""
        return tuple(group for member in self.contained for group in member.held_groups)

    @property
    def included(self) -> bool:
        """Whether it takes part in execution: it holds a step that does."""
        return any(step.included for step in self.held_steps)

    @property
    def shows_its_members(self) -> bool:
        """Whether its Workflow's map shows its members (#2206): always, unless it says
        otherwise."""
        return True

    def declared_actions(self) -> dict[str, list[dict[str, Any]]]:
        """Its own controls and every member's, each by its projection key (#2204)."""
        return {self.key: self.actions(),
                **{key: offered for member in self.contained
                   for key, offered in member.declared_actions().items()}}

    def part(self, key: str) -> Any:
        """Itself, or the member at any depth, whose projection key is ``key``; None when
        it holds none. Each member answers for what it holds (#2204)."""
        if self.key == key:
            return self
        return next((found for found in (member.part(key) for member in self.contained)
                     if found is not None), None)

    def containment(self) -> list[tuple[str, str]]:
        """Its containment, by projection key: itself to each member, then what each
        member contains (#2202)."""
        return [pair for member in self.contained
                for pair in ((self.key, member.key), *member.containment())]

    # -- its On/Off -------------------------------------------------------------------

    @property
    def switch_state(self) -> str:
        """Its derived On/Off state: On, Off or Partial (#2200)."""
        if self._switch_state is None:
            self.reassess()
        return self._switch_state

    def reassess(self) -> None:
        """Derive its state from its members' states, and, when it changed, let its own
        container reassess too (#2200). Upward only: no member is switched."""
        states = {member.switch_state for member in self.contained}
        if not states:
            derived = SWITCH_ON if self.enabled else SWITCH_OFF
        elif states == {SWITCH_ON}:
            derived = SWITCH_ON
        elif states == {SWITCH_OFF}:
            derived = SWITCH_OFF
        else:
            derived = SWITCH_PARTIAL
        changed = derived != self._switch_state
        self._switch_state = derived
        if changed and self.container is not None:
            self.container.reassess()

    def set_enabled(self, enabled: Any) -> None:
        """Switch it On or Off explicitly, and every member with it, recursively; its
        state, and its containers', are then reassessed upward (#2200).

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
        for member in self.contained:
            member.set_enabled(enabled)
        self.reassess()
        workflow.renumber()

    # -- its execution (#2201) -----------------------------------------------------------

    @property
    def execution_mode(self) -> "ExecutionMode":
        """The mode its members execute in: Sequential, unless it is set otherwise."""
        return SEQUENTIAL

    def execute(self, start: Callable[[Any, bool], Future], admitted: Callable[[Any], bool],
                blocked: bool) -> Future:
        """Execute its admitted members as its mode coordinates them; a Future of whether
        any failed. ``start`` starts one member; ``blocked`` comes from its container."""
        return self.execution_mode.execute(
            [one for one in self.contained if admitted(one)], start, blocked)

    def direct(self, direction: Any, blocked: bool) -> Future:
        """Direct its members in ``direction`` (#2203): those the direction admits, each
        directing itself, as its mode coordinates them. ``blocked`` comes from its own
        container; a Future of whether any failed."""
        return self.execute(lambda member, held_back: member.direct(direction, held_back),
                            direction.admits, blocked)

    def execution_links(self, admitted: Any) -> "Contribution":
        """Its execution contribution over the steps in ``admitted`` (#2201): its members'
        contributions, composed by its mode -- where lines enter and leave it and the
        step-to-step links inside it."""
        parts = [part for part in (member.execution_links(admitted) for member in self.contained)
                 if part[0]]
        return self.execution_mode.compose(parts)

    # -- its order --------------------------------------------------------------------

    def number(self, sequence: int) -> int:
        """Number its members on from ``sequence``, each before what it holds -- the one
        sequence steps and groups share, as control.workflow_update stores it (#2132).
        Answers the last number given."""
        for member in self.contained:
            sequence += 1
            member.ordinal = sequence
            sequence = member.number(sequence)
        return sequence

    # -- its structure ----------------------------------------------------------------

    def member(self, name: str) -> Any:
        """Its immediate member of that name.

        Raises:
            AppError: When it holds none; a nested member is its own container's.
        """
        found = next((one for one in self.contained if one.member_name == name), None)
        if found is None:
            raise AppError(f"{self.switch_label} holds no member '{name}'.")
        return found

    def place(self, member: Any, after: Optional[str] = None) -> None:
        """Hold ``member`` after the immediate member ``after`` names, or at the end."""
        held = list(self.contained)
        held.insert(len(held) if after is None else held.index(self.member(after)) + 1, member)
        self._contain(held)

    def insert(self, member: Any, position: int) -> None:
        """Hold ``member`` at ``position`` (0-based) among its members.

        Raises:
            AppError: When ``position`` names no place among them.
        """
        held = list(self.contained)
        held.insert(position_at(position, len(held) + 1, f"{self.switch_label}: member"), member)
        self._contain(held)

    def take(self, member: Any) -> Any:
        """Let go of ``member`` -- one of its own, or the one its name names -- and answer it.

        Raises:
            AppError: When it holds no such member.
        """
        held = member if not isinstance(member, str) else self.member(member)
        if not any(one is held for one in self.contained):
            raise AppError(f"{self.switch_label} holds no such member.")
        self._contain([one for one in self.contained if one is not held])
        held.container = None
        return held

    def move(self, name: str, to: Any) -> None:
        """Move its immediate member of that name to position ``to`` (0-based).

        Raises:
            AppError: When it holds no such member, or ``to`` names no position.
        """
        moved = self.member(name)
        held = self.contained
        position = position_at(to, len(held), f"{self.switch_label}: member")
        if held.index(moved) == position:
            return
        reordered = [one for one in held if one is not moved]
        reordered.insert(position, moved)
        self._contain(reordered)


class PathContainer(WorkflowContainer):
    """An Application path or a Step Group (#2132, #2199): the containers that hold
    steps of one Application and Step Groups, edited the same way.

    States the Application instance its steps belong to (``application_process``).
    """

    @property
    @abstractmethod
    def application_process(self) -> "WorkflowProcess":
        """The Application instance whose steps it holds."""

    def add_step(self, operation: str, name: str, after: Optional[str] = None) -> WorkflowStep:
        """Add a step of its Application to its members, after ``after`` or at the end.

        Only the working definition changes; it is written when the Workflow is saved.
        The step starts from its operation's contract_sample, apply_only and always_run
        false.

        Raises:
            AppError: While the Workflow runs, outside a Workflow, for a blank or taken
                name, an ``after`` it does not hold, or an operation the application
                does not publish or approve.
        """
        workflow = self._editing()
        step = self.application_process.new_step(workflow, operation, name)
        self.place(step, after)
        workflow.adopt(step)
        workflow.renumber()
        return step

    def remove_step(self, name: str) -> None:
        """Remove one of its own member steps; a nested one is its own group's (#2132).

        Raises:
            AppError: While the Workflow runs, or when it holds no step of that name.
        """
        workflow = self._editing()
        self.take(self._member_of_kind(name, WorkflowStep.member_kind))
        workflow.renumber()

    def move_step(self, name: str, to: int) -> None:
        """Move one of its own member steps to position ``to`` (0-based)."""
        workflow = self._editing()
        self.move(self._member_of_kind(name, WorkflowStep.member_kind).member_name, to)
        workflow.renumber()

    def add_group(self, name: str, mode: str = "sequential",
                  after: Optional[str] = None) -> "WorkflowStepGroup":
        """Add an empty Step Group to its members, after ``after`` or at the end.

        Raises:
            AppError: While the Workflow runs, for a blank or taken name, an invalid
                mode, or an ``after`` it does not hold.
        """
        workflow = self._editing()
        workflow.require_free_name(name, f"{self.switch_label}: a new group")
        group = WorkflowStepGroup(name=name, mode=mode)
        self.place(group, after)
        workflow.renumber()
        return group

    def remove_group(self, name: str) -> None:
        """Remove one of its own member groups, with the members it holds."""
        workflow = self._editing()
        self.take(self._member_of_kind(name, WorkflowStepGroup.member_kind))
        workflow.renumber()

    def move_group(self, name: str, to: int) -> None:
        """Move one of its own member groups to position ``to`` (0-based)."""
        workflow = self._editing()
        self.move(self._member_of_kind(name, WorkflowStepGroup.member_kind).member_name, to)
        workflow.renumber()

    def _member_of_kind(self, name: str, kind: str) -> Any:
        """Its immediate member of that name, which must be a ``kind`` (step or group).

        Raises:
            AppError: When it holds none, or that member is of the other kind.
        """
        found = self.member(name)
        if found.member_kind != kind:
            raise AppError(f"{self.switch_label}: '{name}' is a {found.member_kind}, "
                           f"not a {kind}.")
        return found


class WorkflowStepGroup(PathContainer):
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
        self.members: tuple[Any, ...] = ()
        self._contain(members)
        #: Its own execution state: PENDING, RUNNING, then SUCCEEDED or FAILED.
        self.state = "PENDING"

    #: What it is among a path's members (#2199): a group, beside steps.
    member_kind = "group"
    #: What it answers to an operate command (#2132, #2165): its mode, its On/Off and
    #: its own members.
    operations = ("update", "set_enabled", "add_step", "remove_step", "move_step",
                  "add_group", "remove_group", "move_group")

    @property
    def member_name(self) -> str:
        """The name a container finds it by."""
        return self.name

    def actions(self) -> list[dict[str, Any]]:
        """Its own controls (#2204): every part's, then its +/- (#2131), which its
        Workflow's map state answers."""
        return [*super().actions(), self.root.members_toggle(self)]

    def subject_reference(self) -> dict[str, Any]:
        """This Step Group as a subject (#1955, #2152): its Workflow supplies its identity;
        the group names itself within it -- its name, unique among the Workflow's steps
        and groups."""
        workflow = None if self.process is None else self.process.workflow
        return {"kind": "workflow_step_group",
                "workflow": None if workflow is None else workflow.subject_reference(),
                "name": self.name}

    @property
    def execution_mode(self) -> "ExecutionMode":
        """The mode its members execute in, as it is set (#2201)."""
        return EXECUTION_MODES[self.mode]

    @property
    def mode_hint(self) -> str:
        """What its execution mode means (#2131), as its mode states it."""
        return self.execution_mode.hint

    # -- the container contract (#2199) -------------------------------------------

    @property
    def contained(self) -> tuple[Any, ...]:
        """Its immediate members, Steps and Step Groups, in order."""
        return self.members

    def _hold(self, members: tuple[Any, ...]) -> None:
        """Store exactly ``members`` as its members, in that order."""
        self.members = members

    @property
    def switch_label(self) -> str:
        """How a refusal names it."""
        return f"step group '{self.name}'"

    @property
    def process(self) -> Optional["WorkflowProcess"]:
        """The Application instance whose path holds it: its container's; None until held."""
        return None if self.container is None else self.container.application_process

    @property
    def application_process(self) -> "WorkflowProcess":
        """The Application instance whose path holds it."""
        return self.process

    @property
    def held_groups(self) -> tuple["WorkflowStepGroup", ...]:
        """Itself, then every group nested in it, in path order."""
        return (self, *super().held_groups)

    @property
    def steps(self) -> tuple[WorkflowStep, ...]:
        """Every step it holds, nested ones included, in path order."""
        return self.held_steps

    @property
    def groups(self) -> tuple["WorkflowStepGroup", ...]:
        """Itself and every group nested in it, in path order."""
        return self.held_groups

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
                "switch_state": self.switch_state,
                "included": self.included, "state": self.state,
                "process": None if self.process is None else self.process.ordinal,
                "members": [member.key for member in self.members],
                "form": self.form(),
                # Its participation in the path its Workflow releases, whether its
                # Workflow's map shows its members, and where it sits (#2131, #2204, #2206).
                "on_path": self.root.on_path(self),
                "expanded": self.shows_its_members,
                **self.placement()}

    @property
    def shows_its_members(self) -> bool:
        """Whether its Workflow's map shows its members: its +/- (#2131), the map state
        its Workflow holds."""
        return self.root.shows_members(self)

    def explained(self) -> dict[str, Any]:
        """Itself as an explain gesture names it (#1925, #2204)."""
        return {"member_kind": "step_group", "label": self.name, "mode": self.mode,
                "ordinal": self.ordinal}

    def persisted(self, identified: bool) -> dict[str, Any]:
        """Its definition entry, its members' entries within it (#2132, #2204): with its
        governed id for the saved definition, without it for an execution configuration."""
        return {"type": "group",
                **({"workflow_step_group_id": self.governed_id} if identified else {}),
                "name": self.name, "mode": self.mode, "enabled": self.enabled,
                "steps": [member.persisted(identified) for member in self.members]}

    def execute(self, start: Callable[[Any, bool], Future], admitted: Callable[[Any], bool],
                blocked: bool) -> Future:
        """Execute its admitted members as its mode coordinates them (#2132, #2201),
        holding its own execution state while they run."""
        self.state = RUNNING
        self._announce()
        done = super().execute(start, admitted, blocked)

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


#: One part's execution contribution (#2201): the participating steps a line enters it
#: at, the ones it leaves from, and the step-to-step links inside it.
Contribution = tuple[list[WorkflowStep], list[WorkflowStep], list[tuple[WorkflowStep, WorkflowStep]]]


class ExecutionMode(ABC):
    """How a container's members execute (#2132, #2201): the one place a mode's meaning
    lives -- their coordination (``execute``) and their execution dependencies, its
    branching and convergence (``compose``). Execution, relationships and path selection
    all ask it; none interprets the mode itself."""

    #: Its governed name, as a Step Group stores it.
    name: str
    #: What it means, as a Step Group states it (#2131).
    hint: str

    @abstractmethod
    def execute(self, members: Sequence[Any], start: Callable[[Any, bool], Future],
                blocked: bool) -> Future:
        """Start ``members`` as this mode coordinates them; a Future of whether any failed."""

    @abstractmethod
    def compose(self, parts: Sequence[Contribution]) -> Contribution:
        """A container's contribution from its participating members', in member order."""


class SequentialMode(ExecutionMode):
    """Members in order: each starts when the one before it has finished, and depends on
    it -- a line runs from where one member is left to where the next is entered."""

    name = "sequential"
    hint = "Sequential: Members execute in order."

    def execute(self, members: Sequence[Any], start: Callable[[Any, bool], Future],
                blocked: bool) -> Future:
        """Start each member when the one before it has finished; a Future of any failure.

        A member that failed blocks those after it, as the step's release reads
        ``blocked``. A refusal a member raised ends the sequence and is the Future's
        exception. Nothing waits: each finish starts the next.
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

    def compose(self, parts: Sequence[Contribution]) -> Contribution:
        """Entered where its first member is, left where its last is; each member's exits
        link to the next member's entries."""
        links = [link for part in parts for link in part[2]]
        if not parts:
            return [], [], links
        for before, after in zip(parts, parts[1:]):
            links += [(left, entered) for left in before[1] for entered in after[0]]
        return list(parts[0][0]), list(parts[-1][1]), links


class ParallelMode(ExecutionMode):
    """Members at once: all start together, none depends on another -- the lines into
    the container branch to every member and converge after all of them."""

    name = "parallel"
    hint = "Parallel: Members may execute concurrently."

    def execute(self, members: Sequence[Any], start: Callable[[Any, bool], Future],
                blocked: bool) -> Future:
        """Start them all; a Future finished when every one has, of whether any failed.

        A refusal raised by any member is the result once all have finished.
        """
        futures = [start(one, blocked) for one in members]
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

    def compose(self, parts: Sequence[Contribution]) -> Contribution:
        """Entered at every member's entries, left from every member's exits; no member
        links to another."""
        return ([step for part in parts for step in part[0]],
                [step for part in parts for step in part[1]],
                [link for part in parts for link in part[2]])


#: The execution modes, by the name a Step Group stores (#2132, #2201).
EXECUTION_MODES: dict[str, ExecutionMode] = {
    mode.name: mode for mode in (SequentialMode(), ParallelMode())}
SEQUENTIAL = EXECUTION_MODES["sequential"]
#: The mode names a Step Group may be set to.
GROUP_MODES = tuple(EXECUTION_MODES)


def position_at(to: Any, count: int, what: str) -> int:
    """``to`` as a 0-based position among ``count`` parts, or a refusal (#1325).

    Raises:
        AppError: When ``to`` is not a whole number naming one of the positions.
    """
    if isinstance(to, bool) or not isinstance(to, int) or not 0 <= to < count:
        raise AppError(f"{what}: no position {to!r} among {count}.")
    return to


class WorkflowProcess(PathContainer):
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
        given = tuple(steps if path is None else path)
        for member in given:
            if member.container is not None:
                raise AppError(
                    f"process '{name}': '{member.member_name}' already belongs to "
                    f"{member.container.switch_label}."
                )
        # Its path, held as its own (#2199): each member, and so each step and group
        # under it, belongs to this Application through its containers.
        self.path: tuple[Any, ...] = ()
        self._contain(given)
        for step in self.steps:
            if not any(step.operation is one for one in published):
                raise AppError(
                    f"process '{name}': step '{step.id}' instantiates operation "
                    f"'{step.operation.name}', which application "
                    f"'{application.name}' does not publish."
                )

    #: What it is among a Workflow's members (#2199).
    member_kind = "process"
    #: What it answers to an operate command (#2132, #2165): its On/Off and its path.
    operations = ("set_enabled", "add_step", "remove_step", "move_step", "add_group",
                  "remove_group", "move_group")

    @property
    def workflow(self) -> Optional["Workflow"]:
        """The Workflow holding it -- its container -- None before one holds it."""
        return self.container

    @property
    def member_name(self) -> str:
        """The name its Workflow finds it by."""
        return self.name

    def subject_reference(self) -> dict[str, Any]:
        """This Application path as a subject (#1955, #2152): its Workflow supplies its
        identity; the process names itself within it by its governed name."""
        return {"kind": "workflow_process",
                "workflow": None if self.workflow is None else self.workflow.subject_reference(),
                "name": self.name}

    # -- the container contract (#2199) -------------------------------------------

    @property
    def contained(self) -> tuple[Any, ...]:
        """The members of its path, Steps and Step Groups, in order."""
        return self.path

    def _hold(self, members: tuple[Any, ...]) -> None:
        """Store exactly ``members`` as its path, in that order."""
        self.path = members

    @property
    def switch_label(self) -> str:
        """How a refusal names it."""
        return f"process '{self.name}'"

    @property
    def application_process(self) -> "WorkflowProcess":
        """Itself: the Application instance whose steps its path holds."""
        return self

    @property
    def steps(self) -> tuple[WorkflowStep, ...]:
        """Every step of its path, those in groups included, in path order."""
        return self.held_steps

    @property
    def groups(self) -> tuple[WorkflowStepGroup, ...]:
        """Every Step Group of its path, nested ones included, in path order."""
        return self.held_groups

    def projection(self) -> dict[str, Any]:
        """What it shows (#2204): who it is, its Application and its mark, its On/Off, its
        participation, its configuration configured beside resolved, its editor, and its
        steps as each projects itself."""
        return {
            "subject_reference": self.subject_reference(),
            "ordinal": self.ordinal,
            "name": self.name,
            **self.placement(),
            "application": self.application.name,
            "application_icon": self.application.icon,
            "enabled": self.enabled,
            "switch_state": self.switch_state,
            "included": self.included,
            "on_path": self.root.on_path(self),
            "config": configured_and_resolved(self.configured_config, self.config),
            "facts": self.facts(),
            "fields": self.fields(),
            "form": self.form(),
            "steps": [step.projection() for step in self.steps],
        }

    def domain_read(self) -> dict[str, Any]:
        """Itself and its steps' domain reads, without presentation (#1199 S3, #2204)."""
        return {"ordinal": self.ordinal, "name": self.name,
                "application": self.application.name, "enabled": self.enabled,
                "steps": [step.domain_read() for step in self.steps]}

    def explained(self) -> dict[str, Any]:
        """Itself as an explain gesture names it (#1925, #2204)."""
        return {"member_kind": "process", "label": self.name,
                "application": self.application.name, "ordinal": self.ordinal}

    def persisted(self, identified: bool) -> dict[str, Any]:
        """Its definition entry, its path members' entries within it (#2165, #2204): with
        its governed id for the saved definition, without it for an execution
        configuration."""
        return {**({"workflow_process_id": self.governed_id} if identified else {}),
                "name": self.name, "application": self.application.name,
                "enabled": self.enabled, "config": deepcopy(self.configured_config),
                "steps": [member.persisted(identified) for member in self.path]}

    def new_step(self, workflow: "Workflow", operation: str, name: str) -> WorkflowStep:
        """A new step of this Application, for its path or one of its groups.

        Bound through the Workflow's approved implementation catalog; its settings start
        from the operation's contract_sample, apply_only and always_run false.

        Raises:
            AppError: For a blank name, a name a step or group already has, or an
                operation the application does not publish or approve.
        """
        workflow.require_free_name(name, f"process '{self.name}': a new step")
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
            for member in sorted(held.get(governed, []), key=lambda one: one.ordinal):
                group.place(member)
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
