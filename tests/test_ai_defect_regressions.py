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
5. The end of the transport is read by run_to_end as the task's failure.
6. Unstreamed execution evidence omits tool calls and results (D2, #2353).
"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from rey_lib.ai.streaming import AIEvent, AIEventKind
from rey_lib.ai.task import AITask

from tests.ai_answers import enveloped
from tests.test_ai_application import _AiApp, _launching, _Transports  # noqa: F401
from tests.test_ai_oo_contract import (
    _ai,
    _application,
    _conversation,
    _hydrated,
    _Model,
    _Owner,
    _task,
    _until,
    _Waiting,
    WAIT,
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
        application = _application(transports)
        application.call(object(), "explain", "x", relayed.append)
        transports.transport.emit({"object": "t1", "projection": {"status": "completed"}})
        _until(lambda: len(relayed) == 2)
        told = len(relayed)

        transports.transport.end()
        _until(application.ended)

        assert relayed[told:] == []

    def test_an_ended_task_is_not_told_again_when_the_application_closes(self) -> None:
        transports = _Transports()
        relayed: list[dict[str, Any]] = []
        application = _application(transports)
        application.call(object(), "explain", "x", relayed.append)
        transports.transport.emit({"object": "t1", "projection": {"status": "completed"}})
        _until(lambda: len(relayed) == 2)
        told = len(relayed)

        application.close()

        assert relayed[told:] == []


class TestDefect4TerminationIsReleased:
    """A call that ends is released, whatever its observer does and whenever the transports
    tell what they held (#2364, #161)."""

    def test_a_terminal_relay_that_raises_still_releases_the_call(self) -> None:
        transports = _Transports()
        application = _application(transports)
        told: list[dict[str, Any]] = []

        def observer(message: dict[str, Any]) -> None:
            told.append(message)
            if message.get("projection", {}).get("status") == "completed":
                raise RuntimeError("the observer failed")

        application.call(object(), "explain", "x", observer)
        transports.transport.emit({"object": "t1", "projection": {"status": "completed"}})
        _until(lambda: len(told) == 2)

        # The call ended with its terminal relaying, which failed: it is released all the
        # same (the registry's own state), and is told nothing when ai_app ends or the
        # application closes.
        _until(lambda: application._calls == {})  # noqa: SLF001
        transports.transport.end()
        _until(application.ended)
        application.close()

        assert told[2:] == []

    def test_a_wait_that_has_heard_its_ending_leaves_nothing_registered_behind_its_observer(
            self) -> None:
        transports = _Transports()
        application = _application(transports)
        entered, release = threading.Event(), threading.Event()
        told: list[dict[str, Any]] = []
        outcome: list[Any] = []

        def observe(message: dict[str, Any]) -> None:
            told.append(message)
            if message.get("projection", {}).get("status") == "completed":
                entered.set()
                release.wait(WAIT)

        waiting = threading.Thread(target=lambda: outcome.append(application.run_to_end(
            object(), "explain", "x", observe=observe)), daemon=True)
        waiting.start()
        _until(lambda: any("opened" in one for one in told))
        transports.transport.emit({"object": "t1", "projection": {"status": "completed"}})
        assert entered.wait(WAIT)
        waiting.join(WAIT)

        # The wait ended with the task's ending while its terminal relay is still running:
        # the call it began is no longer one ApplicationAI relays.
        try:
            assert outcome == [{"status": "completed"}]
            assert application._calls == {}  # noqa: SLF001 -- the registry's own state
        finally:
            release.set()

    def test_a_running_list_told_late_does_not_end_the_calls_of_the_transport_attached_since(
            self) -> None:
        transports = _Transports()
        armed, held_up, release = threading.Event(), threading.Event(), threading.Event()
        first = [True]

        def earlier_watcher(running: Any) -> None:
            """A watcher of the same transports, told before ApplicationAI is: the first
            telling after it is armed is held up in it, so ApplicationAI is told the list
            that telling captured only once it is released."""
            if armed.is_set() and first:
                first.clear()
                held_up.set()
                release.wait(WAIT)

        told: list[list[str]] = []
        transports.watch(earlier_watcher)
        application = _application(transports)
        transports.watch(lambda running: told.append([one.ref for one in running]))
        application.call(object(), "explain", "x", [].append)
        first_ref = transports.held()[0].ref

        # Another application is held: the transports tell the list as it stands -- ai_app
        # running -- and that telling is held up.
        armed.set()
        opener = threading.Thread(target=lambda: transports.open(_AiApp(), "other"),
                                  daemon=True)
        opener.start()
        assert held_up.wait(WAIT)

        # Meanwhile ai_app ends, is told to have, and the application launches it again and
        # follows a task on the new one.
        relayed: list[dict[str, Any]] = []
        transports.transport.opened = {"opened": {"object": "t2"}}
        transports.transport.end()
        _until(application.ended)
        application.call(object(), "explain", "y", relayed.append)
        told_before = len(told)
        release.set()
        opener.join(WAIT)
        # The held-up telling reaches ApplicationAI: the list as it stood, before the new
        # ai_app was held.
        _until(lambda: any(first_ref in refs for refs in told[told_before:]))
        transports.transport.emit({"object": "t2", "projection": {"status": "completed"}})
        _until(lambda: len(relayed) == 2)

        # The late telling -- a running list without the new ai_app -- ends nothing of it.
        assert [one for one in relayed if one.get("transport_ended")] == []
        assert relayed[-1]["projection"]["status"] == "completed"


class TestDefect4FinalRunEvidence:
    """A call is relayed through the final Run projection, not the task's earlier status (#2364).

    The task's own status is past running once its execution has answered, while the Run it
    executes in is still written to and then finished; ai_app projects both, the Run under
    its ``run``. Everything up to the Run's final projection is evidence the call relays."""

    @staticmethod
    def _projection(status: str, run: str, **more: Any) -> dict[str, Any]:
        """The task's projection as ai_app emits it: its status, and its Run's."""
        return {"object": "t1", "projection": {"status": status, "run": {"status": run, **more}}}

    def test_a_completed_task_whose_run_is_still_under_way_is_not_the_calls_ending(self) -> None:
        transports = _Transports()
        relayed: list[dict[str, Any]] = []
        application = _application(transports)
        application.call(object(), "explain", "x", relayed.append)

        transports.transport.emit(self._projection("running", "RUNNING"))
        transports.transport.emit(self._projection("completed", "RUNNING", stdout="applied\n"))
        final = self._projection("completed", "SUCCEEDED", stdout="applied\nfinished\n")
        transports.transport.emit(final)
        transports.transport.emit(self._projection("completed", "SUCCEEDED", stdout="later\n"))
        transports.transport.end()
        _until(application.ended)

        # The opened answer, then each projection up to the Run's final one: none after it.
        assert relayed[1:] == [self._projection("running", "RUNNING"),
                               self._projection("completed", "RUNNING", stdout="applied\n"),
                               final]

    def test_an_error_while_the_run_is_under_way_is_not_the_calls_ending(self) -> None:
        transports = _Transports()
        relayed: list[dict[str, Any]] = []
        application = _application(transports)
        application.call(object(), "explain", "x", relayed.append)
        refusal = {"object": "t1", "error": "the run failed", "command": "run"}
        final = self._projection("failed", "FAILED", stdout="✗ the run failed\n")

        transports.transport.emit(self._projection("running", "RUNNING"))
        transports.transport.emit(refusal)
        transports.transport.emit(final)
        transports.transport.emit(self._projection("failed", "FAILED", stdout="later\n"))
        transports.transport.end()
        _until(application.ended)

        assert relayed[1:] == [self._projection("running", "RUNNING"), refusal, final]

    def test_a_wait_returns_the_projection_that_states_the_run_finished(self) -> None:
        transports = _Transports()
        application = _application(transports)
        told: list[dict[str, Any]] = []
        outcome: list[Any] = []
        waiting = threading.Thread(target=lambda: outcome.append(application.run_to_end(
            object(), "explain", "x", observe=told.append)), daemon=True)
        waiting.start()
        _until(lambda: any("opened" in one for one in told))
        final = self._projection("completed", "SUCCEEDED", stdout="finished\n")

        transports.transport.emit(self._projection("completed", "RUNNING", stdout="applied\n"))
        transports.transport.emit(final)
        waiting.join(WAIT)

        assert outcome == [final["projection"]]


class TestDefect5TransportTermination:
    """The end of ai_app is a transport outcome, never the task's failure.

    As ``ApplicationAI.run_to_end`` states: None when no ending was heard because the
    transport to its ai_app ended -- a transport outcome, never the execution's.
    """

    def test_a_wait_ends_without_an_outcome_when_ai_app_stops_running(self) -> None:
        transports = _Transports()
        waiting = _Waiting(_application(transports))
        waiting.opened()

        transports.transport.end()

        assert waiting.ended() is None

    def test_a_wait_ends_without_an_outcome_when_the_application_closes(self) -> None:
        transports = _Transports()
        application = _application(transports)
        waiting = _Waiting(application)
        waiting.opened()

        application.close()

        assert waiting.ended() is None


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

