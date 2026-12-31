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

import threading
from abc import ABC, abstractmethod
from concurrent.futures import Future, InvalidStateError
from copy import deepcopy
from typing import (TYPE_CHECKING, Any, Callable, Iterable, Iterator, Mapping, Optional,
                    Sequence)

from rey_lib.config.applications import Application
from rey_lib.config.config_namespace import Namespace
from rey_lib.errors.error_utils import AppError
from rey_lib.logs import AppLogger
from rey_lib.run.run import FAILED, NOT_RUN, SKIPPED, SUCCEEDED
from rey_lib.workflow.workflow_step import (
    PENDING, RUNNING, SWITCH_OFF, SWITCH_ON, SWITCH_PARTIAL, WorkflowPart, WorkflowStep,
    definition_section, fixed_field, setting_form,
)

if TYPE_CHECKING:
    from rey_lib.workflow.workflow import Workflow

__all__ = ["WorkflowProcess", "WorkflowStepGroup"]

_logger = AppLogger(__name__)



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

    ITS ON/OFF STATE IS DERIVED (#2200), never held: asked, it asks its members -- On
    when every member is On, Off when every member is Off, Partial otherwise -- so it is
    always what its members are, and a member's change is its containers' change with
    nothing to notify and nothing to keep in step. Only an explicit switch
    (``set_enabled``) propagates down: it sets every member it holds, nested ones
    included, to the state it states -- what each held before is not preserved -- and
    reports the one change. Its own setting is kept for one case alone: while it holds no
    member, it is what it was last switched to, or governed as.

    Attributes
    ----------
    container : WorkflowContainer | None
        The container holding it; None for the Workflow.
    """

    #: ITS EMPTY-CONTAINER SETTING (#2214). Its one purpose: the On/Off of a container
    #: holding no member -- what it was governed as, or last switched to -- so that its
    #: switch, its Settings and the definition saved for it state what was pressed. It is
    #: read only while it holds no member; once it holds members its state is derived
    #: from them exclusively, and this setting decides nothing. It never affects
    #: execution: a container holding no member holds no step to release.
    _setting: bool = True

    #: ITS ADOPTION OF MEMBERS, one at a time (#2540). Whether a part may be held and its
    #: being held are one decision across every container: two constructions that overlap
    #: for a member would otherwise each be told it is free, and one of them be refused
    #: after it had held the others. A container asks its members and holds them within
    #: it, so a refusal changes nothing however many constructions overlap.
    _adoption = threading.Lock()

    @property
    def member_name(self) -> str:
        """The name a container finds it by: its own name, which the Workflow selects it
        by (#2165)."""
        return self.name

    def take_name(self, name: str) -> None:
        """Be named ``name`` from now on (#3333)."""
        self.name = name

    @property
    @abstractmethod
    def contained(self) -> tuple[Any, ...]:
        """Its immediate members, in order."""

    @abstractmethod
    def _hold(self, members: tuple[Any, ...]) -> None:
        """Store exactly ``members`` as its own collection, in that order."""

    def _contain(self, members: Sequence[Any]) -> None:
        """Hold exactly ``members``, in that order, as its own -- and, where a Workflow
        holds it, have that Workflow number the order that now results (#2216): the one
        place any container's order changes, so the one place numbering follows it."""
        self._hold(self._adopt(members))
        workflow = self.workflow
        if workflow is not None:
            workflow.number_members(0)

    def _completed(self) -> None:
        """The end of one complete structural operation of it (#2513): the numbering has
        followed every change of order (``_contain``), the focus its Workflow holds is
        restated against what the operation left, and the one report of the edit goes out,
        as its own. The primitives (``place``, ``insert``, ``take``, ``move``) report
        nothing: an operation made of several passes through states that are not its
        result, and only its completion is reported."""
        self.workflow.renumber()
        self._changed(self, None)

    @property
    @abstractmethod
    def switch_label(self) -> str:
        """How a refusal names it."""

    @abstractmethod
    def _editing(self) -> "Workflow":
        """The Workflow it is edited within, while it may be edited."""

    def _adopt(self, members: Sequence[Any]) -> tuple[Any, ...]:
        """Make each of ``members`` its own: each is held by it (#2216).

        One identifier names one part (#2507): its immediate members state distinct
        names, and what a member new to it holds -- itself, its steps and its groups --
        states none that the Workflow it belongs to (itself, while it belongs to none)
        already holds, nor one another new member states. Steps and Step Groups share
        one namespace, which the Workflow owns. This is where a name taken is refused,
        however a member new to it comes to be held: constructed, hydrated or added. Every
        member is asked whether it is accepted by it before any is held (#2540), within the
        one adoption every container shares, so a refusal changes nothing.

        Raises:
            AppError: For two members of one name, a name already held, or a member it
                does not accept.
        """
        names = [member.member_name for member in members]
        twice = next((name for name in names if names.count(name) > 1), None)
        if twice is not None:
            raise AppError(f"{self.switch_label} cannot hold two members named '{twice}'.")
        workflow = self.workflow
        scope = self if workflow is None else workflow
        held = [one.member_name for one in (*scope.held_steps, *scope.held_groups)]
        arriving = [one.member_name for member in members if member.container is None
                    for one in (*member.held_steps, *member.held_groups)]
        taken = next((name for name in arriving
                      if name in held or arriving.count(name) > 1), None)
        if taken is not None:
            raise AppError(f"{scope.switch_label} already has a step or group '{taken}'.")
        with self._adoption:
            for member in members:
                member.accepted_by(self)
            for member in members:
                member.held_by(self)
        return tuple(members)

    # -- what it holds, as its members state it -----------------------------------

    @property
    def held_steps(self) -> tuple[WorkflowStep, ...]:
        """Every step it holds, nested ones included, in path order."""
        return tuple(step for member in self.contained for step in member.held_steps)

    @property
    def included(self) -> bool:
        """Whether it takes part in execution: a step it holds is On (#2212, #2338). An
        empty container takes no part, whatever its own empty-container setting."""
        return any(step.included for step in self.held_steps)

    def configured_and_resolved(self) -> dict[str, Any]:
        """Its config, as configured and as resolved (#1325, #2523): ``configured`` keeps
        the {} expressions the configuration states; ``resolved`` is what the run uses.
        Detached, so the snapshot never holds a path into its state."""
        return {"configured": deepcopy(dict(self.configured_config or {})),
                "resolved": deepcopy(dict(self.config or {}))}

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

    def members_settings(self) -> list[dict[str, Any]]:
        """The Settings sections its immediate members contribute, in order, each as the
        member states them (#2213)."""
        return [section for member in self.contained for section in member.presented_settings()]

    def presented_settings(self) -> list[dict[str, Any]]:
        """What it contributes where its container presents its members' Settings
        (#2213): its members' contributions."""
        return self.members_settings()

    def projected_steps(self) -> list[dict[str, Any]]:
        """The step projections its members contribute, in path order (#2218)."""
        return [one for member in self.contained for one in member.projected_steps()]

    def projected_groups(self) -> list[dict[str, Any]]:
        """The Step Group projections its members contribute, in path order (#2218)."""
        return [one for member in self.contained for one in member.projected_groups()]

    def governed(self, kind: str, governed_id: Any) -> Any:
        """Itself, or the member at any depth, that is a ``kind`` persisted under
        ``governed_id``; None when it holds none. Each member answers for what it holds
        (#2219)."""
        return super().governed(kind, governed_id) or next(
            (found for found in (member.governed(kind, governed_id)
                                 for member in self.contained) if found is not None), None)

    def answers_to(self, identifier: str) -> bool:
        """Whether a selector naming ``identifier`` names it (#2165, #2225): its name, while
        it holds a step to select."""
        return self.member_name == identifier and bool(self.held_steps)

    def take_saved_ids(self, saved: Mapping[str, Iterator[Any]]) -> None:
        """Take its own saved id, then give each immediate member its own, in order --
        the depth-first order the save answers them in (#2211)."""
        super().take_saved_ids(saved)
        for member in self.contained:
            member.take_saved_ids(saved)

    def check_connections(self, owner: Any, runtime: Any) -> None:
        """Have each immediate member check the connections it newly names (#2211)."""
        for member in self.contained:
            member.check_connections(owner, runtime)

    # -- its On/Off -------------------------------------------------------------------

    @property
    def switch_state(self) -> str:
        """Its On/Off state, derived from its members' (#2200): On, Off or Partial."""
        states = {member.switch_state for member in self.contained}
        if not states:
            return SWITCH_ON if self._setting else SWITCH_OFF
        if states == {SWITCH_ON}:
            return SWITCH_ON
        if states == {SWITCH_OFF}:
            return SWITCH_OFF
        return SWITCH_PARTIAL

    @property
    def enabled(self) -> bool:
        """Whether it is On or Partial: its state, as its definition stores it."""
        return self.switch_state != SWITCH_OFF

    @enabled.setter
    def enabled(self, enabled: Any) -> None:
        """Switch it, and every member it holds, to ``enabled`` (#2200): its empty-container
        setting (``_setting``), then each immediate member through its own ``enabled``, which
        is how the switch reaches every member at every depth -- the members' answer, and
        nothing reported. Read as every part reads an On/Off (``switched_to``, #2221): the
        one place a container refuses what is no boolean. A container not yet holding its
        members, as it is made, switches none.

        Raises:
            AppError: When ``enabled`` is not a boolean, or the text of one.
        """
        switched = self.switched_to(enabled)
        self._setting = switched
        for member in self.contained:
            member.enabled = switched

    def member_changed(self, member: Any, origin: WorkflowPart,
                       event: Optional[str]) -> None:
        """One of its immediate members reported a change: it passes ``origin`` and its
        ``event`` on, unchanged, through its own owner (#2325)."""
        self._changed(origin, event)

    def set_enabled(self, enabled: Any) -> None:
        """Switch it On or Off explicitly, and every member with it, recursively (#2200), and
        report the one change: the members' settings are switched with it (``enabled``), not
        each reported.

        Raises:
            AppError: While its Workflow runs, outside a Workflow, or when ``enabled``
                is not a boolean.
        """
        self._editing()
        self.enabled = enabled
        self._changed(self, None)

    def reset(self) -> None:
        """Begin a run: each participating child resets itself (#2314); the others keep
        their outcomes."""
        for child in self.participating:
            child.reset()

    @property
    def state(self) -> str:
        """Its execution state, derived from its participating children's own states
        alone (#2302), by the approved rules in order -- the first that matches:
        none participating NOT_RUN; any RUNNING RUNNING; all PENDING PENDING; some PENDING,
        the rest settled RUNNING; any FAILED FAILED; all SKIPPED SKIPPED; all NOT_RUN
        NOT_RUN; any SUCCEEDED SUCCEEDED; any other mix of SKIPPED and NOT_RUN NOT_RUN.
        Children outside the current run contribute nothing."""
        states = [child.state for child in self.participating]
        if not states:
            return NOT_RUN
        if RUNNING in states:
            return RUNNING
        if all(state == PENDING for state in states):
            return PENDING
        if PENDING in states:
            return RUNNING
        if FAILED in states:
            return FAILED
        if all(state == SKIPPED for state in states):
            return SKIPPED
        if all(state == NOT_RUN for state in states):
            return NOT_RUN
        if SUCCEEDED in states:
            return SUCCEEDED
        return NOT_RUN

    def settle_pending(self) -> None:
        """Settle what is still PENDING when execution terminates (#2304): each
        participating child settles its own; it holds no state of its own to settle."""
        for child in self.participating:
            child.settle_pending()

    # -- its execution (#2201) -----------------------------------------------------------

    @property
    def execution_mode(self) -> "ExecutionMode":
        """The mode its members execute in: Sequential, unless it is set otherwise."""
        return SEQUENTIAL

    def execute(self, start: Callable[[Any], Future]) -> Future:
        """Execute its participating children as its mode coordinates them (#2318); a
        Future finished when they have (#2336). ``start`` starts one child."""
        return self.execution_mode.execute(self, start)

    def perform(self, direction: Any) -> Future:
        """Perform its part in ``direction`` (#2203, #2230, #2318): its participating
        children, each performing its own, as its mode coordinates them; a Future finished
        when they have (#2336). Each answers its own ``blocked`` (#2334). Distinct from
        ``Workflow.direct``, which starts a direction."""
        return self.execute(lambda member: member.perform(direction))

    def execution_links(self, admitted: Any) -> "Contribution":
        """Its execution contribution over the steps in ``admitted`` (#2201): its members'
        contributions, composed by its mode -- where lines enter and leave it and the
        step-to-step links inside it."""
        parts = [part for part in (member.execution_links(admitted) for member in self.contained)
                 if part[0]]
        return self.execution_mode.compose(parts)

    # -- its order --------------------------------------------------------------------

    def position(self, to: Any, *, arriving: bool) -> int:
        """``to`` as a 0-based position among its members (#1325, #2228): one more place
        for a member ``arriving``, the places it has for one moving among them.

        Raises:
            AppError: When ``to`` is not a whole number naming one of those places.
        """
        count = len(self.contained) + (1 if arriving else 0)
        if isinstance(to, bool) or not isinstance(to, int) or not 0 <= to < count:
            raise AppError(f"{self.switch_label}: member: no position {to!r} among {count}.")
        return to

    def position_of(self, member: Any) -> int:
        """Where ``member`` stands among its members, counted from 1 (#2216)."""
        return self.contained.index(member) + 1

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

    def member_keyed(self, key: str) -> Any:
        """Its immediate member whose projection key is ``key`` (#2222).

        Raises:
            AppError: When it holds no immediate member with that key.
        """
        found = next((one for one in self.contained if one.key == key), None)
        if found is None:
            raise AppError(f"{self.switch_label} holds no member {key!r}.")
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
        held.insert(self.position(position, arriving=True), member)
        self._contain(held)

    def take(self, held: Any) -> Any:
        """Let go of ``held``, one of its own members, and answer it.

        Raises:
            AppError: When it holds no such member.
        """
        if not any(one is held for one in self.contained):
            raise AppError(f"{self.switch_label} holds no such member.")
        self._contain([one for one in self.contained if one is not held])
        held.released()
        return held

    def move(self, name: str, to: Any) -> None:
        """Move its immediate member of that name to position ``to`` (0-based).

        Raises:
            AppError: When it holds no such member, or ``to`` names no position.
        """
        moved = self.member(name)
        held = self.contained
        position = self.position(to, arriving=False)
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

    def explained(self) -> dict[str, Any]:
        """Itself as an explain gesture names it (#1925, #2204): its number beside what
        every part states; each path container adds what it is of."""
        return {**super().explained(), "ordinal": self.ordinal}

    def _editing(self) -> "Workflow":
        """The Workflow it is edited within, while it may be edited: the one its container
        answers.

        Raises:
            AppError: When it belongs to no Workflow, or its Workflow is running.
        """
        workflow = self.workflow
        if workflow is None:
            raise AppError(f"{self.switch_label} belongs to no workflow to edit it in.")
        workflow.refuse_edit_while_directing()
        return workflow

    @staticmethod
    def member_from(entry: Mapping[str, Any], *, application: Application,
                    workflow: Any) -> Any:
        """One immediate path member, made from its own definition entry (#2210): a Step
        Group where the entry is a group's (``type: group``), else a step -- each through
        its own ``hydrate``.

        Raises:
            AppError: When the entry is not a mapping, or the member refuses it.
        """
        PathContainer.require_object(entry)
        kind = WorkflowStepGroup if entry.get("type") == "group" else WorkflowStep
        return kind.hydrate(entry, application=application, workflow=workflow)

    child_types: tuple[str, ...] = ("step", "serial group", "parallel group")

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
        workflow.require_free_name(name, f"{self.switch_label}: a new step")
        application = self.application_process.application
        # Constructed as every step is (#2215): from its entry, through its own hydrate.
        step = self.member_from(
            WorkflowStep.first_entry(name, operation, application, self.application_process.name),
            application=application, workflow=workflow)
        self.place(step, after)
        self._completed()
        return step

    def remove_step(self, name: str) -> None:
        """Remove one of its own member steps; a nested one is its own group's (#2132).

        Raises:
            AppError: While the Workflow runs, or when it holds no step of that name.
        """
        self._editing()
        self.take(self.member_of_kind(name, WorkflowStep.member_kind))
        self._completed()

    def move_step(self, name: str, to: int) -> None:
        """Move one of its own member steps to position ``to`` (0-based)."""
        self._editing()
        self.move(self.member_of_kind(name, WorkflowStep.member_kind).member_name, to)
        self._completed()

    def add_group(self, name: str, mode: str = "sequential",
                  after: Optional[str] = None) -> "WorkflowStepGroup":
        """Add an empty Step Group to its members, after ``after`` or at the end.

        Raises:
            AppError: While the Workflow runs, for a blank or taken name, an invalid
                mode, or an ``after`` it does not hold.
        """
        workflow = self._editing()
        workflow.require_free_name(name, f"{self.switch_label}: a new group")
        # Constructed as every group is (#2215): from its entry, through its own hydrate.
        group = self.member_from(WorkflowStepGroup.first_entry(name, mode),
                                 application=self.application_process.application,
                                 workflow=workflow)
        self.place(group, after)
        self._completed()
        return group

    def remove_group(self, name: str) -> None:
        """Remove one of its own member groups, with the members it holds."""
        self._editing()
        self.take(self.member_of_kind(name, WorkflowStepGroup.member_kind))
        self._completed()

    def move_group(self, name: str, to: int) -> None:
        """Move one of its own member groups to position ``to`` (0-based)."""
        self._editing()
        self.move(self.member_of_kind(name, WorkflowStepGroup.member_kind).member_name, to)
        self._completed()

    def rename_step(self, name: str, new_name: str) -> None:
        """Rename one of its member steps, the object itself, where it stands (#3333)."""
        self._rename(name, new_name, WorkflowStep.member_kind)

    def rename_group(self, name: str, new_name: str) -> None:
        """Rename one of its member groups, the object itself, where it stands (#3333)."""
        self._rename(name, new_name, WorkflowStepGroup.member_kind)

    def _rename(self, name: str, new_name: str, kind: str) -> None:
        """Rename its member of that kind. Steps and Step Groups share one namespace across
        the Workflow (#2507), so the Workflow refuses a name either has.

        Raises:
            AppError: While a direction runs; when it holds no such member of that kind, or
                the new name is blank or taken.
        """
        workflow = self._editing()
        workflow.rename_part(self.member_of_kind(name, kind), new_name,
                             (*workflow.held_steps, *workflow.held_groups))
        self._completed()

    def move_in(self, source: "PathContainer", name: str, to: int) -> None:
        """Take its source's member ``name``, a step or a group (#3333), into its own
        members at position ``to`` (0-based), the member itself -- its identity, settings
        and references kept (#1325, #2217). The member refuses this container first where
        it does not belong with it, and the position is checked before the source lets it
        go, so a refused move changes nothing.

        Raises:
            AppError: When the source is this container or holds no such member, the
                member refuses this container, or ``to`` names no position.
        """
        moved = source.member(name)
        if source is self:
            raise AppError(
                f"{moved.member_kind} '{name}' is already in {self.switch_label}; a "
                f"{moved.member_kind} moves within its {self.member_kind} with "
                f"move_{moved.member_kind}.")
        moved.belongs_with(self)
        self.position(to, arriving=True)
        self.insert(source.take(moved), to)

    def member_of_kind(self, name: str, kind: str) -> Any:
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
        super().__init__()
        self.name = name
        self.mode = mode
        # Held before its On/Off is assigned: assigning it switches what it holds, and as
        # it is made it holds none (its members are held below, each as its entry states).
        self.members: tuple[Any, ...] = ()
        self.enabled = enabled
        self.ordinal = ordinal
        self.governed_id = governed_id
        # The terminal state it last reported, None while it is not settled (#2542): its
        # members change concurrently, so it claims a report under its own lock; what it
        # reports and tells goes out after the lock is let go.
        self._reported: Optional[str] = None
        self._reporting = threading.Lock()
        self._contain(members)

    @classmethod
    def hydrate(cls, entry: Mapping[str, Any], *, application: Application,
                workflow: Any) -> "WorkflowStepGroup":
        """The Step Group its own definition entry states (#2210), with its immediate
        members made from their entries, each through its own construction. Its
        governed id is the entry's ``workflow_step_group_id``, None where it states none or
        where ``workflow`` is hydrated from authored input (#2541).

        Raises:
            AppError: When the group or a member refuses its entry.
        """
        return cls(
            name=str(entry.get("name") or ""),
            mode=str(entry.get("mode") or ""),
            enabled=entry.get("enabled", True),
            governed_id=entry.get("workflow_step_group_id") if workflow.identified else None,
            members=[cls.member_from(member, application=application, workflow=workflow)
                     for member in entry.get("steps") or []],
        )

    @staticmethod
    def first_entry(name: str, mode: str) -> dict[str, Any]:
        """The definition entry of a Step Group new to a Workflow (#2215): empty, On, in
        ``mode`` -- what :meth:`hydrate` then constructs it from."""
        return {"type": "group", "name": name, "mode": mode, "enabled": True, "steps": []}

    #: What it is among a path's members (#2199): a group, beside steps.
    member_kind = "group"
    #: A Step Group names after an Application instance, before a step (#2225).
    selector_precedence = 2
    #: Its saved id is answered among the groups (#2211).
    saved_ids_key = "groups"
    #: What it answers to an operate command (#2132, #2165): its mode, its On/Off and
    #: its own members.
    operations = ("update", "set_enabled", "add_step", "remove_step", "move_step",
                  "add_group", "remove_group", "move_group", "rename_step", "rename_group")

    def actions(self) -> list[dict[str, Any]]:
        """Its own controls (#2204): every part's, then its +/- (#2131), which its
        Workflow's map state answers."""
        return [*super().actions(), self.workflow.members_toggle(self)]

    def subject_reference(self) -> dict[str, Any]:
        """This Step Group as a subject (#1955, #2152): its Workflow supplies its identity;
        the group names itself within it -- its name, unique among the Workflow's steps
        and groups."""
        return {"kind": "workflow_step_group", **super().subject_reference(),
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
    def application_process(self) -> "WorkflowProcess":
        """The Application instance whose path holds it."""
        return self.process

    def belongs_with(self, container: Any) -> None:
        """Refuse a ``container`` of another Application (#2539): a Step Group belongs with
        what every member of it belongs with, each member stating its own -- however deep
        its groups nest, and whether or not the group is yet held by an Application. Once
        held, it stays within its Application instance and outside itself (#3333).

        Raises:
            AppError: When ``container`` is this group or within it, or in another
                Application instance than the one holding it, or a member does not belong
                with ``container``.
        """
        if any(one is container for one in self.held_groups):
            raise AppError(f"{self.switch_label} cannot be moved into itself or a group "
                           f"it contains.")
        if self.process is not None and container.application_process is not self.process:
            raise AppError(f"{self.switch_label} moves only within its own application box, "
                           f"{self.process.switch_label}.")
        for member in self.members:
            member.belongs_with(container)

    @property
    def held_groups(self) -> tuple["WorkflowStepGroup", ...]:
        """Itself, then every group nested in it, in path order."""
        return (self, *super().held_groups)

    def update(self, name: str, value: Any) -> None:
        """Edit this group's execution mode; the Workflow's Save persists it."""
        self._editing()
        if name != "mode":
            raise AppError(f"step group '{self.name}': no setting {name!r}.")
        if value not in GROUP_MODES:
            raise AppError(f"step group '{self.name}': invalid mode {value!r}.")
        self.mode = value
        self._completed()

    def form(self) -> list[dict[str, Any]]:
        """Its On/Off and mode, through the existing object editor."""
        subject = self.key
        enabled = self.switch_field()
        mode = fixed_field("group.mode", "Execution", self.mode,
                           "Sequential runs members in order; parallel runs them at once.")
        mode.update(control="select", choices=list(GROUP_MODES),
                    command={"command": "operate", "object": subject,
                             "operation": "update", "arguments": {"name": "mode"}},
                    value_input="arguments.value")
        return [definition_section(self.name, [enabled, mode])]

    def presented_settings(self) -> list[dict[str, Any]]:
        """What it contributes where its container presents its members' Settings
        (#2213): its own form, then its members' contributions."""
        return [*self.form(), *self.members_settings()]

    def projected_groups(self) -> list[dict[str, Any]]:
        """Its own projection, then its members' group projections (#2218)."""
        return [self.projection(), *super().projected_groups()]

    def domain_read(self) -> dict[str, Any]:
        """What it is and holds, without presentation (#2218, #2229): the keys the
        Workflow has always published its groups under, less its editor form, its mode's
        hint and its map state."""
        return {"subject_reference": self.subject_reference(),
                "name": self.name, "ordinal": self.ordinal, "mode": self.mode,
                "enabled": self.enabled, "switch_state": self.switch_state,
                "included": self.included, "state": self.state,
                "process": None if self.process is None else self.process.ordinal,
                "members": [member.key for member in self.members],
                # Its participation in the path its Workflow releases, and its container
                # (#2131, #2204, #2206).
                "on_path": self.workflow.on_path(self),
                **self.listing_read()}

    def group_reads(self) -> list[dict[str, Any]]:
        """Its own domain read, then its members' group reads (#2229)."""
        return [self.domain_read(), *super().group_reads()]

    def projection(self) -> dict[str, Any]:
        """What it shows (#2204): its domain read, with its mode's hint, its editor and
        whether its Workflow's map shows its members (#2131)."""
        return {
            "live_guid": self.live_guid,
            **self.domain_read(), "mode_hint": self.mode_hint, "form": self.form(),
                "expanded": self.workflow.shows_members(self),
                "child_types": list(self.child_types),
                "selected": self.selected, "key": self.key}

    def explained(self) -> dict[str, Any]:
        """Itself as an explain gesture names it (#1925, #2204): its mode beside what every
        path container states."""
        return {**super().explained(), "mode": self.mode}

    def persisted(self, identified: bool) -> dict[str, Any]:
        """Its definition entry, its members' entries within it (#2132, #2204): with its
        governed id for the saved definition, without it for an execution configuration."""
        return {"type": "group",
                **({"workflow_step_group_id": self.governed_id} if identified else {}),
                "name": self.name, "mode": self.mode, "enabled": self.enabled,
                "steps": [member.persisted(identified) for member in self.members]}

    def member_changed(self, member: Any, origin: WorkflowPart,
                       event: Optional[str]) -> None:
        """A member reported a change (#2325): passed on unchanged; and where it was the
        member's own execution event that leaves this group settled -- termination
        settlement included -- the group logs and reports its own, ``Group <name>:
        <state>`` (#2509). What a member relays of a part it holds is passed on and not
        answered: that part's own container answered it, and this group answers that
        container's report in its turn. An edit is no execution event.

        A terminal state is reported once (#2542): members that finish at once each find
        the group settled, so the group claims the report -- the state it last reported
        is held, and cleared while it is not settled -- and only the claim reports."""
        super().member_changed(member, origin, event)
        with self._reporting:
            if not self.settled:
                self._reported = None
                return
            state = self.state
            if member is not origin or event is None or self._reported == state:
                return
            self._reported = state
        outcome = f"Group {self.name}: {state}"
        _logger.info("%s", outcome)
        self._changed(self, outcome)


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
    def execute(self, container: Any, start: Callable[[Any], Future]) -> Future:
        """Start ``container``'s participating members as this mode coordinates them, through
        :meth:`startable` (#2335); a Future finished when they have (#2336)."""

    @abstractmethod
    def startable(self, container: Any) -> list[Any]:
        """The participating members of ``container`` this mode lets start now, from their
        own state."""

    @abstractmethod
    def blocks(self, container: Any, member: Any) -> bool:
        """Whether this mode blocks ``member`` of ``container``, from its participating
        members' own state."""

    @abstractmethod
    def compose(self, parts: Sequence[Contribution]) -> Contribution:
        """A container's contribution from its participating members', in member order."""


class SequentialMode(ExecutionMode):
    """Members in order: each starts when the one before it has finished, and depends on
    it -- a line runs from where one member is left to where the next is entered."""

    name = "sequential"
    hint = "Sequential: Members execute in order."

    def startable(self, container: Any) -> list[Any]:
        """THE ORDER: the first participating member still PENDING, once every member
        before it has settled -- none while an earlier member has not (#2319); a blocked
        member starts too, held back by its own release."""
        for member in container.participating:
            if member.state == PENDING:
                return [member]
            if not member.settled:
                return []
        return []

    def blocks(self, container: Any, member: Any) -> bool:
        """THE BLOCKING: a participating member before ``member`` settled FAILED."""
        for earlier in container.participating:
            if earlier is member:
                return False
            if earlier.state == FAILED:
                return True
        return False

    def execute(self, container: Any, start: Callable[[Any], Future]) -> Future:
        """Start each member its order allows (:meth:`startable`, #2335) -- each answers its
        own ``blocked`` (#2319, #2334); a Future finished when they have (#2336). A refusal
        a member raised ends the sequence and is the Future's exception. Nothing waits: each
        finish starts the next."""
        done: Future = Future()

        def advance() -> None:
            ready = self.startable(container)
            if not ready:
                done.set_result(None)
                return
            started = start(ready[0])

            def next_member(finished: Future) -> None:
                refusal = finished.exception()
                if refusal is not None:
                    done.set_exception(refusal)
                    return
                advance()

            started.add_done_callback(next_member)

        advance()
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

    def startable(self, container: Any) -> list[Any]:
        """THE CONCURRENCY: every participating member still PENDING starts at once."""
        return [member for member in container.participating if member.state == PENDING]

    def blocks(self, container: Any, member: Any) -> bool:
        """THE BLOCKING: none -- no member depends on another."""
        return False

    def execute(self, container: Any, start: Callable[[Any], Future]) -> Future:
        """Start every member its policy allows at once (:meth:`startable`, #2335) -- each
        answers its own ``blocked`` (#2320, #2334); a Future finished when every one has
        (#2336).

        A refusal raised by any member is the result once all have finished.
        """
        futures = [start(one) for one in self.startable(container)]
        done: Future = Future()
        if not futures:
            done.set_result(None)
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
                    done.set_result(None)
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
    path : tuple
        Its path: its Steps and Step Groups, in order.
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
        application: Application,
        config: Optional[Mapping[str, Any]],
        governed_id: Any = None,
        configured_config: Optional[Mapping[str, Any]] = None,
        path: Sequence[Any] = (),
        enabled: bool = True,
    ) -> None:
        """Hold the Application instance, its configuration and its steps.

        Parameters
        ----------
        name
            The process's governed name; its position is where its Workflow holds it.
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
        path : Sequence
            Its ordered path of Steps and Step Groups (#2132), each made its own.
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
        super().__init__()
        self.name = name
        # Held before its On/Off is assigned: assigning it switches what it holds, and as
        # it is made it holds none (its path is held below, each member as its entry states).
        self.path: tuple[Any, ...] = ()
        self.enabled = enabled
        self.governed_id = governed_id
        self.application = application
        self.config: Optional[dict[str, Any]] = (
            None if config is None else deepcopy(dict(config))
        )
        stated = config if configured_config is None else configured_config
        self.configured_config: Optional[dict[str, Any]] = (
            None if stated is None else deepcopy(dict(stated))
        )
        # Its path, held as its own (#2199): each member, and so each step and group
        # under it, belongs to this Application through its containers; a member another
        # container holds refuses (WorkflowPart.held_by, #2216), and a step refuses an
        # Application that does not publish its operation (WorkflowStep.belongs_with,
        # #2217).
        self._contain(tuple(path))

    #: What it is among a Workflow's members (#2199).
    member_kind = "process"
    #: An Application instance names after its Workflow, before a group or step (#2225).
    selector_precedence = 1
    #: Its saved id is answered among the processes (#2211).
    saved_ids_key = "processes"
    #: What it answers to an operate command (#2132, #2165): its On/Off and its path.
    operations = ("set_enabled", "add_step", "remove_step", "move_step", "add_group",
                  "remove_group", "move_group", "rename_step", "rename_group")

    def subject_reference(self) -> dict[str, Any]:
        """This Application path as a subject (#1955, #2152): its Workflow supplies its
        identity; the process names itself within it by its governed name."""
        return {"kind": "workflow_process", **super().subject_reference(), "name": self.name}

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
    def ordinal(self) -> int:
        """Its position among its Workflow's Application instances, from 1 (#2216): where
        its Workflow holds it; 0 while none does."""
        return 0 if self.container is None else self.container.position_of(self)

    def number(self, sequence: int) -> int:
        """Have its path number itself on from ``sequence`` (#2216): its own number is its
        position. Answers the last number taken."""
        return self.number_members(sequence)


    def projection(self) -> dict[str, Any]:
        """What it shows (#2204): what every part shows, with its number, its name, its
        container, its Application and its mark, its configuration configured beside
        resolved, its facts and fields, and its steps as each projects itself."""
        return {
            **super().projection(),
            "ordinal": self.ordinal,
            "name": self.name,
            "container": self.container_key,
            "application": self.application.name,
            "application_icon": self.application.icon,
            "config": self.configured_and_resolved(),
            "facts": self.facts(),
            "fields": self.fields(),
            "steps": self.projected_steps(),
        }

    def domain_read(self) -> dict[str, Any]:
        """Itself and its steps' domain reads, without presentation (#1199 S3, #2204):
        its steps as its path composes them (#2229)."""
        return {"ordinal": self.ordinal, "name": self.name,
                "application": self.application.name, "enabled": self.enabled,
                "steps": self.step_reads(), "application_icon": self.application.icon,
                **self.listing_read()}

    def explained(self) -> dict[str, Any]:
        """Itself as an explain gesture names it (#1925, #2204): its Application beside what
        every path container states."""
        return {**super().explained(), "application": self.application.name}

    def persisted(self, identified: bool) -> dict[str, Any]:
        """Its definition entry, its path members' entries within it (#2165, #2204): with
        its governed id for the saved definition, without it for an execution
        configuration."""
        return {**({"workflow_process_id": self.governed_id} if identified else {}),
                "name": self.name, "application": self.application.name,
                "enabled": self.enabled, "config": deepcopy(self.configured_config),
                "steps": [member.persisted(identified) for member in self.path]}

    @staticmethod
    def first_entry(name: str, application: str) -> dict[str, Any]:
        """The definition entry of an Application instance new to a Workflow (#2215): no
        configuration, an empty path, On -- what :meth:`hydrate` then constructs it from."""
        return {"name": name, "application": application, "enabled": True, "config": None,
                "steps": []}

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

    def form(self) -> list[dict[str, Any]]:
        """Its settings as its editor presents them (#1325): what the workflow defines
        for this process -- its On/Off edited as a group's is (#2165) -- then its
        application's configuration, shown, not edited."""
        enabled = self.switch_field()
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
    def hydrate(cls, entry: Mapping[str, Any], *, application: Application,
                workflow: Any) -> "WorkflowProcess":
        """The Application instance its own definition entry states (#2210): the entry
        :meth:`persisted` states, from a governed definition or an execution
        configuration alike.

        Its configuration is resolved by the process itself, through ``workflow``'s
        paths (``Workflow.resolved_settings``); null stays null. It makes its immediate
        path members from their entries, each through its own construction
        (:meth:`PathContainer.member_from`), and holds them in order. Its governed id is
        the entry's ``workflow_process_id``, None where the entry states none or where
        ``workflow`` is hydrated from authored input (#2541).

        Raises:
            AppError: When a member or the process is refused.
        """
        configured = entry.get("config")
        return cls(
            name=str(entry.get("name") or ""),
            governed_id=entry.get("workflow_process_id") if workflow.identified else None,
            application=application,
            config=None if configured is None else workflow.resolved_settings(configured),
            configured_config=configured,
            path=[cls.member_from(member, application=application, workflow=workflow)
                  for member in entry.get("steps") or []],
            # Its own On/Off (#2165), On where its entry states none.
            enabled=entry.get("enabled", True),
        )
