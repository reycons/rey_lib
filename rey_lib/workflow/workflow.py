"""Workflow -- the orchestrator of a fully hydrated workflow graph.

The root of the workflow object model (backlog 950). A Workflow holds its
governed workflow-level configuration, its
WorkflowProcess children, each grouping its WorkflowStep children, and the
Control it creates child Runs through. The workflow hydrator creates that whole
graph in one pass; by the time ``direct`` is called every object is fully hydrated,
and nothing here hydrates, merges, propagates or reconstructs configuration.

``direct(step, from_step, to_step)`` directs the steps (backlog 964). There is
no Workflow Run: each Step Run is a child of the Application Run that created
this Workflow (``run_id``) and writes through the Workflow's log. The Workflow
selects the path; each container directs its admitted members as its mode
coordinates them; each step decides whether it is released (dry run, earlier
failure, ``always_run``, #2203) from this direction's execution values -- its
``apply``, and the working ``data`` and ``metadata`` its steps share. A released
step runs itself: it checks its own contract, creates its own Step Run and
executes through it. A step a terminal run-time rule holds back creates its own
Step Run, finished NOT RUN. ``step_sequence`` is the step's ordinal. Running a
step changes the step's own state; it stays in the graph, so the Workflow is
reusable and a later ``direct`` releases its steps again. The Workflow is RUNNING
while ``direct`` executes, and refuses a second ``direct`` until it returns. It tells
its observers each time it or one of its steps changes. ``direct`` returns the
direction's outcome: the Workflow's own state, derived from the members the direction
admitted (#2500).

The existing logging is consumed exactly as it is.

Built beside the recovered procedural engine (backlog 949), whose
``run_workflow`` is the behavioural reference; nothing here imports it.

Hydration (backlog 963) follows the HTTP operations': each canonical object
hydrates itself from its control.workflow_flat_vw rows. Hydration builds the
graph and nothing else -- no step is released or executed and no Run is
created.

Public API
----------
Workflow       The orchestrator.
"""

from __future__ import annotations

import shlex
import threading

from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

from rey_lib.config.applications import Application
from rey_lib.config.config_namespace import Namespace
from rey_lib.config.config_paths import PathResolver, resolve_config_paths
from rey_lib.config.config_utils import record_config_file_references
from rey_lib.config.inventory import to_plain_data
from rey_lib.config.bootstrap import open_shared_control
from rey_lib.errors.error_utils import AppError, ConfigError
from rey_lib.logs import (
    AppLogger,
    bind_run,
    clear_run,
    log_run_complete,
    log_run_start,
    log_step_failure,
)
from rey_lib.presentation.map_layout import MapLayout, MapLayoutScope
from rey_lib.run.run import ABORTED, FAILED, NOT_RUN, SKIPPED, SUCCEEDED
from rey_lib.workflow.workflow_process import (
    PathContainer, WorkflowContainer, WorkflowProcess, WorkflowStepGroup,
)
from rey_lib.workflow.workflow_step import (
    FROM, ONLY, PENDING, RUNNING, TO, WorkflowPart, WorkflowStep,
    definition_section, fixed_field, setting_form,
)

__all__ = ["Workflow", "WorkflowStepGroup"]

_logger = AppLogger(__name__)


#: A Workflow's state before its first ``direct``, and after a refused one.
IDLE = "IDLE"

#: How a line states its source's state where that is not already one of the line states
#: (#3038): an idle Workflow is PENDING, an aborted step FAILED.
_LINE_STATES = {IDLE: PENDING, ABORTED: FAILED}

#: Steps executing at once where a Workflow states no Processors setting (#1989).
DEFAULT_PROCESSORS = 4
#: The one arrangement of a Workflow's map (#1542): its reading, unfocused -- the
#: ("workflow", {"workflow_id"}, {}) layouts it has always saved.
_LAYOUT_SCOPE = MapLayoutScope.of("workflow", {})

#: The operation of the hosting application that directs a Workflow unattended (#2174):
#: its published ``run`` command, which takes the Workflow's name and its execution
#: configuration.
_RUN_OPERATION = "run"


class SelectorRefusal(AppError):
    """A selector the Workflow refuses (#2547): the step combined with a range, an
    identifier naming no part or more than one equally strongly, or an empty range.

    The Workflow alone interprets a selector, so only it raises this; an edit that leaves a
    held selector refused clears that selection, and an AppError of any other cause
    propagates without clearing it.
    """


class Workflow(WorkflowContainer):
    """A fully hydrated workflow: its governed state, groups, applications and steps.

    Attributes
    ----------
    workflow_id : int
        The workflow's governed identity: its control.workflow id (#1141).
    name : str
        The workflow's governed name.
    enabled : bool
        False refuses every run; it is reported as a refused run.
    config : dict | None
        The workflow's configuration as governed (control.workflow.config).
    control : Any
        The Control the child step executions are created through (``StepExecution.start``,
        the step factory over the common ``Execution.start``).
    processes : tuple[WorkflowProcess, ...]
        The configured Application instances, derived from the held groups.
    groups : tuple[WorkflowStepGroup, ...]
        The ordered groups, each holding its existing Application instances.
    steps : dict[str, WorkflowStep]
        The steps of every process, keyed by ``WorkflowStep.id``, in
        workflow-wide ordinal order.
    run_state : str
        Its run lifecycle, published as ``state``:
        ``RUNNING`` while ``direct`` executes; then the direction's outcome, the
        Workflow's own state once the steps it admitted have settled -- ``SUCCEEDED``,
        ``FAILED``, ``SKIPPED`` or ``NOT RUN`` (#2500) -- until the next one. ``IDLE``
        before the first direction and after a refused one. A selector that cannot be
        resolved ends ``FAILED`` with no ``RUNNING`` announced before it; a refused
        direction announces no ``RUNNING`` at all.
    run_id : int | None
        The Application Run of the application that created this Workflow: its
        link to its live application execution. None where no application did.
    """

    def __init__(
        self,
        *,
        workflow_id: Any,
        name: str,
        enabled: bool,
        config: Optional[Mapping[str, Any]],
        processes: Sequence[WorkflowProcess],
        control: Any,
        runtime: Any = None,
        log: Any = None,
        run_id: Optional[int] = None,
        configured_config: Optional[Mapping[str, Any]] = None,
        applications: Optional[Iterable[Application]] = None,
        identified: bool = True,
    ) -> None:
        """Hold the workflow's governed state and take ownership of its processes.

        Parameters
        ----------
        workflow_id
            The workflow's governed identity, its control.workflow id: an int or a
            string of ASCII digits 0-9, held as an int.
        name, enabled
            The workflow's governed name and switch.
        config : Mapping[str, Any] | None
            The workflow's governed configuration, resolved. Copied.
        configured_config : Mapping[str, Any] | None
            The same configuration as governed, its {} expressions intact (#1325);
            None when it was not given apart, when it is the resolved one. Copied.
            Resolution never writes to it.
        processes : Sequence[WorkflowProcess]
            The workflow's processes, each already hydrated with its steps.
        control : Any
            The existing Control the child Runs are created through.
        runtime : Any
            The runtime this Workflow was hydrated from: the context every step
            executes in.
        log : RunLog | None
            The Workflow's log: the creating application's run log, which each
            Step Run writes through.
        run_id : int | None
            The Application Run id of the application creating this Workflow,
            as that application passes it.
        applications : Iterable[Application] | None
            The applications hydration was given: what a process added while
            editing instantiates (#1325), each answering the operations it publishes
            and the implementations it approves (#2228). None where none was given.
        identified : bool
            Whether the definition it is hydrated from is governed (#2541): True, its
            parts hold the governed ids it states; False for authored input -- an
            execution configuration -- whose parts hold none. Read by each part it
            hydrates.

        Raises
        ------
        AppError
            When the governed id or the name is missing, or a process already
            belongs to another workflow.
        """
        super().__init__()
        self.workflow_id = self._identity(workflow_id)
        if not name:
            raise AppError("a workflow is missing required 'name'.")
        self.name = name
        # Held before its On/Off is assigned: assigning it switches what it holds, and as
        # it is made it holds none (its processes are held below, each as its entry states).
        self.processes: tuple[WorkflowProcess, ...] = ()
        self.enabled = enabled
        self.config: Optional[dict[str, Any]] = (
            None if config is None else deepcopy(dict(config))
        )
        stated = config if configured_config is None else configured_config
        self.configured_config: Optional[dict[str, Any]] = (
            None if stated is None else deepcopy(dict(stated))
        )
        self.control = control
        self.runtime = runtime
        self.log = log
        self.run_id = run_id
        self.identified = identified
        # The applications a process added while editing instantiates (#1325), by name.
        self._applications: dict[str, Application] = {
            one.name: one for one in (applications or ())}
        # Its Application instances, in order, held as its own (#2199); each owns its
        # path of steps and groups; one another Workflow holds refuses (held_by, #2216).
        self._contain(processes)
        self.run_state = IDLE
        #: The step this Workflow last released, None before it has released one.
        #: The held process, and step, this Workflow is opened at (backlog 1126):
        #: owner state naming one of its own parts, None where it is opened whole.
        self.focused_process: Optional[WorkflowProcess] = None
        self.focused_step: Optional[WorkflowStep] = None
        # THE APPLICABLE PATH (#2343): the latest of the reviewed selection and the
        # executed direction -- the running one while it runs -- as its selectors; empty,
        # the whole Workflow. The steps they name are resolved from the Workflow as it is
        # (:meth:`_path_steps`), never held (#2519). Outcomes stay on the Steps.
        self._direction_selected: dict[str, str] = {}
        # The run path selected for review (#1735), as its selectors: what Run directs;
        # empty -- the whole Workflow -- until a path is selected. A direction given its
        # own selectors does not change it (#2343).
        self._selected: dict[str, str] = {}
        # Told when this Workflow or one of its steps changes.
        self._observers: list[Any] = []
        # One direction at a time: held for the whole of ``direct``.
        self._running = threading.Lock()
        # The running direction's first failure, what RUN_COMPLETE reports (#2203).
        self._first_failure: Optional[dict[str, Any]] = None
        self._failure_guard = threading.Lock()
        # One act at a time: an operation, and the snapshot answering it (the
        # same contract as Source, Transform and Target).
        self._acting = threading.RLock()
        # The definition as last saved -- as governed when hydrated -- against which
        # the working one is unsaved (#1325): Save is offered only while they differ.
        self._saved = self.configured_definition()
        # Its map's layout (#1542): the canonical MapLayout, held once bound to a Control.
        self._layout: Optional[MapLayout] = None
        # The Step Groups whose members its map hides (#2131): its presentation state,
        # held beside its map layout; every group shows its members until collapsed.
        self._collapsed: set[WorkflowStepGroup] = set()
        # The command line Save as CLI Command last wrote (#2174); None until it is pressed.
        self._cli_command: Optional[str] = None
        # The arrangement before each edit since the last Save, latest last (#3333).
        self._history: list[tuple[Any, ...]] = []

    @staticmethod
    def _identity(workflow_id: Any) -> int:
        """Its persisted identity, the control.workflow id ``workflow_id`` denotes (#2228):
        an int, or a non-empty string of the ASCII digits 0-9 exactly as given -- no
        surrounding space, sign or other digit script. A bool is not an id.

        Raises:
            AppError: When ``workflow_id`` denotes no id.
        """
        if isinstance(workflow_id, bool):
            identity = None
        elif isinstance(workflow_id, int):
            identity = workflow_id
        elif (isinstance(workflow_id, str) and workflow_id
              and all(char in "0123456789" for char in workflow_id)):
            identity = int(workflow_id)
        else:
            identity = None
        if identity is None:
            raise AppError(
                f"a workflow is missing its governed id (control.workflow id); "
                f"given {workflow_id!r}."
            )
        return identity

    def subject_reference(self) -> dict[str, Any]:
        """This Workflow as a subject (#1955, #2152), stated by the Workflow itself: its
        governed id -- the reference workflow_app has always published for it."""
        return {"kind": "workflow", "workflow_id": self.workflow_id}

    def toggle_group(self, ordinal: Any) -> None:
        """Show or hide a Step Group's members on its map, the group's +/- (#2131).

        Presentation state the Workflow holds, as it holds its map layout; nothing is
        saved and no execution changes.

        Raises:
            AppError: When no group has that ordinal.
        """
        group = self.part(f"{WorkflowStepGroup.member_kind}:{ordinal}")
        if group is None:
            raise AppError(f"workflow '{self.name}' holds no step group {ordinal!r}.")
        self._collapsed ^= {group}
        self._changed(self, None)

    @property
    def processors(self) -> int:
        """The Workflow's one concurrency limit: how many steps execute at once.

        Its own setting, ``execution.processors`` in its configuration (#1989,
        #2132); DEFAULT_PROCESSORS where it states none.

        Raises:
            AppError: When the setting is not a positive whole number.
        """
        value = ((self.config or {}).get("execution") or {}).get("processors",
                                                                DEFAULT_PROCESSORS)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise AppError(f"workflow '{self.name}': execution.processors must be a "
                           f"positive whole number; it is {value!r}.")
        return value

    def bind_map_layout(self) -> None:
        """Hold this Workflow's map layout, persisted through its existing Control (#1542)."""
        if self.control is not None:
            self._layout = MapLayout(self.control, {"workflow_id": self.workflow_id})

    def _map_layout(self) -> MapLayout:
        """Its bound map layout.

        Raises:
            ConfigError: When it was bound to no Control.
        """
        if self._layout is None:
            raise ConfigError("This Workflow has no map persistence connection.")
        return self._layout

    def edit_map_layout(self, geometry: Any, scope: Any) -> None:
        """Hold a reported geometry edit of the arrangement ``scope`` names; only Save writes it."""
        self._map_layout().edit(geometry, MapLayoutScope.given(scope), _LAYOUT_SCOPE)
        self._changed(self, None)

    def save_map_layout(self, scope: Any) -> None:
        """Save the held geometry of the arrangement ``scope`` names."""
        self._map_layout().save(MapLayoutScope.given(scope), _LAYOUT_SCOPE)
        self._changed(self, None)

    def load_map_layout(self, scope: Any) -> None:
        """Hold the saved arrangement ``scope`` names again; nothing is written."""
        self._map_layout().load(MapLayoutScope.given(scope), _LAYOUT_SCOPE)
        self._changed(self, None)

    def map_layout_projection(self) -> dict[str, Any]:
        """Its map's geometry and the exact commands its MapLayout permits."""
        return self._map_layout().projection(_LAYOUT_SCOPE)

    @classmethod
    def hydrate(
        cls,
        definition: Mapping[str, Any],
        *,
        workflow_id: Any,
        name: str,
        applications: Iterable[Application],
        control: Any,
        runtime: Any = None,
        log: Any = None,
        run_id: Optional[int] = None,
        identified: bool = True,
    ) -> "Workflow":
        """The Workflow its definition states, fully constructed (#2210).

        ``identified`` states whether the definition is governed (#2541): True, its parts
        hold the governed ids it states; False where it is authored input, whose parts
        hold none, whatever it states.

        ``definition`` is the one Workflow configuration contract -- what
        :meth:`configured_definition` states and control.workflow_update reads: its
        On/Off, its config, and each Application's entry with its path. A governed
        definition (control.workflow_definition_vw) and an execution configuration
        (:meth:`execution_configuration`) are the same contract; neither is reshaped.
        ``workflow_id`` and ``name`` are its identity, the governed Workflow's.

        The Workflow makes itself, resolves its own config through its declared
        ``paths`` (:meth:`resolved_settings`, the context build's resolution), then
        makes each Application from its entry (``WorkflowProcess.hydrate``), each of
        which makes its own members. Nothing is executed or released, and no Run is
        created.

        Raises:
            AppError: When an Application entry names an Application that is not
                present, or any object of the graph is refused.
        """
        cls.require_object(definition)
        by_name = {application.name: application for application in applications}
        configured = definition.get("config")
        # Its own On/Off is a container's (#2168): an Off Workflow is constructed like
        # any other, and a step switched On after it still executes.
        workflow = cls(
            workflow_id=workflow_id,
            name=name,
            enabled=definition.get("enabled", True),
            config=configured,
            configured_config=configured,
            processes=(),
            control=control,
            runtime=runtime,
            log=log,
            run_id=run_id,
            applications=by_name.values(),
            identified=identified,
        )
        workflow.config = None if configured is None else workflow.resolved_settings(configured)
        entries = definition.get("processes")
        if not isinstance(entries, list):
            raise AppError(f"workflow '{name}': its definition states no list of processes.")
        workflow._hold_constructed([workflow.member_from(entry) for entry in entries])
        return workflow

    def member_from(self, entry: Any) -> WorkflowProcess:
        """One of its Application instances, made from its own definition entry through
        ``WorkflowProcess.hydrate`` with the Application it names (#2215): the one
        construction of an Application instance, loaded, configured or added.

        Raises:
            AppError: When the entry is not an object, or names an Application this
                Workflow was not constructed with.
        """
        self.require_object(entry)
        application = self._applications.get(str(entry.get("application") or ""))
        if application is None:
            raise AppError(
                f"workflow '{self.name}': process '{entry.get('name')}' instantiates "
                f"application '{entry.get('application')}', which is not published for "
                f"this workflow.")
        return WorkflowProcess.hydrate(entry, application=application, workflow=self)

    def _hold_constructed(self, processes: Sequence[WorkflowProcess]) -> None:
        """Hold the Applications its construction made, in order, numbered; what it now
        holds is its definition as saved (#2210)."""
        self._contain(processes)
        self.renumber()
        self._saved = self.configured_definition()

    @classmethod
    def from_governed(
        cls,
        ctx: Any,
        workflow_name: Optional[str] = None,
        *,
        workflow_id: Any = None,
        workflow_process_id: Any = None,
        workflow_step_id: Any = None,
        log: Any = None,
        run_id: Optional[int] = None,
    ) -> "Workflow":
        """One workflow of this installation, constructed from its governed definition.

        Named by exactly one identity: its name, its control.workflow id, or the
        governed id of one of its processes or steps (backlog 1126). As an HTTP
        operation is established: the runtime's one Control reads the governed
        definition (control.workflow_definition_vw, #2210), and :meth:`hydrate`
        constructs the Workflow from it with the installation's Applications and the
        implementations each approves. A Workflow named by a process or step is
        focused on it.
        Nothing is executed or released, and no Run is created. The Workflow holds
        ``ctx`` as its runtime and ``log`` as its own log, so it is self-contained,
        and ``run_id`` -- the Application Run id the creating application passes --
        as its link to that live application execution.

        Raises:
            ConfigError: If no identity, or more than one, is given, the runtime
                has no control database, or the installation has no such workflow,
                process or step.
        """
        identities = {
            "name": workflow_name, "id": workflow_id,
            "process id": workflow_process_id, "step id": workflow_step_id,
        }
        given = [(kind, value) for kind, value in identities.items() if value is not None]
        if len(given) != 1:
            raise ConfigError(
                "Workflow: name the workflow by exactly one of its name, its id, or the "
                "id of one of its processes or steps."
            )
        kind, value = given[0]
        named = f"'{value}'" if kind == "name" else f"{kind} {value}"
        governed = cls._governed_definition(
            ctx, named, workflow_name=workflow_name, workflow_id=workflow_id,
            workflow_process_id=workflow_process_id, workflow_step_id=workflow_step_id)
        workflow = cls._hydrated(ctx, governed, governed["definition"], log=log,
                                 run_id=run_id)
        if workflow_process_id is not None or workflow_step_id is not None:
            workflow.focus(
                workflow_process_id=workflow_process_id, workflow_step_id=workflow_step_id,
            )
        return workflow

    @classmethod
    def from_configuration(
        cls,
        ctx: Any,
        workflow_name: str,
        configuration: Mapping[str, Any],
        *,
        log: Any = None,
        run_id: Optional[int] = None,
    ) -> "Workflow":
        """The governed Workflow named, as an execution configuration states it (#2174).

        Its identity is the installation's governed Workflow of that name; everything
        that decides what it executes is ``configuration``, as
        :meth:`execution_configuration` stated it -- not the governed definition, which
        may have changed since. ``configuration`` is the same definition contract a
        governed Workflow is constructed from, so it is constructed by the same
        :meth:`hydrate` (#2210), and a CLI or scheduled run directs exactly as an
        interactive one does. Its parts carry no governed ids: the configuration states
        none, and any it does state are ignored (#2541) -- it is authored input.

        Raises:
            ConfigError: When the runtime has no control database, or the installation
                has no such workflow.
        """
        governed = cls._governed_definition(ctx, f"'{workflow_name}'",
                                            workflow_name=workflow_name)
        return cls._hydrated(ctx, governed, configuration, log=log, run_id=run_id,
                             identified=False)

    @staticmethod
    def _governed_definition(ctx: Any, named: str, **identity: Any) -> dict[str, Any]:
        """The installation's governed Workflow ``identity`` names, as the runtime's one
        Control reads it (control.workflow_definition_vw): its id, name and definition,
        with that Control (``control``), which the Workflow saves through.

        Raises:
            ConfigError: When the runtime has no control database, or the installation
                has no such workflow.
        """
        control = open_shared_control(ctx).shared_control
        if control is None:
            raise ConfigError(
                f"Workflow: this runtime has no control database to read workflow "
                f"{named} from."
            )
        found = control.workflow_definition(ctx.installation.name, **identity)
        if not found:
            raise ConfigError(
                f"Workflow: installation '{ctx.installation.name}' has no workflow {named}."
            )
        return {**found[0], "control": control}

    @classmethod
    def _hydrated(cls, ctx: Any, governed: Mapping[str, Any],
                  definition: Mapping[str, Any], *, log: Any,
                  run_id: Optional[int], identified: bool = True) -> "Workflow":
        """The governed Workflow constructed from ``definition``, with the installation's
        Applications and the implementations each approves: the one construction every
        opening takes. ``identified`` states whether ``definition`` is governed (#2541)."""
        return cls.hydrate(
            definition,
            workflow_id=governed["workflow_id"],
            name=str(governed["workflow_name"]),
            applications=ctx.applications,
            control=governed["control"],
            runtime=ctx,
            log=log,
            run_id=run_id,
            identified=identified,
        )

    child_types: tuple[str, ...] = ("application",)

    def select_object(self, identity: Mapping[str, Any]) -> bool:
        """Select this Workflow or one part it holds (#3312).

        Each object holds its own ``selected``; the tree and the Map both change
        it here and show it. Selecting one clears the others. Execution focus is separate and is not moved. ``identity`` names the
        object by its Map key, this Workflow's id or the part's governed id.
        An empty key clears the selection; an object held elsewhere changes
        nothing.
        """
        parts = (*self.processes, *self.held_groups, *self.held_steps)
        key = str(identity.get("key") or "")
        if key:
            found = next((one for one in (self, *parts) if one.key == key), None)
        elif str(identity.get("workflow_id") or "") == str(self.workflow_id):
            found = self
        else:
            found = next(
                (one for one in parts if one.governed_id is not None
                 and str(identity.get(one.subject_reference()["kind"] + "_id") or "")
                 == str(one.governed_id)),
                None)
        if found is not None or identity.get("key") == "":
            for one in (self, *parts):
                one.selected = one is found
        return found is not None

    def focus(self, *, workflow_process_id: Any = None, workflow_step_id: Any = None) -> None:
        """Open this Workflow at one of its own processes or steps (backlog 1126).

        Owner state naming a held part, never a new object: the process or step is
        found among this Workflow's own by its governed id. Focusing a step also
        focuses the process holding it.

        Raises:
            ConfigError: If not exactly one id is given, or this Workflow holds no
                process or step with it.
        """
        if (workflow_process_id is None) == (workflow_step_id is None):
            raise ConfigError(
                f"workflow '{self.name}': focus exactly one process or step."
            )
        with self._acting:
            if workflow_step_id is not None:
                # Each part answers for itself and its members (#2219).
                step = self.governed(WorkflowStep.member_kind, workflow_step_id)
                if step is None:
                    raise ConfigError(
                        f"workflow '{self.name}' holds no step {workflow_step_id}."
                    )
                self.focused_step, self.focused_process = step, step.process
                return
            process = self.governed(WorkflowProcess.member_kind, workflow_process_id)
            if process is None:
                raise ConfigError(
                    f"workflow '{self.name}' holds no process {workflow_process_id}."
                )
            self.focused_process, self.focused_step = process, None

    # -- its snapshot --------------------------------------------------------

    def facts(self) -> list[dict[str, str]]:
        """What this Workflow is, as its editor states it (#1325): label and value."""
        return [{"label": "Workflow", "value": self.name}]

    def form(self) -> list[dict[str, Any]]:
        """Its definition, then its members' Settings as they present them (#2213) -- each
        Step Group's form, composed through the containers holding it -- through the
        existing editor."""
        # Its On/Off, edited as every container's is (#2168).
        enabled = self.switch_field()
        # The command Save as CLI Command last wrote (#2174), once it has been pressed.
        command = ([fixed_field("workflow.cli_command", "CLI command", self._cli_command,
                                "Runs this execution configuration unattended, as saved.")]
                   if self._cli_command is not None else [])
        return [definition_section("Workflow", [
            fixed_field("workflow.name", "name", self.name, "The workflow's name."),
            enabled,
            *command,
            fixed_field("workflow.processors", "Processors", self.processors,
                        "How many steps execute at once, across all groups."),
            *setting_form(self.configured_config, self.config),
        ]), *self.members_settings()]

    @property
    def directing(self) -> bool:
        """Whether a direction is running: its definition is not edited meanwhile (#1325)."""
        return self._running.locked()

    def resolved_settings(self, configured: Mapping[str, Any]) -> dict[str, Any]:
        """Settings resolved as hydration resolves them, through this Workflow's paths."""
        tree = Namespace({"settings": deepcopy(dict(configured))})
        declared = (self.configured_config or {}).get("paths") or []
        resolver = getattr(self.runtime, "paths", None)
        if isinstance(resolver, PathResolver):
            # The runtime's resolver owns the run-time tokens (backlog 3109).
            resolver.resolve_tree(tree, declared)
        else:
            resolve_config_paths(tree, declared)
        return dict(to_plain_data(tree)["settings"])

    def act(self) -> Any:
        """The lock one act is taken under: an operation, and the snapshot answering it."""
        return self._acting

    # -- editing its definition (#1325) --------------------------------------

    def add_process(self, application: str, name: str,
                    after: Optional[str] = None) -> WorkflowProcess:
        """Add a process instantiating one of the Workflow's applications.

        Only the working definition changes; it is written when the Workflow is
        saved. The application is one of those this Workflow was hydrated with;
        the process is constructed as every process is (:meth:`member_from`), from
        its first entry: no configuration, no steps. It goes after the process
        ``after`` names, or at the end; the order is restated.

        Args:
            application: The application, by name.
            name: The process's name: not blank, and no other process has it.
            after: The process it follows, or None for the end.

        Returns:
            The process added.

        Raises:
            AppError: While a direction runs, for a blank or taken name, an
                ``after`` naming no process, or an application this Workflow was
                not hydrated with.
        """
        self._editing()
        if not str(name or "").strip():
            raise AppError(f"workflow '{self.name}': a new process needs a name.")
        # Constructed as every Application instance is (#2215): from its entry; held after
        # ``after`` or at the end, as every container places a member -- which refuses a
        # name it already holds (``_adopt``), before it holds the process.
        process = self.member_from(WorkflowProcess.first_entry(name, application))
        self.place(process, after)
        self._completed()
        return process

    def remove_process(self, name: str) -> None:
        """Remove one process, and the steps it holds, from the working definition.

        Nothing is written: the governed rows go when the Workflow is saved. The
        steps after it close up, keeping the Workflow-wide order.

        Args:
            name: The process, by its name -- unique in a Workflow, as
                control.workflow_update requires.

        Raises:
            AppError: While a direction runs, or when no process has that name.
        """
        self._editing()
        process = self.member(name)
        self.take(process)
        self._completed()

    def move_process(self, name: str, to: int) -> None:
        """Move one process to position ``to`` (0-based) among the processes.

        Its steps move with it as a group, in their own order. Moving it where it
        is changes nothing. Nothing is written.

        Raises:
            AppError: While a direction runs, when no process has that name, or
                ``to`` names no position.
        """
        self._editing()
        self.move(name, to)
        self._completed()

    def rename_process(self, name: str, new_name: str) -> None:
        """Rename one process, the object itself, where it stands (#3333).

        Raises:
            AppError: While a direction runs; when the Workflow holds no such process, or
                the new name is blank or another process has it.
        """
        self._editing()
        self.rename_part(self.member(name), new_name, self.processes)
        self._completed()

    def rename_part(self, part: WorkflowPart, name: str, named: Iterable[WorkflowPart]) -> None:
        """Have one of its parts take a new name, one no other of ``named`` has, and restate
        the selected path under it (#3333): the path releases the same parts as before.

        Raises:
            AppError: For a name that is not nonblank text, one another of ``named`` has,
                or one under which a held selector would no longer name the same part.
        """
        previous = part.member_name
        self.require_free_name(name, f"{self.switch_label}: {part.member_kind} '{previous}'")
        taken = next((one for one in named if one is not part and one.member_name == name), None)
        if taken is not None:
            raise AppError(f"{self.switch_label} already has a {taken.member_kind} '{name}'.")
        restated = []
        rivals = [one for one in self.parts_named(name) if one is not part]
        for held in (self._selected, self._direction_selected):
            for key, value in held.items():
                if value is None:
                    continue
                target = self._part_named(value)
                follows = target is part and value == previous
                if not follows and value != name:
                    continue
                # The strongest answer to a selector is the part it names (#2225): the
                # renamed part may neither lose its own path nor take another's.
                if target is part:
                    moved = any(one.selector_precedence <= part.selector_precedence
                                for one in rivals)
                else:
                    moved = bool(part.held_steps) and (
                        part.selector_precedence <= target.selector_precedence)
                if moved:
                    raise AppError(
                        f"{self.switch_label}: naming {part.member_kind} '{previous}' "
                        f"'{name}' would change the selected path '{value}'.")
                if follows:
                    restated.append((held, key))
        part.take_name(name)
        for held, key in restated:
            held[key] = name

    def container_keyed(self, key: str) -> PathContainer:
        """Its process or Step Group, at any depth, whose projection key is ``key``
        (#2528): the containers its steps and groups are edited in.

        Raises:
            AppError: When no process or group it holds has that key.
        """
        found = next((one for one in (*self.processes, *self.held_groups)
                      if one.key == key), None)
        if found is None:
            raise AppError(f"{self.switch_label} holds no member {key!r}.")
        return found

    def move_step_to_process(self, step: str, source: PathContainer,
                             destination: PathContainer, to: int) -> None:
        """Move one step, the object itself, from one of its processes or Step Groups to
        another (#1325, #2528).

        A step moves within its container with ``PathContainer.move_step``; across
        containers it moves here, as itself: its id, governed id, label, operation,
        settings, references and authored process_name are kept -- nothing is
        removed and added again. It goes to position ``to`` (0-based) among the
        destination's members, its container becomes the destination, and the
        Workflow-wide order is restated. Nothing is written: Save sends it under
        the destination, by its governed id.

        Args:
            step: The step, by its name (unique Workflow-wide).
            source: The process or group that holds it, as the caller resolved it.
            destination: The process or group it moves to, as the caller resolved it.
            to: Its position among the destination's members, 0 to their count.

        Raises:
            AppError: While a direction runs; when either container is not one this
                Workflow holds, they are the same container, the source holds no
                step of that name, the destination's application does not publish
                the step's operation, or ``to`` names no position.
        """
        self._editing()
        for container in (source, destination):
            if not any(one is container for one in (*self.processes, *self.held_groups)):
                raise AppError(f"workflow '{self.name}' holds no such "
                               f"{container.member_kind} '{container.member_name}'.")
        # The destination takes it in from the source (#2217): the step refuses an
        # Application that does not publish its operation, before anything moves.
        moved = source.member_of_kind(step, WorkflowStep.member_kind)
        destination.move_in(source, moved.member_name, to)
        self._completed()

    def move_part(self, part: str, container: str, to: int) -> None:
        """Move one step or Step Group, the object itself with everything it holds, to
        another process or Step Group (#3333), each named by its projection key.

        A part moves within its container with ``PathContainer.move_step`` or
        ``move_group``. It keeps its live and governed ids, its name and its settings.
        Nothing is written: Save sends it under its new container.

        Args:
            part: The key of the step or group.
            container: The key of the process or group it moves to.
            to: Its position among all the members of that container, 0 to their count.

        Raises:
            AppError: While a direction runs; when the Workflow holds no such part or
                container, the part is already in that container or does not belong with
                it, or ``to`` names no position.
        """
        self._editing()
        moved = self.part(part)
        if not isinstance(moved, (WorkflowStep, WorkflowStepGroup)):
            raise AppError(f"{self.switch_label} holds no step or group {part!r}.")
        self.container_keyed(container).move_in(moved.container, moved.member_name, to)
        self._completed()

    def require_free_name(self, name: str, what: str) -> None:
        """Refuse a name that is not nonblank text.

        Whether a name is taken is the container's to refuse where it holds the member
        (``WorkflowContainer._adopt``, #2507): Steps and Step Groups share one namespace
        in a Workflow, a selection names either (#2132).

        Raises:
            AppError: For a name that is not text, or is blank.
        """
        if not isinstance(name, str) or not name.strip():
            raise AppError(f"{what} needs a name.")

    def refuse_edit_while_directing(self) -> None:
        """Refuse an edit of the definition while a direction runs (#1325).

        Raises:
            AppError: While a direction runs.
        """
        if self.directing:
            raise AppError(f"workflow '{self.name}' cannot be edited while it runs.")

    def operation_references(self, application: str, operation: str) -> Any:
        """The setting references of one Application operation, read through its Control
        where it offers them (code.reference, #1330); None where it does not. A step asks
        with its own Application and operation names (#2219)."""
        read = getattr(self.control, "references", None)
        return read(application, operation) if callable(read) else None

    def renumber(self) -> None:
        """Restate what a structural edit leaves.

        The numbers are already taken: a container numbers the Workflow as it holds its
        members (``WorkflowContainer._contain``, #2216), so ``steps`` follows. What a
        removed step or process leaves behind is this Workflow's own focus, which is
        cleared here, and a selection the edit leaves unresolvable, which is cleared too
        (#2519). The observers are told by the edit itself, which reports its own
        change as it completes (``_completed``, #2513, #2325).
        """
        if self.focused_process is not None and not any(
                one is self.focused_process for one in self.processes):
            self.focused_process, self.focused_step = None, None
        if self.focused_step is not None and self.focused_step.id not in self.steps:
            self.focused_step = None
        # What an edit leaves a selection naming no longer resolves (#2519): it is cleared,
        # here, before the edit reports its own change once -- no report of its own.
        steps = list(self.steps.values())
        for held in (self._selected, self._direction_selected):
            try:
                self._select(steps, **held)
            except SelectorRefusal:
                held.clear()

    # -- saving its definition (#1325) ---------------------------------------

    def persisted(self, identified: bool) -> dict[str, Any]:
        """Its definition, the one Workflow configuration contract (#2210): its own On/Off
        (#2168), its config as configured -- {} expressions intact -- and each
        Application's entry as the Application states it (#2204), with governed ids for
        the saved definition, without them for an execution configuration. What
        :meth:`hydrate` constructs a Workflow from. A copy: nothing held is shared."""
        return {"enabled": self.enabled, "config": deepcopy(self.configured_config or {}),
                "processes": [process.persisted(identified) for process in self.processes]}

    def configured_definition(self) -> dict[str, Any]:
        """The complete working definition, as configured: what :meth:`save` sends --
        its definition with governed ids (None for a part added while editing). Equal
        definitions are the same working state."""
        return self.persisted(True)

    def execution_configuration(self) -> dict[str, Any]:
        """Everything that decides what a direction of it executes, and nothing else (#2174).

        Its definition without governed ids (:meth:`persisted`): its own On/Off; its
        config -- Processors and execution parameters; each Application with its On/Off
        and configuration; and each path of Step Groups (mode, On/Off) and steps
        (operation, settings, On/Off, apply_only, always_run). Without what only presents
        it -- map layout, collapsed groups, focus, the selected path. A copy;
        :meth:`from_configuration` constructs a Workflow from it.
        """
        return self.persisted(False)

    def cli_command(self) -> str:
        """The command line that reproduces its execution configuration unattended (#2174).

        Built by its hosting Application from that Application's own configuration
        (``Application.command_line``: the configured Python, its entry point, the
        installation's configuration path) for the published run operation, with this
        Workflow's name and its :meth:`execution_configuration` as one JSON argument --
        so a scheduler runs it without the Console, through the same direction, run
        records and logging as any run. It names connections only as the configuration
        does; it carries no credential, the run signing in as any unattended run of
        the installation does.

        Raises:
            ConfigError: When its runtime states no hosting application it configures,
                or that application refuses the operation or its inputs.
        """
        hosting = getattr(self.runtime, "app_name", None)
        application = next((one for one in getattr(self.runtime, "applications", None) or ()
                            if one.name == hosting), None)
        if application is None:
            raise ConfigError(
                f"workflow '{self.name}': its runtime configures no hosting application "
                f"{hosting!r} to write a command for.")
        return shlex.join(application.command_line(
            self.runtime, _RUN_OPERATION,
            {"workflow_name": self.name, "configuration": self.execution_configuration()}))

    def save_cli_command(self) -> None:
        """Save as CLI Command (#2174): write the command line for its execution
        configuration as it is now, and state it in its Settings until the next."""
        self._cli_command = self.cli_command()
        self._changed(self, None)

    def save(self) -> None:
        """Save the Workflow, then its current Map layout, every time (#3333).

        Raises:
            AppError: "Workflow and Map layout not saved" when the Workflow is not saved,
                the layout then not being attempted; "Workflow saved; Map layout not
                saved" when only the layout fails. Saving again writes both.
        """
        try:
            self._save_definition()
            # What is saved is not undone: its parts now stand for saved rows.
            self._history.clear()
        except (AppError, ConnectionError) as exc:
            raise AppError(f"Workflow and Map layout not saved: {exc}") from exc
        try:
            self._map_layout().save(_LAYOUT_SCOPE, _LAYOUT_SCOPE)
        except (AppError, ConnectionError) as exc:
            raise AppError(f"Workflow saved; Map layout not saved: {exc}") from exc
        finally:
            self._changed(self, None)

    def _save_definition(self) -> None:
        """Save the complete working definition to the governed workflow it came from.

        THE WORKFLOW SAVES ITSELF, as the Loader's Transform does: its definition
        (:meth:`configured_definition`), every process and step in order, each with
        its own settings, as configured -- {} expressions intact --
        each with the governed id it holds (None for one added while editing),
        through its own Control. The database owns how they become rows: updated,
        inserted, or deleted when not sent. The ids it answers with, in order,
        become the processes' and steps' governed ids.

        Raises:
            AppError: While a direction runs, or when the answer does not account
                for every process and step.
            ConfigError: When this Workflow holds no Control to save through.
        """
        self._editing()
        if self.control is None:
            raise ConfigError(f"workflow '{self.name}' has no control database to save to.")
        from rey_lib.db.connection import connection_owner

        control = getattr(self.runtime, "shared_control", None)
        if control is not None and control.binds("get_config_connections"):
            # Each step checks the connections it newly names, through its containers.
            self.check_connections(connection_owner(), self.runtime)
        saved = self.control.update_workflow(self.workflow_id, self.configured_definition())
        steps = len(self.held_steps)
        groups = len(self.held_groups)
        saved_groups = list(saved.get("groups") or [])
        if (len(saved["processes"]) != len(self.processes)
                or len(saved["steps"]) != steps or len(saved_groups) != groups):
            raise AppError(
                f"workflow '{self.name}': the save answered {len(saved['processes'])} "
                f"processes, {len(saved['steps'])} steps and {len(saved_groups)} groups "
                f"for {len(self.processes)}, {steps} and {groups}.")
        # Answered in saved order, depth first (#2132): each Application takes its own and
        # gives its members theirs (#2211).
        self.take_saved_ids({"processes": iter(saved["processes"]),
                             "steps": iter(saved["steps"]), "groups": iter(saved_groups)})
        self._saved = self.configured_definition()

    def take_saved_ids(self, saved: Mapping[str, Iterator[Any]]) -> None:
        """Give each of its Applications its saved id (#2211); its own is its workflow_id,
        which a save does not change."""
        for process in self.processes:
            process.take_saved_ids(saved)

    # -- its observers -------------------------------------------------------

    def observe(self, observer: Any) -> None:
        """Be told, through ``observer.changed(workflow)``, each time this Workflow changes."""
        self._observers.append(observer)

    def definition_changed(self) -> None:
        """Its working definition changed without a change of order -- a part switched On
        or Off, a group's mode edited (#2212): tell the observers."""
        self._changed(self, None)

    def _become(self, state: str) -> None:
        """Take ``state`` as its run lifecycle, and tell the observers."""
        self.run_state = state
        self._changed(self, f"Workflow state: {state}")

    def _changed(self, origin: WorkflowPart, event: Optional[str]) -> None:
        """The inherited report of a change (#2325), at the root: with no owner above it,
        it tells every display observer (backlog 1045).

        ``origin`` is the part the change is of -- itself or one of its parts -- and
        ``event`` the execution event that part stated, passed to the observer as it
        was worded; None for a change that is not one (an edit, a step starting).

        The boundary where the Workflow calls external display behaviour: an
        observer cannot decide whether the domain execution succeeds. Each
        observer's failure is converted to its AppError, reported once (rule 79),
        and the next observer is still told; the Workflow, its Steps and their
        Runs continue by their own lifecycle. Nothing else is caught here.
        """
        for observer in list(self._observers):
            try:
                observer.changed(self, event)
            except Exception as exc:  # noqa: BLE001 — canonical notification boundary
                error = exc if isinstance(exc, AppError) else AppError(
                    f"workflow '{self.name}': display observer failed")
                if error is not exc:
                    error.__cause__ = exc
                error.report(f"workflow '{self.name}' observer notification", source=__name__)

    def unsaved(self) -> bool:
        """Whether the working definition differs from the one last saved (#1325)."""
        return self.configured_definition() != self._saved

    # -- what its parts' controls take from it (#2204) ---------------------------------

    def run_action(self) -> dict[str, Any]:
        """Run: directs the selected path, or the default path where none is (#1735)."""
        return {"id": "workflow_run", "command": {"command": "direct", **self._selected}}

    def path_selections(self, name: str) -> list[dict[str, Any]]:
        """The three path selections of the part named ``name`` (#1735, #2165): they select
        and light a path for review and execute nothing. The selected one is pressed;
        pressing it again clears the selection. The path itself is the Workflow's."""
        offered = []
        for action, selector in (("workflow_run_to", "to_step"),
                                 ("workflow_run_from", "from_step"),
                                 ("workflow_run_only", "step")):
            pressed = self._selected == {selector: name}
            offered.append(
                {"id": action, "role": {"act": "select", "on": "path"}, "pressed": pressed,
                 "command": {"command": "operate", "object": self.key, "operation": "select",
                             "arguments": {} if pressed else {selector: name}}})
        return offered

    def run_boundary_of(self, part: Any) -> Optional[str]:
        """The run boundary the applicable path designates ``part`` (#2306, #2343) -- the
        running direction while it runs, else the latest of the reviewed selection and
        the executed direction: ONLY when ``step`` names it, or when ``from_step`` and
        ``to_step`` both name it; FROM when ``from_step`` names it; TO when ``to_step``
        does; else None. Each selector names its part as the path resolves it
        (:meth:`_part_named`)."""
        selected = self._direction_selected
        if "step" in selected and self._part_named(selected["step"]) is part:
            return ONLY
        is_from = "from_step" in selected and self._part_named(selected["from_step"]) is part
        is_to = "to_step" in selected and self._part_named(selected["to_step"]) is part
        if is_from and is_to:
            return ONLY
        if is_from:
            return FROM
        if is_to:
            return TO
        return None

    def save_actions(self) -> list[dict[str, Any]]:
        """Save (#1325), on every part, always (#3333)."""
        return [{"id": "save", "role": {"act": "save", "on": "definition"},
                  "command": {"command": "operate", "object": self.key,
                              "operation": "save", "arguments": {}}}]

    def members_toggle(self, group: WorkflowStepGroup) -> dict[str, Any]:
        """A group's +/- (#2131): whether its map shows its members, the map state this
        Workflow holds."""
        return {"id": "toggle_object_columns", "kind": "toggle",
                "role": {"act": "toggle", "on": "members"},
                "pressed": group not in self._collapsed,
                "command": {"command": "operate", "object": self.key,
                            "operation": "toggle_group", "arguments": {"ordinal": group.ordinal}}}

    def actions(self) -> list[dict[str, Any]]:
        """Its own controls: every part's, then Save as CLI Command (#2174)."""
        return [*super().actions(),
                {"id": "save_cli_command", "role": {"act": "save", "on": "cli_command"},
                 "command": {"command": "operate", "object": self.key,
                             "operation": "save_cli_command", "arguments": {}}}]

    def relationships(self) -> list[dict[str, Any]]:
        """The held hierarchy, and the execution dependencies between its steps (#2202).

        ``contains`` as each container states its members; ``precedes`` from step to
        step as the containers and their modes compose them -- a line enters the
        participating steps of a Parallel group, branching, and leaves from all of them,
        converging; a Sequential container's lines follow its participating steps in
        order. This describes execution; it does not run it.
        """
        # The execution dependencies between steps, as the containers and their modes
        # compose them (#2201, #2202): over every step, and over the path Run releases --
        # its included steps only, so a step that is Off is never on it. A line is a pair
        # of steps, None before the first; the path may join steps the whole does not.
        entries, _exits, links = self.execution_links(set(self.steps.values()))
        lit_entries, _lit_exits, lit_links = self.execution_links(self._lit_path())
        lit = dict.fromkeys([*((None, entered) for entered in lit_entries), *lit_links])
        lines = dict.fromkeys([*((None, entered) for entered in entries), *links, *lit])
        return [
            # The hierarchy, as each container states its own members (#2199).
            *({"source": source, "target": target, "kind": "contains", "on_path": False}
              for source, target in dict.fromkeys(self.containment())),
            *({"source": self.key if before is None else before.key, "target": after.key,
               "kind": "precedes", "on_path": (before, after) in lit,
               # A line states the execution state of the part it leaves (#3038): the
               # Workflow for the first, else the step before.
               **({"state": self._line_state(before)} if (before, after) in lit else {})}
              for before, after in lines)]

    def _line_state(self, before: Optional[WorkflowStep]) -> str:
        """The state a line leaving ``before`` -- None for this Workflow -- states (#3038):
        the state it holds, read once so a change under way cannot split it."""
        held = self.run_state if before is None else before.state
        return _LINE_STATES.get(held, held)

    def explain(self, node_id: str) -> dict[str, Any] | None:
        """The selection an explain gesture on its map names (#1925, #2142): the object of
        this Workflow drawn as ``node_id`` -- the Workflow itself, an Application path, a
        Step Group or a step, by the key its projection gives it -- as itself, from what
        it holds. None when it holds no such object.
        """
        with self._acting:
            part = self.part(str(node_id or ""))
            if part is None:
                return None
            # The part names itself (#2204); the Workflow says whose part it is.
            return {"identity": {"member": str(node_id), "workflow": self.name,
                                 **part.explained()}}

    def on_path(self, part: Any) -> bool:
        """Whether ``part`` is on the path Run releases (#1735, #2165, #2220): it holds a
        step of the lit path. A part asks."""
        lit = self._lit_path()
        return any(one in lit for one in part.held_steps)

    def shows_members(self, group: WorkflowStepGroup) -> bool:
        """Whether its map shows ``group``'s members (#2131): the map state it holds."""
        return group not in self._collapsed

    @property
    def steps(self) -> dict[str, WorkflowStep]:
        """Every step it holds, by id, in path order -- the declared workflow-wide order.
        A view of what its Applications hold, never a second collection kept in step."""
        return {step.id: step for step in self.held_steps}

    def step_named(self, name: str) -> WorkflowStep:
        """Its step of that name, as a capability names it (#1325, #2222).

        Raises:
            AppError: When it holds no step of that name.
        """
        step = self.steps.get(name)
        if step is None:
            raise AppError(f"workflow '{self.name}' holds no step '{name}'.")
        return step

    # -- the container contract (#2199): it holds its Applications ------------------

    @property
    def contained(self) -> tuple[WorkflowProcess, ...]:
        """Its Applications, in order."""
        return self.processes

    def _hold(self, members: tuple[Any, ...]) -> None:
        """Store exactly ``members`` as its Applications, in that order."""
        self.processes = members

    @property
    def switch_label(self) -> str:
        """How a refusal names it."""
        return f"workflow '{self.name}'"

    @property
    def key(self) -> str:
        """Its projection key: ``workflow``."""
        return "workflow"

    @property
    def workflow(self) -> "Workflow":
        """Itself: the Workflow its parts belong to, as their containers answer (#2221)."""
        return self

    @property
    def blocked(self) -> bool:
        """Whether its container blocks it: held by no container, never."""
        return False

    #: What it is: the top of its containers, which its parts find as their Workflow.
    member_kind = "workflow"
    #: What it answers to an operate command (#1325, #1735, #2131, #2168, #2174).
    operations = ("undo", "set_enabled", "add_process", "remove_process", "move_process",
                  "move_part", "rename_process", "save",
                  "select", "toggle_group", "save_cli_command")

    def answers_to(self, identifier: str) -> bool:
        """Whether a selector naming ``identifier`` names it (#2165, #2225): its own name
        selects the whole of it, whatever it holds."""
        return identifier == self.name

    @property
    def undo_depth(self) -> int:
        """How many edits since the last Save can be undone (#3333)."""
        return len(self._history)

    @contextmanager
    def recording(self) -> Iterator[None]:
        """Keep the arrangement as it stood before a command that changes it (#3333).

        A command that is refused, changes no arrangement, or itself takes from the
        history adds nothing to it.
        """
        before = self._arrangement()
        depth = len(self._history)
        yield
        if len(self._history) == depth and self._arrangement()[:2] != before[:2]:
            self._history.append(before)

    def _arrangement(self) -> tuple[Any, ...]:
        """What every container holds, each part's name and On/Off, and the selection."""
        holders = (self, *self.processes, *self.held_groups)
        parts = (*self.processes, *self.held_groups, *self.held_steps)
        return (
            (self.enabled, tuple((one, tuple(one.contained)) for one in holders)),
            tuple((one, one.member_name, one.enabled, getattr(one, "mode", None))
                  for one in parts),
            dict(self._selected),
            dict(self._direction_selected),
        )

    def undo(self) -> None:
        """Reverse the latest edit, putting the same objects back where they were (#3333).

        Raises:
            AppError: While a direction runs, or when there is nothing to undo.
        """
        self._editing()
        if not self._history:
            raise AppError("There is nothing to undo.")
        (enabled, holders), parts, selected, direction = self._history.pop()
        self.enabled = enabled
        for part, name, switched, mode in parts:
            part.take_name(name)
            part.enabled = switched
            if mode is not None:
                part.mode = mode
        for holder in (self, *self.processes, *self.held_groups):
            for member in holder.contained:
                member.released()
            holder._hold(())
        for holder, members in holders:
            holder._contain(members)
        self._selected, self._direction_selected = dict(selected), dict(direction)
        self._completed()

    def _editing(self) -> "Workflow":
        """Itself, while it may be edited."""
        self.refuse_edit_while_directing()
        return self

    def _path_steps(self) -> tuple[WorkflowStep, ...]:
        """THE PATH (#1735, #2165, #2220, #2519): the steps the applicable selectors name in
        the Workflow as it is -- none, when what they select holds no step -- else the
        default path: every step, as Run with no selection directs it. One resolution
        (:meth:`_select`) for both, whenever it is asked: while a direction runs the
        Workflow cannot be edited, so what it admits stays what it was directed with. The
        one path membership: a direction admits what it holds (:meth:`admits`), and the
        map lights what of it each step includes (:meth:`_lit_path`)."""
        return self._select(list(self.steps.values()), **self._direction_selected)

    def _lit_path(self) -> set[WorkflowStep]:
        """The path's steps that take part in execution, each by its own inclusion
        (#2165, #2220): what a direction releases and the map lights; a step that is Off
        is held back and records NOT RUN."""
        return {one for one in self._path_steps() if one.enabled}

    def projection(self, ctx: Any) -> dict[str, Any]:
        """What this Workflow shows: one snapshot of the hydrated graph.

        The hierarchy as it is held (#965): Workflow -> WorkflowProcess (one
        configured Application) -> WorkflowStep. Read from the objects already
        built -- nothing is re-read, re-resolved or rehydrated -- and built from
        copies, so the snapshot is never a path into its state.

        Args:
            ctx: The runtime context. Unused: nothing is read.
        """
        with self._acting:
            # No presentation (#1215): the governed subject's, resolved by
            # Projection.for_subject in the host.
            return {
                # What every part shows: its subject reference (#2152), its On / Off /
                # Partial (#2200), whether it takes part in execution (#2165), its place on
                # the path Run releases (#1735, #2165) and its editor (#1325).
                **super().projection(),
                "name": self.name,
                # How many edits can be undone (#3333).
                "undo_depth": self.undo_depth,
                # Each object's reference and its own selected state, for the notice.
                "selection": [{"reference": one.subject_reference(), "selected": one.selected,
                               "key": one.key, "container": one.container_key,
                               "name": one.member_name,
                               "order": None if one.container is None
                               else one.container.position_of(one)}
                              for one in (self, *self.processes, *self.held_groups,
                                          *self.held_steps)],
                # Its map's title (#1720): its own name and the type of map it is, presented
                # by the shared MapPanel as every map's title is.
                "title": {"name": self.name, "map_type": "Workflow Map"},
                **({"layout": self.map_layout_projection()} if self._layout is not None else {}),
                # Its live settings, as configured ({} intact) and as resolved (#1325),
                # read from the object as every other field here is.
                "config": self.configured_and_resolved(),
                # What its editor draws, stated whole by the object (#1325).
                "facts": self.facts(),
                "fields": self.fields(),
                # Every part's own controls, by key, as each declares them (#2204).
                "actions": self.declared_actions(),
                "relationships": self.relationships(),
                # Each group and each Application as it projects itself (#2204), the
                # groups as its Applications compose them (#2218).
                "groups": self.projected_groups(),
                "state": self.run_state,
                # The part this Workflow is opened at (backlog 1126), None when whole.
                "focus": None if self.focused_process is None else {
                    "process": self.focused_process.ordinal,
                    "step": None if self.focused_step is None else self.focused_step.id,
                },
                "processes": [process.projection() for process in self.processes],
            }

    def definition(self) -> dict[str, Any]:
        """What this Workflow is, and where its execution stands (#1199 S3).

        Its domain read, independent of how it is presented, in the structure it has
        always published (#2229): identity, whether it is enabled, its state, each Step
        Group's domain read, and each process's own domain read with its steps -- each
        part stating its own, its containers composing them. No presentation (forms,
        controls, map state, display relationships, focus) and nothing it was
        configured with (settings, contracts, config). Read from the objects already
        built, under one act, as copies -- nothing is re-read.
        """
        with self._acting:
            return {
                "workflow_id": self.workflow_id,
                "name": self.name,
                "enabled": self.enabled,
                "state": self.run_state,
                # Each Step Group's domain read, as its Applications compose them (#2229).
                "groups": self.group_reads(),
                # Each Application's own domain read, its steps' within it (#2204).
                "processes": [process.domain_read() for process in self.processes],
            }

    def step_settings(self) -> list[dict[str, Any]]:
        """Each step's configured settings, in path order, as each states its own and its
        containers compose them (#2229): under one act, as copies."""
        with self._acting:
            return super().step_settings()

    def direct(
        self,
        step: Optional[str] = None,
        from_step: Optional[str] = None,
        to_step: Optional[str] = None,
        *,
        apply: bool = True,
        metadata: Optional[dict[str, Any]] = None,
    ) -> Optional[str]:
        """Direct the eligible steps: all, one, or an inclusive range of them.

        The Workflow selects the path and holds the run; it executes none. Each
        container directs its admitted members as its mode coordinates them, and
        each step decides its own release (#2203). A released WorkflowStep runs itself through its
        own Run, a child of the Application Run (``run_id``) that writes through
        the Workflow's log. The Workflow hands each step this direction's
        ``apply``, ``data`` and ``metadata``, created fresh for every direction.
        Every step executes in this Workflow's ``runtime``.

        Parameters
        ----------
        apply : bool
            False requests dry-run, permitted only when config.execution.dry_run
            is True: a step with ``apply_only`` is not released (NOT RUN).
        step : str | None
            Run exactly the one step matching this identifier, or every step of
            the process it names.
        from_step, to_step : str | None
            Run the inclusive ordered range between them. A process name starts
            at its first step, or ends at its last.
        metadata : dict | None
            Seeded into this direction's ``metadata``, which its Step Runs share.

        Identifiers resolve against each step's ``id``, ``label`` or
        ``process_name``; no match or more than one fails closed.

        Returns
        -------
        str | None
            The direction's outcome, which is the Workflow's own state once the steps
            it admitted have settled (#2500): ``FAILED`` when a released step failed;
            ``SUCCEEDED`` when one succeeded; ``SKIPPED`` when every one was skipped;
            ``NOT RUN`` when none was released (every admitted step held back, or none
            admitted, as in a Workflow holding no step). A selected step that is held
            back is not executed and so is not a success. None for an Off Workflow
            holding no step that is On, which is recorded as refused and releases
            nothing (#2168).

        Raises
        ------
        AppError
            When the Workflow is already running, on an invalid or unresolvable
            selection, or for a step whose settings do not satisfy its contract
            (recorded as run evidence first).
        """
        if not isinstance(apply, bool):
            raise AppError(f"workflow '{self.name}': apply must be a boolean.")
        if not apply and ((self.config or {}).get("execution") or {}).get("dry_run") is not True:
            raise AppError(f"workflow '{self.name}' does not declare dry-run support.")
        if not self._running.acquire(blocking=False):
            raise AppError(f"workflow '{self.name}' is already running.")
        outcome: Optional[str] = FAILED
        try:
            outcome = self._direct(self.runtime, apply=apply, step=step,
                                   from_step=from_step, to_step=to_step,
                                   metadata=metadata)
            return outcome
        finally:
            try:
                # The direction's outcome is this Workflow's state until the next
                # one; a direction that raised failed. A refused one ran nothing.
                self._become(IDLE if outcome is None else outcome)
            finally:
                self._running.release()

    def _direct(
        self,
        ctx: Any,
        *,
        apply: bool,
        step: Optional[str],
        from_step: Optional[str],
        to_step: Optional[str],
        metadata: Optional[dict[str, Any]],
    ) -> Optional[str]:
        """The release itself (see :meth:`direct`): it becomes RUNNING once the selection
        is resolved and installed, so what it tells its observers first already states
        the requested path. A refused direction announces no RUNNING: it runs nothing and
        the Workflow stays IDLE."""
        name = self.name
        # Off, with no step switched On since (#2168): a governed outcome, reported as a
        # refused run. An Off Workflow holding a step that is On directs it.
        if self.enabled is False and not self.included:
            return self._refused(ctx, apply=apply)

        # Fails closed, changing nothing, before the selection it resolves is held (#2519): a
        # direction refused for its selection, or as a run, leaves the applicable path as it
        # was.
        self._select(list(self.steps.values()), step=step, from_step=from_step,
                     to_step=to_step)
        # The executed direction is the applicable path from here on (#2343).
        self._direction_selected = {key: value for key, value in
                                    (("step", step), ("from_step", from_step),
                                     ("to_step", to_step)) if value is not None}
        self._become(RUNNING)
        self.reset()
        self._changed(self, None)

        # This direction's execution values, handed to each step it releases or
        # holds back: what one step writes in ``data`` or ``metadata``, a later
        # step of the same direction reads. Fresh for every direction.
        run_log = self.log
        data: dict[str, Any] = {}
        shared_metadata: dict[str, Any] = dict(metadata or {})

        try:
            ctx.workflow_name = name
        except (AttributeError, TypeError):
            # A bare object() ctx cannot accept dynamic attributes.
            pass
        # Workflow semantic base -> level 4 (SGC_Rey_Log_Nest_Level_Hierarchy_Correction).
        run_log.set_nest_level("workflow")
        log_run_start(run_log, workflow=name, apply=apply)
        # Bound so file_utils records file operations through it. One scope, one
        # clear_run(): whatever leaves this direction, the binding is undone (#1045).
        bind_run(run_log)
        try:
            record_config_file_references(ctx, run_log)
            run_log.enter_phase("steps")

            # THE COMPOSITE OVER ONE BOUNDED EXECUTOR (#2132, #2203): the Workflow directs
            # itself as a container; each container directs its admitted members as its
            # mode coordinates them, holding no worker while it waits; each step decides
            # and performs its own release on one of the Processors workers, from the
            # direction it is given.
            # TERMINATION (#2322): once every worker has finished -- leaving the executor
            # waits for them -- whatever of the direction is still PENDING settles itself
            # NOT_RUN, however execution ended, before any outcome is recorded or announced.
            try:
                with ThreadPoolExecutor(max_workers=self.processors,
                                        thread_name_prefix=f"workflow-{name}") as pool:
                    self._first_failure = None
                    direction = Direction(self, ctx, apply=apply, data=data,
                                          metadata=shared_metadata, pool=pool)
                    self.perform(direction).result()
            finally:
                self.settle_pending()

            # One completion, after the whole declared order has been walked. The outcome
            # is this Workflow's own state, derived from the members the direction
            # admitted once each has settled (#2500); its record is that state's word.
            run_log.set_nest_level("workflow")
            outcome = self.state
            if outcome == FAILED:
                log_run_complete(run_log, "failed", **self._first_failure)
            else:
                log_run_complete(run_log, "success" if outcome == SUCCEEDED else outcome.lower())
            run_log.enter_phase("close")
            return outcome
        finally:
            clear_run()

    # -- selection ------------------------------------------------------------

    def select(
        self,
        step: Optional[str] = None,
        from_step: Optional[str] = None,
        to_step: Optional[str] = None,
    ) -> None:
        """Select a run path for review (#1735), executing nothing; no selector clears it.

        The selection resolves exactly as :meth:`direct` resolves it (``_select``, fail
        closed) and is held: its steps are the route the relationships light and the
        steps the projection states ``on_path``, each line in its step's own state
        (#2344), and its selectors are what Run directs. Cleared, the default path -- the whole
        Workflow, through what is On -- is lit, and Run directs it.

        Raises
        ------
        AppError
            While a direction is running, or on an invalid or unresolvable selection.
        """
        if self.directing:
            raise AppError(f"workflow '{self.name}' is running: no path is selected meanwhile.")
        self._select(list(self.steps.values()), step=step, from_step=from_step,
                     to_step=to_step)
        # The reviewed selection, and with it the applicable path (#2343): no selector
        # clears both.
        self._selected = {key: value for key, value in
                          (("step", step), ("from_step", from_step), ("to_step", to_step))
                          if value is not None}
        self._direction_selected = dict(self._selected)
        self._changed(self, None)

    def _select(
        self,
        steps: list[WorkflowStep],
        *,
        step: Optional[str] = None,
        from_step: Optional[str] = None,
        to_step: Optional[str] = None,
    ) -> tuple[WorkflowStep, ...]:
        """Resolve the steps to execute, in the order of ``steps`` (fail closed, #2519).

        ``step`` selects one step; ``from_step`` runs to the end; ``to_step`` runs
        from the start; both is the inclusive ordered range. ``step`` cannot
        combine with a range, and a reversed range fails closed. With no
        selector, every step runs. An identifier naming one of this Workflow's
        processes selects by membership with ``step`` -- exactly the steps that
        process holds, in release order, never a step of another process between
        them -- and is a range endpoint with ``from_step`` (its first step) and
        ``to_step`` (its last), where the range is positional (backlog 1044).

        This Workflow's own name selects the whole Workflow, as any of the three
        (#2165). A range endpoint inside a Parallel group (#2132, #2165) has no order
        among its siblings: the range runs to or from it and leaves out every member
        that runs concurrently with it, at each Parallel level that holds it.
        """
        name = self.name
        if step is not None and (from_step is not None or to_step is not None):
            raise SelectorRefusal(
                f"workflow '{name}': 'step' cannot be combined with 'from_step'/'to_step'."
            )
        if step is None and from_step is None and to_step is None:
            return tuple(steps)

        if step is not None:
            held = set(self._part_named(step).held_steps)
            return tuple(one for one in steps if one in held)

        # A range follows the execution dependencies the containers and their modes
        # state (#2202), never row order: to a part, it and what precedes it; from a part,
        # it and what follows it. A Parallel sibling neither precedes nor follows.
        _entries, _exits, links = self.execution_links(set(steps))
        chosen = set(steps)
        for anchor, key, value in ((from_step, 0, 1), (to_step, 1, 0)):
            if anchor is None:
                continue
            onward: dict[WorkflowStep, set[WorkflowStep]] = {}
            for link in links:
                onward.setdefault(link[key], set()).add(link[value])
            found = set(self._part_named(anchor).held_steps)
            frontier = list(found)
            while frontier:
                for one in onward.get(frontier.pop(), ()):
                    if one not in found:
                        found.add(one)
                        frontier.append(one)
            chosen &= found
        if not chosen:
            raise SelectorRefusal(
                f"workflow '{name}': from_step '{from_step}' does not lead to to_step "
                f"'{to_step}' (empty range)."
            )
        return tuple(one for one in steps if one in chosen)

    def _part_named(self, identifier: str) -> Any:
        """The part a selector names (#2165, #2225): every part answers whether the
        identifier names it (``parts_named``) and states how strongly
        (``selector_precedence``) -- the Workflow by its own name, then an Application,
        then a Step Group by name, then a step by id, label or authored name. The
        strongest answer is the part; two equally strong answers are ambiguous. Fails
        closed; no fuzzy matching.

        Raises:
            AppError: When it names no part, or more than one equally strongly.
        """
        found = self.parts_named(identifier)
        if not found:
            raise SelectorRefusal(
                f"workflow '{self.name}': no step matches identifier '{identifier}'."
            )
        strongest = min(one.selector_precedence for one in found)
        named = [one for one in found if one.selector_precedence == strongest]
        if len(named) > 1:
            raise SelectorRefusal(
                f"workflow '{self.name}': step identifier '{identifier}' is ambiguous "
                f"(matches {len(named)} steps)."
            )
        return named[0]

    # -- run-level evidence ---------------------------------------------------

    def _refused(self, ctx: Any, *, apply: bool) -> None:
        """Record a disabled workflow as a refused run, through the Workflow's log.

        A RUN_START and a terminal RUN_COMPLETE; no step is released. The run log is finalized by the app's common shutdown.
        """
        name = self.name
        message = (
            f"workflow '{name}' is Off and holds no step that is On; it was not "
            f"executed. Switch it, or one of its steps, On to run it."
        )
        try:
            ctx.workflow_name = name
        except (AttributeError, TypeError):
            pass
        run_log = self.log
        run_log.set_nest_level("workflow")
        log_run_start(run_log, workflow=name, apply=apply)
        bind_run(run_log)
        try:
            _logger.warning("%s", message)
            log_run_complete(run_log, "refused", message=message)
        finally:
            clear_run()

    def admits(self, member: Any) -> bool:
        """Whether ``member`` holds a step of the path (#2203, #2220): the one path
        membership the map lights from (:meth:`_path_steps`); each admitted step then
        decides its own release."""
        path = self._path_steps()
        return any(one in path for one in member.held_steps)

    def record_failure(self, evidence: Mapping[str, Any]) -> None:
        """A released step's Run failed, as the step states it (WorkflowStep.failure_evidence,
        #2226): kept as the run's failure when it is the first, what RUN_COMPLETE reports.
        Parallel steps settle at once, so under a lock."""
        with self._failure_guard:
            if self._first_failure is None:
                self._first_failure = dict(evidence)

    def record_refusal(self, evidence: Mapping[str, Any]) -> None:
        """Record a released step's contract refusal, as the step states it
        (WorkflowStep.refusal_evidence, #2226), as this direction's failure.

        The evidence is the originating error's own, through the canonical evidence
        path; nothing here relabels or recreates it. The caller re-raises that same
        error. Not reported here: it propagates, and the AppError boundary reports it
        once.
        """
        # Run-level evidence: written at the workflow's level, which the Workflow resets.
        run_log = self.log
        run_log.set_nest_level("workflow")
        failure_id = log_step_failure(run_log, **evidence)
        log_run_complete(run_log,
            "failed",
            message=evidence["message"],
            failure_record_id=failure_id,
            failed_step_id=evidence["failed_step_id"],
            failed_step_name=evidence["failed_step_name"],
            failure_message=evidence["message"],
        )


class Direction:
    """The execution context of one direction of a Workflow (#2203): what its parts are
    directed with, and nothing they decide. Each step is given it and releases itself
    from it: its Workflow, the runtime, apply, the data and metadata the direction's
    steps share, and the one bounded executor its steps run on. Which steps are directed,
    whether a step is released and how the run's failure is recorded are the Workflow's
    and the step's own."""

    def __init__(self, workflow: "Workflow", ctx: Any, *, apply: bool, data: dict[str, Any],
                 metadata: dict[str, Any], pool: Any) -> None:
        self.workflow = workflow
        self.ctx = ctx
        self.apply = apply
        self.data = data
        self.metadata = metadata
        self._pool = pool

    @property
    def log(self) -> Any:
        """The Workflow's log, which every step's Run writes through."""
        return self.workflow.log

    def submit(self, release: Callable[..., bool], *arguments: Any) -> Future:
        """Run ``release`` on one of the Workflow's Processors workers."""
        return self._pool.submit(release, *arguments)


