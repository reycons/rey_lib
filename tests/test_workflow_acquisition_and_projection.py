"""A Workflow acquired by its id, and the snapshot it shows (backlog 970 follow-on).

The Console's Workflow panel opens with the workflow's control.workflow id and
holds the canonical Workflow for as long as it is open. ``from_governed`` takes
that id through the installation-wide governed read; ``projection`` answers from
the hydrated graph and reads nothing.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from rey_lib.config.applications import Application, ApplicationOperation
from rey_lib.errors.error_utils import AppError, ConfigError
from rey_lib.workflow import workflow as workflow_module
from rey_lib.workflow.workflow import Workflow
from rey_lib.workflow.workflow_process import WorkflowProcess
from rey_lib.workflow.workflow_step import WorkflowStep


class _Control:
    """Answers the governed read and counts it."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows, self.calls = rows, []

    def workflow(self, installation: str, workflow_name: str | None = None) -> list[dict[str, Any]]:
        self.calls.append((installation, workflow_name))
        return [row for row in self.rows
                if workflow_name is None or row["workflow_name"] == workflow_name]


def _acquire(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]],
             *args: Any, **kwargs: Any) -> tuple[list[Any], _Control]:
    """Call from_governed with the read and the hydration stubbed; return what hydrated."""
    control = _Control(rows)
    hydrated: list[Any] = []
    monkeypatch.setattr(workflow_module, "open_shared_control",
                        lambda ctx: SimpleNamespace(shared_control=control))
    monkeypatch.setattr(Workflow, "hydrate", classmethod(
        lambda cls, given, **_: hydrated.append(list(given)) or "hydrated"))
    ctx = SimpleNamespace(installation=SimpleNamespace(name="admin"), applications=())
    assert Workflow.from_governed(ctx, *args, **kwargs) == "hydrated"
    return hydrated, control


ROWS = [
    {"workflow_id": 15, "workflow_name": "code_index", "workflow_step_name": "a"},
    {"workflow_id": 15, "workflow_name": "code_index", "workflow_step_name": "b"},
    {"workflow_id": 14, "workflow_name": "other", "workflow_step_name": "c"},
]


def test_by_id_hydrates_that_workflows_rows_from_the_installation_wide_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hydrated, control = _acquire(monkeypatch, ROWS, workflow_id=15)

    assert control.calls == [("admin", None)]
    assert [row["workflow_step_name"] for row in hydrated[0]] == ["a", "b"]


def test_an_id_as_text_names_the_same_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    hydrated, _ = _acquire(monkeypatch, ROWS, workflow_id="15")

    assert len(hydrated[0]) == 2


def test_by_name_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    hydrated, control = _acquire(monkeypatch, ROWS, "code_index")

    assert control.calls == [("admin", "code_index")]
    assert len(hydrated[0]) == 2


def test_an_unknown_id_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ConfigError, match="has no workflow id 99"):
        _acquire(monkeypatch, ROWS, workflow_id=99)


@pytest.mark.parametrize("args, kwargs", [((), {}), (("code_index",), {"workflow_id": 15})],
                         ids=["neither", "both"])
def test_exactly_one_identity_is_required(args: tuple, kwargs: dict) -> None:
    with pytest.raises(ConfigError, match="exactly one"):
        Workflow.from_governed(SimpleNamespace(), *args, **kwargs)


def _workflow() -> Workflow:
    """A hydrated-shaped graph: two steps of one process."""
    application = Application(name="app", icon="app.app", workflow_operations=(
        ApplicationOperation(name="load", contract_definition={}),
        ApplicationOperation(name="check", contract_definition={}),
    ))
    steps = [
        WorkflowStep(id="s1", process_name="p", label="One", ordinal=1, application=application,
                     operation_name="load", approved={"load": lambda *_: None}, settings={},
                     apply_only=True),
        WorkflowStep(id="s2", process_name="p", label="Two", ordinal=2, application=application,
                     operation_name="check", approved={"check": lambda *_: None}, settings={}),
    ]
    process = WorkflowProcess(name="p", ordinal=1, application=application, config=None,
                              steps=steps)
    return Workflow(workflow_id=1, name="code_index", enabled=True, config=None,
                    processes=[process], control=object())


def test_the_projection_is_the_hydrated_hierarchy_and_reads_nothing() -> None:
    projection = _workflow().projection(object())
    projection.pop("relationships")
    actions = projection.pop("actions")
    # Each object's editor (facts, fields, form) is asserted on its own below.
    forms = [projection.pop("form"), *(one.pop("form") for one in projection["processes"]),
             *(step.pop("form") for one in projection["processes"] for step in one["steps"])]
    for owner in [projection, *projection["processes"],
                  *(step for one in projection["processes"] for step in one["steps"])]:
        owner.pop("fields")
    assert [section["label"] for section in forms[0]] == ["Workflow"]
    assert [section["label"] for section in forms[1]] == ["Workflow", "app settings"]
    assert [section["label"] for section in forms[2]] == ["Workflow", "app · load"]
    assert set(actions) == {"workflow", "process:1", "step:1", "step:2"}
    # No presentation (#1215): the Workflow's governed subject's, never its own.
    assert projection == {
        "name": "code_index",
        # Its map's title (#1720).
        "title": {"name": "code_index", "map_type": "Workflow Map"},
        "enabled": True,
        # Its live configuration, as configured and as resolved (#1325).
        "config": {"configured": {}, "resolved": {}},
        "facts": [{"label": "Workflow", "value": "code_index"}],
        "state": "IDLE",
        # No path selected (#1735): nothing on it.
        "on_path": False,
        "released": None,
        "focus": None,
        "processes": [
            {
                "ordinal": 1,
                "name": "p",
                "application": "app",
                "application_icon": "app.app",
                "on_path": False,
                "config": {"configured": {}, "resolved": {}},
                "facts": [{"label": "Process", "value": "p"}, {"label": "Application", "value": "app"}],
                "steps": [
                    {"ordinal": 1, "id": "s1", "operation": "load",
                     "settings": {"configured": {}, "resolved": {}},
                     "facts": [{"label": "Step", "value": "1  s1"},
                               {"label": "Operation", "value": "load"},
                               {"label": "Process", "value": "p"}],
                     "apply_only": True, "always_run": False,
                     "state": "PENDING", "on_path": False, "run_id": None},
                    {"ordinal": 2, "id": "s2", "operation": "check",
                     "settings": {"configured": {}, "resolved": {}},
                     "facts": [{"label": "Step", "value": "2  s2"},
                               {"label": "Operation", "value": "check"},
                               {"label": "Process", "value": "p"}],
                     "apply_only": False, "always_run": False,
                     "state": "PENDING", "on_path": False, "run_id": None},
                ],
            },
        ],
    }


def test_the_projection_is_a_copy_not_a_path_into_the_workflow() -> None:
    workflow = _workflow()
    projection = workflow.projection(object())
    projection["processes"][0]["steps"].clear()
    projection["processes"].clear()

    assert len(workflow.projection(object())["processes"][0]["steps"]) == 2


def test_one_act_at_a_time() -> None:
    workflow = _workflow()

    with workflow.act():
        # Re-entrant, as the transport takes the projection inside the act.
        assert workflow.projection(object())["name"] == "code_index"


def test_workflow_supplies_existing_commands_for_every_display_subject() -> None:
    actions = _workflow().projection(object())["actions"]
    assert actions["workflow"] == [{"id": "workflow_run", "command": {"command": "direct"}}]
    path = {"act": "select", "on": "path"}

    def select(selector: str, name: str) -> dict[str, Any]:
        return {"command": "operate", "object": "workflow", "operation": "select",
                "arguments": {selector: name}}

    for subject, name in [("process:1", "p"), ("step:1", "s1"), ("step:2", "s2")]:
        # Each part's path selections (#1735) select a path; only Run directs.
        assert actions[subject] == [
            {"id": "workflow_run", "command": {"command": "direct"}},
            {"id": "workflow_run_to", "role": path, "pressed": False,
             "command": select("to_step", name)},
            {"id": "workflow_run_from", "role": path, "pressed": False,
             "command": select("from_step", name)},
            {"id": "workflow_run_only", "role": path, "pressed": False,
             "command": select("step", name)},
        ]


def test_a_selected_path_is_lit_for_review_and_run_directs_it() -> None:
    workflow = _workflow()
    projection = workflow.projection(object())

    workflow.select(to_step="s1")

    # Nothing ran: no step was released, every step keeps its state.
    assert workflow.released is None
    assert [step.state for step in workflow.steps.values()] == [
        step["state"] for process in projection["processes"] for step in process["steps"]]
    # The path is lit through the existing relationships: its entry, PENDING.
    lit = [one for one in workflow.relationships() if "state" in one]
    assert lit == [
        {"source": "workflow", "target": "process:1", "kind": "contains", "state": "PENDING"},
        {"source": "process:1", "target": "step:1", "kind": "contains", "state": "PENDING"},
    ]
    # Run directs exactly the selected path, from every subject.
    assert all(listed[0] == {"id": "workflow_run",
                             "command": {"command": "direct", "to_step": "s1"}}
               for listed in workflow.actions().values())
    # The steps Run will release are stated on the path; the others are not. The Workflow
    # and the process holding them are on it too.
    projected = workflow.projection(object())
    steps = [step for process in projected["processes"] for step in process["steps"]]
    assert [step["on_path"] for step in steps] == [True, False]
    assert projected["on_path"] is True
    assert [process["on_path"] for process in projected["processes"]] == [True]
    # The selected path selection is on, and pressing it again clears the path; the
    # others are off and select their own path.
    to_s1 = workflow.actions()["step:1"][1]
    assert (to_s1["pressed"], to_s1["command"]["arguments"]) == (True, {})
    from_s1 = workflow.actions()["step:1"][2]
    assert (from_s1["pressed"], from_s1["command"]["arguments"]) == (False, {"from_step": "s1"})


def test_clearing_the_selected_path_lights_nothing_and_run_directs_the_whole_workflow() -> None:
    workflow = _workflow()
    workflow.select(to_step="s1")

    workflow.select()

    assert not any("state" in one for one in workflow.relationships())
    projected = workflow.projection(object())
    steps = [step for process in projected["processes"] for step in process["steps"]]
    assert [step["on_path"] for step in steps] == [False, False]
    assert projected["on_path"] is False
    assert [process["on_path"] for process in projected["processes"]] == [False]
    assert all(listed[0] == {"id": "workflow_run", "command": {"command": "direct"}}
               for listed in workflow.actions().values())
    assert not any(one.get("pressed") for listed in workflow.actions().values() for one in listed)


def test_selecting_a_path_fails_closed_and_waits_for_a_running_direction() -> None:
    workflow = _workflow()

    with pytest.raises(AppError):
        workflow.select(step="s1", to_step="s2")
    with pytest.raises(AppError):
        workflow.select(step="missing")
    # A refused selection leaves Run directing the whole Workflow.
    assert workflow.actions()["workflow"] == [
        {"id": "workflow_run", "command": {"command": "direct"}}]

    workflow._running.acquire()
    try:
        with pytest.raises(AppError):
            workflow.select(step="s1")
    finally:
        workflow._running.release()


def test_relationships_project_hierarchy_and_execution_order() -> None:
    assert _workflow().projection(object())["relationships"] == [
        {"source": "workflow", "target": "process:1", "kind": "contains"},
        {"source": "process:1", "target": "step:1", "kind": "contains"},
        {"source": "process:1", "target": "step:2", "kind": "contains"},
        {"source": "step:1", "target": "step:2", "kind": "precedes"},
    ]


CHILD_ROWS = [
    {"workflow_id": 15, "workflow_name": "code_index", "workflow_process_id": 150,
     "workflow_step_id": 1501, "workflow_step_name": "a"},
    {"workflow_id": 15, "workflow_name": "code_index", "workflow_process_id": 150,
     "workflow_step_id": 1502, "workflow_step_name": "b"},
    {"workflow_id": 14, "workflow_name": "other", "workflow_process_id": 140,
     "workflow_step_id": 1401, "workflow_step_name": "c"},
]


def _acquire_focused(
    monkeypatch: pytest.MonkeyPatch, **kwargs: Any,
) -> tuple[list[Any], list[dict]]:
    """from_governed by a child id: what hydrated, and the focus the Workflow was asked for."""
    control = _Control(CHILD_ROWS)
    hydrated: list[Any] = []
    focused: list[dict] = []
    monkeypatch.setattr(workflow_module, "open_shared_control",
                        lambda ctx: SimpleNamespace(shared_control=control))
    monkeypatch.setattr(Workflow, "hydrate", classmethod(
        lambda cls, given, **_: hydrated.append(list(given)) or SimpleNamespace(
            focus=lambda **child: focused.append(child))))
    ctx = SimpleNamespace(installation=SimpleNamespace(name="admin"), applications=())
    Workflow.from_governed(ctx, **kwargs)
    return hydrated, focused


class TestAProcessOrStepNamesItsWorkflow:
    """The governed read places a child in its workflow; nothing else restates it (1126)."""

    def test_a_process_id_hydrates_the_workflow_holding_it_and_focuses_it(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        hydrated, focused = _acquire_focused(monkeypatch, workflow_process_id=150)

        assert [row["workflow_step_name"] for row in hydrated[0]] == ["a", "b"]
        assert focused == [{"workflow_process_id": 150, "workflow_step_id": None}]

    def test_a_step_id_hydrates_the_workflow_holding_it_and_focuses_it(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        hydrated, focused = _acquire_focused(monkeypatch, workflow_step_id="1401")

        assert [row["workflow_step_name"] for row in hydrated[0]] == ["c"]
        assert focused == [{"workflow_process_id": None, "workflow_step_id": "1401"}]

    def test_an_unknown_child_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with pytest.raises(ConfigError, match="has no workflow step id 9"):
            _acquire_focused(monkeypatch, workflow_step_id=9)

    @pytest.mark.parametrize("kwargs", [
        {"workflow_id": 15, "workflow_process_id": 150},
        {"workflow_process_id": 150, "workflow_step_id": 1501},
    ], ids=["workflow-and-process", "process-and-step"])
    def test_two_identities_are_refused_not_ranked(self, kwargs: dict) -> None:
        with pytest.raises(ConfigError, match="exactly one"):
            Workflow.from_governed(SimpleNamespace(), **kwargs)


def _focusable() -> Workflow:
    """The same graph, its process and steps carrying governed ids."""
    workflow = _workflow()
    (process,) = workflow.processes
    process.governed_id = 150
    for governed, step in zip((1501, 1502), process.steps):
        step.governed_id = governed
    return workflow


class TestTheWorkflowIsOpenedAtOneOfItsParts:
    def test_a_focused_step_projects_its_process_and_its_id(self) -> None:
        workflow = _focusable()

        workflow.focus(workflow_step_id=1502)

        assert workflow.projection(None)["focus"] == {"process": 1, "step": "s2"}

    def test_a_focused_process_projects_no_step(self) -> None:
        workflow = _focusable()

        workflow.focus(workflow_process_id="150")

        assert workflow.projection(None)["focus"] == {"process": 1, "step": None}

    def test_a_part_it_does_not_hold_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="holds no step 9"):
            _focusable().focus(workflow_step_id=9)

    def test_focus_names_exactly_one_part(self) -> None:
        with pytest.raises(ConfigError, match="exactly one"):
            _focusable().focus(workflow_process_id=150, workflow_step_id=1501)


# -- its definition (#1199 S3): the domain read, independent of presentation --


def test_the_definition_is_what_the_workflow_is_and_where_it_stands() -> None:
    assert _workflow().definition() == {
        "workflow_id": 1,
        "name": "code_index",
        "enabled": True,
        "state": "IDLE",
        "released": None,
        "processes": [
            {
                "ordinal": 1,
                "name": "p",
                "application": "app",
                "steps": [
                    {"ordinal": 1, "id": "s1", "operation": "load",
                     "apply_only": True, "always_run": False,
                     "state": "PENDING", "run_id": None},
                    {"ordinal": 2, "id": "s2", "operation": "check",
                     "apply_only": False, "always_run": False,
                     "state": "PENDING", "run_id": None},
                ],
            },
        ],
    }


def test_the_definition_carries_no_presentation_and_no_configuration() -> None:
    workflow = _focusable()
    workflow.focus(workflow_step_id=workflow.steps["s2"].governed_id)
    definition = workflow.definition()

    assert not {"panel_type", "actions", "relationships", "focus"} & set(definition)
    step = definition["processes"][0]["steps"][0]
    assert not {"settings", "contract", "label", "process_name"} & set(step)


def test_the_definition_is_a_copy_read_under_one_act() -> None:
    workflow = _workflow()
    with workflow.act():
        definition = workflow.definition()
    definition["processes"][0]["steps"].clear()

    assert len(workflow.definition()["processes"][0]["steps"]) == 2
