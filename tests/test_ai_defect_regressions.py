"""Focused AI defect regression tests (#2352, deliverable 1.2 -- #2354).

Each test asserts the behaviour the existing objects must have, through their public
interfaces, for one defect identified by the independent AI architectural evaluation
or confirmed while establishing the contract suite (#2353). They are kept apart from
the permanent contract suite (``test_ai_oo_contract``): a test here fails while its
defect stands, and passes once the owning deliverable corrects it. The assertions
state the required behaviour and are not weakened to the current one.

Deterministic, on the contract suite's infrastructure: the model replaced at the
provider boundary only (``AI._model``), the existing Control, conversation and
AppTransports doubles. No engine and no database is reached.

Defects here (the hosted one, experience publication, is ai_app's own file):

1. Execution registration leaks when session setup fails.
2. The run named for a task is cleared during execution (restored by the host).
4. A completed relay stays registered with ApplicationAI.
5. The end of the transport is read as the task's failure.
6. Unstreamed execution evidence omits tool calls and results (D2, #2353).
"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from rey_lib.ai.streaming import AIEvent, AIEventKind
from rey_lib.ai.task import AITask

from tests.ai_answers import enveloped
from tests.test_ai_application import _Transports
from tests.test_ai_oo_contract import (
    WAIT,
    _ai,
    _application,
    _conversation,
    _hydrated,
    _Model,
    _Owner,
    _task,
    _until,
)


class TestDefect1ExecutionRegistration:
    """An execution that cannot set up its session leaves nothing registered."""

    def test_a_failed_session_setup_leaves_the_task_not_running(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ai = _ai(_Model(enveloped("never")).model, monkeypatch)
        # The engine session's setup reads the task's shared instructions; an entry
        # that is not an instruction makes that setup fail.
        task = _task(execution_mechanism="claude_agent_sdk",
                     instructions=("not an instruction",))

        with pytest.raises(Exception) as first:
            ai.execute_task(task, conversation=_conversation())

        assert ai.cancel_task(task.id) is False
        assert ai.cancelling(task.id) is False
        with pytest.raises(type(first.value)):
            ai.execute_task(task, conversation=_conversation())


class TestDefect2RunIdentity:
    """The run named for a task stays its run through the execution."""

    def test_the_run_named_before_execution_is_the_tasks_run_after_it(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = _task()
        task.record_run("42")

        _ai(_Model(enveloped("answered")).model, monkeypatch).execute_task(task)

        assert (task.status, task.run_id) == (AITask.COMPLETED, "42")
        assert task.projection()["run_id"] == "42"

    def test_the_run_named_is_the_tasks_run_while_it_executes(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = _task()
        task.record_run("43")
        seen: list[str] = []

        def observe(event: AIEvent) -> None:
            if event.kind is AIEventKind.EXECUTION_STARTED:
                seen.append(task.run_id)

        _ai(_Model(enveloped("answered")).model, monkeypatch).execute_task(
            task, observe=observe)

        assert seen == ["43"]


class TestDefect4CompletedRelays:
    """A task that has ended is no longer relayed."""

    def test_an_ended_task_is_not_told_again_when_its_ai_app_stops(self) -> None:
        transports = _Transports()
        relayed: list[dict[str, Any]] = []
        _application(transports).call(object(), "explain", "x", relayed.append)
        transports.listener({"object": "t1", "projection": {"status": "completed"}})
        told = len(relayed)

        transports.tell([])

        assert relayed[told:] == []

    def test_an_ended_task_is_not_told_again_when_the_application_closes(self) -> None:
        transports = _Transports()
        relayed: list[dict[str, Any]] = []
        application = _application(transports)
        application.call(object(), "explain", "x", relayed.append)
        transports.listener({"object": "t1", "projection": {"status": "completed"}})
        told = len(relayed)

        application.close()

        assert relayed[told:] == []

    def test_messages_after_a_tasks_ending_are_not_relayed(self) -> None:
        transports = _Transports()
        relayed: list[dict[str, Any]] = []
        _application(transports).call(object(), "explain", "x", relayed.append)
        transports.listener({"object": "t1", "projection": {"status": "completed"}})
        told = len(relayed)

        transports.listener({"object": "t1", "event": {"kind": "execution_started"}})

        assert relayed[told:] == []


class TestDefect5TransportTermination:
    """The end of ai_app is a transport outcome, never the task's failure."""

    def test_a_wait_ends_without_an_outcome_when_ai_app_stops_running(self) -> None:
        transports = _Transports()
        application = _application(transports)
        outcome: list[Any] = []

        waiting = threading.Thread(
            target=lambda: outcome.append(application.run_to_end(object(), "explain", "x")),
            daemon=True)
        waiting.start()
        _until(lambda: bool(transports.transport.sent))
        transports.tell([])
        waiting.join(WAIT)

        assert outcome == [None]

    def test_a_wait_ends_without_an_outcome_when_the_application_closes(self) -> None:
        transports = _Transports()
        application = _application(transports)
        outcome: list[Any] = []

        waiting = threading.Thread(
            target=lambda: outcome.append(application.run_to_end(object(), "explain", "x")),
            daemon=True)
        waiting.start()
        _until(lambda: bool(transports.transport.sent))
        application.close()
        waiting.join(WAIT)

        assert outcome == [None]

    def test_a_relayed_task_is_not_told_it_failed_when_ai_app_stops(self) -> None:
        transports = _Transports()
        relayed: list[dict[str, Any]] = []
        _application(transports).call(object(), "explain", "x", relayed.append)

        transports.tell([])

        ending = relayed[-1]
        failed = "error" in ending or (ending.get("projection") or {}).get("status") == "failed"
        assert not failed


class TestDefect6UnstreamedEvidence:
    """Execution evidence holds the tool calls and results whether or not it streams."""

    def test_unstreamed_evidence_reports_each_tool_call_and_its_result(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        model = _Model(enveloped("done"), calls=[("run_query", {"sql": "SELECT 1"})])
        evidence: list[AIEvent] = []

        _ai(model.model, monkeypatch).execute_task(
            _hydrated(), {"database.query": _Owner(answer={"n": 1}),
                          "tree.children": _Owner()}, evidence=evidence.append)

        requested = [event.tool_call.name for event in evidence
                     if event.kind is AIEventKind.TOOL_CALL_REQUESTED]
        accepted = [event.tool_result.value for event in evidence
                    if event.kind is AIEventKind.TOOL_RESULT_ACCEPTED]
        assert requested == ["run_query"]
        assert accepted == [{"n": 1}]

