"""A refused edit never makes a WorkflowStep's invalid state observable (#2543, D5).

Contract (owner decision D5 on #2545): invalid settings must never become publicly
observable; a refused operation leaves the object unchanged; the Step owns the guarantee
itself, on its own settings, whatever its caller does. The settings of a Step are what it
holds (``settings``, ``configured_settings``); the observer here reads them from outside, at
the moment its operation reviews the edit.

An edit that is refused also never costs another edit that was accepted, and the Step offers
no route to its settings but ``update``.
"""

from __future__ import annotations

import threading
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from rey_lib.config.applications import Application, ApplicationContract, ApplicationOperation
from rey_lib.errors.error_utils import AppError
from rey_lib.workflow.workflow import Workflow
from tests.conftest import make_db_run_log
from tests.support.workflow_runs import RecordingControl

_SCHEMA = "https://json-schema.org/draft/2020-12/schema"
_HELD = {"limit": 3, "retries": 1}


class _Definition(RecordingControl):
    """A control whose stored definition holds no process."""

    def workflow_definition(self, installation: str, **identity: Any) -> list[dict[str, Any]]:
        """The one stored Workflow, empty."""
        return [{"workflow_id": 21, "workflow_name": "wf", "definition": {"processes": []}}]


@pytest.fixture()
def step(tmp_path: Path) -> Any:
    """A Step of a Workflow, holding ``limit`` 3 under a contract that requires at least 1,
    and ``retries`` 1."""
    operation = ApplicationOperation(
        name="load",
        contract_definition={
            "$schema": _SCHEMA, "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1},
                           "retries": {"type": "integer", "minimum": 0}},
        },
        contract_sample={"limit": 3})
    application = Application(
        name="app", workflow_operations=(operation,),
        approved_implementations={"load": lambda *_: None})
    context = SimpleNamespace(
        shared_control=_Definition(), installation=SimpleNamespace(name="review"),
        applications=(application,))
    configuration = {"processes": [{"name": "p", "application": "app", "steps": [
        {"name": "s", "operation": "load", "settings": dict(_HELD),
         "apply_only": False, "always_run": False}]}]}
    workflow = Workflow.from_configuration(
        context, "wf", configuration, log=make_db_run_log(tmp_path))
    return workflow.steps["s"]


@pytest.fixture()
def observed(step: Any, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, Any]]:
    """What the Step publicly holds each time its contract reviews an edit: resolved and
    configured settings, read from outside."""
    held: list[tuple[Any, Any]] = []
    original = ApplicationContract.review

    def watching(contract: Any, settings: Any, specification: Optional[Any] = None) -> Any:
        """Record what the Step holds as it is asked to review, then review as ever."""
        held.append((deepcopy(step.settings), deepcopy(step.configured_settings)))
        return original(contract, settings, specification)

    monkeypatch.setattr(ApplicationContract, "review", watching)
    return held


class TestARefusedEditNeverExposesInvalidState:
    """The Step holds what it held until an edit is accepted."""

    def test_a_refused_edit_is_not_held_while_it_is_reviewed(
            self, step: Any, observed: list[tuple[Any, Any]]) -> None:
        with pytest.raises(AppError, match="minimum of 1"):
            step.update("limit", "0")

        assert observed, "the edit was refused before its contract reviewed it"
        assert observed == [(_HELD, _HELD)] * len(observed)

    def test_a_refused_edit_leaves_the_step_as_it_was(self, step: Any) -> None:
        settings, configured = step.settings, step.configured_settings

        with pytest.raises(AppError, match="minimum of 1"):
            step.update("limit", "0")

        assert (step.settings, step.configured_settings) == (_HELD, _HELD)
        assert step.settings is settings and step.configured_settings is configured

    def test_text_that_is_no_value_of_the_type_leaves_the_step_as_it_was(
            self, step: Any, observed: list[tuple[Any, Any]]) -> None:
        with pytest.raises(AppError, match="not a integer value"):
            step.update("limit", "many")

        assert observed == []
        assert (step.settings, step.configured_settings) == (_HELD, _HELD)

    def test_an_accepted_edit_is_held_once_it_is_accepted(self, step: Any) -> None:
        step.update("limit", "5")

        accepted = {"limit": 5, "retries": 1}
        assert (step.settings, step.configured_settings) == (accepted, accepted)


class TestARefusedEditNeverCostsAnAcceptedEdit:
    """What another edit had accepted is still held when an overlapping edit is refused."""

    def test_an_edit_accepted_while_another_is_reviewed_is_kept_when_that_one_is_refused(
            self, step: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        reviewing, release = threading.Event(), threading.Event()
        original = ApplicationContract.review

        def holding(contract: Any, settings: Any, specification: Optional[Any] = None) -> Any:
            """Hold the refused edit inside its first review until the test lets it go."""
            if threading.current_thread().name == "refused-edit" and not reviewing.is_set():
                reviewing.set()
                release.wait(timeout=10)
            return original(contract, settings, specification)

        monkeypatch.setattr(ApplicationContract, "review", holding)
        outcomes: dict[str, Optional[AppError]] = {}

        def edit(label: str, name: str, text: str) -> None:
            """Make one edit as its own caller and keep how it ended."""
            try:
                step.update(name, text)
                outcomes[label] = None
            except AppError as exc:
                outcomes[label] = exc

        refused = threading.Thread(
            target=edit, args=("refused", "limit", "0"), name="refused-edit")
        accepted = threading.Thread(
            target=edit, args=("accepted", "retries", "7"), name="accepted-edit")
        refused.start()
        assert reviewing.wait(timeout=10), "the first edit never reached its review"
        accepted.start()
        # A writer that waits behind the first one has not finished when this gives up on it;
        # the second edit is never required to finish while the first is held.
        accepted.join(timeout=1)
        release.set()
        refused.join(timeout=10)
        accepted.join(timeout=10)

        assert not refused.is_alive() and not accepted.is_alive()
        assert outcomes["accepted"] is None
        assert "minimum of 1" in str(outcomes["refused"])
        kept = {"limit": 3, "retries": 7}
        assert (step.settings, step.configured_settings) == (kept, kept)


class TestTheStepOffersNoRouteAroundItsEdit:
    """``update`` is the one way a Step's settings change, and the Step stays one object."""

    @pytest.mark.parametrize(
        "name", ["setting_path", "setting_at", "set_setting", "clear_setting"])
    def test_the_rejected_public_methods_are_not_offered(self, step: Any, name: str) -> None:
        assert not hasattr(step, name)

    def test_the_workflow_holds_the_one_step_after_a_refused_and_an_accepted_edit(
            self, step: Any) -> None:
        workflow = step.workflow

        with pytest.raises(AppError, match="minimum of 1"):
            step.update("limit", "0")
        assert workflow.steps["s"] is step

        step.update("limit", "5")
        assert workflow.steps["s"] is step
        assert step.workflow is workflow
