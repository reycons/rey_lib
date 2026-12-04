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

import threading

from concurrent.futures import ThreadPoolExecutor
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
from rey_lib.run.run import FAILED, NOT_RUN, SKIPPED, SUCCEEDED
from rey_lib.workflow.workflow_process import WorkflowProcess, position_at
from rey_lib.workflow.workflow_step import (
    RUNNING, WorkflowStep, definition_section, fixed_field, form_fields, setting_form,
)

__all__ = ["Workflow", "WorkflowStepGroup"]

_logger = AppLogger(__name__)


#: A Workflow's state before its first ``direct``, and after a refused one.
IDLE = "IDLE"

#: A step's states that are the outcome of its Run: what it completed as.
_STEP_OUTCOMES = frozenset({SUCCEEDED, FAILED, SKIPPED, NOT_RUN})


class WorkflowStepGroup:
    """A Workflow's ordered configured Application instances, not another runner.

    Applications keep their existing WorkflowProcess, configuration and Steps.
    This object owns group membership; Workflow owns the enclosing definition
    and its execution. The legacy ungrouped definition has one implicit group.
    """

    def __init__(self, workflow: "Workflow", name: str, ordinal: int,
                 applications: Sequence[WorkflowProcess], *,
                 mode: str = "sequential", max_parallel: int = 1) -> None:
        if not isinstance(name, str) or not name.strip():
            raise AppError("A Workflow step group requires a name.")
        if len({id(one) for one in applications}) != len(applications):
            raise AppError(f"step group '{name}' contains an application more than once.")
        self.workflow = workflow
        self.name = name
        self.ordinal = ordinal
        self.applications = tuple(applications)
        if mode not in ("sequential", "parallel"):
            raise AppError(f"step group '{name}': mode must be sequential or parallel.")
        if isinstance(max_parallel, bool) or not isinstance(max_parallel, int) or max_parallel < 1:
            raise AppError(f"step group '{name}': max_parallel must be a positive integer.")
        self.mode = mode
        self.max_parallel = max_parallel

    def update(self, name: str, value: Any) -> None:
        """Edit this group's execution settings; the Workflow's Save persists them."""
        self.workflow.refuse_edit_while_directing()
        if name == "mode":
            if value not in ("sequential", "parallel"):
                raise AppError(f"step group '{self.name}': invalid mode {value!r}.")
            self.mode = value
        elif name == "max_parallel":
            if isinstance(value, str) and value.isdecimal():
                value = int(value)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise AppError(f"step group '{self.name}': max_parallel must be a positive integer.")
            self.max_parallel = value
        else:
            raise AppError(f"step group '{self.name}': no execution setting {name!r}.")
        self.workflow._explicit_groups = True

    def form(self) -> list[dict[str, Any]]:
        """Execution controls presented through the existing object editor."""
        fields = []
        for name, label, value in (("mode", "Execution", self.mode),
                                   ("max_parallel", "Parallel limit", self.max_parallel)):
            field = fixed_field(name, label, value, "This group's execution settings.")
            if name == "mode":
                field.update(control="select", choices=["sequential", "parallel"])
            field["command"] = {"command": "operate", "object": f"group:{self.ordinal}",
                                "operation": "update", "arguments": {"name": name}}
            field["value_input"] = "arguments.value"
            fields.append(field)
        return [definition_section(self.name, fields)]

    def add_application(self, application: WorkflowProcess, at: int) -> None:
        """Adopt one existing configured Application, without copying its state."""
        self.workflow.refuse_edit_while_directing()
        if application.workflow is not None and application.workflow is not self.workflow:
            raise AppError(f"step group '{self.name}': application belongs to another Workflow.")
        origin = next((group for group in self.workflow.groups
                       if application in group.applications), None)
        if origin is self:
            raise AppError(f"step group '{self.name}': application is already held here.")
        if origin is None and application.steps:
            raise AppError("An application with existing steps must be hydrated by its Workflow.")
        if isinstance(at, bool) or not isinstance(at, int) or not 0 <= at <= len(self.applications):
            raise AppError(f"step group '{self.name}': invalid application position {at!r}.")
        if origin is not None:
            origin._remove_application(application)
        ordered = list(self.applications)
        ordered.insert(at, application)
        self.applications = tuple(ordered)
        application.workflow = self.workflow
        self.workflow.renumber()

    def remove_application(self, application: WorkflowProcess) -> None:
        """Remove this group's instance through its existing Workflow owner."""
        if application not in self.applications:
            raise AppError(f"step group '{self.name}' holds no such application.")
        self.workflow.remove_process(application)

    def _remove_application(self, application: WorkflowProcess) -> None:
        """Release membership while Workflow settles focus and global order."""
        self.applications = tuple(one for one in self.applications if one is not application)

    def move_application(self, application: WorkflowProcess, to: int) -> None:
        """Move an instance inside this group; its Steps stay with it."""
        self.workflow.refuse_edit_while_directing()
        position = position_at(to, len(self.applications), f"step group '{self.name}': application")
        if application not in self.applications:
            raise AppError(f"step group '{self.name}' holds no such application.")
        ordered = [one for one in self.applications if one is not application]
        ordered.insert(position, application)
        self.applications = tuple(ordered)
        self.workflow.renumber()

    def configured_definition(self) -> dict[str, Any]:
        """Group membership and execution policy; application settings stay on their owner."""
        return {"name": self.name,
                "mode": self.mode, "max_parallel": self.max_parallel,
                "applications": [one.name for one in self.applications]}

    def projection(self) -> dict[str, Any]:
        """References to the same Application instances the Workflow presents."""
        return {"name": self.name, "ordinal": self.ordinal,
                "mode": self.mode, "max_parallel": self.max_parallel,
                "form": self.form(),
                "applications": [{"ordinal": one.ordinal, "name": one.name,
                                  "application": one.application.name,
                                  "steps": [step.ordinal for step in one.steps]}
                                 for one in self.applications]}


class Workflow:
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
        execution = (self.config or {}).get("execution") or {}
        self._explicit_groups = "groups" in execution
        self.groups: tuple[WorkflowStepGroup, ...] = self._hydrate_groups(
            execution.get("groups"), processes)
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
        for process in self.processes:
            process.workflow = self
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
        self._map_layout_enabled = False
        self._map_layout_state: Optional[dict[str, Any]] = None

    @property
    def processes(self) -> tuple[WorkflowProcess, ...]:
        """The existing application-instance view, derived from group ownership."""
        return tuple(one for group in self.groups for one in group.applications)

    def _hydrate_groups(self, configured: Any,
                        processes: Sequence[WorkflowProcess]) -> tuple[WorkflowStepGroup, ...]:
        """Resolve declared membership to the existing Application instances."""
        if not self._explicit_groups:
            return (WorkflowStepGroup(self, self.name, 1, processes),)
        if not isinstance(configured, list):
            raise AppError(f"workflow '{self.name}': execution.groups must be a list.")
        groups: list[WorkflowStepGroup] = []
        assigned: set[int] = set()
        names: set[str] = set()
        for at, entry in enumerate(configured, start=1):
            if (not isinstance(entry, Mapping)
                    or not {"name", "applications"} <= set(entry)
                    or set(entry) - {"name", "applications", "mode", "max_parallel"}):
                raise AppError(f"workflow '{self.name}': a group states name and applications.")
            name = entry["name"]
            if not isinstance(name, str) or not name.strip() or name in names:
                raise AppError(f"workflow '{self.name}': group names must be nonblank and unique.")
            members = entry["applications"]
            if not isinstance(members, list) or any(not isinstance(one, str) for one in members):
                raise AppError(f"step group '{name}': applications must name existing instances.")
            held: list[WorkflowProcess] = []
            for member in members:
                matches = [one for one in processes if one.name == member]
                if len(matches) != 1 or id(matches[0]) in assigned:
                    raise AppError(f"step group '{name}': application '{member}' is missing, "
                                   "ambiguous or already grouped.")
                assigned.add(id(matches[0]))
                held.append(matches[0])
            groups.append(WorkflowStepGroup(self, name, at, held,
                                            mode=entry.get("mode", "sequential"),
                                            max_parallel=entry.get("max_parallel", 1)))
            names.add(name)
        if len(assigned) != len(processes):
            raise AppError(f"workflow '{self.name}': every application must belong to one group.")
        if tuple(one for group in groups for one in group.applications) != tuple(processes):
            raise AppError(f"workflow '{self.name}': group membership must preserve "
                           "the configured application order.")
        return tuple(groups)

    def group(self, name: str) -> WorkflowStepGroup:
        """The held group of this name, without constructing another object."""
        found = next((one for one in self.groups if one.name == name), None)
        if found is None:
            raise AppError(f"workflow '{self.name}' holds no step group '{name}'.")
        return found

    def add_group(self, name: str) -> WorkflowStepGroup:
        """Add an empty working group; the existing Workflow Save persists it."""
        self.refuse_edit_while_directing()
        if any(one.name == name for one in self.groups):
            raise AppError(f"workflow '{self.name}' already has step group '{name}'.")
        group = WorkflowStepGroup(self, name, len(self.groups) + 1, ())
        self.groups += (group,)
        self._explicit_groups = True
        self._changed()
        return group

    def remove_group(self, name: str) -> None:
        """Remove an empty group without implicitly deleting its applications."""
        self.refuse_edit_while_directing()
        group = self.group(name)
        if group.applications or len(self.groups) == 1:
            raise AppError(f"step group '{name}' must be empty and not the last group.")
        self.groups = tuple(one for one in self.groups if one is not group)
        self._explicit_groups = True
        self.renumber()

    def move_group(self, name: str, to: int) -> None:
        """Move a group with its existing application instances and steps."""
        self.refuse_edit_while_directing()
        group = self.group(name)
        position = position_at(to, len(self.groups), f"workflow '{self.name}': group")
        ordered = [one for one in self.groups if one is not group]
        ordered.insert(position, group)
        self.groups = tuple(ordered)
        self._explicit_groups = True
        self.renumber()

    def bind_map_layout(self) -> None:
        """Enable the Workflow's saved map geometry through its existing Control."""
        self._map_layout_enabled = self.control is not None

    def _map_layout(self) -> dict[str, Any]:
        if not self._map_layout_enabled:
            raise ConfigError("This Workflow has no map persistence connection.")
        if self._map_layout_state is None:
            row = self.control.map_layout("workflow", {"workflow_id": self.workflow_id}, {})
            geometry = row["geometry"] if row else None
            self._map_layout_state = {"geometry": geometry, "saved": geometry,
                                      "revision": int(row["revision"]) if row else 0}
        return self._map_layout_state

    def edit_map_layout(self, geometry: dict[str, Any]) -> None:
        """Hold reported geometry independently of this Workflow's definition."""
        if not isinstance(geometry, dict) or not {"elements", "positions", "pan", "zoom"} <= geometry.keys():
            raise ConfigError("A Workflow map edit requires its graph geometry.")
        # ``routes``: the reader's routing of the lines they moved (#1426), by line id.
        if geometry.keys() - {"elements", "positions", "pan", "zoom", "viewport", "routes"}:
            raise ConfigError("A Workflow map layout contains geometry only.")
        self._map_layout()["geometry"] = deepcopy(geometry)
        self._changed()

    def save_map_layout(self) -> None:
        """Persist only this Workflow's held map geometry and recover its revision."""
        held = self._map_layout()
        if held["geometry"] is None:
            raise ConfigError("This Workflow has no map geometry to save.")
        subject = {"workflow_id": self.workflow_id}
        self.control.save_map_layout("workflow", subject, {}, held["geometry"], held["revision"])
        row = self.control.map_layout("workflow", subject, {})
        if row is None:
            raise ConfigError("The saved Workflow map layout could not be recovered.")
        held.update(geometry=row["geometry"], saved=row["geometry"], revision=int(row["revision"]))
        self._changed()

    def map_layout_projection(self) -> dict[str, Any]:
        """The map edit and Save this Workflow permits, projected as commands."""
        held = self._map_layout()
        actions = [{"role": {"act": "set", "on": "map_layout"},
                    "command": {"command": "operate", "object": "workflow",
                                "operation": "edit_map_layout", "arguments": {}},
                    "inputs": {"geometry": ["arguments", "geometry"]}}]
        if held["geometry"] is not None and held["geometry"] != held["saved"]:
            actions.append({"role": {"act": "save", "on": "map_layout"},
                            "command": {"command": "operate", "object": "workflow",
                                        "operation": "save_map_layout", "arguments": {}}})
        return {"key": f"workflow:{self.workflow_id}", "geometry": deepcopy(held["geometry"]),
                "revision": held["revision"], "actions": actions}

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
            AppError: When the rows are empty, the workflow is disabled, a
                process names an Application that is not present, or any
                object of the graph is refused.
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
        # As HttpOperation.hydrate refuses a disabled job: a disabled workflow
        # is never offered as a hydrated runnable workflow.
        if not first.get("workflow_enabled"):
            raise AppError(f"workflow '{name}' is disabled.")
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
        control = open_shared_control(ctx).shared_control
        if control is None:
            raise ConfigError(
                f"Workflow: this runtime has no control database to read workflow "
                f"{named} from."
            )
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
        workflow = cls.hydrate(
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
        if workflow_process_id is not None or workflow_step_id is not None:
            workflow.focus(
                workflow_process_id=workflow_process_id, workflow_step_id=workflow_step_id,
            )
        return workflow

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
        """Its definition and owned group controls through the existing editor."""
        selected = fixed_field("workflow.group", "Run group", self._selected.get("group", ""),
                               "Choose one group, or clear to run the selected workflow path.")
        selected.update(control="select", choices=["", *[one.name for one in self.groups]],
                        command={"command": "operate", "object": "workflow",
                                 "operation": "select", "arguments": {}},
                        value_input="arguments.group")
        return [definition_section("Workflow", [
            fixed_field("workflow.name", "name", self.name, "The workflow's name."),
            fixed_field("workflow.enabled", "enabled", self.enabled, "Whether it may run."),
            selected,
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
                    after: Optional[str] = None, group: Optional[str] = None) -> WorkflowProcess:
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
        if group is None and len(self.groups) != 1:
            raise AppError(f"workflow '{self.name}': select a group for the new application.")
        held = self.groups[0] if group is None else self.group(group)
        previous = None if after is None else self._process_named(after)
        if previous is not None and previous not in held.applications:
            raise AppError(f"step group '{held.name}' does not hold application '{after}'.")
        landed = (len(held.applications) if previous is None
                  else held.applications.index(previous) + 1)
        instantiated = self._applications.get(application)
        if instantiated is None:
            raise AppError(
                f"workflow '{self.name}': application '{application}' is not published "
                f"for this workflow.")
        process = WorkflowProcess(name=name, ordinal=0, application=instantiated,
                                  config=None, steps=())
        held.add_application(process, landed)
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
        group = next(one for one in self.groups if process in one.applications)
        group._remove_application(process)
        process.workflow = None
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
        process = self._process_named(name)
        position = position_at(to, len(self.processes), f"workflow '{self.name}': process")
        if self.processes.index(process) == position:
            return
        group = next(one for one in self.groups if process in one.applications)
        target = self.processes[position]
        if target not in group.applications:
            raise AppError(f"workflow '{self.name}': moving between step groups "
                           "requires an explicit group selection.")
        group.move_application(process, group.applications.index(target))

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
        moved = next((one for one in source.steps if one.id == step), None)
        if moved is None:
            raise AppError(f"process '{source.name}' holds no step '{step}'.")
        # By identity, as WorkflowProcess binds a step: the destination's application
        # must publish the very operation the step instantiates.
        if not any(moved.operation is one for one in destination.application.workflow_operations):
            raise AppError(
                f"workflow '{self.name}': process '{destination.name}' instantiates "
                f"application '{destination.application.name}', which does not publish "
                f"step '{step}''s operation '{moved.operation.name}'.")
        position = position_at(to, len(destination.steps) + 1,
                               f"process '{destination.name}': step")
        source.steps = tuple(one for one in source.steps if one is not moved)
        steps = list(destination.steps)
        steps.insert(position, moved)
        destination.steps = tuple(steps)
        moved.process = destination
        self.renumber()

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

        Processes are numbered 1.. in their order; steps 1.. Workflow-wide, each
        process's steps together and in their own order. ``steps`` follows.
        """
        for at, group in enumerate(self.groups, start=1):
            group.ordinal = at
        ordered = []
        for at, process in enumerate(self.processes, start=1):
            process.ordinal = at
            ordered.extend(process.steps)
        for at, step in enumerate(ordered, start=1):
            step.ordinal = at
        self.steps = {step.id: step for step in ordered}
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
        if self._explicit_groups:
            execution["groups"] = [one.configured_definition() for one in self.groups]
        config["execution"] = execution
        return {"config": config, "processes": [
            {
                "workflow_process_id": process.governed_id,
                "name": process.name,
                "application": process.application.name,
                "config": deepcopy(process.configured_config),
                "steps": [
                    {
                        "workflow_step_id": step.governed_id,
                        "name": step.id,
                        "operation": step.operation.name,
                        "process_name": step.process_name,
                        "label": step.label,
                        "settings": deepcopy(step.configured_settings),
                    }
                    for step in process.steps
                ],
            }
            for process in self.processes
        ]}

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
        if (len(saved["processes"]) != len(self.processes)
                or len(saved["steps"]) != len(steps)):
            raise AppError(
                f"workflow '{self.name}': the save answered {len(saved['processes'])} "
                f"processes and {len(saved['steps'])} steps for {len(self.processes)} "
                f"and {len(steps)}.")
        for process, governed in zip(self.processes, saved["processes"]):
            process.governed_id = governed
        for step, governed in zip(steps, saved["steps"]):
            step.governed_id = governed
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

        def commands(name: Optional[str] = None) -> list[dict[str, Any]]:
            # Run directs the selected path, or the whole Workflow where none is (#1735).
            offered = [{"id": "workflow_run",
                        "command": {"command": "direct", **self._selected}}]
            if name is not None:
                # Each part's path selections (#1735): they select and light a path for
                # review, and execute nothing. The selected one is pressed; pressing it
                # again clears the path, so Run directs the whole Workflow.
                for action, selector in (
                    ("workflow_run_to", "to_step"),
                    ("workflow_run_from", "from_step"),
                    ("workflow_run_only", "step"),
                ):
                    pressed = self._selected == {selector: name}
                    offered.append(
                        {"id": action, "role": {"act": "select", "on": "path"},
                         "pressed": pressed,
                         "command": {"command": "operate", "object": "workflow",
                                     "operation": "select",
                                     "arguments": {} if pressed else {selector: name}}})
            return offered + save

        return {
            "workflow": commands(),
            **{f"process:{process.ordinal}": commands(process.name)
               for process in self.processes},
            **{f"step:{step.ordinal}": commands(step.id) for step in self.steps.values()},
        }

    def relationships(self) -> list[dict[str, Any]]:
        """The held hierarchy and execution stages, including parallel barriers.

        A parallel group's applications are independent branches, each retaining
        its own step order. Its external continuation leaves the group, never an
        arbitrarily chosen last branch. This describes execution; it does not run it.
        """
        relationships: dict[tuple[str, str, str], dict[str, Any]] = {}

        def link(source: str, target: str, kind: str) -> dict[str, Any]:
            return relationships.setdefault((source, target, kind),
                                            {"source": source, "target": target, "kind": kind,
                                             "on_path": False})

        for group in self.groups:
            parent = f"group:{group.ordinal}" if group.mode == "parallel" else "workflow"
            if parent != "workflow":
                link("workflow", parent, "contains")
            for process in group.applications:
                owner = f"process:{process.ordinal}"
                link(parent, owner, "contains")
                for step in process.steps:
                    link(owner, f"step:{step.ordinal}", "contains")

        def execution(chosen: Sequence[WorkflowStep], selected: bool) -> None:
            admitted = set(chosen)
            stages: list[tuple[str, Sequence[WorkflowStep]]] = []

            def follows(before: tuple[str, Sequence[WorkflowStep]],
                        after: tuple[str, Sequence[WorkflowStep]]) -> None:
                edge = link(before[0], after[0], "precedes")
                if selected:
                    edge["on_path"] = True
                    states = [self._path_state(one) for one in before[1]]
                    edge["state"] = ("NOT RUN" if "NOT RUN" in states
                                     else self._path_state(after[1][0]))

            for group in self.groups:
                branches = [[one for one in process.steps if one in admitted]
                            for process in group.applications]
                branches = [branch for branch in branches if branch]
                if not branches:
                    continue
                if group.mode == "parallel":
                    stages.append((f"group:{group.ordinal}",
                                   [one for branch in branches for one in branch]))
                    for branch in branches:
                        for before, after in zip(branch, branch[1:]):
                            follows((f"step:{before.ordinal}", [before]),
                                    (f"step:{after.ordinal}", [after]))
                else:
                    stages.extend((f"step:{one.ordinal}", [one])
                                  for branch in branches for one in branch)
            if stages:
                follows(("workflow", []), stages[0])
            for before, after in zip(stages, stages[1:]):
                follows(before, after)

        # With no explicit selection Run directs the whole Workflow; display
        # exactly that effective path without changing the selection itself.
        execution(list(self.steps.values()), not self._direction_steps)
        if self._direction_steps:
            execution(self._direction_steps, True)
        return list(relationships.values())

    def _path_state(self, step: WorkflowStep) -> str:
        """A release-path endpoint's state in this direction, owned by its Step."""
        return step.state if step in self._observed_steps else "PENDING"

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
                "name": self.name,
                # Its map's title (#1720): its own name and the type of map it is, presented
                # by the shared MapPanel as every map's title is.
                "title": {"name": self.name, "map_type": "Workflow Map"},
                "enabled": self.enabled,
                **({"layout": self.map_layout_projection()} if self._map_layout_enabled else {}),
                # Its live settings, as configured ({} intact) and as resolved (#1325),
                # read from the object as every other field here is.
                "config": _configured_and_resolved(self.configured_config, self.config),
                # What its editor draws, stated whole by the object (#1325).
                "facts": self.facts(),
                "fields": self.fields(),
                "form": self.form(),
                "actions": self.actions(),
                "relationships": self.relationships(),
                "groups": [group.projection() for group in self.groups],
                "state": self.state,
                # On the selected path (#1735): it holds a step Run will release.
                "on_path": bool(self._direction_steps),
                # The part this Workflow is opened at (backlog 1126), None when whole.
                "focus": None if self.focused_process is None else {
                    "process": self.focused_process.ordinal,
                    "step": None if self.focused_step is None else self.focused_step.id,
                },
                "processes": [
                    {
                        "ordinal": process.ordinal,
                        "name": process.name,
                        "application": process.application.name,
                        "application_icon": process.application.icon,
                        # On the selected path (#1735): it holds a step Run will release.
                        "on_path": any(step in self._direction_steps
                                       for step in process.steps),
                        "config": _configured_and_resolved(process.configured_config,
                                                           process.config),
                        "facts": process.facts(),
                        "fields": process.fields(),
                        "form": process.form(),
                        "steps": [
                            {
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
                                "apply_only": step.apply_only,
                                "always_run": step.always_run,
                                "state": step.state,
                                # On the selected path (#1735): a step Run will release.
                                "on_path": step in self._direction_steps,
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
        group: Optional[str] = None,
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
        group : str | None
            Run this group's steps only; cannot be combined with a step path.
        metadata : dict | None
            Seeded into this direction's ``metadata``, which its Step Runs share.

        Identifiers resolve against each step's ``id``, ``label`` or
        ``process_name``; no match or more than one fails closed.

        Returns
        -------
        str | None
            The direction's outcome: ``SUCCEEDED``, or ``FAILED`` when a released
            step failed; None for a disabled Workflow, which is recorded as
            refused and releases nothing.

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
                                   from_step=from_step, to_step=to_step, group=group,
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
        group: Optional[str] = None,
    ) -> Optional[str]:
        """The release itself, while this Workflow is RUNNING (see :meth:`direct`)."""
        name = self.name
        # Being switched off is a governed outcome, reported as a refused run.
        if self.enabled is False:
            return self._refused(ctx, apply=apply)

        steps = list(self.steps.values())
        selected = self._select(steps, step=step, from_step=from_step, to_step=to_step,
                                group=group)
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

            # The first failure, captured once: the reason ordinary steps stopped.
            # A later always_run failure records itself without replacing it. In a
            # parallel group several steps settle at once, so it is set under a lock.
            first_failure: dict[str, Any] | None = None
            failure_guard = threading.Lock()

            def release(one: WorkflowStep) -> None:
                """Release one step, or hold it back, exactly as the ordered walk does."""
                nonlocal first_failure
                # The step's indent level: workflow-step semantic level 5.
                run_log.set_nest_level("workflow_step")
                with failure_guard:
                    failed_before = first_failure is not None
                # A terminal run-time rule holds the step back: an earlier failure
                # (unless always_run), an Off toggle, or apply_only in a dry run. It is never
                # released; the Step records its NOT RUN transition through its own Run.
                if not one.enabled or (failed_before and not one.always_run) or (
                    not apply and one.apply_only
                ):
                    _logger.info("workflow '%s' step '%s' not released.", name, one.id)
                    one.not_released(
                        control=self.control, parent_run_id=self.run_id, log=run_log,
                        apply=apply, data=data, metadata=shared_metadata, workflow_name=name,
                    )
                    return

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
                if child.status == FAILED:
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

            def release_member(member: Sequence[WorkflowStep]) -> None:
                """One application of a parallel group: its steps in order."""
                for one in member:
                    release(one)

            # Which parallel group each step belongs to (#1989). A group's
            # applications keep the configured order, so its steps are contiguous
            # in the ordered walk and the group is released where its first step is.
            parallel_group = {
                id(one): held
                for held in self.groups if held.mode == "parallel"
                for application in held.applications for one in application.steps
            }
            released_groups: set[int] = set()
            for index, one in enumerate(steps):
                if index not in selected:
                    continue
                held = parallel_group.get(id(one))
                if held is None:
                    release(one)
                    continue
                if id(held) in released_groups:
                    continue
                released_groups.add(id(held))
                self._release_parallel(held, steps, selected, release_member)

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

    def _release_parallel(
        self,
        held: WorkflowStepGroup,
        steps: Sequence[WorkflowStep],
        selected: Iterable[int],
        release_member: Callable[[Sequence[WorkflowStep]], None],
    ) -> None:
        """Release one parallel group: its applications at once, up to ``max_parallel``.

        Each application of the group runs its own selected steps in order, on its
        own thread, through the same
        release rules as the ordered walk. The walk continues only when every
        application has finished, so a later step (resolution) starts after all of
        them. A step that refused before running is raised once every application
        has finished.

        Parameters
        ----------
        held : WorkflowStepGroup
            The parallel group, with its applications and ``max_parallel``.
        steps : Sequence[WorkflowStep]
            The Workflow's steps in their declared order.
        selected : Iterable[int]
            Indexes of the steps this direction selected.
        release_member : Callable
            Releases one application's selected steps, in order.
        """
        chosen = {id(steps[index]) for index in selected}
        members = [
            member for member in (
                tuple(one for one in application.steps if id(one) in chosen)
                for application in held.applications
            ) if member
        ]
        if not members:
            return
        _logger.info(
            "workflow '%s' group '%s' releases %d applications, at most %d at once.",
            self.name, held.name, len(members), held.max_parallel,
        )
        with ThreadPoolExecutor(max_workers=held.max_parallel,
                                thread_name_prefix=f"workflow-{held.name}") as pool:
            futures = [pool.submit(release_member, member) for member in members]
        raised = [future.exception() for future in futures if future.exception() is not None]
        if raised:
            raise raised[0]

    # -- selection ------------------------------------------------------------

    def select(
        self,
        step: Optional[str] = None,
        from_step: Optional[str] = None,
        to_step: Optional[str] = None,
        group: Optional[str] = None,
    ) -> None:
        """Select a run path for review (#1735), executing nothing; no selector clears it.

        The selection resolves exactly as :meth:`direct` resolves it (``_select``, fail
        closed) and is held: its steps are the route the relationships light and the
        steps the projection states ``on_path``, each PENDING until a direction observes
        it, and its selectors are what Run directs. Cleared, nothing is lit and Run
        directs the whole Workflow.

        Raises
        ------
        AppError
            While a direction is running, or on an invalid or unresolvable selection.
        """
        if self.directing:
            raise AppError(f"workflow '{self.name}' is running: no path is selected meanwhile.")
        steps = list(self.steps.values())
        if step is None and from_step is None and to_step is None and group in (None, ""):
            self._selected = {}
            self._direction_steps = ()
            self._observed_steps.clear()
            self._changed()
            return
        selected = self._select(steps, step=step, from_step=from_step, to_step=to_step,
                                group=group)
        self._selected = {key: value for key, value in
                          (("step", step), ("from_step", from_step), ("to_step", to_step),
                           ("group", group))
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
        group: Optional[str] = None,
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
        """
        name = self.name
        total = len(steps)
        if group is not None:
            if step is not None or from_step is not None or to_step is not None:
                raise AppError(f"workflow '{name}': group cannot be combined with a step path.")
            held = self.group(group)
            return {index for index, one in enumerate(steps) if one.process in held.applications}
        if step is not None and (from_step is not None or to_step is not None):
            raise AppError(
                f"workflow '{name}': 'step' cannot be combined with 'from_step'/'to_step'."
            )
        if step is None and from_step is None and to_step is None:
            return set(range(total))

        if step is not None:
            for process in self.processes:
                if process.name == step and process.steps:
                    return {index for index, one in enumerate(steps) if one.process is process}
            return {self._resolve_index(steps, step)}

        start = self._resolve_span(steps, from_step)[0] if from_step is not None else 0
        end = self._resolve_span(steps, to_step)[1] if to_step is not None else total - 1
        if start > end:
            raise AppError(
                f"workflow '{name}': from_step '{from_step}' resolves after to_step "
                f"'{to_step}' (empty range)."
            )
        return set(range(start, end + 1))

    def _resolve_span(self, steps: list[WorkflowStep], identifier: str) -> tuple[int, int]:
        """The first and last step index ``identifier`` stands for, as a range endpoint.

        One of this Workflow's processes, by name: its first and last step in
        release order. Otherwise the one step it matches. A range concern only:
        it does not define a process's membership (see :meth:`_select`).
        """
        for process in self.processes:
            if process.name == identifier and process.steps:
                indices = [index for index, one in enumerate(steps) if one.process is process]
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
            f"workflow '{name}' is disabled and was not executed. Set "
            f"'enabled: true' on the workflow definition to run it."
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
