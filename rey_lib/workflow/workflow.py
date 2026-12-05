"""Workflow -- the orchestrator of a fully hydrated workflow graph.

The root of the workflow object model (backlog 950). A Workflow holds its
governed workflow-level configuration, its
WorkflowProcess children, each grouping its WorkflowStep children, and the
Control it creates child Runs through. The workflow hydrator creates that whole
graph in one pass; by the time ``direct`` is called every object is fully hydrated,
and nothing here hydrates, merges, propagates or reconstructs configuration.

``direct(step, from_step, to_step)`` directs the steps (backlog 964). There is
no Workflow Run: each Step Run is a child of the Application Run that created
this Workflow (``run_id``) and writes through the Workflow's log. For each
hydrated step, in workflow-wide ordinal order, the Workflow decides whether it
is released (selection, dry run, earlier failure, ``always_run``) and sets its
indent level, and hands the step this direction's execution values -- its
``apply``, and the working ``data`` and ``metadata`` its steps share. A released
step runs itself: it checks its own contract, creates its own Step Run and
executes through it. A step a terminal run-time rule holds back creates its own
Step Run, finished NOT RUN. ``step_sequence`` is the step's ordinal. Running a
step changes the step's own state; it stays in the graph, so the Workflow is
reusable and a later ``direct`` releases its steps again. The Workflow is RUNNING
while ``direct`` executes, and refuses a second ``direct`` until it returns. It tells
its observers each time it or one of its steps changes. ``direct`` returns the
direction's outcome.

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
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from rey_lib.config.applications import Application
from rey_lib.config.config_namespace import Namespace
from rey_lib.config.config_paths import resolve_config_paths
from rey_lib.config.config_utils import record_config_file_references
from rey_lib.config.inventory import to_plain_data
from rey_lib.config.bootstrap import open_shared_control
from rey_lib.errors.error_utils import AppError, ConfigError, build_safe_error_payload
from rey_lib.logs import (
    AppLogger,
    bind_run,
    clear_run,
    log_run_complete,
    log_run_start,
    log_step_failure,
)
from rey_lib.presentation.map_layout import MapLayout, MapLayoutScope
from rey_lib.run.run import FAILED, NOT_RUN, SKIPPED, SUCCEEDED
from rey_lib.workflow.workflow_process import (
    WorkflowContainer, WorkflowProcess, WorkflowStepGroup, in_order, position_at,
)
from rey_lib.workflow.workflow_step import (
    RUNNING, SWITCH_ON, SWITCH_PARTIAL, WorkflowStep, definition_section, fixed_field,
    form_fields, setting_form,
)

__all__ = ["Workflow", "WorkflowStepGroup"]

_logger = AppLogger(__name__)


#: A Workflow's state before its first ``direct``, and after a refused one.
IDLE = "IDLE"

#: Steps executing at once where a Workflow states no Processors setting (#1989).
DEFAULT_PROCESSORS = 4
#: The one arrangement of a Workflow's map (#1542): its reading, unfocused -- the
#: ("workflow", {"workflow_id"}, {}) layouts it has always saved.
_LAYOUT_SCOPE = MapLayoutScope.of("workflow", {})

#: The operation of the hosting application that directs a Workflow unattended (#2174):
#: its published ``run`` command, which takes the Workflow's name and its execution
#: configuration.
_RUN_OPERATION = "run"

#: A step's states that are the outcome of its Run: what it completed as.
_STEP_OUTCOMES = frozenset({SUCCEEDED, FAILED, SKIPPED, NOT_RUN})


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
        The Control the child Runs are created through (``Run.start``).
    processes : tuple[WorkflowProcess, ...]
        The configured Application instances, derived from the held groups.
    groups : tuple[WorkflowStepGroup, ...]
        The ordered groups, each holding its existing Application instances.
    steps : dict[str, WorkflowStep]
        The steps of every process, keyed by ``WorkflowStep.id``, in
        workflow-wide ordinal order.
    state : str
        ``RUNNING`` while ``direct`` executes; then the direction's outcome,
        ``SUCCEEDED`` or ``FAILED``, until the next one. ``IDLE`` before the first
        direction and after a refused one.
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
        approved: Optional[Mapping[str, Mapping[str, Callable[..., Any]]]] = None,
        applications: Optional[Iterable[Application]] = None,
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
        approved : Mapping[str, Mapping[str, Callable]] | None
            Each application's approved implementation catalog, by application
            name, as hydration was given it: what a step added while editing is
            bound through (#1325). None where none was given.
        applications : Iterable[Application] | None
            The applications hydration was given: what a process added while
            editing instantiates (#1325). None where none was given.

        Raises
        ------
        AppError
            When the governed id or the name is missing, a process already
            belongs to another workflow, or two steps share a workflow-wide
            ordinal.
        """
        governed = _governed_id(workflow_id)
        if governed is None:
            raise AppError(
                f"a workflow is missing its governed id (control.workflow id); "
                f"given {workflow_id!r}."
            )
        self.workflow_id = governed
        if not name:
            raise AppError("a workflow is missing required 'name'.")
        self.name = name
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
        # The approved implementation catalogs a step added while editing is bound
        # through (#1325), by application name.
        self._approved: dict[str, Mapping[str, Callable[..., Any]]] = dict(approved or {})
        # The applications a process added while editing instantiates (#1325), by name.
        self._applications: dict[str, Application] = {
            one.name: one for one in (applications or ())}
        for process in processes:
            if process.workflow is not None:
                raise AppError(
                    f"workflow '{name}': process '{process.name}' already belongs to "
                    f"workflow '{process.workflow.name}'."
                )
        # Its Application instances, in order, held as its own (#2199); each owns its
        # path of steps and groups.
        self.processes: tuple[WorkflowProcess, ...] = ()
        self._contain(processes)
        steps = [step for process in self.processes for step in process.steps]
        seen: dict[int, str] = {}
        for step in steps:
            if step.ordinal in seen:
                raise AppError(
                    f"workflow '{name}': steps '{seen[step.ordinal]}' and '{step.id}' "
                    f"share ordinal {step.ordinal}."
                )
            seen[step.ordinal] = step.id
        # The declared workflow-wide order: control.workflow_step.ordinal.
        self.steps: dict[str, WorkflowStep] = {
            one.id: one for one in sorted(steps, key=lambda one: one.ordinal)
        }
        self.state = IDLE
        #: The step this Workflow last released, None before it has released one.
        #: The held process, and step, this Workflow is opened at (backlog 1126):
        #: owner state naming one of its own parts, None where it is opened whole.
        self.focused_process: Optional[WorkflowProcess] = None
        self.focused_step: Optional[WorkflowStep] = None
        # This direction's route and the Steps that have reported a transition.
        # Outcomes stay on the Steps; no previous direction is inferred from them.
        self._direction_steps: tuple[WorkflowStep, ...] = ()
        self._observed_steps: set[WorkflowStep] = set()
        # The run path selected for review (#1735), as its selectors: what Run directs;
        # empty -- the whole Workflow -- until a path is selected.
        self._selected: dict[str, str] = {}
        # Told when this Workflow or one of its steps changes.
        self._observers: list[Any] = []
        for one in self.steps.values():
            one.observe(self)
            # A step's edited settings resolve through this Workflow's paths (#1325).
            one.bind_resolution(self._resolved_settings)
        # One direction at a time: held for the whole of ``direct``.
        self._running = threading.Lock()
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

    def subject_reference(self) -> dict[str, Any]:
        """This Workflow as a subject (#1955, #2152), stated by the Workflow itself: its
        governed id -- the reference workflow_app has always published for it."""
        return {"kind": "workflow", "workflow_id": self.workflow_id}

    @property
    def groups(self) -> tuple[WorkflowStepGroup, ...]:
        """Every Step Group of its Application paths, nested ones included, in order.

        Each group is owned by the Application path, or the group, that holds it
        (#2132); this is a reading of them, not a second membership.
        """
        return self.held_groups

    def toggle_group(self, ordinal: Any) -> None:
        """Show or hide a Step Group's members on its map, the group's +/- (#2131).

        Presentation state the Workflow holds, as it holds its map layout; nothing is
        saved and no execution changes.

        Raises:
            AppError: When no group has that ordinal.
        """
        group = next((one for one in self.groups if str(one.ordinal) == str(ordinal)), None)
        if group is None:
            raise AppError(f"workflow '{self.name}' holds no step group {ordinal!r}.")
        self._collapsed ^= {group}
        self._changed()

    def group(self, name: str) -> WorkflowStepGroup:
        """The held group of this name, without constructing another object."""
        found = next((one for one in self.groups if one.name == name), None)
        if found is None:
            raise AppError(f"workflow '{self.name}' holds no step group '{name}'.")
        return found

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
        self._changed()

    def save_map_layout(self, scope: Any) -> None:
        """Save the held geometry of the arrangement ``scope`` names."""
        self._map_layout().save(MapLayoutScope.given(scope), _LAYOUT_SCOPE)
        self._changed()

    def load_map_layout(self, scope: Any) -> None:
        """Hold the saved arrangement ``scope`` names again; nothing is written."""
        self._map_layout().load(MapLayoutScope.given(scope), _LAYOUT_SCOPE)
        self._changed()

    def map_layout_projection(self) -> dict[str, Any]:
        """Its map's geometry and the exact commands its MapLayout permits."""
        return self._map_layout().projection(_LAYOUT_SCOPE)

    @classmethod
    def hydrate(
        cls,
        rows: Sequence[Mapping[str, Any]],
        *,
        applications: Iterable[Application],
        approved: Mapping[str, Mapping[str, Callable[..., Any]]],
        control: Any,
        runtime: Any = None,
        log: Any = None,
        run_id: Optional[int] = None,
    ) -> "Workflow":
        """The workflow its governed rows state, fully hydrated (backlog 963).

        ``rows`` are this workflow's rows of control.workflow_flat_vw, one per
        step. Their configuration is resolved once, through the context build's
        own resolution (``config_paths.resolve_config_paths``) against the
        workflow's declared ``paths``; run-time placeholders survive as they do
        there. Each process is then hydrated with its Application and that
        Application's approved implementation catalog. Nothing is executed or
        released, and no Run is created.

        Raises:
            AppError: When the rows are empty, a process names an Application
                that is not present, or any object of the graph is refused.
        """
        if not rows:
            raise AppError("a workflow was hydrated from no rows.")
        first = rows[0]
        name = str(first.get("workflow_name") or "")
        # One workflow's rows: its governed identity is theirs, and theirs alone.
        ids = {str(row.get("workflow_id")) for row in rows}
        if len(ids) != 1:
            raise AppError(
                f"workflow '{name}' was hydrated from rows of more than one workflow: "
                f"{', '.join(sorted(ids))}."
            )
        # Its own On/Off is a container's (#2168): an Off Workflow is hydrated like any
        # other, and a step switched On after it still executes.
        config = first.get("workflow_config")
        # THE CONFIGURED VALUES, taken before resolution substitutes in place: each
        # object holds them live beside the resolved ones the run uses (#1325).
        configured = deepcopy(config)
        configured_rows = [
            {"configured_process_config": deepcopy(row.get("process_config")),
             "configured_step_settings": deepcopy(row.get("step_settings"))}
            for row in rows
        ]
        tree = Namespace({
            "config": config,
            "rows": [
                {"process_config": row.get("process_config"),
                 "step_settings": row.get("step_settings")}
                for row in rows
            ],
        })
        resolve_config_paths(tree, (config or {}).get("paths") or [])
        resolved = to_plain_data(tree)
        rows = [
            {**row, **resolved_row, **configured_row}
            for row, resolved_row, configured_row in zip(rows, resolved["rows"], configured_rows)
        ]

        grouped: dict[Any, list[Mapping[str, Any]]] = {}
        for row in rows:
            if row.get("workflow_process_id") is not None:
                grouped.setdefault(row["workflow_process_id"], []).append(row)
        by_name = {application.name: application for application in applications}
        processes = []
        for process_rows in grouped.values():
            application_name = str(process_rows[0].get("application_name") or "")
            application = by_name.get(application_name)
            if application is None:
                raise AppError(
                    f"workflow '{name}': process '{process_rows[0].get('process_name')}' "
                    f"instantiates application '{application_name}', which is not present."
                )
            processes.append(WorkflowProcess.hydrate(
                process_rows, application=application,
                approved=approved.get(application_name) or {},
            ))
        # How each step reads its operation's setting references (#1330), through
        # Control where it offers them: nothing is read until a field is selected.
        read = getattr(control, "references", None)
        if callable(read):
            for process in processes:
                for step in process.steps:
                    step.bind_references(
                        lambda application=process.application.name,
                        operation=step.operation.name: read(application, operation))
        return cls(
            workflow_id=first.get("workflow_id"),
            name=name,
            enabled=bool(first.get("workflow_enabled")),
            config=resolved["config"],
            configured_config=configured,
            processes=sorted(processes, key=lambda process: process.ordinal),
            control=control,
            runtime=runtime,
            log=log,
            run_id=run_id,
            approved=approved,
            applications=by_name.values(),
        )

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
        """One workflow of this installation, hydrated from its governed rows.

        Named by exactly one identity: its name, its control.workflow id, or the
        governed id of one of its processes or steps (backlog 1126). As an HTTP
        operation is established: the runtime's one Control reads the
        installation's rows, and :meth:`hydrate` builds the graph from them with
        the installation's Applications and the implementations each approves.
        By an id, the installation-wide read supplies the rows and those of that
        workflow are kept -- for a process or step id, the workflow those very rows
        place it in -- and a Workflow named by a process or step is focused on it.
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
        control = cls._governed_control(ctx, named)
        if workflow_name is not None:
            rows = control.workflow(ctx.installation.name, workflow_name)
        else:
            column = {"id": "workflow_id", "process id": "workflow_process_id",
                      "step id": "workflow_step_id"}[kind]
            every = control.workflow(ctx.installation.name)
            owning = {str(row.get("workflow_id")) for row in every
                      if str(row.get(column)) == str(value)}
            rows = [row for row in every if str(row.get("workflow_id")) in owning]
        if not rows:
            raise ConfigError(
                f"Workflow: installation '{ctx.installation.name}' has no workflow "
                f"{named}."
            )
        workflow = cls._hydrated(ctx, rows, control, log=log, run_id=run_id)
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
        may have changed since. Interpreted by the same hydration a governed Workflow
        takes (:meth:`hydrate`), from the rows the governed definition would give for
        it, so a CLI or scheduled run directs exactly as an interactive one does.

        Raises:
            ConfigError: When the runtime has no control database, the installation has
                no such workflow, or ``configuration`` states no list of processes.
        """
        named = f"'{workflow_name}'"
        control = cls._governed_control(ctx, named)
        governed = control.workflow(ctx.installation.name, workflow_name)
        if not governed:
            raise ConfigError(
                f"Workflow: installation '{ctx.installation.name}' has no workflow {named}."
            )
        rows = _configured_rows(governed[0], configuration)
        return cls._hydrated(ctx, rows, control, log=log, run_id=run_id)

    @staticmethod
    def _governed_control(ctx: Any, named: str) -> Any:
        """The runtime's one Control, which reads the installation's workflows.

        Raises:
            ConfigError: When the runtime has no control database.
        """
        control = open_shared_control(ctx).shared_control
        if control is None:
            raise ConfigError(
                f"Workflow: this runtime has no control database to read workflow "
                f"{named} from."
            )
        return control

    @classmethod
    def _hydrated(cls, ctx: Any, rows: Sequence[Mapping[str, Any]], control: Any, *,
                  log: Any, run_id: Optional[int]) -> "Workflow":
        """The Workflow ``rows`` state, with the installation's Applications and the
        implementations each approves: the one hydration every opening takes."""
        return cls.hydrate(
            rows,
            applications=ctx.applications,
            approved={
                application.name: application.approved_implementations
                for application in ctx.applications
            },
            control=control,
            runtime=ctx,
            log=log,
            run_id=run_id,
        )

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
                step = next((one for one in self.steps.values()
                             if str(one.governed_id) == str(workflow_step_id)), None)
                if step is None:
                    raise ConfigError(
                        f"workflow '{self.name}' holds no step {workflow_step_id}."
                    )
                self.focused_step, self.focused_process = step, step.process
                return
            process = next((one for one in self.processes
                            if str(one.governed_id) == str(workflow_process_id)), None)
            if process is None:
                raise ConfigError(
                    f"workflow '{self.name}' holds no process {workflow_process_id}."
                )
            self.focused_process, self.focused_step = process, None

    # -- its snapshot --------------------------------------------------------

    def facts(self) -> list[dict[str, str]]:
        """What this Workflow is, as its editor states it (#1325): label and value."""
        return [{"label": "Workflow", "value": self.name}]

    def fields(self) -> list[dict[str, Any]]:
        """Its configuration, configured beside resolved (#1325); shown, not edited --
        nothing publishes what a Workflow's configuration may hold."""
        return form_fields(self.form())

    def form(self) -> list[dict[str, Any]]:
        """Its definition and its groups' controls through the existing editor."""
        # Its On/Off, edited as every container's is (#2168).
        enabled = fixed_field("workflow.enabled", "On", self.enabled,
                              "Switching it sets every member; a member may then be "
                              "switched on its own.")
        enabled["command"] = {"command": "operate", "object": "workflow",
                              "operation": "set_enabled", "arguments": {}}
        enabled["value_input"] = "arguments.enabled"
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
        ]), *[section for group in self.groups for section in group.form()]]

    @property
    def directing(self) -> bool:
        """Whether a direction is running: its definition is not edited meanwhile (#1325)."""
        return self._running.locked()

    def _resolved_settings(self, configured: Mapping[str, Any]) -> dict[str, Any]:
        """Settings resolved as hydration resolves them, through this Workflow's paths."""
        tree = Namespace({"settings": deepcopy(dict(configured))})
        resolve_config_paths(tree, (self.configured_config or {}).get("paths") or [])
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
        the process is built by the constructor hydration builds each process
        with, with no configuration and no steps. It goes after the process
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
        self.refuse_edit_while_directing()
        if not str(name or "").strip():
            raise AppError(f"workflow '{self.name}': a new process needs a name.")
        if any(one.name == name for one in self.processes):
            raise AppError(f"workflow '{self.name}' already has a process '{name}'.")
        landed = (len(self.processes) if after is None
                  else self.processes.index(self._process_named(after)) + 1)
        instantiated = self._applications.get(application)
        if instantiated is None:
            raise AppError(
                f"workflow '{self.name}': application '{application}' is not published "
                f"for this workflow.")
        process = WorkflowProcess(name=name, ordinal=0, application=instantiated,
                                  config=None, steps=())
        self.insert(process, landed)
        self.renumber()
        return process

    def remove_process(self, name: str | WorkflowProcess) -> None:
        """Remove one process, and the steps it holds, from the working definition.

        Nothing is written: the governed rows go when the Workflow is saved. The
        steps after it close up, keeping the Workflow-wide order.

        Args:
            name: The process by name, or the process itself -- the one a caller
                already resolved, removed as it is and not looked up again by name,
                so one of two processes that share a name can be removed (#1325).

        Raises:
            AppError: While a direction runs, when no process has that name, or
                when the process given is not one of this Workflow's.
        """
        self.refuse_edit_while_directing()
        if isinstance(name, WorkflowProcess):
            process = name
            if not any(one is process for one in self.processes):
                raise AppError(
                    f"workflow '{self.name}' holds no such process '{process.name}'.")
        else:
            process = self._process_named(name)
        self.take(process)
        if self.focused_process is process:
            self.focused_process, self.focused_step = None, None
        self.renumber()

    def move_process(self, name: str, to: int) -> None:
        """Move one process to position ``to`` (0-based) among the processes.

        Its steps move with it as a group, in their own order. Moving it where it
        is changes nothing. Nothing is written.

        Raises:
            AppError: While a direction runs, when no process has that name, or
                ``to`` names no position.
        """
        self.refuse_edit_while_directing()
        self.move(self._process_named(name).name, to)
        self.renumber()

    def move_step_to_process(self, step: str, source: WorkflowProcess,
                             destination: WorkflowProcess, to: int) -> None:
        """Move one step, the object itself, from one of its processes to another (#1325).

        A step moves within its process with ``WorkflowProcess.move_step``; across
        processes it moves here, as itself: its id, governed id, label, operation,
        settings, references and authored process_name are kept -- nothing is
        removed and added again. It goes to position ``to`` (0-based) among the
        destination's steps, its process becomes the destination, and the
        Workflow-wide order is restated. Nothing is written: Save sends it under
        the destination, by its governed id.

        Args:
            step: The step, by its name (unique Workflow-wide).
            source: The process that holds it, as the caller resolved it.
            destination: The process it moves to, as the caller resolved it.
            to: Its position among the destination's steps, 0 to their count.

        Raises:
            AppError: While a direction runs; when either process is not one of
                this Workflow's, they are the same process, the source holds no
                step of that name, the destination's application does not publish
                the step's operation, or ``to`` names no position.
        """
        self.refuse_edit_while_directing()
        for process in (source, destination):
            if not any(one is process for one in self.processes):
                raise AppError(
                    f"workflow '{self.name}' holds no such process '{process.name}'.")
        if source is destination:
            raise AppError(
                f"workflow '{self.name}': step '{step}' is already in process "
                f"'{source.name}'; a step moves within its process with move_step.")
        moved = source.member(step)
        if moved.member_kind != WorkflowStep.member_kind:
            raise AppError(f"process '{source.name}': '{step}' is a group, not a step.")
        # By identity, as WorkflowProcess binds a step: the destination's application
        # must publish the very operation the step instantiates.
        if not any(moved.operation is one for one in destination.application.workflow_operations):
            raise AppError(
                f"workflow '{self.name}': process '{destination.name}' instantiates "
                f"application '{destination.application.name}', which does not publish "
                f"step '{step}''s operation '{moved.operation.name}'.")
        # Each container moves it through its own operations (#2199): the source lets it
        # go, the destination holds it at the position given among its path members.
        position_at(to, len(destination.contained) + 1, f"process '{destination.name}': step")
        destination.insert(source.take(moved), to)
        self.renumber()

    def require_free_name(self, name: str, what: str) -> None:
        """Refuse a blank name, or one a step or group of this Workflow already has.

        Steps and Step Groups share one namespace in a Workflow: a selection names
        either (#2132).

        Raises:
            AppError: For a blank or taken name.
        """
        if not str(name or "").strip():
            raise AppError(f"{what} needs a name.")
        if name in self.steps or any(one.name == name for one in self.groups):
            raise AppError(f"workflow '{self.name}' already has a step or group '{name}'.")

    def _process_named(self, name: str) -> WorkflowProcess:
        """This Workflow's process of that name.

        Raises:
            AppError: When it holds none.
        """
        process = next((one for one in self.processes if one.name == name), None)
        if process is None:
            raise AppError(f"workflow '{self.name}' holds no process '{name}'.")
        return process

    def refuse_edit_while_directing(self) -> None:
        """Refuse an edit of the definition while a direction runs (#1325).

        Raises:
            AppError: While a direction runs.
        """
        if self.directing:
            raise AppError(f"workflow '{self.name}' cannot be edited while it runs.")

    def approved_for(self, application: str) -> Mapping[str, Callable[..., Any]]:
        """The approved implementation catalog of one application, as hydration had it."""
        return self._approved.get(application) or {}

    def adopt(self, step: WorkflowStep) -> None:
        """Take a step added while editing as hydration takes each step: observed,
        its configured settings resolved through this Workflow's paths, its setting
        references read through Control where it offers them (#1325, #1330)."""
        step.observe(self)
        step.bind_resolution(self._resolved_settings)
        step.settings = self._resolved_settings(step.configured_settings)
        read = getattr(self.control, "references", None)
        if callable(read):
            step.bind_references(
                lambda application=step.process.application.name,
                operation=step.operation.name: read(application, operation))

    def renumber(self) -> None:
        """Restate the order after a structural edit, and tell the observers.

        Processes are numbered 1.. in their order. Steps and Step Groups share one
        sequence across the Workflow, depth first through each Application path,
        a group before its members -- as control.workflow_update stores them
        (#2132). ``steps`` follows.
        """
        # Its Applications are numbered 1.. among themselves; each numbers its own path on
        # the one sequence steps and groups share (WorkflowContainer.number, #2199).
        sequence = 0
        for at, process in enumerate(self.processes, start=1):
            process.ordinal = at
            sequence = process.number(sequence)
        self.steps = {step.id: step for step in self.held_steps}
        if self.focused_step is not None and self.focused_step.id not in self.steps:
            self.focused_step = None
        self._changed()

    # -- saving its definition (#1325) ---------------------------------------

    def configured_definition(self) -> dict[str, Any]:
        """The complete working definition, as configured: what :meth:`save` sends.

        Its config (each step's apply_only and always_run as ``execution.steps``),
        every process and every step in order, {} expressions intact, each with the
        governed id it holds (None for one added while editing). A copy: nothing
        held is shared. Equal definitions are the same working state.
        """
        config = deepcopy(self.configured_config or {})
        execution = dict(config.get("execution") or {})
        execution["steps"] = {
            step.id: {"apply_only": step.apply_only, "always_run": step.always_run,
                      "enabled": step.enabled}
            for step in self.steps.values()
        }
        config["execution"] = execution

        def element(member: Any) -> dict[str, Any]:
            """One path member as control.workflow_update reads it (#2132)."""
            if isinstance(member, WorkflowStepGroup):
                return {"type": "group", "workflow_step_group_id": member.governed_id,
                        "name": member.name, "mode": member.mode, "enabled": member.enabled,
                        "steps": [element(one) for one in member.members]}
            return {
                "workflow_step_id": member.governed_id,
                "name": member.id,
                "operation": member.operation.name,
                "process_name": member.process_name,
                "label": member.label,
                "settings": deepcopy(member.configured_settings),
            }

        # Its own On/Off (#2168): control.workflow_update stores it.
        return {"config": config, "enabled": self.enabled, "processes": [
            {
                "workflow_process_id": process.governed_id,
                "name": process.name,
                "application": process.application.name,
                # Its own On/Off (#2165): control.workflow_update stores it.
                "enabled": process.enabled,
                "config": deepcopy(process.configured_config),
                "steps": [element(one) for one in process.path],
            }
            for process in self.processes
        ]}

    def execution_configuration(self) -> dict[str, Any]:
        """Everything that decides what a direction of it executes, and nothing else (#2174).

        Its working definition as configured: its own On/Off; its config, {} expressions
        intact -- Processors, execution parameters, each step's On/Off, apply_only and
        always_run; each Application with its On/Off and configuration; and each path of
        Step Groups (mode, On/Off) and steps (operation, settings). Without governed ids,
        and without what only presents it -- map layout, collapsed groups, focus, the
        selected path. A copy; :meth:`from_configuration` interprets it.
        """
        definition = self.configured_definition()

        def element(member: Mapping[str, Any]) -> dict[str, Any]:
            if member.get("type") == "group":
                return {"type": "group", "name": member["name"], "mode": member["mode"],
                        "enabled": member["enabled"],
                        "steps": [element(one) for one in member["steps"]]}
            return {name: member[name]
                    for name in ("name", "operation", "process_name", "label", "settings")}

        return {
            "enabled": definition["enabled"],
            "config": definition["config"],
            "processes": [
                {"name": process["name"], "application": process["application"],
                 "enabled": process["enabled"], "config": process["config"],
                 "steps": [element(one) for one in process["steps"]]}
                for process in definition["processes"]
            ],
        }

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
        self._changed()

    def save(self) -> None:
        """Save the complete working definition to the governed workflow it came from.

        THE WORKFLOW SAVES ITSELF, as the Loader's Transform does: its config
        (each step's apply_only and always_run as ``execution.steps``), every
        process and every step in order, as configured -- {} expressions intact --
        each with the governed id it holds (None for one added while editing),
        through its own Control. The database owns how they become rows: updated,
        inserted, or deleted when not sent. The ids it answers with, in order,
        become the processes' and steps' governed ids.

        Raises:
            AppError: While a direction runs, or when the answer does not account
                for every process and step.
            ConfigError: When this Workflow holds no Control to save through.
        """
        self.refuse_edit_while_directing()
        if self.control is None:
            raise ConfigError(f"workflow '{self.name}' has no control database to save to.")
        from rey_lib.db.connection import connection_owner, workflow_connection_names

        control = getattr(self.runtime, "shared_control", None)
        if control is not None and control.binds("get_config_connections"):
            owner = connection_owner()
            for process in self.processes:
                for step in process.steps:
                    added = workflow_connection_names(step.settings) - step.initial_connection_names
                    for name in added:
                        try:
                            owner.resolve(self.runtime, name)
                        except ConfigError:
                            raise ConfigError("A workflow edit names an unavailable connection.") from None
        definition = self.configured_definition()
        config = definition["config"]
        execution = config["execution"]
        saved = self.control.update_workflow(self.workflow_id, definition)
        steps = list(self.steps.values())
        groups = list(self.groups)
        saved_groups = list(saved.get("groups") or [])
        if (len(saved["processes"]) != len(self.processes)
                or len(saved["steps"]) != len(steps) or len(saved_groups) != len(groups)):
            raise AppError(
                f"workflow '{self.name}': the save answered {len(saved['processes'])} "
                f"processes, {len(saved['steps'])} steps and {len(saved_groups)} groups "
                f"for {len(self.processes)}, {len(steps)} and {len(groups)}.")
        for process, governed in zip(self.processes, saved["processes"]):
            process.governed_id = governed
        for step, governed in zip(steps, saved["steps"]):
            step.governed_id = governed
        # Answered in saved order, depth first, as ``groups`` reads them (#2132).
        for group, governed in zip(groups, saved_groups):
            group.governed_id = governed
        self.configured_config = config
        resolved = dict(self.config or {})
        resolved["execution"] = deepcopy(execution)
        self.config = resolved
        self._saved = self.configured_definition()
        self._changed()

    # -- its observers -------------------------------------------------------

    def observe(self, observer: Any) -> None:
        """Be told, through ``observer.changed(workflow)``, each time this Workflow changes."""
        self._observers.append(observer)

    def step_changed(self, step: WorkflowStep) -> None:
        """One of this Workflow's steps changed its state: so has this Workflow.

        A step that has completed is announced with its outcome.
        """
        if step in self._direction_steps:
            self._observed_steps.add(step)
        completed = step.state in _STEP_OUTCOMES
        self._changed(f"Step {step.id}: {step.state}" if completed else None)

    def group_changed(self, group: WorkflowStepGroup) -> None:
        """One of its Step Groups changed its execution state (#2132)."""
        settled = group.state in (SUCCEEDED, FAILED)
        self._changed(f"Group {group.name}: {group.state}" if settled else None)

    def _become(self, state: str) -> None:
        """Take ``state``, and tell the observers."""
        self.state = state
        self._changed(f"Workflow state: {state}")

    def _changed(self, notification: Optional[str] = None) -> None:
        """Tell every display observer this Workflow changed (backlog 1045).

        ``notification`` is the event, as this Workflow states it, when the change
        is one: the Workflow entering a state, or a step completing. None for a
        change that is not (a step starting, say). The observer is told both.

        The boundary where the Workflow calls external display behaviour: an
        observer cannot decide whether the domain execution succeeds. Each
        observer's failure is converted to its AppError, reported once (rule 79),
        and the next observer is still told; the Workflow, its Steps and their
        Runs continue by their own lifecycle. Nothing else is caught here.
        """
        for observer in list(self._observers):
            try:
                observer.changed(self, notification)
            except Exception as exc:  # noqa: BLE001 — canonical notification boundary
                error = exc if isinstance(exc, AppError) else AppError(
                    f"workflow '{self.name}': display observer failed")
                if error is not exc:
                    error.__cause__ = exc
                error.report(f"workflow '{self.name}' observer notification", source=__name__)

    def unsaved(self) -> bool:
        """Whether the working definition differs from the one last saved (#1325)."""
        return self.configured_definition() != self._saved

    def actions(self) -> dict[str, list[dict[str, Any]]]:
        """The existing display subjects and their exact commands.

        Each subject's direction commands; and, on every subject while the working
        definition is unsaved, Save (#1325) -- the Workflow's own save, by the operate
        command the host answers.
        """
        save = ([{"id": "save", "role": {"act": "save", "on": "definition"},
                  "command": {"command": "operate", "object": "workflow",
                              "operation": "save", "arguments": {}}}]
                if self.unsaved() else [])

        def switch(subject: str, part: Any) -> dict[str, Any]:
            # Its On/Off as its state says (#2131, #2200): pressed while On, mixed while
            # Partial. A press switches it explicitly -- Off when On, On otherwise, so a
            # Partial container is switched On.
            state = part.switch_state
            return {"id": "workflow_enabled", "role": {"act": "toggle", "on": "enabled"},
                    "pressed": (True if state == SWITCH_ON else "mixed"
                                if state == SWITCH_PARTIAL else False),
                    "command": {"command": "operate", "object": subject,
                                "operation": "set_enabled",
                                "arguments": {"enabled": state != SWITCH_ON}}}

        def commands(name: str) -> list[dict[str, Any]]:
            # Run directs the selected path, or the whole Workflow where none is (#1735).
            offered = [{"id": "workflow_run",
                        "command": {"command": "direct", **self._selected}}]
            # Each part's path selections (#1735): they select and light a path for review,
            # and execute nothing. The selected one is pressed; pressing it again clears
            # the path, so Run directs the whole Workflow. The same three on every part --
            # the Workflow, an Application, a group, a step -- whatever its mode or On/Off
            # (#2165): what a range means in a parallel group is _select's.
            for action, selector in (("workflow_run_to", "to_step"),
                                     ("workflow_run_from", "from_step"),
                                     ("workflow_run_only", "step")):
                pressed = self._selected == {selector: name}
                offered.append(
                    {"id": action, "role": {"act": "select", "on": "path"},
                     "pressed": pressed,
                     "command": {"command": "operate", "object": "workflow",
                                 "operation": "select",
                                 "arguments": {} if pressed else {selector: name}}})
            return offered + save

        return {
            "workflow": [*commands(self.name), switch("workflow", self),
                         # Save as CLI Command (#2174): the Workflow writes the command.
                         {"id": "save_cli_command", "role": {"act": "save", "on": "cli_command"},
                          "command": {"command": "operate", "object": "workflow",
                                      "operation": "save_cli_command", "arguments": {}}}],
            **{f"process:{process.ordinal}": [
                *commands(process.name),
                switch(f"process:{process.ordinal}", process),
            ] for process in self.processes},
            **{f"group:{group.ordinal}": [
                *commands(group.name),
                switch(f"group:{group.ordinal}", group),
                {"id": "toggle_object_columns", "kind": "toggle",
                 "role": {"act": "toggle", "on": "members"},
                 "pressed": group not in self._collapsed,
                 "command": {"command": "operate", "object": "workflow",
                             "operation": "toggle_group",
                             "arguments": {"ordinal": group.ordinal}}},
            ] for group in self.groups},
            **{f"step:{step.ordinal}": [
                *commands(step.id),
                switch(f"step:{step.ordinal}", step),
            ] for step in self.steps.values()},
        }

    def relationships(self) -> list[dict[str, Any]]:
        """The held hierarchy and execution stages, including parallel barriers.

        Each Application path, and each Sequential group inside it, links its
        consecutive members; a Parallel group's members precede nothing among
        themselves. A line reaches a group, never a member inside it, and the next
        line leaves the group (#2132). This describes execution; it does not run it.
        """
        relationships: dict[tuple[str, str, str], dict[str, Any]] = {}

        def link(source: str, target: str, kind: str) -> dict[str, Any]:
            return relationships.setdefault((source, target, kind),
                                            {"source": source, "target": target, "kind": kind,
                                             "on_path": False})

        def key(member: Any) -> str:
            kind = "group" if isinstance(member, WorkflowStepGroup) else "step"
            return f"{kind}:{member.ordinal}"

        def held_steps(member: Any) -> tuple[WorkflowStep, ...]:
            return member.steps if isinstance(member, WorkflowStepGroup) else (member,)

        def contain(owner: str, members: Sequence[Any]) -> None:
            for member in members:
                link(owner, key(member), "contains")
                if isinstance(member, WorkflowStepGroup):
                    contain(key(member), member.members)

        for process in self.processes:
            link("workflow", f"process:{process.ordinal}", "contains")
            contain(f"process:{process.ordinal}", process.path)

        def execution(chosen: Sequence[WorkflowStep], selected: bool) -> None:
            admitted = set(chosen)

            def present(members: Sequence[Any]) -> list[Any]:
                return [one for one in members if any(s in admitted for s in held_steps(one))]

            def follows(before: Any, after: Any) -> None:
                source = "workflow" if before is None else key(before)
                edge = link(source, key(after), "precedes")
                if selected:
                    edge["on_path"] = True
                    states = ([] if before is None
                              else [self._path_state(one) for one in held_steps(before)
                                    if one in admitted])
                    edge["state"] = ("NOT RUN" if "NOT RUN" in states
                                     else self._path_state(present_steps(after)[0]))

            def present_steps(member: Any) -> list[WorkflowStep]:
                return [one for one in held_steps(member) if one in admitted]

            def inside(group: WorkflowStepGroup) -> None:
                members = present(group.members)
                if group.mode == "sequential":
                    for before, after in zip(members, members[1:]):
                        follows(before, after)
                for one in members:
                    if isinstance(one, WorkflowStepGroup):
                        inside(one)

            # The Workflow's path: each Application's path in turn.
            stages = [one for process in self.processes for one in present(process.path)]
            if stages:
                follows(None, stages[0])
            for before, after in zip(stages, stages[1:]):
                follows(before, after)
            for one in stages:
                if isinstance(one, WorkflowStepGroup):
                    inside(one)

        # The execution order, unlit; then the path Run releases, lit, through its
        # included steps only (#2165): the default path where none is selected, and a
        # step that is Off is never on it.
        execution(list(self.steps.values()), False)
        execution([one for one in self._path_steps() if one.included], True)
        return list(relationships.values())

    def explain(self, node_id: str) -> dict[str, Any] | None:
        """The selection an explain gesture on its map names (#1925, #2142): the object of
        this Workflow drawn as ``node_id`` -- the Workflow itself, an Application path, a
        Step Group or a step, by the key its projection gives it -- as itself, from what
        it holds. None when it holds no such object.
        """
        with self._acting:
            held: dict[str, dict[str, Any]] = {
                "workflow": {"member_kind": "workflow", "label": self.name},
                **{f"process:{process.ordinal}": {
                    "member_kind": "process", "label": process.name,
                    "application": process.application.name, "ordinal": process.ordinal}
                   for process in self.processes},
                **{f"group:{group.ordinal}": {
                    "member_kind": "step_group", "label": group.name, "mode": group.mode,
                    "ordinal": group.ordinal}
                   for group in self.groups},
                **{f"step:{step.ordinal}": {
                    "member_kind": "step", "label": step.id,
                    "operation": step.operation.name, "ordinal": step.ordinal}
                   for step in self.steps.values()},
            }
            named = held.get(str(node_id or ""))
            if named is None:
                return None
            return {"identity": {"member": str(node_id), "workflow": self.name, **named}}

    def _path_state(self, step: WorkflowStep) -> str:
        """A release-path endpoint's state in this direction, owned by its Step."""
        return step.state if step in self._observed_steps else "PENDING"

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

    def _editing(self) -> "Workflow":
        """Itself, while it may be edited."""
        self.refuse_edit_while_directing()
        return self

    def _on_path(self, steps: Iterable[WorkflowStep]) -> bool:
        """Whether any of ``steps`` is on the path Run releases (#1735, #2165) -- the
        selected one, else the default -- and included: a step that is Off never is."""
        path = self._path_steps()
        return any(one.included and one in path for one in steps)

    def _path_steps(self) -> tuple[WorkflowStep, ...]:
        """The steps of the path Run releases (#1735, #2165): the direction selected or
        running, else the default path -- every step, as Run with no selection directs
        it. Which of them execute is each step's inclusion."""
        return self._direction_steps or tuple(self.steps.values())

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
                # Each part's subject reference, as the part states it (#2152).
                "subject_reference": self.subject_reference(),
                "name": self.name,
                # Its map's title (#1720): its own name and the type of map it is, presented
                # by the shared MapPanel as every map's title is.
                "title": {"name": self.name, "map_type": "Workflow Map"},
                "enabled": self.enabled,
                # Its derived On / Off / Partial (#2200), and whether it takes part in
                # execution (#2165): it holds an included step.
                "switch_state": self.switch_state,
                "included": self.included,
                **({"layout": self.map_layout_projection()} if self._layout is not None else {}),
                # Its live settings, as configured ({} intact) and as resolved (#1325),
                # read from the object as every other field here is.
                "config": _configured_and_resolved(self.configured_config, self.config),
                # What its editor draws, stated whole by the object (#1325).
                "facts": self.facts(),
                "fields": self.fields(),
                "form": self.form(),
                "actions": self.actions(),
                "relationships": self.relationships(),
                # Each group on the selected path (#2165) when it holds an included step
                # Run will release.
                "groups": [{**group.projection(), "expanded": group not in self._collapsed,
                            "on_path": self._on_path(group.steps)}
                           for group in self.groups],
                "state": self.state,
                # On the selected path (#1735, #2165): it holds an included step Run will
                # release.
                "on_path": self._on_path(self.steps.values()),
                # The part this Workflow is opened at (backlog 1126), None when whole.
                "focus": None if self.focused_process is None else {
                    "process": self.focused_process.ordinal,
                    "step": None if self.focused_step is None else self.focused_step.id,
                },
                "processes": [
                    {
                        "subject_reference": process.subject_reference(),
                        "ordinal": process.ordinal,
                        "name": process.name,
                        "application": process.application.name,
                        "application_icon": process.application.icon,
                        # Its own On/Off, and whether it takes part in execution (#2165).
                        "enabled": process.enabled,
                        "switch_state": process.switch_state,
                        "included": process.included,
                        # On the selected path (#1735, #2165): it holds an included step
                        # Run will release.
                        "on_path": self._on_path(process.steps),
                        "config": _configured_and_resolved(process.configured_config,
                                                           process.config),
                        "facts": process.facts(),
                        "fields": process.fields(),
                        "form": process.form(),
                        "steps": [
                            {
                                "subject_reference": step.subject_reference(),
                                "ordinal": step.ordinal,
                                "id": step.id,
                                "operation": step.operation.name,
                                "settings": _configured_and_resolved(
                                    step.configured_settings, step.settings),
                                # What its editor draws, stated whole by the step:
                                # who it is, and every setting its operation offers.
                                "facts": step.facts(),
                                "fields": step.fields(),
                                # The same settings as sections, as the editor presents them.
                                "form": step.form(),
                                "enabled": step.enabled,
                                "switch_state": step.switch_state,
                                # Whether it takes part in execution (#2165).
                                "included": step.included,
                                "apply_only": step.apply_only,
                                "always_run": step.always_run,
                                "state": step.state,
                                # On the selected path (#1735, #2165): an included step
                                # Run will release.
                                "on_path": self._on_path((step,)),
                                "run_id": (step.current_run.run_id
                                           if step.current_run is not None else None),
                            }
                            for step in process.steps
                        ],
                    }
                    for process in self.processes
                ],
            }

    def definition(self) -> dict[str, Any]:
        """What this Workflow is, and where its execution stands (#1199 S3).

        Its domain read, independent of how it is presented: identity, whether it
        is enabled, its state and the step it released, and each process's
        Application with its steps and their own states and Runs. No presentation
        (panel type, display commands, display relationships, focus) and nothing it
        was configured with (settings, contracts, config). Read from the objects
        already built, under one act, as copies -- nothing is re-read.
        """
        with self._acting:
            return {
                "workflow_id": self.workflow_id,
                "name": self.name,
                "enabled": self.enabled,
                "state": self.state,
                "groups": [group.projection() for group in self.groups],
                "processes": [
                    {
                        "ordinal": process.ordinal,
                        "name": process.name,
                        "application": process.application.name,
                        "enabled": process.enabled,
                        "steps": [
                            {
                                "ordinal": step.ordinal,
                                "id": step.id,
                                "operation": step.operation.name,
                                "enabled": step.enabled,
                                "apply_only": step.apply_only,
                                "always_run": step.always_run,
                                "state": step.state,
                                "run_id": (step.current_run.run_id
                                           if step.current_run is not None else None),
                            }
                            for step in process.steps
                        ],
                    }
                    for process in self.processes
                ],
            }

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

        The Workflow decides eligibility and releases each eligible step in
        order; it executes none. A released WorkflowStep runs itself through its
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
            The direction's outcome: ``SUCCEEDED``, or ``FAILED`` when a released
            step failed; None for an Off Workflow holding no step that is On,
            which is recorded as refused and releases nothing (#2168).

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
            self._direction_steps = ()
            self._observed_steps.clear()
            self._become(RUNNING)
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
        """The release itself, while this Workflow is RUNNING (see :meth:`direct`)."""
        name = self.name
        # Off, with no step switched On since (#2168): a governed outcome, reported as a
        # refused run. An Off Workflow holding a step that is On directs it.
        if self.enabled is False and not self.included:
            return self._refused(ctx, apply=apply)

        steps = list(self.steps.values())
        selected = self._select(steps, step=step, from_step=from_step, to_step=to_step)
        self._direction_steps = tuple(one for index, one in enumerate(steps) if index in selected)
        self._changed()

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

            # The first failure, captured once: what RUN_COMPLETE reports. A later
            # failure records itself without replacing it. Steps of a parallel group
            # settle at once, so it is set under a lock.
            first_failure: dict[str, Any] | None = None
            failure_guard = threading.Lock()

            def release(one: WorkflowStep, blocked: bool) -> bool:
                """Release one step, or hold it back; whether it failed.

                ``blocked`` is its container's answer (#2132): a member before it in
                a sequential container failed, so it depends on a failure.
                """
                nonlocal first_failure
                # The step's indent level: workflow-step semantic level 5.
                run_log.set_nest_level("workflow_step")
                # A terminal run-time rule holds the step back: a failure it depends on
                # (unless always_run), not being included (#2165: Off, as its container's
                # switch set it or as it was switched since), or apply_only in a dry run.
                # It is never released; the Step records its NOT RUN transition through
                # its own Run.
                if not one.included or (
                    blocked and not one.always_run
                ) or (not apply and one.apply_only):
                    _logger.info("workflow '%s' step '%s' not released.", name, one.id)
                    one.not_released(
                        control=self.control, parent_run_id=self.run_id, log=run_log,
                        apply=apply, data=data, metadata=shared_metadata, workflow_name=name,
                    )
                    return False

                # Released: the step checks its own contract, creates its own Run and
                # executes through it. A refusal raises before any Step Run exists.
                try:
                    child = one.run(control=self.control, parent_run_id=self.run_id, log=run_log,
                                    apply=apply, data=data, metadata=shared_metadata, ctx=ctx,
                                    workflow_name=name)
                except AppError as refusal:
                    # The step's own refusal propagates unchanged; the Workflow only
                    # records the consequence for its direction.
                    self._pre_execution_failure(one, refusal)
                    raise
                if child.status != FAILED:
                    return False
                failure_message = (
                    child.error or child.detail or f"workflow step '{one.id}' failed."
                )
                with failure_guard:
                    if first_failure is None:
                        first_failure = {
                            "message": failure_message,
                            "failure_record_id": child.failure_record_id,
                            "failed_step_id": one.id,
                            "failed_step_name": one.label,
                            "failure_message": failure_message,
                        }
                return True

            # THE COMPOSITE OVER ONE BOUNDED EXECUTOR (#2132): only executing steps
            # take one of the Workflow's Processors workers; each group coordinates
            # its own members by their completion and holds none while it waits, so
            # nesting neither multiplies the limit nor deadlocks.
            chosen = set(self._direction_steps)

            def admitted(member: Any) -> bool:
                held = member.steps if isinstance(member, WorkflowStepGroup) else (member,)
                return any(one in chosen for one in held)

            with ThreadPoolExecutor(max_workers=self.processors,
                                    thread_name_prefix=f"workflow-{name}") as pool:

                def start(member: Any, blocked: bool) -> Future:
                    if isinstance(member, WorkflowStepGroup):
                        return member.execute(start, admitted, blocked)
                    return pool.submit(release, member, blocked)

                # The Workflow's path: each Application's path in turn, in order.
                path = [one for process in self.processes for one in process.path
                        if admitted(one)]
                in_order(path, start, False).result()

            # One completion, after the whole declared order has been walked.
            run_log.set_nest_level("workflow")
            if first_failure is None:
                log_run_complete(run_log, "success")
            else:
                log_run_complete(run_log, "failed", **first_failure)
            run_log.enter_phase("close")
            return SUCCEEDED if first_failure is None else FAILED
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
        steps the projection states ``on_path``, each PENDING until a direction observes
        it, and its selectors are what Run directs. Cleared, the default path -- the whole
        Workflow, through what is On -- is lit, and Run directs it.

        Raises
        ------
        AppError
            While a direction is running, or on an invalid or unresolvable selection.
        """
        if self.directing:
            raise AppError(f"workflow '{self.name}' is running: no path is selected meanwhile.")
        steps = list(self.steps.values())
        if step is None and from_step is None and to_step is None:
            self._selected = {}
            self._direction_steps = ()
            self._observed_steps.clear()
            self._changed()
            return
        selected = self._select(steps, step=step, from_step=from_step, to_step=to_step)
        self._selected = {key: value for key, value in
                          (("step", step), ("from_step", from_step), ("to_step", to_step))
                          if value is not None}
        self._direction_steps = tuple(one for index, one in enumerate(steps) if index in selected)
        self._observed_steps.clear()
        self._changed()

    def _select(
        self,
        steps: list[WorkflowStep],
        *,
        step: Optional[str],
        from_step: Optional[str],
        to_step: Optional[str],
    ) -> set[int]:
        """Resolve the set of step indices to execute (fail closed).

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
        total = len(steps)
        if step is not None and (from_step is not None or to_step is not None):
            raise AppError(
                f"workflow '{name}': 'step' cannot be combined with 'from_step'/'to_step'."
            )
        if step is None and from_step is None and to_step is None:
            return set(range(total))

        if step is not None:
            if step == name:
                return set(range(total))
            for process in self.processes:
                if process.name == step and process.steps:
                    return {index for index, one in enumerate(steps) if one.process is process}
            # A Step Group, by name: exactly the steps it holds (#2132).
            for held in self.groups:
                if held.name == step:
                    members = set(held.steps)
                    return {index for index, one in enumerate(steps) if one in members}
            return {self._resolve_index(steps, step)}

        start = self._resolve_span(steps, from_step)[0] if from_step is not None else 0
        end = self._resolve_span(steps, to_step)[1] if to_step is not None else total - 1
        if start > end:
            raise AppError(
                f"workflow '{name}': from_step '{from_step}' resolves after to_step "
                f"'{to_step}' (empty range)."
            )
        concurrent = {id(one) for endpoint in (from_step, to_step) if endpoint is not None
                      for one in self._concurrent_with(steps, endpoint)}
        return {index for index in range(start, end + 1) if id(steps[index]) not in concurrent}

    def _concurrent_with(self, steps: list[WorkflowStep],
                         identifier: str) -> list[WorkflowStep]:
        """The steps that run concurrently with the range endpoint ``identifier`` (#2165).

        At each Parallel group holding it -- directly, or through the groups between --
        the steps of every other member of that group. None for the Workflow itself, an
        Application, or a part no Parallel group holds.
        """
        if identifier == self.name or any(one.name == identifier for one in self.processes):
            return []
        held: Any = next((one for one in self.groups if one.name == identifier), None)
        if held is None:
            held = steps[self._resolve_index(steps, identifier)]
        holder = {id(member): group for group in self.groups for member in group.members}
        concurrent: list[WorkflowStep] = []
        while id(held) in holder:
            group = holder[id(held)]
            if group.mode == "parallel":
                concurrent += [step for member in group.members if member is not held
                               for step in (member.steps if isinstance(member, WorkflowStepGroup)
                                            else (member,))]
            held = group
        return concurrent

    def _resolve_span(self, steps: list[WorkflowStep], identifier: str) -> tuple[int, int]:
        """The first and last step index ``identifier`` stands for, as a range endpoint.

        One of this Workflow's processes, by name: its first and last step in
        release order. Otherwise the one step it matches. A range concern only:
        it does not define a process's membership (see :meth:`_select`). This
        Workflow's own name spans all of it (#2165). A member of a Parallel group is an
        endpoint like any other; its concurrent siblings are :meth:`_select`'s to leave
        out (#2165).
        """
        if identifier == self.name and steps:
            return 0, len(steps) - 1
        for process in self.processes:
            if process.name == identifier and process.steps:
                indices = [index for index, one in enumerate(steps) if one.process is process]
                return min(indices), max(indices)
        for held in self.groups:
            if held.name == identifier:
                members = set(held.steps)
                indices = [index for index, one in enumerate(steps) if one in members]
                if not indices:
                    raise AppError(f"workflow '{self.name}': group '{identifier}' holds no step.")
                return min(indices), max(indices)
        index = self._resolve_index(steps, identifier)
        return index, index

    def _resolve_index(self, steps: list[WorkflowStep], identifier: str) -> int:
        """Return the one step index matching ``identifier`` by id, label or process.

        Fails closed on no match and on an ambiguous match. No fuzzy matching.
        """
        matches = [
            index
            for index, one in enumerate(steps)
            if identifier in (one.id, one.label, one.process_name)
        ]
        if not matches:
            raise AppError(
                f"workflow '{self.name}': no step matches identifier '{identifier}'."
            )
        if len(matches) > 1:
            raise AppError(
                f"workflow '{self.name}': step identifier '{identifier}' is ambiguous "
                f"(matches {len(matches)} steps)."
            )
        return matches[0]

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

    def _pre_execution_failure(self, one: WorkflowStep, error: AppError) -> None:
        """Record a released step's contract refusal as this direction's failure.

        The evidence is the originating error's own, through the canonical
        evidence path (``build_safe_error_payload``) an in-step failure uses in
        Run.execute; nothing here relabels or recreates it. The caller re-raises
        that same error. Not reported here: it propagates, and the AppError
        boundary reports it once.
        """
        # Run-level evidence: written at the workflow's level, which the Workflow resets.
        run_log = self.log
        run_log.set_nest_level("workflow")
        payload = build_safe_error_payload(
            error,
            failed_step_id=one.id,
            failed_step_name=one.label or one.id,
            failed_step_sequence=one.ordinal,
            process=one.process_name,
        )
        failure_id = log_step_failure(run_log, **payload)
        log_run_complete(run_log,
            "failed",
            message=payload["message"],
            failure_record_id=failure_id,
            failed_step_id=one.id,
            failed_step_name=one.label or one.id,
            failure_message=payload["message"],
        )


def _governed_id(value: Any) -> int | None:
    """The control.workflow id ``value`` denotes, or None when it denotes none.

    An int, or a non-empty string of the ASCII digits 0-9 exactly as given --
    no surrounding space, sign or other digit script. A bool is not an id.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value and all(char in "0123456789" for char in value):
        return int(value)
    return None


def _configured_rows(governed: Mapping[str, Any],
                     configuration: Any) -> list[dict[str, Any]]:
    """The rows control.workflow_flat_vw would give for an execution configuration (#2174).

    The Workflow's identity is the governed row's; everything else is the
    configuration's, as :meth:`Workflow.execution_configuration` states it. Each
    process, group and step is keyed by its place in the configuration -- a key for
    hydration to group by, never a governed id: a Workflow interpreted from a
    configuration is directed, not saved. Elements are numbered depth first across the
    Workflow, as control.workflow_update numbers them.

    Raises:
        ConfigError: When the configuration states no list of processes.
    """
    if not isinstance(configuration, Mapping) or not isinstance(
            configuration.get("processes"), list):
        raise ConfigError("A Workflow execution configuration states its processes as a list.")
    workflow = {name: governed.get(name)
                for name in ("workflow_id", "workflow_name", "installation_id",
                             "installation_key")}
    workflow["workflow_enabled"] = bool(configuration.get("enabled", True))
    workflow["workflow_config"] = deepcopy(configuration.get("config") or {})
    rows: list[dict[str, Any]] = []
    ordinal = 0

    def place(members: Sequence[Any], held: Mapping[str, Any], parent: Optional[str]) -> None:
        nonlocal ordinal
        for member in members:
            ordinal += 1
            if not isinstance(member, Mapping):
                raise ConfigError("A Workflow execution configuration path member is an object.")
            if member.get("type") == "group":
                group = f"group:{ordinal}"
                rows.append({**held, "workflow_step_group_id": group,
                             "parent_workflow_step_group_id": parent,
                             "group_name": member.get("name"), "group_mode": member.get("mode"),
                             "group_enabled": bool(member.get("enabled", True)),
                             "group_ordinal": ordinal})
                place(member.get("steps") or [], held, group)
                continue
            rows.append({**held, "workflow_step_id": f"step:{ordinal}",
                         "workflow_step_name": member.get("name"),
                         "configured_process_name": member.get("process_name"),
                         "step_label": member.get("label"), "step_ordinal": ordinal,
                         "application_operation_name": member.get("operation"),
                         "step_settings": deepcopy(member.get("settings")),
                         "step_workflow_step_group_id": parent})

    for process_ordinal, process in enumerate(configuration["processes"], start=1):
        if not isinstance(process, Mapping):
            raise ConfigError("A Workflow execution configuration process is an object.")
        held = {**workflow, "workflow_process_id": f"process:{process_ordinal}",
                "process_name": process.get("name"), "process_ordinal": process_ordinal,
                "application_name": process.get("application"),
                "process_config": deepcopy(process.get("config")),
                "process_enabled": bool(process.get("enabled", True))}
        # The process itself, as the flat view gives a process with no steps.
        rows.append(dict(held))
        place(process.get("steps") or [], held, None)
    return rows


def _configured_and_resolved(
    configured: Optional[Mapping[str, Any]], resolved: Optional[Mapping[str, Any]],
) -> dict[str, Any]:
    """One live object's settings, as configured and as resolved (#1325).

    ``configured`` keeps the {} expressions the configuration states; ``resolved``
    is what the run uses. Read from the object; detached like the rest of the
    snapshot, so the channel never holds a path into its state.
    """
    return {
        "configured": deepcopy(dict(configured or {})),
        "resolved": deepcopy(dict(resolved or {})),
    }
