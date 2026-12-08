"""A part holds a governed identity only where its definition is governed (#2541, D1).

Contract (owner decision on #2541): CLI input is authored, never governed. A part hydrated
from it holds no governed id, whatever the input supplies, and the input still runs; a
governed definition keeps every governed id it states. The Workflow states which its
definition is, and each part reads it from the Workflow it is hydrated within.
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rey_lib.config.applications import Application, ApplicationOperation
from rey_lib.workflow.workflow import Workflow
from tests.conftest import make_db_run_log
from tests.support.workflow_runs import RecordingControl

_SCHEMA = "https://json-schema.org/draft/2020-12/schema"

#: A definition entry that states a governed id on every kind of part.
_STATED = {
    "enabled": True, "config": {},
    "processes": [{
        "name": "p", "application": "app", "enabled": True, "config": None,
        "workflow_process_id": 205,
        "steps": [
            {"type": "group", "name": "g", "mode": "sequential", "enabled": True,
             "workflow_step_group_id": 77,
             "steps": [{"name": "inner", "operation": "load", "settings": {},
                        "apply_only": False, "always_run": False, "enabled": True,
                        "workflow_step_id": 904}]},
            {"name": "s", "operation": "load", "settings": {}, "apply_only": False,
             "always_run": False, "enabled": True, "workflow_step_id": 903}]}]}


class _Definition(RecordingControl):
    """A control whose stored definition holds no process."""

    def workflow_definition(self, installation: str, **identity: Any) -> list[dict[str, Any]]:
        """The one stored Workflow, empty."""
        return [{"workflow_id": 21, "workflow_name": "wf", "definition": {"processes": []}}]


@pytest.fixture()
def application() -> Application:
    """An Application publishing the operation ``load``."""
    operation = ApplicationOperation(
        name="load", contract_definition={"$schema": _SCHEMA, "type": "object"})
    return Application(name="app", workflow_operations=(operation,),
                       approved_implementations={"load": lambda *_: None})


def _ids(workflow: Workflow) -> tuple[Any, ...]:
    """The governed ids of the process, the group and the two steps, as they are held."""
    process = workflow.processes[0]
    group = process.path[0]
    return (process.governed_id, group.governed_id, group.members[0].governed_id,
            workflow.steps["s"].governed_id)


def test_cli_input_that_states_governed_ids_gives_no_part_a_governed_id(
        application: Application, tmp_path: Path) -> None:
    context = SimpleNamespace(
        shared_control=_Definition(), installation=SimpleNamespace(name="review"),
        applications=(application,))

    workflow = Workflow.from_configuration(
        context, "wf", deepcopy(_STATED), log=make_db_run_log(tmp_path))

    assert workflow.workflow_id == 21
    assert _ids(workflow) == (None, None, None, None)
    assert [one.id for one in workflow.steps.values()] == ["inner", "s"]


def test_cli_input_without_governed_ids_behaves_as_it_does(
        application: Application, tmp_path: Path) -> None:
    context = SimpleNamespace(
        shared_control=_Definition(), installation=SimpleNamespace(name="review"),
        applications=(application,))
    stated = deepcopy(_STATED)
    stated["processes"][0].pop("workflow_process_id")
    stated["processes"][0]["steps"][0].pop("workflow_step_group_id")
    stated["processes"][0]["steps"][0]["steps"][0].pop("workflow_step_id")
    stated["processes"][0]["steps"][1].pop("workflow_step_id")

    workflow = Workflow.from_configuration(
        context, "wf", stated, log=make_db_run_log(tmp_path))

    assert _ids(workflow) == (None, None, None, None)


def test_a_governed_definition_keeps_every_governed_id_it_states(
        application: Application, tmp_path: Path) -> None:
    workflow = Workflow.hydrate(
        deepcopy(_STATED), workflow_id=21, name="wf", applications=[application],
        control=RecordingControl(), runtime=SimpleNamespace(),
        log=make_db_run_log(tmp_path))

    assert _ids(workflow) == (205, 77, 904, 903)
