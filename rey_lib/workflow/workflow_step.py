"""WorkflowStep -- one ApplicationOperation instantiated in a workflow.

The leaf of the workflow object model (backlog 950). A step is one fully
configured ApplicationOperation: bound once, at construction, to an operation
its application publishes and to the implementation the application's approved
catalog holds for it, with its resolved settings (already composed by
hydration) and its declarations (``apply_only``, ``always_run``).

It owns its own state: PENDING until it first runs, RUNNING while its Run
executes, then that Run's outcome. The Workflow decides when it is released; the
released step creates its own Run, calls it, and takes its state from the Run's
outcome when the Run returns. Running a step changes its state; the step stays
in its Workflow's graph, and a later release changes its state again. It tells
its one observer, its Workflow, each time its state changes.

Built beside the recovered procedural engine (backlog 949); nothing here imports
it.

Public API
----------
WorkflowStep    A bound, configured operation instance.
"""

from __future__ import annotations

import csv
import io
import json
import re
import threading
import uuid
from abc import ABC, abstractmethod
from copy import deepcopy
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Iterator, Mapping, Optional

from rey_lib.config.applications import Application
from rey_lib.config.inventory import to_plain_data
from rey_lib.config.operation_contract import settings_shape
from rey_lib.content import Content
from rey_lib.errors.error_utils import AppError, ConfigError, build_safe_error_payload
from rey_lib.formatting import markdown_to_html
from rey_lib.logs import AppLogger
from rey_lib.run.run import (
    FAILED, NOT_RUN, SKIPPED, SUCCEEDED, Execution, StepExecution,
)

if TYPE_CHECKING:
    from rey_lib.workflow.workflow_process import WorkflowProcess

__all__ = ["WorkflowStep", "definition_section", "fixed_field", "form_fields", "setting_fields",
           "setting_form"]

_logger = AppLogger(__name__)

#: The subject type of a step's child Run.
_STEP_SUBJECT = "step"

#: A step's state before it has run.
PENDING = "PENDING"
#: A step's state while its Run executes: the Execution's own declaration (O-15).
RUNNING = Execution.RUNNING
#: States the common state table defines (#2300); no execution produces them yet.
QUEUED = "QUEUED"
WAITING = "WAITING"
PAUSED = "PAUSED"
RETRYING = "RETRYING"
CANCELLED = "CANCELLED"
TIMED_OUT = "TIMED_OUT"

#: The On/Off states of a Workflow part (#2200): a step is On or Off; a container is On
#: (every member On), Off (every member Off) or Partial (any other mix) -- derived.
SWITCH_ON = "on"
SWITCH_OFF = "off"
SWITCH_PARTIAL = "partial"

#: The run boundary a part may be designated (#2306): run from it, run only it, or run
#: through it; a part that is no boundary has None.
FROM = "FROM"
ONLY = "ONLY"
TO = "TO"




class WorkflowPart(ABC):
    # Whether this object is selected, held by the object itself; a class that is
    # never clicked reads False. Selection is not execution focus.
    selected: bool = False

    """What every part of a Workflow states of itself (#2199, #2204) -- the Workflow, an
    Application, a Step Group and a step: the container holding it, its projection key,
    the Workflow at its root, and its own controls.

    Its controls are its own: the three path selections under its name and its On/Off as
    its state says, between its Workflow's Run and Save. A container declares its own and
    composes its members' (``declared_actions``).
    """

    #: What it is: ``step``, ``group`` or ``process``; the Workflow states ``workflow``.
    member_kind: str = ""
    #: The container holding it -- None for the Workflow; set by the container.
    container: Any = None
    #: Its persisted identity, where it has one: None until it is saved, and for a part
    #: constructed from an execution configuration. The Workflow's is its workflow_id.
    governed_id: Any = None
    ordinal: int

    # -- the common contract of a Workflow execution object (#2300) ----------------------
    # Declared here, as ``ordinal`` is; each part implements what it owns.

    @property
    def run_boundary(self) -> Optional[str]:
        """Its designated run boundary (#2306): FROM, ONLY, TO, or None -- as its Workflow,
        which owns the run selection, answers for it."""
        return self.workflow.run_boundary_of(self)
    #: Whether it is enabled.
    enabled: bool
    @property
    def parent(self) -> Any:
        """The immediate owning container (#2302): the container holding it; None for the
        root Workflow."""
        return self.container
    @property
    def children(self) -> tuple[Any, ...]:
        """The ordered collection of its immediate children (#2301): its contained
        members, as it states them; empty for a part that holds none."""
        return self.contained

    @property
    def has_children(self) -> bool:
        """Whether its children collection is non-empty (#2301)."""
        return bool(self.children)

    @property
    def children_states(self) -> tuple[str, ...]:
        """The current execution state of each of its immediate children, in child order
        (#2302): each child's own; empty for a part that holds none."""
        return tuple(child.state for child in self.children)

    #: Its execution state.
    state: str

    #: THE STATE TABLE (#2300): the one definition of the execution states and what each
    #: means -- whether it is active, settled and successful. Every part inherits it; the
    #: part determines its own current state. Read-only throughout, the table and each
    #: state's classification alike (#2347).
    state_table: Mapping[str, Mapping[str, bool]] = MappingProxyType({
        PENDING: MappingProxyType({"active": False, "settled": False, "successful": False}),
        QUEUED: MappingProxyType({"active": False, "settled": False, "successful": False}),
        RUNNING: MappingProxyType({"active": True, "settled": False, "successful": False}),
        WAITING: MappingProxyType({"active": False, "settled": False, "successful": False}),
        PAUSED: MappingProxyType({"active": False, "settled": False, "successful": False}),
        RETRYING: MappingProxyType({"active": True, "settled": False, "successful": False}),
        SUCCEEDED: MappingProxyType({"active": False, "settled": True, "successful": True}),
        FAILED: MappingProxyType({"active": False, "settled": True, "successful": False}),
        Execution.ABORTED: MappingProxyType(
            {"active": False, "settled": True, "successful": False}),
        SKIPPED: MappingProxyType({"active": False, "settled": True, "successful": False}),
        NOT_RUN: MappingProxyType({"active": False, "settled": True, "successful": False}),
        CANCELLED: MappingProxyType({"active": False, "settled": True, "successful": False}),
        TIMED_OUT: MappingProxyType({"active": False, "settled": True, "successful": False}),
    })

    @property
    def active(self) -> bool:
        """Whether its current state is active, as the state table defines it."""
        return self.state_table[self.state]["active"]

    @property
    def settled(self) -> bool:
        """Whether its current state is settled, as the state table defines it."""
        return self.state_table[self.state]["settled"]

    @property
    def successful(self) -> bool:
        """Whether its current state is successful, as the state table defines it."""
        return self.state_table[self.state]["successful"]

    @property
    def participating(self) -> tuple[Any, ...]:
        """The immediate children admitted to the current run, in child order (#2303): its
        children its Workflow admits; empty for a part that holds none."""
        workflow = self.workflow
        return tuple(child for child in self.children if workflow.admits(child))

    @property
    def blocked(self) -> bool:
        """Whether it is blocked from normal execution (#2312): its parent is blocked, or
        its parent's execution mode blocks it among the parent's participating children.
        The root Workflow states its own (never). Whether it executes despite being
        blocked is its own decision, not this one."""
        parent = self.parent
        return parent.blocked or parent.execution_mode.blocks(parent, self)

    @property
    @abstractmethod
    def member_name(self) -> str:
        """The name its container finds it by, and a selector names it by (#2214)."""

    @property
    @abstractmethod
    def switch_state(self) -> str:
        """Its On/Off state (#2200, #2214): On or Off -- or, for a container, Partial."""

    @property
    def key(self) -> str:
        """Its projection key: ``kind:governed id``, or ``kind:temporary id`` until Save."""
        if self.governed_id is not None:
            return f"{self.member_kind}:{self.governed_id}"
        with self._identifying:
            if self._temporary_id is None:
                self._temporary_id = uuid.uuid4().hex
            return f"{self.member_kind}:{self._temporary_id}"

    @property
    def workflow(self) -> Any:
        """The Workflow it belongs to, as its container answers it (#2165, #2221); None
        while no container holds it. The Workflow answers itself."""
        return None if self.container is None else self.container.workflow

    @property
    def process(self) -> Optional["WorkflowProcess"]:
        """The Application instance it belongs to, as its container answers it: the one
        whose path holds it; None while no container holds it."""
        return None if self.container is None else self.container.application_process

    def subject_reference(self) -> dict[str, Any]:
        """What every part states of itself as a subject (#1955, #2152): its Workflow, which
        supplies its identity -- None while none holds it. Each part states its kind and
        the name it carries within that Workflow beside it."""
        workflow = self.workflow
        return {"workflow": None if workflow is None else workflow.subject_reference()}

    def switched_to(self, enabled: Any) -> bool:
        """The On/Off an explicit switch states (#2221, #2229): a boolean, or the text
        ``true`` or ``false`` in any case, surrounding space ignored -- every input a part
        has accepted -- one reading for every part.

        Raises:
            AppError: For anything else, Partial included: Partial is never chosen.
        """
        if isinstance(enabled, str) and enabled.strip().lower() in ("true", "false"):
            return enabled.strip().lower() == "true"
        if not isinstance(enabled, bool):
            raise AppError(f"{self.member_kind} '{self.member_name}': enabled must be a "
                           f"boolean.")
        return enabled

    def fields(self) -> list[dict[str, Any]]:
        """Its settings as its editor draws them (#1325, #2521): the fields of its own
        ``form``, each configured beside resolved, with the command that edits it where
        it may be edited. The one statement for every part that presents a form; nothing
        is written."""
        return form_fields(self.form())

    @classmethod
    def require_object(cls, entry: Any) -> None:
        """The one statement that a definition entry is an object (#2520): every part
        reads its definition from entries that are mappings, and every part states the
        refusal of one that is not in these words, reached from the class or an instance.

        Raises:
            AppError: When ``entry`` is not a mapping, naming the entry and the
                requirement.
        """
        if not isinstance(entry, Mapping):
            raise AppError(f"definition entry {entry!r} is not an object: a definition "
                           f"entry must be an object.")

    @property
    def container_key(self) -> Optional[str]:
        """The projection key of the container holding it, None for the Workflow (#2206):
        the containment it states, not where any map draws it."""
        return None if self.container is None else self.container.key

    def switch_field(self, subject: Optional[str] = None, selected: Optional[str] = None,
                     references: Optional[Mapping[str, Mapping[str, Any]]] = None
                     ) -> dict[str, Any]:
        """Its On/Off in its Settings (#2206): the very state its switch shows -- On, Off
        or Partial -- edited by the same explicit switch. Partial is shown, never chosen:
        it is derived."""
        state = self.switch_state
        field = fixed_field(f"{self.member_kind}.enabled", "On",
                            {SWITCH_ON: "true", SWITCH_OFF: "false"}.get(state, SWITCH_PARTIAL),
                            "Switching a container sets everything in it; anything may then "
                            "be switched on its own. Partial: what it holds differs.",
                            subject, selected, references)
        field.update(
            control="select",
            choices=[{"value": "true", "label": "On"}, {"value": "false", "label": "Off"},
                     *([{"value": SWITCH_PARTIAL, "label": "Partial"}]
                       if state == SWITCH_PARTIAL else [])],
            command={"command": "operate", "object": self.key, "operation": "set_enabled",
                     "arguments": {}},
            value_input="arguments.enabled")
        return field

    def switch_action(self) -> dict[str, Any]:
        """Its On/Off as its state says (#2131, #2200): pressed while On, mixed while
        Partial. A press switches it explicitly -- Off when On, On otherwise, so a Partial
        container is switched On."""
        state = self.switch_state
        return {"id": "workflow_enabled", "role": {"act": "toggle", "on": "enabled"},
                "pressed": (True if state == SWITCH_ON else "mixed"
                            if state == SWITCH_PARTIAL else False),
                "command": {"command": "operate", "object": self.key,
                            "operation": "set_enabled",
                            "arguments": {"enabled": state != SWITCH_ON}}}

    def actions(self) -> list[dict[str, Any]]:
        """Its own controls (#2165, #2204): its Workflow's Run, its three path selections,
        its Workflow's Save while unsaved, and its On/Off -- the same on every part,
        whatever its mode or state."""
        workflow = self.workflow
        return [workflow.run_action(), *workflow.path_selections(self.member_name),
                *workflow.save_actions(), self.switch_action()]

    def declared_actions(self) -> dict[str, list[dict[str, Any]]]:
        """Its controls, by its projection key."""
        return {self.key: self.actions()}

    def explained(self) -> dict[str, Any]:
        """Itself as an explain gesture names it (#1925, #2204, #2523): what kind of member
        it is and the name it is found by. Each part states what else it is beside this."""
        return {"member_kind": self.member_kind, "label": self.member_name}

    def projection(self) -> dict[str, Any]:
        """What every part shows of itself (#2204, #2523): who it is as a subject, its
        On/Off and what it derives from it, whether it takes part in execution, whether it
        is on the path its Workflow releases, and its editor. Each part adds what only it
        shows; the Workflow, whose projection is asked with its runtime context, adds its
        own beside this."""
        return {
            "subject_reference": self.subject_reference(),
            "enabled": self.enabled,
            "switch_state": self.switch_state,
            "included": self.included,
            "on_path": self.workflow.on_path(self),
            "form": self.form(),
            "child_types": list(self.child_types),
            "selected": self.selected,
            "key": self.key,
            "edit": self.edit(),
        }

    def presented_settings(self) -> list[dict[str, Any]]:
        """The Settings sections it contributes where a container presents its members'
        Settings (#2213): a step contributes none -- its own are shown where it is
        selected."""
        return []

    def projected_steps(self) -> list[dict[str, Any]]:
        """The step projections it contributes to its Application's projection (#2218)."""
        return []

    def projected_groups(self) -> list[dict[str, Any]]:
        """The Step Group projections it contributes to its Workflow's projection (#2218)."""
        return []

    def step_settings(self) -> list[dict[str, Any]]:
        """Each step's configured settings it holds, in path order, as each step states
        its own (#2229): its members' answers, composed."""
        return [entry for member in self.contained for entry in member.step_settings()]

    def step_reads(self) -> list[dict[str, Any]]:
        """Each step's domain read it holds, in path order, as each step states its own
        (#2229): its members' answers, composed."""
        return [entry for member in self.contained for entry in member.step_reads()]

    def group_reads(self) -> list[dict[str, Any]]:
        """Each Step Group's domain read it holds, in path order, as each group states its
        own (#2229): its members' answers, composed."""
        return [entry for member in self.contained for entry in member.group_reads()]

    def part(self, key: str) -> Any:
        """Itself when ``key`` is its projection key, else None; a container also asks
        its members."""
        return self if self.key == key else None

    #: THE SELECTION CONTRACT (#2225): how strongly a selector naming it names it -- the
    #: lower, the stronger. Each kind of part declares its own: the Workflow, then an
    #: Application instance, then a Step Group, then a step, so a name an Application and
    #: a step's authored name share selects the Application.
    selector_precedence: int = 0

    @abstractmethod
    def answers_to(self, identifier: str) -> bool:
        """Whether a selector naming ``identifier`` names it (#2225)."""

    def parts_named(self, identifier: str) -> list[Any]:
        """Itself where a selector naming ``identifier`` names it, then what its members
        answer, in path order (#2225); a step holds no members."""
        return [*([self] if self.answers_to(identifier) else []),
                *(found for member in self.contained
                  for found in member.parts_named(identifier))]

    @property
    def contained(self) -> tuple[Any, ...]:
        """Its immediate members: none; a container states its own (#2199, #2225)."""
        return ()

    def number_members(self, sequence: int) -> int:
        """Have its members number themselves on from ``sequence``, in order, each before
        what it holds -- the one sequence steps and groups share, as
        control.workflow_update stores it (#2132, #2216). Answers the last number taken:
        ``sequence`` itself for a part that holds no members."""
        for member in self.contained:
            sequence = member.number(sequence)
        return sequence

    def number(self, sequence: int) -> int:
        """Take the next number after ``sequence`` as its own, then have its members
        number themselves after it (#2132, #2216): a part comes before its members.
        Answers the last number taken."""
        self.ordinal = sequence + 1
        return self.number_members(self.ordinal)

    @property
    def held_groups(self) -> tuple[Any, ...]:
        """Every Step Group it holds, nested ones included, in path order: what its members
        hold, composed; none for a part that holds no members."""
        return tuple(group for member in self.contained for group in member.held_groups)

    def containment(self) -> list[tuple[str, str]]:
        """Its containment, by projection key: itself to each member, then what each member
        contains (#2202); none for a part that holds no members."""
        return [pair for member in self.contained
                for pair in ((self.key, member.key), *member.containment())]

    def governed(self, kind: str, governed_id: Any) -> Any:
        """Itself when it is a ``kind`` persisted under ``governed_id``, else None; a
        container also asks its members (#2219)."""
        found = (self.member_kind == kind and self.governed_id is not None
                 and str(self.governed_id) == str(governed_id))
        return self if found else None

    def belongs_with(self, container: Any) -> None:
        """Refuse a ``container`` it cannot be held within, whoever holds it now (#2217):
        each part states its own. A part whose container does not bear on it accepts any;
        a Step and a Step Group refuse a container of another Application.

        Raises:
            AppError: Where it does not belong with ``container``.
        """

    def accepted_by(self, container: Any) -> None:
        """Refuse a ``container`` it does not belong with, or when another already holds it
        (#2540), changing nothing: a container asks every member this before it holds any.

        Raises:
            AppError: When it does not belong with ``container``, or another container
                already holds it.
        """
        self.belongs_with(container)
        if self.container is not None and self.container is not container:
            raise AppError(f"'{self.member_name}' already belongs to "
                           f"{self.container.switch_label}.")

    def held_by(self, container: Any) -> None:
        """Be held by ``container`` (#2216): the container it now belongs to.

        Raises:
            AppError: When ``container`` does not accept it.
        """
        self.accepted_by(container)
        self.container = container

    def released(self) -> None:
        """Be let go by the container holding it (#2216): it belongs to none."""
        self.container = None

    def _changed(self, origin: "WorkflowPart", event: Optional[str]) -> None:
        """Report a change to its immediate owner, the container holding it (#2325):
        ``origin`` is the part the change is of, and ``event`` the execution event that
        part stated for it -- None for a change that is not one, an edit. Both pass on
        unchanged; the owner reports its own. Nothing while no container holds it."""
        if self.container is not None:
            self.container.member_changed(self, origin, event)

    def reset(self) -> None:
        """Reset its execution state (#2300): each part implements its own.

        Raises:
            NotImplementedError: Where a part does not implement it.
        """
        raise NotImplementedError(f"{type(self).__name__} does not implement reset.")

    def perform(self, direction: Any) -> Any:
        """Perform its part in ``direction`` (#2317): the common execution contract; each
        part implements its own. Whether it is blocked it answers itself (#2334).

        Raises:
            NotImplementedError: Where a part does not implement it.
        """
        raise NotImplementedError(f"{type(self).__name__} does not implement perform.")

    def member_changed(self, member: Any, origin: "WorkflowPart",
                       event: Optional[str]) -> None:
        """Receive notification of a change from an immediate child (#2300), carrying
        ``origin`` and its ``event``, None for an edit (#2325): each part implements its
        own.

        Raises:
            NotImplementedError: Where a part does not implement it.
        """
        raise NotImplementedError(f"{type(self).__name__} does not implement "
                                  f"member_changed.")

    def set_enabled(self, enabled: Any) -> None:
        """Change its enabled state (#2300): each part implements its own.

        Raises:
            NotImplementedError: Where a part does not implement it.
        """
        raise NotImplementedError(f"{type(self).__name__} does not implement set_enabled.")

    def settle_pending(self) -> None:
        """Settle what is still PENDING when execution terminates (#2304): each part
        implements its own.

        Raises:
            NotImplementedError: Where a part does not implement it.
        """
        raise NotImplementedError(f"{type(self).__name__} does not implement "
                                  f"settle_pending.")

    #: The key the persistence contract answers its saved id under (#2211):
    #: ``processes``, ``groups`` or ``steps``.
    saved_ids_key: str = ""
    #: What a part not yet saved is named by: one id for its life until Save.
    _temporary_id: Optional[str] = None
    _identifying = threading.Lock()
    #: A temporary key, wherever a text such as a map arrangement states one.
    temporary_key = re.compile(r"(?:process|step|group):[0-9a-f]{32}")
    #: The attribute this part's name is held in.
    name_attribute: str = "name"
    #: How each child type is added: label, icon, operation, arguments, required inputs.
    child_edits = MappingProxyType({
        "application": ("Application", "process", "add_process", {},
                        ("application", "name")),
        "step": ("Step", "step", "add_step", {}, ("operation", "name")),
        "serial group": ("Serial group", "sequential", "add_group",
                         {"mode": "sequential"}, ("name",)),
        "parallel group": ("Parallel group", "parallel", "add_group",
                           {"mode": "parallel"}, ("name",)),
    })

    def take_saved_ids(self, saved: Mapping[str, Iterator[Any]]) -> None:
        """Take its own saved id: the next the save answered under its key (#2211).
        A container then gives each of its members theirs."""
        self.governed_id = next(saved[self.saved_ids_key])
        self._temporary_id = None

    def rename(self, name: str) -> None:
        """Give a step, Step Group or Application another name, as itself (#3323).

        Its ids do not change. A name must not be blank, nor one another step or
        group uses -- for an Application, another Application. A path selection that
        named it names it still.

        Raises:
            AppError: While a direction runs, or for a blank or used name.
        """
        workflow = self.workflow._editing()
        workflow.require_free_name(name, f"{self.member_kind} '{self.member_name}': a renamed part")
        held = (workflow.processes if self.container is workflow
                else (*workflow.held_steps, *workflow.held_groups))
        if any(one is not self and one.member_name == name for one in held):
            raise AppError(f"{workflow.switch_label} already has a {self.member_kind} '{name}'.")
        old = self.member_name
        selections = (workflow._selected, workflow._direction_selected)
        selected = (any(old in one.values() for one in selections)
                    and workflow._part_named(old) is self)
        setattr(self, self.name_attribute, name)
        if selected:
            for one in selections:
                one.update({selector: name for selector, value in one.items() if value == old})
        workflow.renumber()
        self._changed(self, None)

    def edit(self) -> Optional[dict[str, Any]]:
        """What a reader may change here, each with its command; None while running."""
        workflow = self.workflow
        if workflow.directing:
            return None

        def command(key: str, operation: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
            return {"command": "operate", "object": key, "operation": operation,
                    "arguments": dict(arguments)}

        def inputs(*names: str) -> dict[str, list[str]]:
            return {name: ["arguments", name] for name in names}

        add = []
        for child in self.child_types:
            label, icon, operation, arguments, required = self.child_edits[child]
            entry = {"type": child, "label": label, "icon": icon,
                     "command": command(self.key, operation, arguments),
                     "inputs": inputs(*required)}
            if "operation" in required:
                entry["application"] = self.application_process.application.name
            add.append(entry)
        container = self.container
        if container is None:
            return {"add": add, "remove": None, "rename": None, "destinations": []}

        def accepts(candidate: Any) -> bool:
            try:
                self.belongs_with(candidate)
            except AppError:
                return False
            return True

        contents = [one.member_name for one in (*self.held_groups, *self.held_steps)
                    if one is not self]
        return {
            "add": add,
            "remove": {"command": command(container.key, f"remove_{self.member_kind}",
                                          {"name": self.member_name}),
                       "contents": contents},
            "rename": {"command": command(self.key, "rename", {}), "inputs": inputs("name")},
            "destinations": [workflow.key] if container is workflow else [
                one.key for one in (*workflow.processes, *workflow.held_groups)
                if accepts(one)],
        }

    #: The operations it answers to an operate command (#2205), each its own method.
    operations: tuple[str, ...] = ()

    def operate(self, operation: Any, arguments: Mapping[str, Any]) -> None:
        """Answer an operate command with its own method of that name (#2205).

        Raises:
            AppError: When it declares no such operation.
        """
        if operation not in self.operations:
            raise AppError(f"{self.member_kind} {self.key} answers "
                           f"{', '.join(self.operations)}, not {operation!r}.")
        getattr(self, operation)(**dict(arguments))


class WorkflowStep(WorkflowPart):
    """One ApplicationOperation instantiated in a workflow, with its own settings.

    Attributes
    ----------
    id : str
        The step's authored identity.
    process_name : str
        The authored process the step was declared under.
    label : str
        The step's human label; the step name in run records.
    ordinal : int
        The step's position in its workflow's execution order.
    operation : ApplicationOperation
        The published operation this step instantiates.
    implementation : Callable
        The approved implementation bound to that operation.
    settings : dict
        This instance's configured settings, already composed.
    apply_only : bool
        Held for the Workflow: the step is not run in a dry run.
    always_run : bool
        Held for the Workflow: the step stays eligible after an earlier failure.
    process : WorkflowProcess | None
        The WorkflowProcess that owns this step; set by that process when it is
        constructed, None before.
    state : str
        ``PENDING``, ``RUNNING`` while its Run executes, then that Run's status.
    current_run : StepExecution | None
        The Run this step last created, None before it first runs.
    governed_id : Any
        The governed row this step was hydrated from (control.workflow_step id),
        None for a step built otherwise (backlog 1126).
    configured_object : Any
        The operation's configured object, made once at hydration where the
        application approves a class for the operation (#2035); None otherwise.
    """

    def __init__(
        self,
        *,
        id: str,
        process_name: str,
        label: str,
        ordinal: int,
        application: Application,
        operation_name: str,
        settings: Mapping[str, Any],
        apply_only: bool = False,
        always_run: bool = False,
        enabled: bool = True,
        governed_id: Any = None,
        configured_settings: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """Bind the step to its published operation and approved implementation.

        Parameters
        ----------
        id, process_name, label, ordinal
            The step's authored identity and position.
        application : Application
            The application the step's process instantiates.
        operation_name : str
            The name of the operation, as the application publishes it; the
            application answers the operation and the implementation it approves
            for it (``Application.workflow_operation``, ``approved_implementation``).
        settings : Mapping[str, Any]
            The step's composed settings for this operation instance.
        apply_only, always_run : bool
            Engine flags, held for the Workflow.
        enabled : bool
            Whether Workflow may release this step. Defaults to On.
        governed_id : Any
            The governed row it was hydrated from, where it was.

        Raises
        ------
        AppError
            When the application does not publish the operation, or publishes
            it without approving an implementation for it.
        """
        if not id:
            raise AppError("a workflow step is missing required 'id'.")
        self.id = id
        self.governed_id = governed_id
        self.process_name = process_name
        self.label = label or id
        self.ordinal = ordinal
        # Bound through its Application's own answers (#2228): the operation it publishes,
        # by identity, and the implementation it approves for it; the step refuses a
        # binding its Application does not give.
        operation = application.workflow_operation(operation_name)
        if operation is None:
            raise AppError(
                f"step '{id}' names operation '{operation_name}', which application "
                f"'{application.name}' does not publish.")
        implementation = application.approved_implementation(operation_name)
        if implementation is None:
            raise AppError(
                f"step '{id}': operation '{operation_name}' is published by "
                f"'{application.name}' but is not in its approved implementation catalog.")
        self.operation = operation
        self.implementation = implementation
        # The Application it was bound to: whose approval it holds, which no operation or
        # callable it shares with another Application can stand for (#2539).
        self.application = application
        # Deep-copied: a handler mutating a nested setting must not reach the
        # mapping hydration passed in, or any other holder of it.
        self.settings: dict[str, Any] = deepcopy(dict(settings))
        # The settings as governed, {} expressions intact, beside the resolved ones
        # the run reads (#1325); the resolved ones when none were given apart.
        self.configured_settings: dict[str, Any] = deepcopy(dict(
            settings if configured_settings is None else configured_settings))
        from rey_lib.db.connection import workflow_connection_names

        self.initial_connection_names = (workflow_connection_names(self.configured_settings)
                                         if governed_id is not None else frozenset())
        self.apply_only = apply_only
        self.always_run = always_run
        self.enabled = self.switched_to(enabled)
        self._state = PENDING
        # Its refusal evidence in the current run (#2283): None unless it refused.
        self._refusal: Optional[dict[str, Any]] = None
        self.current_run: Optional[StepExecution] = None
        # Its operation's setting references by setting path, read through its Workflow
        # (#1330): None until a field is first selected.
        self._references: Optional[dict[str, dict[str, Any]]] = None
        # The field its editor selected, whose reference it projects (#1330).
        self._selected: Optional[str] = None
        # THE CONFIGURED OBJECT (#2035). Where the application approves a class for
        # this operation, that class is the operation's configured object: made once
        # here, with this step, during the Workflow's hydration, and kept for the
        # hydrated Workflow's lifetime. Its StepExecution reaches it through the existing
        # execution path (StepExecution.execute calls step.implementation). A function is bound
        # exactly as before, and has no configured object.
        self.configured_object: Any = None
        if isinstance(self.implementation, type):
            self.configured_object = self.implementation(self)
            self.implementation = self.configured_object.run

    def subject_reference(self) -> dict[str, Any]:
        """This step as a subject (#1955, #2152): its Workflow supplies its identity; the
        step names itself within it by its authored id."""
        return {"kind": "workflow_step", **super().subject_reference(), "id": self.id}

    @classmethod
    def hydrate(
        cls,
        entry: Mapping[str, Any],
        *,
        application: Application,
        workflow: Any,
    ) -> "WorkflowStep":
        """The step its own definition entry states (#2210): the entry :meth:`persisted`
        states, from a governed definition or an execution configuration alike.

        Its settings are resolved by the step itself, through ``workflow``'s paths
        (``Workflow.resolved_settings``), before it is made -- its configured object is
        made with it and reads them. It is bound through ``application``'s own answers:
        the operation it publishes and the implementation it approves (#2228).
        ``apply_only`` and ``always_run``
        are its own and must be booleans: a missing or invalid value is refused, never
        filled from this constructor's defaults; ``enabled`` is On where the entry
        states none. Its governed id is the entry's ``workflow_step_id``, None where the
        entry states none (an execution configuration) -- or where ``workflow`` is hydrated from
        authored input (``identified`` False, #2541), whatever the entry states.

        Raises:
            AppError: Naming the step, when either control is missing or not a
                boolean, or when the constructor refuses the binding.
        """
        step_id = str(entry.get("name") or "")
        for name in ("apply_only", "always_run"):
            if not isinstance(entry.get(name), bool):
                raise AppError(f"step '{step_id}': its definition states no boolean '{name}'.")
        configured = dict(entry.get("settings") or {})
        return cls(
            id=step_id,
            process_name=str(entry.get("process_name") or ""),
            label=str(entry.get("label") or ""),
            ordinal=0,
            application=application,
            operation_name=str(entry.get("operation") or ""),
            settings=workflow.resolved_settings(configured),
            configured_settings=configured,
            apply_only=entry["apply_only"],
            always_run=entry["always_run"],
            enabled=entry.get("enabled", True),
            governed_id=entry.get("workflow_step_id") if workflow.identified else None,
        )

    def contract_refusal(self, workflow_name: str) -> str:
        """Why this step's settings do not satisfy its operation's contract, or ''.

        The settings are reviewed whole against the operation's
        ``contract_definition`` (JSON Schema, backlog 939). Unsupported keys are
        tolerated with a warning naming them; a violation refuses. The Workflow
        calls this before releasing the step.
        """
        unsupported, violations = self.operation.review(to_plain_data(self.settings))
        if unsupported:
            _logger.warning(
                "workflow '%s': process '%s' carries settings the contract of "
                "implementation '%s' does not support; they are ignored: %s",
                workflow_name, self.process_name, self.operation.name,
                "; ".join(unsupported),
            )
        if not violations:
            return ""
        return (
            f"workflow '{workflow_name}': process '{self.process_name}' settings do not "
            "satisfy the "
            f"contract of implementation '{self.operation.name}': "
            + "; ".join(violations)
        )

    def apply_selection(self, name: str) -> None:
        """Select one of its fields, whose reference it then projects (#1330).

        A selection is state (#1323): the editor reports the field selected, and this
        step's next projection carries that field's instructions. Its operation's
        references are read the first time a field is selected, then held.

        Raises:
            AppError: When the step has no field ``name``.
        """
        if name not in {one["name"] for one in self.fields()}:
            raise AppError(f"step '{self.id}' has no field '{name}'.")
        if self._references is None:
            workflow = self.workflow
            self._references = {
                str(one.get("setting_path")): dict(one)
                for one in (workflow.operation_references(self.process.application.name,
                                                          self.operation.name)
                            if workflow is not None else None) or []}
        self._selected = name

    @staticmethod
    def first_entry(name: str, operation: str, application: Application,
                    process_name: str) -> dict[str, Any]:
        """The definition entry of a step new to a Workflow (#2215): its operation's
        contract_sample as its settings, apply_only and always_run false, On -- what
        :meth:`hydrate` then constructs it from, as it constructs every step; an
        operation ``application`` does not publish has no sample, and the construction
        refuses it.
        """
        published = application.workflow_operation(operation)
        sample = {} if published is None else dict(published.contract_sample or {})
        return {"name": name, "operation": operation, "process_name": process_name,
                "label": "", "settings": deepcopy(sample),
                "apply_only": False, "always_run": False, "enabled": True}

    def facts(self) -> list[dict[str, str]]:
        """What this step is, as its editor states it (#1325): label and value, in order.

        Then what its configured object states about itself, where it states any
        (#1990): the object's own facts, shown as given.
        """
        own = getattr(self.configured_object, "facts", None)
        return [
            {"label": "Step", "value": f"{self.ordinal}  {self.id}"},
            {"label": "Operation", "value": self.operation.name},
            {"label": "Process",
             "value": self.process.name if self.process is not None else self.process_name},
            *(own() if callable(own) else []),
        ]

    def form(self) -> list[dict[str, Any]]:
        """Its settings as its editor presents them (#1325), in two sections:

        - **Workflow** -- what the workflow defines for this step: its name, label,
          position, and its own engine controls (``apply_only``, ``always_run``,
          #2210). The On toggle is editable here;
          the other authored properties remain shown.
        - **<application> · <operation>** -- the settings the application exposes to
          the workflow through this operation's contract, in the sections it
          describes (:func:`setting_form`), each editable where the contract allows.
        """
        application = self.process.application.name if self.process is not None else ""
        subject = self.key
        references = self._references or {}

        def fixed(name: str, label: str, value: Any, hint: str) -> dict[str, Any]:
            """One field the workflow defines, selectable for its reference."""
            return fixed_field(name, label, value, hint, subject, self._selected, references)

        settings = setting_form(self.configured_settings, self.settings,
                                self.operation.contract_definition, subject,
                                references, self._selected)
        enabled = self.switch_field(subject, self._selected, references)
        # A feed is one of the feeds this step's own sanitization configures.
        feeds = (self.configured_settings.get("sanitization") or {}).get("feeds")
        if isinstance(feeds, Mapping):
            for item in settings:
                if item.get("name") == "feed":
                    item["control"] = "select"
                    item["choices"] = [str(one) for one in feeds]

        return [
            definition_section("Workflow", [
                enabled,
                fixed("step.name", "name", self.id, "The step's name in the workflow."),
                fixed("step.label", "label", self.label, "What the step is called."),
                fixed("step.ordinal", "ordinal", self.ordinal,
                      "Its position in the workflow's order."),
                fixed("step.apply_only", "apply_only", self.apply_only,
                      "Held back on a dry run."),
                fixed("step.always_run", "always_run", self.always_run,
                      "Runs even after an earlier step failed."),
            ]),
            definition_section(
                " · ".join(one for one in (application, self.operation.name) if one),
                settings, self.operation.description),
        ]

    def set_enabled(self, enabled: Any) -> None:
        """Edit this step's execution toggle through its existing Workflow editor."""
        workflow = self.workflow
        if workflow is not None:
            workflow.refuse_edit_while_directing()
        # Its own setting only: its containers' state is derived from it when asked
        # (#2200); nothing else changes. It reports its own change (#2325).
        self.enabled = self.switched_to(enabled)
        self._changed(self, None)

    @property
    def state(self) -> str:
        """Its execution state in the current run: the one it holds itself -- PENDING,
        RUNNING or its outcome."""
        return self._state

    @property
    def refused(self) -> bool:
        """Whether it refused in the current run: its contract refused its release."""
        return self._refusal is not None

    @property
    def switch_state(self) -> str:
        """Its On/Off state (#2200): a step is On or Off."""
        return SWITCH_ON if self.enabled else SWITCH_OFF

    # -- a member of a container (#2199) ------------------------------------------

    #: What it is among a path's members: a step, beside groups.
    member_kind = "step"
    #: Its saved id is answered among the steps (#2211).
    saved_ids_key = "steps"
    name_attribute = "id"
    #: What it answers to an operate command (#1325, #1330, #2165).
    operations = ("update", "apply_selection", "set_enabled", "rename")

    def belongs_with(self, container: Any) -> None:
        """Refuse a container whose Application does not publish its operation (#2217):
        a step instantiates its own Application's operation, by identity. A container
        not yet within an Application instance accepts it.

        Raises:
            AppError: When the container's Application does not publish its operation, does
                not approve the implementation the step holds for it, or is not the
                Application the step was bound to (#2539): an operation or a callable two
                Applications share is approved by each for itself.
        """
        process = container.application_process
        if process is not None and not any(self.operation is one
                                           for one in process.application.workflow_operations):
            raise AppError(
                f"{container.switch_label} instantiates application "
                f"'{process.application.name}', which does not publish step '{self.id}''s "
                f"operation '{self.operation.name}'.")
        # What it holds from its Application: the class it made its configured object from
        # (#2035), where one was approved, else the implementation itself.
        held = (self.implementation if self.configured_object is None
                else type(self.configured_object))
        if (process is not None and process.application.approved_implementation(
                self.operation.name) is not held):
            raise AppError(
                f"{container.switch_label} instantiates application "
                f"'{process.application.name}', which does not approve step '{self.id}''s "
                f"implementation of operation '{self.operation.name}'.")
        if process is not None and process.application.name != self.application.name:
            raise AppError(
                f"{container.switch_label} instantiates application "
                f"'{process.application.name}', which is not the application "
                f"'{self.application.name}' step '{self.id}' belongs to.")

    def check_connections(self, owner: Any, runtime: Any) -> None:
        """Refuse a connection its settings newly name that ``owner`` cannot resolve in
        ``runtime`` (#2211): the connections it was constructed with stand.

        Raises:
            ConfigError: When a newly named connection is unavailable.
        """
        from rey_lib.db.connection import workflow_connection_names

        for name in workflow_connection_names(self.settings) - self.initial_connection_names:
            try:
                owner.resolve(runtime, name)
            except ConfigError:
                raise ConfigError("A workflow edit names an unavailable connection.") from None

    @property
    def member_name(self) -> str:
        """The name a container finds it by: its id."""
        return self.id

    @property
    def included(self) -> bool:
        """Whether it takes part in execution (#2338, #2523): exactly when it is On. The one
        statement of it: a container takes part when a step it holds does."""
        return self.enabled

    @property
    def held_steps(self) -> tuple["WorkflowStep", ...]:
        """The steps it stands for: itself."""
        return (self,)

    #: A step names weakest (#2225): after the Workflow, an Application and a Step Group.
    selector_precedence = 3

    def answers_to(self, identifier: str) -> bool:
        """Whether a selector naming ``identifier`` names it (#2225): its id, its label or
        its authored process name."""
        return identifier in (self.id, self.label, self.process_name)

    # -- what it states of itself (#2204) -----------------------------------------

    def persisted(self, identified: bool) -> dict[str, Any]:
        """Its definition entry, as control.workflow_update reads it (#2132): with its
        governed id for the saved definition, without it for an execution configuration."""
        return {**({"workflow_step_id": self.governed_id} if identified else {}),
                "name": self.id, "operation": self.operation.name,
                "process_name": self.process_name, "label": self.label,
                "settings": deepcopy(self.configured_settings),
                # Its own execution settings (#2210): the persistence contract stores them.
                **self.execution_settings()}

    def configured_and_resolved(self) -> dict[str, Any]:
        """Its settings, as configured and as resolved (#1325, #2523): ``configured`` keeps
        the {} expressions the configuration states; ``resolved`` is what the run uses.
        Detached, so the snapshot never holds a path into its state."""
        return {"configured": deepcopy(dict(self.configured_settings or {})),
                "resolved": deepcopy(dict(self.settings or {}))}

    def projection(self) -> dict[str, Any]:
        """What it shows (#2204): what every part shows, with its number, its id, its
        container, its operation, its settings configured beside resolved, its facts and
        fields, its flags, its state and its current Run."""
        return {
            **super().projection(),
            "ordinal": self.ordinal,
            "id": self.id,
            "container": self.container_key,
            "operation": self.operation.name,
            "settings": self.configured_and_resolved(),
            "facts": self.facts(),
            "fields": self.fields(),
            "apply_only": self.apply_only,
            "always_run": self.always_run,
            "state": self.state,
            "run_id": self.current_run.run_id if self.current_run is not None else None,
        }

    child_types: tuple[str, ...] = ()


    def projected_steps(self) -> list[dict[str, Any]]:
        """Its own projection, which its Application lists among its steps (#2218)."""
        return [self.projection()]

    def domain_read(self) -> dict[str, Any]:
        """Itself and where its execution stands, without presentation (#1199 S3, #2204):
        with its authored process name, which workflow_app --view lists (#2229)."""
        return {"ordinal": self.ordinal, "id": self.id, "operation": self.operation.name,
                "process_name": self.process_name,
                "enabled": self.enabled, "apply_only": self.apply_only,
                "always_run": self.always_run, "state": self.state,
                "run_id": self.current_run.run_id if self.current_run is not None else None,
                # What a live Tree places it by (#3323).
                "key": self.key, "governed_id": self.governed_id, "container": self.container_key,
                "subject_reference": self.subject_reference()}

    def step_reads(self) -> list[dict[str, Any]]:
        """Its own domain read, which its Application lists among its steps (#2229)."""
        return [self.domain_read()]

    def step_settings(self) -> list[dict[str, Any]]:
        """Its own configured settings, as the AI context lists them (#2229): its id, its
        number and its settings as configured."""
        return [{"step": self.id, "ordinal": self.ordinal,
                 "settings": to_plain_data(self.configured_settings)}]

    def explained(self) -> dict[str, Any]:
        """Itself as an explain gesture names it (#1925, #2204): its operation and number
        beside what every part states."""
        return {**super().explained(), "operation": self.operation.name,
                "ordinal": self.ordinal}

    def execution_settings(self) -> dict[str, Any]:
        """Its own execution settings, as its definition entry states them (#2210)."""
        return {"apply_only": self.apply_only, "always_run": self.always_run,
                "enabled": self.enabled}

    # -- its own release in a direction (#2203) -----------------------------------

    def releases(self, *, apply: bool) -> bool:
        """Whether it is released: On (#2165, #2338), not blocked -- its own derived
        ``blocked`` (#2334) -- unless it always runs, and not apply_only in a dry run.
        Otherwise it is held back -- a terminal NOT RUN its own Run records."""
        return (self.enabled and (not self.blocked or self.always_run)
                and (apply or not self.apply_only))

    def perform(self, direction: Any) -> Any:
        """Perform its part in ``direction`` (#2230): release itself on one of its
        Workflow's workers; a Future finished when it has (#2336)."""
        return direction.submit(self.release, direction)

    def release(self, direction: Any) -> None:
        """Release itself, or hold itself back, in ``direction``; its outcome is its own
        ``state`` (#2336).

        Released, it checks its own contract, creates its own Run and executes through
        it; a refusal raises before any Run exists, the direction recording the
        consequence. Held back, its own Run records NOT RUN.
        """
        # Its indent level: workflow-step semantic level 5.
        direction.log.set_nest_level("workflow_step")
        if not self.releases(apply=direction.apply):
            _logger.info("workflow '%s' step '%s' not released.", direction.workflow.name,
                         self.id)
            self.not_released(direction)
            return
        try:
            child = self.run(direction)
        except AppError as refusal:
            evidence = self.refusal_evidence(refusal)
            self._refusal = evidence
            self._become(FAILED)
            direction.workflow.record_refusal(evidence)
            raise
        if child.status == FAILED:
            direction.workflow.record_failure(self.failure_evidence(child))

    def run_identity(self) -> dict[str, Any]:
        """Who it is in run evidence (#2226): its id and its name in run records."""
        return {"failed_step_id": self.id, "failed_step_name": self.label or self.id}

    def failure_evidence(self, child: StepExecution) -> dict[str, Any]:
        """Its failed Run as the run's failure evidence (#2226): the Run's error or detail,
        its failure record, and who it is -- what RUN_COMPLETE reports."""
        message = child.error or child.detail or f"workflow step '{self.id}' failed."
        return {"message": message, "failure_record_id": child.failure_record_id,
                **self.run_identity(), "failure_message": message}

    def refusal_evidence(self, error: AppError) -> dict[str, Any]:
        """Its contract refusal as run evidence (#2226): the originating error's own,
        through the canonical evidence path (``build_safe_error_payload``), with who it
        is, its position and its authored process."""
        return build_safe_error_payload(error, **self.run_identity(),
                                        failed_step_sequence=self.ordinal,
                                        process=self.process_name)

    def execution_links(self, admitted: Any) -> tuple[list["WorkflowStep"], list["WorkflowStep"],
                                                       list[tuple["WorkflowStep", "WorkflowStep"]]]:
        """Its execution contribution (#2201): entered and left at itself when it is among
        ``admitted``, nothing otherwise."""
        return ([self], [self], []) if self in admitted else ([], [], [])

    def read_text(self, name: str, path: list[Any], text: Any) -> Any:
        """The editor's text of one setting read as the value it states (#2522): its edit
        contract. A constant its contract names is the one whose text the form renders it
        as; text of a setting its contract declares no type for is JSON where it opens as an
        array or an object; a value of a declared type is read by its operation, which owns
        what the type means; what is no text is the value as it is.

        Raises:
            AppError: When the text is not a value of the declared type.
        """
        if not isinstance(text, str):
            return text
        for constant in self.operation.constants(path, self.settings):
            if _as_text(constant) == text:
                return deepcopy(constant)
        kind = self.operation.declared_type(path, self.settings)
        try:
            if kind is None and text[:1] in ("[", "{"):
                return json.loads(text)
            return self.operation.read(path, self.settings, text)
        except ValueError as exc:
            raise AppError(
                f"step '{self.id}': '{text}' is not a {kind or 'JSON'} value for '{name}'."
            ) from exc

    def update(self, name: str, value: Any) -> None:
        """Edit one configured setting of this live step (#1325); nothing is written.

        ``name`` is the setting's path as its field states it -- ``scope``, or
        ``sources[0].source.path`` for one value inside a list of source sets.
        ``value`` arrives as the editor's text and is read as the contract's type
        there; blank clears it (a list item is removed). The configured settings
        keep the {} expressions as given, and the resolved settings the run reads
        follow them. Refused while the Workflow runs, for a path the contract does
        not describe, and where the edited value violates its declaration or the
        edit adds a contract violation.

        An edit that selects another variant of the contract moves the settings
        to it (``ApplicationOperation.carried``), and what that variant requires
        and does not yet have is entered afterwards; release still refuses it
        until then.

        Raises:
            AppError: When the edit is refused.
        """
        path = _path_of(self.id, name)
        spec = self.operation.specification_at(path, self.settings)
        if spec is None:
            raise AppError(
                f"step '{self.id}': operation '{self.operation.name}' has no setting '{name}'.")
        workflow = self.workflow
        if workflow is not None:
            workflow.refuse_edit_while_directing()
        configured = deepcopy(self.configured_settings)
        if self.operation.declared_type(path, self.settings) == "array" and isinstance(value, str):
            # A list of single values arrives as one comma-separated line.
            values = [one.strip() for one in next(csv.reader([value]), []) if one.strip()]
            _set_at(self.id, configured, path,
                    [self.read_text(name, [*path, 0], one) for one in values])
        elif value is None or value == "":
            _clear_at(configured, path)
        else:
            _set_at(self.id, configured, path, self.read_text(name, path, value))
        resolved = (workflow.resolved_settings(configured) if workflow is not None
                    else deepcopy(configured))
        previous = self.operation.variant(self.settings)
        chosen = self.operation.variant(resolved)
        moved = chosen is not None and chosen != previous
        if moved:
            configured = self.operation.carried(configured, previous, chosen)
            resolved = (workflow.resolved_settings(configured) if workflow is not None
                        else deepcopy(configured))
        before_unknown, before = self.operation.review(
            to_plain_data(self.settings), self.operation.applied_contract(self.settings))
        after_unknown, after = self.operation.review(
            to_plain_data(resolved), self.operation.applied_contract(resolved))
        if moved:
            # The new variant's required settings are not yet entered.
            after = [message for kind, message in self.operation.findings(
                to_plain_data(resolved), self.operation.applied_contract(resolved))
                if kind not in ("required", "additionalProperties")]
        # A changed field must itself satisfy its declaration, even if the old
        # value already violated the same enclosing variant.
        edited = _value_at(resolved, path)
        if edited is not _ABSENT:
            _unknown, invalid = self.operation.review(to_plain_data(edited), spec)
            if invalid or _unknown:
                raise AppError(f"step '{self.id}': {name}: {'; '.join([*_unknown, *invalid])}")
        added = [one for one in [*after_unknown, *after] if one not in [*before_unknown, *before]]
        if added:
            raise AppError(f"step '{self.id}': {'; '.join(added)}")
        self.configured_settings = configured
        self.settings = resolved

    def run(self, direction: Any) -> StepExecution:
        """Run this released step through its own Run, and return that Run.

        In the released step's order (backlog 964/965): check its contract, create
        its Run as a child of its Workflow's Application Run, become RUNNING, execute
        through that Run in the direction's runtime, then take the Run's outcome as its
        state. A refused contract raises before any Run exists and leaves the state
        unchanged. The execution context -- its Workflow, ``log``, ``apply``, and the
        ``data`` and ``metadata`` the direction's steps share -- is ``direction``'s
        (#2341); the step does not keep it.

        Raises:
            AppError: When the step's settings do not satisfy its contract.
        """
        workflow_name = direction.workflow.name
        refusal = self.contract_refusal(workflow_name)
        if refusal:
            raise AppError(refusal)
        child = self._start_run(direction)
        self._become(RUNNING)
        try:
            child.execute(self, direction.ctx, sequence=self.ordinal, workflow_name=workflow_name)
        except SystemExit:
            # The step's exit ended its Run, which holds the outcome: the step takes it, as
            # it does on a normal end, and the exit continues unchanged.
            self._become(child.status)
            raise
        self._become(child.status)
        return child

    def not_released(self, direction: Any) -> StepExecution:
        """Record terminal non-release and retain its Run as this Step's outcome.

        The step decided it is not released (``releases``). It owns its Run association
        and state; the existing Run records the unchanged non-release evidence.
        No operation or operation-contract check is performed.
        """
        child = self._start_run(direction)
        child.not_released(step=self, sequence=self.ordinal,
                           workflow_name=direction.workflow.name)
        self._become(child.status)
        return child

    def _start_run(self, direction: Any) -> StepExecution:
        """Create this step's own Run, a child of its Workflow's Application Run, and keep
        it.

        The Run works in ``direction``'s execution inputs: the same ``data`` and
        ``metadata`` objects, not copies, so what one step writes a later step of
        the same direction reads.
        """
        workflow = direction.workflow
        child = StepExecution.start(
            workflow.control,
            subject_type=_STEP_SUBJECT,
            subject_id=self.id,
            subject_name=self.label,
            app_name=self.process.application.name if self.process is not None else "",
            settings=self.settings,
            parent_run_id=workflow.run_id,
            log=direction.log, apply=direction.apply, data=direction.data,
            metadata=direction.metadata,
        )
        self.current_run = child
        return child

    def _become(self, state: str) -> None:
        """Take ``state``, log it as its own event, and report it to its owner (#2325):
        a settled state is reported as its execution event, ``Step <id>: <state>``."""
        self._state = state
        _logger.info("Step %s: %s", self.id, state)
        self._changed(self, f"Step {self.id}: {state}" if self.settled else None)

    def reset(self) -> None:
        """Begin a run with nothing of a previous one: PENDING, no refusal, and no current
        Run until this run creates one (#2339) -- the previous Run stays in its records."""
        self._state = PENDING
        self._refusal = None
        self.current_run = None

    def settle_pending(self) -> None:
        """Settle as NOT_RUN if still PENDING when execution terminates (#2304); any
        other state is its outcome and stays."""
        if self._state == PENDING:
            self._become(NOT_RUN)



def _as_text(value: Any) -> str:
    """A setting as the editor's text: blank, a word, or its JSON."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    return json.dumps(value)


def setting_fields(
    configured: Optional[Mapping[str, Any]],
    resolved: Optional[Mapping[str, Any]],
    schema: Optional[Mapping[str, Any]] = None,
    subject: Optional[str] = None,
) -> list[dict[str, Any]]:
    """One live object's settings, one field per individual value (#1325).

    :func:`setting_form` flattened: every field of every section, in order, each
    labelled by its whole path (``sources › feed_inbox › source › path``).
    """
    return _flattened(setting_form(configured, resolved, schema, subject))


def setting_form(
    configured: Optional[Mapping[str, Any]],
    resolved: Optional[Mapping[str, Any]],
    schema: Optional[Mapping[str, Any]] = None,
    subject: Optional[str] = None,
    references: Optional[Mapping[str, Mapping[str, Any]]] = None,
    selected: Optional[str] = None,
) -> list[dict[str, Any]]:
    """One live object's settings as its editor presents them: sections and fields (#1325).

    Walks what the application publishes (``schema``, its operation's contract)
    down to each single value, and states the hierarchy it describes: an object's
    properties (in its order, then any other key the object holds) are a section,
    a list of groups is a section holding one section per item -- a source set is
    labelled by its ``name`` -- and a single value, or a list of single values
    (comma-separated), is a field. Where no schema describes a part, the configured
    values themselves are walked. A value the schema names and the object does not
    hold is still a field, blank.

    A section states its ``name`` (its path), ``label``, ``hint`` and ``summary`` --
    its first values as one line (``name=feed_inbox · enabled=true · …``), drawn
    while it is collapsed -- and its ``items``. A field states its path, label,
    control, configured and resolved values as text, choices, help, and -- only
    where ``subject`` names the object that edits it and the schema describes it --
    the command that edits it. Where ``subject`` is named, every field declares the
    command that selects it (#1330); only the ``selected`` field carries its
    instructions, from ``references``. Everything is the object's; the editor draws it.
    """
    return _items([], [], dict(schema or {}), dict(configured or {}), dict(resolved or {}),
                  False, subject, dict(references or {}), selected)


def form_fields(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every field of a form, in order, labelled by its whole path of section labels."""
    return _flattened(items)


def _flattened(items: list[dict[str, Any]], within: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """Every field beneath ``items``, labelled by its whole path of section labels."""
    made: list[dict[str, Any]] = []
    for item in items:
        if "items" in item:
            made.extend(_flattened(item["items"], (*within, str(item["label"]))))
        else:
            made.append({**item, "label": " › ".join((*within, str(item["label"])))})
    return made


#: How many of a section's items its collapsed summary names before "…".
_SUMMARY_ITEMS = 3


def _section(path: list[Any], label: list[str], spec: Mapping[str, Any],
             items: list[dict[str, Any]]) -> dict[str, Any]:
    """One group of settings, with the one-line summary it shows while collapsed."""
    named = []
    for item in items[:_SUMMARY_ITEMS]:
        if "items" in item:
            named.append(str(item["label"]))
        else:
            value = str(item["value"])
            named.append(f"{str(item['label']).removesuffix(' *')}="
                         f"{value if len(value) <= 40 else value[:39] + '…'}")
    if len(items) > _SUMMARY_ITEMS:
        named.append("…")
    return {
        "name": _path_text(path),
        "label": label[-1] if label else "",
        "hint": str(spec.get("description") or ""),
        "summary": " · ".join(named),
        "items": items,
    }


#: A value an object does not hold, as distinct from one it holds as None.
_ABSENT = object()


def _items(path: list[Any], label: list[str], spec: Mapping[str, Any], configured: Any,
           resolved: Any, required: bool, subject: Optional[str],
           references: Mapping[str, Mapping[str, Any]],
           selected: Optional[str]) -> list[dict[str, Any]]:
    """The sections and fields at ``path``: the hierarchy the schema describes."""
    spec = settings_shape(spec, resolved)
    if spec.get("title"):
        label = [*label[:-1], str(spec["title"])]
    kind = spec.get("type") or (
        "object" if isinstance(configured, Mapping) or isinstance(resolved, Mapping) else
        "array" if isinstance(configured, list) or isinstance(resolved, list) else None)
    if kind == "object" and not spec.get("enum"):
        properties = dict(spec.get("properties") or {})
        needed = set(spec.get("required") or [])
        held = configured if isinstance(configured, Mapping) else {}
        after = resolved if isinstance(resolved, Mapping) else {}
        items: list[dict[str, Any]] = []
        for key in dict.fromkeys([*properties, *held, *after]):
            extra = spec.get("additionalProperties")
            child = properties.get(key, extra if isinstance(extra, Mapping) else {})
            items.extend(_items([*path, key], [*label, str(key)], dict(child or {}),
                                held.get(key, _ABSENT), after.get(key, _ABSENT), key in needed,
                                subject, references, selected))
        return items if not path else [_section(path, label, spec, items)]
    if kind == "array" and _is_value_list(spec, configured, resolved):
        # A list of single values is one setting: its values, comma-separated.
        return [_field(path, label, spec, _as_csv(configured), _as_csv(resolved),
                       required, subject, references, selected)]
    if kind == "array":
        each = dict(spec.get("items") or {})
        held = configured if isinstance(configured, list) else []
        after = resolved if isinstance(resolved, list) else []
        items = []
        for at in range(max(len(held), len(after))):
            one = held[at] if at < len(held) else _ABSENT
            named = one.get("name") if isinstance(one, Mapping) else None
            items.extend(_items([*path, at], [*label, str(named) if named else f"#{at + 1}"],
                                each, one, after[at] if at < len(after) else _ABSENT, False,
                                subject, references, selected))
        return [_section(path, label, spec, items)]
    return [_field(path, label, spec, _as_text(None if configured is _ABSENT else configured),
                   _as_text(None if resolved is _ABSENT else resolved), required, subject,
                   references, selected)]


#: How each schema type reads in a field's help.
_TYPE_HELP = {
    "string": "text", "boolean": "true or false", "integer": "a whole number",
    "number": "a number", "object": "a group of settings",
}


def _field(path: list[Any], label: list[str], spec: Mapping[str, Any], value: str,
           resolved: str, required: bool, subject: Optional[str],
           references: Optional[Mapping[str, Mapping[str, Any]]] = None,
           selected: Optional[str] = None) -> dict[str, Any]:
    """One setting as its editor draws it: label, control, values, help, its commands,
    and -- only while it is the selected field -- its instructions."""
    variants = spec.get("oneOf") or []
    pairs = ([{"value": _as_text(one["const"]),
               "label": str(one.get("title") or _as_text(one["const"]))}
              for one in variants]
             if variants and all("const" in one for one in variants) else [])
    choices = pairs or spec.get("enum")
    named = _path_text(path)
    return {
        "name": named,
        # Its own name: its sections say where it is, and the full path is in the help.
        "label": f"{label[-1] if label else named}{' *' if required else ''}",
        "control": ("select" if choices else
                    "checkbox" if spec.get("type") == "boolean" else "text"),
        "value": value,
        "resolved": resolved,
        **({"choices": pairs or [_as_text(one) for one in choices]} if choices else {}),
        "hint": _help(named, spec, required),
        "required": required,
        **({"instructions": _instructions(
            named, label[-1] if label else named, spec, required, value, resolved,
            (references or {}).get(re.sub(r"\[\d+\]", "", named)))}
           if selected is not None and named == selected else {}),
        **_selection_command(subject, named),
        **({"command": {"command": "operate", "object": subject,
                        "operation": "update", "arguments": {"name": named}},
            "value_input": "arguments.value"} if subject is not None and spec else {}),
    }


def _help(named: str, spec: Mapping[str, Any], required: bool) -> str:
    """What a reader hovering over a setting needs: what it is and what it may be.

    Every line is the application's own contract read aloud -- its description, the
    type it states, its choices, its default, how many values -- never invented.
    """
    lines = [str(spec["description"])] if spec.get("description") else []
    lines.extend(_expectations(spec, required))
    lines.append(f"Setting: {named}")
    return "\n".join(lines)


def _expectations(spec: Mapping[str, Any], required: bool) -> list[str]:
    """What the application's contract says a setting may be, line by line."""
    lines: list[str] = []
    kind = spec.get("type")
    if kind == "array":
        item = dict(spec.get("items") or {})
        of = _TYPE_HELP.get(str(item.get("type")), "values")
        lines.append(f"A list of {of}, comma-separated.")
        if item.get("enum"):
            lines.append("Each one of: " + ", ".join(_as_text(one) for one in item["enum"]) + ".")
        if spec.get("minItems"):
            lines.append(f"At least {spec['minItems']}.")
    elif spec.get("enum"):
        lines.append("One of: " + ", ".join(_as_text(one) for one in spec["enum"]) + ".")
    elif kind in _TYPE_HELP:
        lines.append(f"Expects {_TYPE_HELP[kind]}.")
    if "default" in spec:
        lines.append(f"Default: {_as_text(spec['default']) or '(blank)'}.")
    if required:
        lines.append("Required.")
    if not spec:
        lines.append("Not described by the application; shown as held.")
    return lines


def _instructions(named: str, label: str, spec: Mapping[str, Any], required: bool,
                  value: str, resolved: str,
                  reference: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """The detailed instructions for one setting, as canonical Content (#1330).

    The governed reference (code.reference) says what goes in the setting, how the
    application uses it and an example; the contract says what it may be; the step
    says what it holds. Markdown, with the HTML the shared renderer prepares.
    """
    title = str((reference or {}).get("title") or label)
    parts = [f"## {title}", ""]
    if reference and reference.get("instructions"):
        parts += [str(reference["instructions"]).strip(), ""]
    else:
        parts += ["_No reference is written for this setting yet._", ""]
    if reference and reference.get("example"):
        parts += ["**Example**", "", "```", str(reference["example"]).strip(), "```", ""]
    expected = _expectations(spec, required)
    if spec.get("description"):
        expected.insert(0, str(spec["description"]))
    if expected:
        parts += ["### What the application expects", ""]
        parts += [f"- {one}" for one in expected] + [""]
    parts += ["### In this step", "",
              f"- Configured: `{value}`" if value else "- Configured: _(blank)_",
              f"- Resolved: `{resolved}`" if resolved else "- Resolved: _(blank)_",
              f"- Setting: `{named}`"]
    text = "\n".join(parts)
    return Content(name=title, text=text, language="markdown",
                   html=markdown_to_html(text), html_trusted=True).projection()["content"]


def _is_value_list(spec: Mapping[str, Any], configured: Any, resolved: Any) -> bool:
    """Whether a list holds single values (one setting) rather than groups of settings."""
    item_type = dict(spec.get("items") or {}).get("type")
    if item_type is not None:
        return item_type not in ("object", "array")
    values = [*(configured if isinstance(configured, list) else []),
              *(resolved if isinstance(resolved, list) else [])]
    return all(not isinstance(one, (Mapping, list)) for one in values)


def _as_csv(values: Any) -> str:
    """A list of single values as one comma-separated line; blank for none."""
    if not isinstance(values, list):
        return ""
    line = io.StringIO()
    csv.writer(line, lineterminator="").writerow(_as_text(one) for one in values)
    return line.getvalue()


def _path_text(path: list[Any]) -> str:
    """A setting's path as its field names it: ``sources[0].source.path``."""
    text = ""
    for part in path:
        text += f"[{part}]" if isinstance(part, int) else (f".{part}" if text else str(part))
    return text


def _path_of(step: str, name: str) -> list[Any]:
    """``sources[0].source.path`` as its parts.

    Raises:
        AppError: When the name is not a setting path.
    """
    parts: list[Any] = []
    for key, index in re.findall(r"([^.\[\]]+)|\[(\d+)\]", name or ""):
        parts.append(int(index) if index else key)
    if not parts or _path_text(parts) != name:
        raise AppError(f"step '{step}': '{name}' is not a setting path.")
    return parts


def _value_at(data: Any, path: list[Any]) -> Any:
    """The value at ``path``, or ``_ABSENT``."""
    for part in path:
        if isinstance(part, int):
            if not isinstance(data, list) or part >= len(data):
                return _ABSENT
        elif not isinstance(data, Mapping) or part not in data:
            return _ABSENT
        data = data[part]
    return data


def _set_at(step: str, data: dict[str, Any], path: list[Any], value: Any) -> None:
    """Set the value at ``path``, making the objects on the way; a list index must exist.

    Raises:
        AppError: When the path runs through a value that is not a container, or
            names a list item that does not exist.
    """
    place: Any = data
    for at, part in enumerate(path):
        last = at == len(path) - 1
        if isinstance(part, int):
            if not isinstance(place, list) or part >= len(place):
                raise AppError(f"step '{step}': '{_path_text(path)}' names no list item.")
        elif not isinstance(place, dict):
            raise AppError(f"step '{step}': '{_path_text(path)}' runs through a single value.")
        if last:
            place[part] = value
            return
        if not isinstance(part, int) and part not in place:
            place[part] = {}
        place = place[part]


def _clear_at(data: dict[str, Any], path: list[Any]) -> None:
    """Remove the value at ``path``: a key goes, a list item is taken out."""
    parent = _value_at(data, path[:-1]) if len(path) > 1 else data
    last = path[-1]
    if isinstance(last, int) and isinstance(parent, list) and last < len(parent):
        parent.pop(last)
    elif isinstance(parent, dict):
        parent.pop(last, None)


def definition_section(label: str, items: list[dict[str, Any]],
                       hint: str = "") -> dict[str, Any]:
    """One top-level group of an object's settings: who defines them (#1325).

    The Workflow's own definition, or the settings an application exposes. Its
    summary is its first values, as every section's is.
    """
    return _section([f"@{label}"], [label], {"description": hint}, items)


def fixed_field(name: str, label: str, value: Any, hint: str = "",
                subject: Optional[str] = None, selected: Optional[str] = None,
                references: Optional[Mapping[str, Mapping[str, Any]]] = None) -> dict[str, Any]:
    """A setting the workflow defines, shown and not edited here (#1325).

    Where ``subject`` is named it declares the command that selects it, and while it
    is the ``selected`` field it carries its instructions (#1330).
    """
    text = _as_text(value)
    return {
        "name": name,
        "label": label,
        "control": "checkbox" if isinstance(value, bool) else "text",
        "value": text,
        "resolved": text,
        "hint": "\n".join(one for one in (hint, f"Setting: {name}") if one),
        "required": False,
        **({"instructions": _instructions(name, label, {"description": hint} if hint else {},
                                          False, text, text, (references or {}).get(name))}
           if selected is not None and name == selected else {}),
        **_selection_command(subject, name),
    }


def _selection_command(subject: Optional[str], name: str) -> dict[str, Any]:
    """The command that selects field ``name`` of ``subject`` (#1330); none without one."""
    if subject is None:
        return {}
    return {"selection_command": {"command": "operate", "object": subject,
                                  "operation": "apply_selection", "arguments": {"name": name}}}
