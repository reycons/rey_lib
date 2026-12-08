"""An edit clears a selection only when the Workflow refuses its selector (#2547, D3).

Contract (owner decision D3 on #2545): a selector refusal is distinguishable from an unrelated
AppError; the Workflow alone interprets a selector and invalidates its held selection; a
selection is cleared only on an explicit selector refusal, the whole range when either endpoint
is refused, and an unrelated error propagates from the edit without clearing any selection.
The selection is read as a reviewer reads it: the pressed path selection, and the part on the
lit path.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rey_lib.config.applications import Application, ApplicationOperation
from rey_lib.errors.error_utils import AppError
from rey_lib.workflow.workflow import Workflow
from tests.conftest import make_db_run_log

_SCHEMA = "https://json-schema.org/draft/2020-12/schema"


@pytest.fixture()
def workflow(tmp_path: Path) -> Workflow:
    """A Workflow of three processes, ``p1``, ``p2`` and ``p3``, each holding the step
    ``s1``, ``s2`` and ``s3``."""
    operation = ApplicationOperation(
        name="load",
        contract_definition={
            "$schema": _SCHEMA, "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1}},
        },
        contract_sample={"limit": 3})
    application = Application(
        name="app", workflow_operations=(operation,),
        approved_implementations={"load": lambda *_: None})
    context = SimpleNamespace(
        shared_control=SimpleNamespace(
            workflow_definition=lambda installation, **identity: [
                {"workflow_id": 21, "workflow_name": "wf", "definition": {"processes": []}}]),
        installation=SimpleNamespace(name="review"), applications=(application,))
    configuration = {"processes": [
        {"name": f"p{number}", "application": "app", "steps": [
            {"name": f"s{number}", "operation": "load", "settings": {"limit": 3},
             "apply_only": False, "always_run": False}]}
        for number in (1, 2, 3)]}
    return Workflow.from_configuration(
        context, "wf", configuration, log=make_db_run_log(tmp_path))


def _only_selected(workflow: Workflow, name: str) -> bool:
    """Whether the Workflow presses 'run only' for the part ``name``."""
    return next(one for one in workflow.path_selections(name)
                if one["id"] == "workflow_run_only")["pressed"]


class TestAnEditClearsASelectionItRefuses:
    """A selection the edit leaves unresolvable is cleared."""

    def test_a_selected_step_whose_process_is_removed_is_cleared(
            self, workflow: Workflow) -> None:
        workflow.select(step="s2")
        assert _only_selected(workflow, "s2")

        workflow.remove_process("p2")

        assert not _only_selected(workflow, "s2")

    def test_a_range_is_cleared_whole_when_one_endpoint_is_refused(
            self, workflow: Workflow) -> None:
        workflow.select(from_step="s2", to_step="s3")
        assert not workflow.on_path(workflow.member("p1"))

        workflow.remove_process("p3")

        assert workflow.on_path(workflow.member("p1"))
        assert workflow.on_path(workflow.member("p2"))

    def test_a_valid_selection_survives_an_edit_that_leaves_it_resolvable(
            self, workflow: Workflow) -> None:
        workflow.select(step="s1")

        workflow.remove_process("p3")

        assert _only_selected(workflow, "s1")


class TestAnUnrelatedErrorClearsNoSelection:
    """An AppError that is no refusal of the selector propagates from the edit."""

    def test_the_error_propagates_and_the_selection_is_kept(
            self, workflow: Workflow, monkeypatch: pytest.MonkeyPatch) -> None:
        workflow.select(step="s2")

        def failing(identifier: str) -> Any:
            """A cause outside selector interpretation, raised while a part is named."""
            raise AppError("not a selector refusal")

        with monkeypatch.context() as patched:
            patched.setattr(workflow, "parts_named", failing)
            with pytest.raises(AppError, match="not a selector refusal"):
                workflow.remove_process("p3")

        assert _only_selected(workflow, "s2")
