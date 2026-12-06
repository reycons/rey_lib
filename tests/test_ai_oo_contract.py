"""The permanent AI contract suite (#2352, deliverable 1.1 -- #2353).

The behaviour AI objectification must preserve, asserted through the public
interfaces of real objects: AI, AITask, AIToolSet, AITool, AIConversation,
ApplicationAI and the canonical subject contract. Nothing here asserts a private
attribute, an internal call sequence or the current orchestration arrangement.

Deterministic. No engine and no database is reached:

- The model is replaced at the provider boundary only, through ``AI._model``,
  the seam the existing AI tests use. AI offers no public seam for a
  deterministic model; that absence is recorded on #2353 as a finding and no
  other mechanism is introduced.
- Governed reads and conversation persistence go through the existing in-memory
  Control doubles of the AI tests; ApplicationAI's transports are the existing
  AppTransports double. No other double or transport abstraction is made here.

Live provider verification is separate (#2372) and is not part of this suite.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any, AsyncIterator, Callable, Sequence

import pytest
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from rey_lib.ai.ai import AI
from rey_lib.ai.application import AIAcceptance, ApplicationAI
from rey_lib.ai.content import AIContent, AIContentKind, AIInput
from rey_lib.ai.conversation import AIConversation
from rey_lib.ai.errors import (
    AICancelled,
    AIConfigurationError,
    AIProviderError,
    AIRequestError,
    AIToolError,
    AIUnavailableError,
)
from rey_lib.ai.streaming import AIEvent, AIEventKind
from rey_lib.ai.task import AITask
from rey_lib.ai.tools import AITool, AIToolSet
from rey_lib.errors.error_utils import AppError

from tests.ai_answers import enveloped
from tests.test_ai_application import _Transport, _Transports
from tests.test_ai_conversation import _Control as _ConversationControl
from tests.test_ai_task_holding import _Control as _GovernedControl
from tests.test_ai_tools import _hydrated, _Owner

#: How long a test waits on another thread before it fails.
WAIT = 10.0


# -- the provider boundary ------------------------------------------------------


class _Model:
    """A deterministic engine at the provider boundary: what it answers, and what it saw.

    Each turn issues the next scripted tool call, or else answers. It records the
    prompts it was given and the tool results returned to it -- what crossed the
    provider boundary, and nothing of how AI arranged it.
    """

    def __init__(self, *answers: str, calls: Sequence[tuple[str, dict[str, Any]]] = (),
                 fails: Exception | None = None) -> None:
        """Script the engine.

        Args:
            answers: The texts it answers, in turn; the last repeats.
            calls: The tool calls it asks for, one per turn, before answering.
            fails: The failure it raises instead of answering.
        """
        self._answers = list(answers) or [enveloped("answered")]
        self._calls = list(calls)
        self._fails = fails
        self.prompts: list[str] = []
        self.returned: list[Any] = []
        self.model = FunctionModel(self._turn, stream_function=self._stream)

    async def _stream(self, messages: list[ModelMessage],
                      info: AgentInfo) -> AsyncIterator[Any]:
        """Answer one streamed turn: the same answer or tool call, as one piece."""
        part = self._turn(messages, info).parts[0]
        if isinstance(part, ToolCallPart):
            yield {0: DeltaToolCall(name=part.tool_name, json_args=json.dumps(part.args),
                                    tool_call_id=part.tool_call_id)}
        else:
            yield str(part.content)

    def _turn(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        """Answer one turn of the conversation the engine is given."""
        last = messages[-1]
        if isinstance(last, ModelRequest):
            for part in last.parts:
                if isinstance(part, ToolReturnPart):
                    self.returned.append(part.content)
                elif hasattr(part, "content") and isinstance(part.content, str):
                    self.prompts.append(part.content)
        if self._fails is not None:
            raise self._fails
        if self._calls:
            name, arguments = self._calls.pop(0)
            return ModelResponse(parts=[ToolCallPart(name, arguments)])
        answer = self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]
        return ModelResponse(parts=[TextPart(answer)])


def _ai(model: FunctionModel, monkeypatch: pytest.MonkeyPatch) -> AI:
    """The real AI, its engine replaced at the provider boundary only."""
    ai = AI()
    monkeypatch.setattr(ai, "_model", lambda *engine_facts: model)
    return ai


def _task(**facts: Any) -> AITask:
    """One composed unit of work, as hydration states it."""
    given: dict[str, Any] = {
        "task_key": "explain", "profile_key": "local_testing",
        "model_identifier": "ollama:qwen3-coder-next:latest",
        "base_url": "http://localhost:11434/v1",
        "instruction_key": "explain_v1", "contract_body": "Explain it.",
        "input": AIInput.prompt("What is this?"),
    }
    given.update(facts)
    return AITask(**given)


def _under_way(signal: threading.Event) -> FunctionModel:
    """An engine that signals once it is under way, then streams until withdrawn."""

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        yield "first "
        signal.set()
        for _ in range(500):
            await asyncio.sleep(0.01)
            yield "more "
    return FunctionModel(stream_function=stream)


# -- task lifecycle and state transitions --------------------------------------------


class TestTaskLifecycle:
    """An AITask owns its lifecycle; callers read it and never write it."""

    def test_a_composed_task_is_idle_with_no_outcome(self) -> None:
        task = _task()

        assert (task.status, task.answer, task.error, task.run_id) == (AITask.IDLE, None, "", "")
        assert task.projection()["status"] == AITask.IDLE

    def test_the_lifecycle_cannot_be_assigned_by_a_caller(self) -> None:
        task = _task()

        with pytest.raises(AttributeError):
            task.status = AITask.COMPLETED  # type: ignore[misc]
        assert task.status == AITask.IDLE

    def test_an_executed_task_is_completed_and_holds_its_answer(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = _task()

        result = _ai(_Model(enveloped("ready")).model, monkeypatch).execute_task(task)

        assert task.status == AITask.COMPLETED
        assert task.answer is result
        assert task.error == ""
        projected = task.projection()
        assert projected["status"] == AITask.COMPLETED
        assert projected["answer"]["text"] == "ready"

    def test_while_it_executes_the_task_is_running_with_no_earlier_outcome(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = _task()
        ai = _ai(_Model(enveloped("first"), enveloped("second")).model, monkeypatch)
        ai.execute_task(task)
        seen: list[tuple[str, Any]] = []

        def observe(event: AIEvent) -> None:
            if event.kind is AIEventKind.EXECUTION_STARTED:
                seen.append((task.status, task.answer))

        result = ai.execute_task(task, observe=observe)

        assert seen == [(AITask.RUNNING, None)]
        assert (task.status, result.text) == (AITask.COMPLETED, "second")


# -- model execution and execution registration --------------------------------------


class TestExecutionAndRegistration:
    """AI composes, holds and executes its session's tasks."""

    def test_a_hydrated_task_is_held_idle_under_its_own_id(self) -> None:
        ai = AI()

        task = ai.hydrate_task(_GovernedControl(), "local", task_key="explain")

        assert task.id
        assert ai.task(task.id) is task
        assert task.status == AITask.IDLE

    def test_an_id_that_addresses_no_task_is_answered_with_nothing(self) -> None:
        assert AI().task("no-such-task") is None

    def test_a_held_task_executed_is_the_task_ai_answers_for(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ai = _ai(_Model(enveloped("held answer")).model, monkeypatch)
        task = ai.hydrate_task(_GovernedControl(), "local", task_key="explain",
                               input=AIInput.prompt("Explain."))

        ai.execute_task(task)

        held = ai.task(task.id)
        assert held is task
        assert (held.status, held.answer.text) == (AITask.COMPLETED, "held answer")

    def test_the_result_states_what_actually_ran(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result = _ai(_Model(enveloped("ready")).model, monkeypatch).execute_task(_task())

        assert result.execution.execution_id
        assert (result.execution.profile_id, result.execution.model) == (
            "local_testing", "ollama:qwen3-coder-next:latest")

    def test_a_task_naming_an_unknown_fact_is_refused_at_composition(self) -> None:
        ai = AI()

        with pytest.raises(AIRequestError):
            ai.hydrate_task(_GovernedControl(), "local", task_key="explain", no_such_fact=1)


# -- run association -----------------------------------------------------------------


class TestRunAssociation:
    """The task names the run executing it, and naming it changes nothing else."""

    def test_the_run_named_is_the_tasks_run(self) -> None:
        task = _task()

        task.record_run("42")

        assert task.run_id == "42"
        assert task.projection()["run_id"] == "42"
        assert task.status == AITask.IDLE

    def test_naming_the_run_after_the_answer_keeps_the_answer(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = _task()
        result = _ai(_Model(enveloped("kept")).model, monkeypatch).execute_task(task)

        task.record_run("43")

        assert (task.run_id, task.status, task.answer) == ("43", AITask.COMPLETED, result)


# -- successful and failed execution ------------------------------------------------


class TestSuccessAndFailure:
    """An outcome is the task's own; a failure is Rey's own error."""

    def test_a_provider_failure_is_reys_provider_error_and_fails_the_task(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        model = _Model(fails=ModelHTTPError(503, "ollama:qwen3-coder-next:latest"))
        task = _task()

        with pytest.raises(AIProviderError):
            _ai(model.model, monkeypatch).execute_task(task)

        assert (task.status, task.answer) == (AITask.FAILED, None)
        assert task.error

    def test_a_failed_task_executed_again_can_complete(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = _task()
        with pytest.raises(AIProviderError):
            _ai(_Model(fails=ModelHTTPError(503, "x")).model, monkeypatch).execute_task(task)

        _ai(_Model(enveloped("recovered")).model, monkeypatch).execute_task(task)

        assert (task.status, task.error, task.answer.text) == (
            AITask.COMPLETED, "", "recovered")


# -- refusal and cancellation -------------------------------------------------------


class TestRefusalAndCancellation:
    """A refused request changes nothing; a withdrawn one ends cancelled."""

    def test_input_other_than_text_is_refused_and_the_task_is_unchanged(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        model = _Model()
        task = _task(input=AIInput.of(AIContent(kind=AIContentKind.IMAGE, value="aGk=")))

        with pytest.raises(AIRequestError):
            _ai(model.model, monkeypatch).execute_task(task)

        assert task.status == AITask.IDLE
        assert model.prompts == []

    def test_a_running_task_withdrawn_ends_cancelled_neither_failed_nor_answered(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        under_way = threading.Event()
        ai, task = _ai(_under_way(under_way), monkeypatch), _task()
        signalled: list[bool] = []

        def withdraw() -> None:
            under_way.wait(WAIT)
            signalled.append(ai.cancel_task(task.id))

        withdrawal = threading.Thread(target=withdraw, daemon=True)
        withdrawal.start()
        with pytest.raises(AICancelled):
            ai.execute_task(task, observe=lambda event: None)
        withdrawal.join(WAIT)

        assert signalled == [True]
        assert (task.status, task.answer, task.error) == (AITask.CANCELLED, None, "")

    def test_cancelling_a_task_with_nothing_running_signals_nothing(self) -> None:
        ai = AI()
        task = ai.hydrate_task(_GovernedControl(), "local", task_key="explain")

        assert ai.cancel_task(task.id) is False
        assert ai.cancel_task("no-such-task") is False
        assert ai.cancelling(task.id) is False
        assert task.status == AITask.IDLE


# -- tool validation, binding and invocation ------------------------------------------


class TestTools:
    """AITool validates and translates; AIToolSet binds and coordinates; the owner acts."""

    def test_arguments_that_break_the_schema_never_reach_the_owner(self) -> None:
        owner = _Owner()
        toolset = AIToolSet(_hydrated().tools,
                            {"database.query": owner, "tree.children": owner})

        with pytest.raises(AIToolError):
            toolset.invoke("run_query", {"query": "SELECT 1"})

        assert owner.calls == []

    def test_a_valid_call_reaches_the_canonical_owner_and_its_answer_returns(self) -> None:
        owner = _Owner(answer={"rows": [1]})
        toolset = AIToolSet(_hydrated().tools,
                            {"database.query": owner, "tree.children": _Owner()})

        answered = toolset.invoke("run_query", {"sql": "SELECT 1"})

        assert answered == {"rows": [1]}
        assert owner.calls == [{"sql": "SELECT 1"}]

    def test_a_tool_not_offered_cannot_be_invoked(self) -> None:
        toolset = AIToolSet(_hydrated().tools,
                            {"database.query": _Owner(), "tree.children": _Owner()})

        with pytest.raises(AIToolError):
            toolset.invoke("drop_everything", {})

    def test_a_tool_bound_to_no_capability_is_a_configuration_error(self) -> None:
        with pytest.raises(AIConfigurationError):
            AIToolSet(_hydrated().tools, {"database.query": _Owner()})

    def test_an_unbound_contextual_tool_is_not_offered_and_does_not_stop_the_set(self) -> None:
        toolset = AIToolSet(_hydrated().tools, {"database.query": _Owner()},
                            contextual={"tree.children"})

        assert [tool.name for tool in toolset.tools()] == ["run_query"]

    def test_an_identical_non_replay_safe_call_runs_once(self) -> None:
        owner = _Owner()
        toolset = AIToolSet(_hydrated().tools,
                            {"database.query": owner, "tree.children": _Owner()})

        first = toolset.invoke("run_query", {"sql": "append 1"})
        second = toolset.invoke("run_query", {"sql": "append 1"})

        assert first == second
        assert owner.calls == [{"sql": "append 1"}]

    def test_a_replay_safe_call_runs_every_time(self) -> None:
        owner = _Owner()
        toolset = AIToolSet(_hydrated().tools,
                            {"database.query": _Owner(), "tree.children": owner})

        toolset.invoke("list_children", {"node": "a"})
        toolset.invoke("list_children", {"node": "a"})

        assert owner.calls == [{"node": "a"}, {"node": "a"}]

    def test_an_owners_refusal_is_the_owners_and_nothing_is_kept(self) -> None:
        owner = _Owner(refuses="refused by its owner")
        toolset = AIToolSet(_hydrated().tools,
                            {"database.query": owner, "tree.children": _Owner()})

        for _ in range(2):
            with pytest.raises(AppError, match="refused by its owner"):
                toolset.invoke("run_query", {"sql": "write"})

        assert len(owner.calls) == 2

    def test_a_tool_the_model_calls_during_execution_reaches_its_owner(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        model = _Model(enveloped("done"), calls=[("run_query", {"sql": "SELECT 1"})])
        owner = _Owner(answer=[{"id": 1}])
        task = _hydrated()

        result = _ai(model.model, monkeypatch).execute_task(
            task, {"database.query": owner, "tree.children": _Owner()})

        assert owner.calls == [{"sql": "SELECT 1"}]
        assert model.returned == [[{"id": 1}]]
        assert (task.status, result.text) == (AITask.COMPLETED, "done")

    def test_a_tool_states_its_own_call_identity(self) -> None:
        tool = AITool(name="pair", capability_key="pair")

        assert tool.replay_key({"b": 2, "a": 1}) == tool.replay_key({"a": 1, "b": 2})
        assert tool.replay_key({"a": 1}) != tool.replay_key({"a": 2})


# -- conversation identity and exchange recording ------------------------------------


def _conversation(control: _ConversationControl | None = None) -> AIConversation:
    """A new conversation about one subject, persisted through ``control``."""
    return AIConversation(control or _ConversationControl(), 1, 7,
                          {"kind": "workflow", "workflow_id": 8}, owner_user_id=5)


class TestConversation:
    """AIConversation owns its identity, its history and what it records."""

    def test_a_new_conversation_has_no_identity_and_no_history(self) -> None:
        conversation = _conversation()

        assert conversation.conversation_id is None
        assert conversation.messages() == []

    def test_the_first_exchange_gives_it_its_identity_and_records_both_sides(self) -> None:
        conversation = _conversation()

        recorded = conversation.record_exchange(prompt="What is it?", run_id=10,
                                                answer="A workflow.")

        assert recorded is True
        assert conversation.conversation_id is not None
        assert [(one["role"], one["content"], one["run_id"])
                for one in conversation.messages()] == [
            ("user", "What is it?", 10), ("assistant", "A workflow.", 10)]

    def test_an_exchange_is_recorded_once_per_run(self) -> None:
        conversation = _conversation()
        conversation.record_exchange(prompt="Once.", run_id=11, answer="Yes.")

        again = conversation.record_exchange(prompt="Once.", run_id=11, answer="Yes.")

        assert again is False
        assert len(conversation.messages()) == 2

    def test_a_failed_exchange_keeps_its_prompt_and_makes_up_no_answer(self) -> None:
        conversation = _conversation()

        conversation.record_exchange(prompt="Fails.", run_id=12, answer=None)

        assert [one["role"] for one in conversation.messages()] == ["user"]

    def test_an_exchange_with_no_run_is_refused(self) -> None:
        conversation = _conversation()

        with pytest.raises(AIRequestError):
            conversation.record_exchange(prompt="No run.", run_id=None, answer="x")
        assert conversation.conversation_id is None

    def test_one_conversation_keeps_its_identity_across_exchanges(self) -> None:
        conversation = _conversation()
        conversation.record_exchange(prompt="First.", run_id=13, answer="One.")
        identity = conversation.conversation_id

        conversation.record_exchange(prompt="Second.", run_id=14, answer="Two.")

        assert conversation.conversation_id == identity
        assert [one["content"] for one in conversation.messages()] == [
            "First.", "One.", "Second.", "Two."]

    def test_the_context_offered_is_the_recorded_history(self) -> None:
        conversation = _conversation()
        conversation.record_exchange(prompt="Asked.", run_id=15, answer="Answered.")

        offered = conversation.context("local", "explain")

        assert [one["content"] for one in offered["messages"]] == ["Asked.", "Answered."]

    def test_an_archived_conversation_stays_its_own(self) -> None:
        control = _ConversationControl()
        conversation = _conversation(control)
        conversation.record_exchange(prompt="Keep.", run_id=16, answer="Kept.")

        conversation.archive()

        assert conversation.conversation_id is not None
        assert [one["content"] for one in conversation.messages()] == ["Keep.", "Kept."]


# -- session continuation ------------------------------------------------------------


def _capacity_task(**facts: Any) -> AITask:
    """A task on a stateless engine with its stated capacity."""
    return _task(context_window_tokens=32768, output_reserve_tokens=4096,
                 characters_per_token=3.0, **facts)


class TestSessionContinuation:
    """A follow-up on the same conversation continues from what was recorded."""

    def test_a_follow_up_is_given_the_exchange_recorded_before_it(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        model = _Model(enveloped("first answer"), enveloped("second answer"))
        ai = _ai(model.model, monkeypatch)
        conversation = _conversation()
        first = _capacity_task(input=AIInput.prompt("Opening question."))
        first.record_run("20")
        result = ai.execute_task(first, conversation=conversation)
        conversation.record_exchange(prompt="Opening question.", run_id=20, answer=result.text)

        follow_up = _capacity_task(input=AIInput.prompt("And then?"))
        follow_up.record_run("21")
        ai.execute_task(follow_up, conversation=conversation)

        given = model.prompts[-1]
        assert "Opening question." in given and "first answer" in given
        assert "And then?" in given

    def test_another_conversation_is_not_given_this_ones_history(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        model = _Model(enveloped("answer"))
        ai = _ai(model.model, monkeypatch)
        recorded = _conversation()
        recorded.record_exchange(prompt="Private question.", run_id=22, answer="Private.")

        ai.execute_task(_capacity_task(), conversation=_conversation())

        assert "Private question." not in model.prompts[-1]

    def test_releasing_a_session_keeps_the_conversation(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ai = _ai(_Model(enveloped("answer")).model, monkeypatch)
        conversation = _conversation()
        conversation.record_exchange(prompt="Before.", run_id=23, answer="Kept.")
        ai.execute_task(_capacity_task(), conversation=conversation)

        ai.release_session(conversation)
        ai.release_sessions()

        assert [one["content"] for one in conversation.messages()] == ["Before.", "Kept."]


# -- events and reporting --------------------------------------------------------------


class TestEventsAndReporting:
    """One execution is reported as canonical events, from its start to its end."""

    def test_a_completed_execution_starts_and_ends_with_its_result(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        events: list[AIEvent] = []

        result = _ai(_Model(enveloped("told")).model, monkeypatch).execute_task(
            _task(), evidence=events.append)

        assert events[0].kind is AIEventKind.EXECUTION_STARTED
        assert events[-1].kind is AIEventKind.EXECUTION_COMPLETED
        assert events[-1].result is result
        assert {event.execution_id for event in events} == {result.execution.execution_id}

    def test_a_failed_execution_ends_failed_with_why(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        events: list[AIEvent] = []

        with pytest.raises(AIProviderError):
            _ai(_Model(fails=ModelHTTPError(503, "x")).model, monkeypatch).execute_task(
                _task(), evidence=events.append)

        assert events[0].kind is AIEventKind.EXECUTION_STARTED
        assert events[-1].kind is AIEventKind.EXECUTION_FAILED
        assert events[-1].error
        kinds = {event.kind for event in events}
        assert AIEventKind.EXECUTION_COMPLETED not in kinds

    def test_a_cancelled_execution_ends_cancelled_only(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        under_way = threading.Event()
        ai, task = _ai(_under_way(under_way), monkeypatch), _task()
        events: list[AIEvent] = []
        withdrawal = threading.Thread(
            target=lambda: under_way.wait(WAIT) and ai.cancel_task(task.id), daemon=True)
        withdrawal.start()

        with pytest.raises(AICancelled):
            ai.execute_task(task, observe=events.append)
        withdrawal.join(WAIT)

        assert events[-1].kind is AIEventKind.EXECUTION_CANCELLED
        kinds = {event.kind for event in events}
        assert not kinds & {AIEventKind.EXECUTION_COMPLETED, AIEventKind.EXECUTION_FAILED}

    def test_a_tool_call_and_its_result_are_reported(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        model = _Model(enveloped("done"), calls=[("run_query", {"sql": "SELECT 1"})])
        events: list[AIEvent] = []

        _ai(model.model, monkeypatch).execute_task(
            _hydrated(), {"database.query": _Owner(answer={"n": 1}),
                          "tree.children": _Owner()}, observe=events.append)

        requested = [event for event in events
                     if event.kind is AIEventKind.TOOL_CALL_REQUESTED]
        accepted = [event for event in events
                    if event.kind is AIEventKind.TOOL_RESULT_ACCEPTED]
        assert [(one.tool_call.name, one.tool_call.arguments) for one in requested] == [
            ("run_query", {"sql": "SELECT 1"})]
        assert [(one.tool_result.value, one.tool_result.failed) for one in accepted] == [
            ({"n": 1}, False)]
        assert accepted[0].tool_result.call_id == requested[0].tool_call.id

    def test_an_observer_that_fails_does_not_decide_the_outcome(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = _task()

        def failing(event: AIEvent) -> None:
            raise RuntimeError("the observer broke")

        result = _ai(_Model(enveloped("unaffected")).model, monkeypatch).execute_task(
            task, observe=failing)

        assert (task.status, result.text) == (AITask.COMPLETED, "unaffected")

    def test_an_event_projects_as_plain_data(self, monkeypatch: pytest.MonkeyPatch) -> None:
        events: list[AIEvent] = []
        _ai(_Model(enveloped("plain")).model, monkeypatch).execute_task(
            _task(), evidence=events.append)

        projected = events[-1].projection()

        assert projected["kind"] == "execution_completed"
        assert projected["result"]["text"] == "plain"


# -- subject result acceptance and refusal -------------------------------------------


class _Subject:
    """A canonical subject over its own live object (ApplicationAISubject).

    It declares the media types it accepts and applies or refuses a result itself.
    """

    def __init__(self, accepts: Sequence[str]) -> None:
        """Accept results of ``accepts``; apply each accepted one to ``applied``."""
        self._accepts = tuple(accepts)
        self.applied: list[tuple[str, str]] = []

    def subject_reference(self) -> dict[str, Any]:
        """The governed subject the task is about."""
        return {"kind": "query", "query_id": 4}

    def context(self) -> None:
        """No held context beside the input."""
        return None

    def default_input(self, task_key: str) -> str:
        """No default input: the caller always gives one."""
        raise AppError(f"No default input for {task_key}.")

    def accepted_media_types(self) -> tuple[str, ...]:
        """The media types this subject receives a result as."""
        return self._accepts

    def accept(self, media_type: str, text: str) -> AIAcceptance:
        """Apply an accepted result, or say why not."""
        if media_type not in self._accepts:
            return AIAcceptance(accepted=False, reason=f"{media_type} is not accepted here.")
        self.applied.append((media_type, text))
        return AIAcceptance(accepted=True, text=text)


def _application(transports: _Transports | None = None) -> ApplicationAI:
    """An application's AI: a SQL-producing task and a presented-only one."""
    return ApplicationAI(("generate_sql", "explain"), transports or _Transports(),
                         task_artifacts={"generate_sql": ("sql",)})


class TestSubjectResults:
    """The subject decides what result it receives; a task applies only where it can."""

    def test_a_task_whose_result_the_subject_accepts_applies_to_it(self) -> None:
        subject = _Subject(accepts=("text/x-sql",))

        assert _application().applicable_tasks(subject) == ("generate_sql", "explain")

    def test_a_task_whose_result_the_subject_cannot_receive_is_not_offered(self) -> None:
        subject = _Subject(accepts=("text/markdown",))

        application = _application()

        assert application.applicable_tasks(subject) == ("explain",)
        assert "generate_sql" not in application.seat(subject).get("ai_tasks", [])

    def test_naming_such_a_task_is_refused_before_anything_launches(self) -> None:
        transports = _Transports()

        with pytest.raises(AIRequestError):
            _application(transports).call(object(), "generate_sql", "x", lambda m: None,
                                          subject=_Subject(accepts=("text/markdown",)))
        assert transports.launched == []

    def test_the_subject_applies_what_it_accepts_and_refuses_the_rest(self) -> None:
        subject = _Subject(accepts=("text/x-sql",))

        applied = subject.accept("text/x-sql", "SELECT 1")
        refused = subject.accept("text/html", "<p>")

        assert (applied.accepted, applied.text) == (True, "SELECT 1")
        assert (refused.accepted, bool(refused.reason)) == (False, True)
        assert subject.applied == [("text/x-sql", "SELECT 1")]


# -- application-facing execution ---------------------------------------------------


def _until(condition: Callable[[], bool]) -> None:
    """Wait for ``condition``, failing after WAIT seconds."""
    deadline = time.monotonic() + WAIT
    while not condition():
        assert time.monotonic() < deadline, "never happened"
        time.sleep(0.01)


def _ending(transports: _Transports, status: str = "completed") -> Callable[[], None]:
    """Answer the task opened over ``transports`` with its ended projection."""

    def end() -> None:
        _until(lambda: transports.listener is not None and bool(transports.transport.sent))
        transports.listener({"object": "t1",
                             "projection": {"status": status, "answer": {"text": "done"}}})
    return end


class TestApplicationFacingExecution:
    """ApplicationAI runs one available task on ai_app's AI and says how it ended."""

    def test_a_task_not_available_to_the_application_is_refused(self) -> None:
        transports = _Transports()

        with pytest.raises(AIRequestError):
            _application(transports).call(object(), "not_declared", "x", lambda m: None)
        assert transports.launched == []

    def test_a_call_answers_the_object_the_task_is_held_under(self) -> None:
        relayed: list[dict[str, Any]] = []

        held = _application().call(object(), "explain", "Explain it.", relayed.append)

        assert held == "t1"
        assert relayed[0]["opened"]["object"] == "t1"

    def test_ai_apps_refusal_to_open_the_task_is_the_calls_refusal(self) -> None:
        transports = _Transports(_Transport(opened={"error": "task is disabled"}))

        with pytest.raises(AIRequestError, match="task is disabled"):
            _application(transports).call(object(), "explain", "x", lambda m: None)

    def test_an_ai_app_that_cannot_be_reached_is_unavailable(self) -> None:
        refusing = _Transports(refuses=AppError("not configured"))

        with pytest.raises(AIUnavailableError):
            _application(refusing).call(object(), "explain", "x", lambda m: None)

    def test_only_messages_about_the_callers_task_are_relayed(self) -> None:
        transports = _Transports()
        relayed: list[dict[str, Any]] = []
        _application(transports).call(object(), "explain", "x", relayed.append)

        transports.listener({"object": "t1", "event": {"kind": "execution_started"}})
        transports.listener({"object": "other", "event": {"kind": "execution_started"}})

        assert [one.get("object") for one in relayed[1:]] == ["t1"]

    def test_run_to_end_answers_how_the_task_ended(self) -> None:
        transports = _Transports()
        ending = threading.Thread(target=_ending(transports), daemon=True)
        ending.start()

        ended = _application(transports).run_to_end(object(), "explain", "Explain it.")
        ending.join(WAIT)

        assert ended["status"] == "completed"
        assert ended["answer"] == {"text": "done"}

    def test_run_to_end_answers_a_refusal_as_failed(self) -> None:
        transports = _Transports()

        def refuse() -> None:
            _until(lambda: bool(transports.transport.sent))
            transports.listener({"object": "t1", "error": "refused by ai_app"})

        refusing = threading.Thread(target=refuse, daemon=True)
        refusing.start()
        ended = _application(transports).run_to_end(object(), "explain", "x")
        refusing.join(WAIT)

        assert ended == {"status": "failed", "error": "refused by ai_app"}


# -- transport termination -------------------------------------------------------------


class TestTransportTermination:
    """When ai_app ends, nothing waits on a task it can no longer end."""

    def test_an_ai_app_that_stops_running_ends_every_task_it_relays(self) -> None:
        transports = _Transports()
        relayed: list[dict[str, Any]] = []
        _application(transports).call(object(), "explain", "x", relayed.append)

        transports.tell([])

        assert relayed[-1]["object"] == "t1"
        assert "error" in relayed[-1] and "projection" not in relayed[-1]

    def test_a_wait_on_a_task_ends_without_an_outcome_when_its_transport_ends(self) -> None:
        transports = _Transports()
        application = _application(transports)

        def end_transport() -> None:
            _until(lambda: bool(transports.transport.sent))
            transports.transport.has_ended = True

        ending = threading.Thread(target=end_transport, daemon=True)
        ending.start()
        ended = application.run_to_end(object(), "explain", "x")
        ending.join(WAIT)

        assert ended is None
        assert application.ended() is True

    def test_closing_the_application_ends_its_tasks_and_its_ai_app(self) -> None:
        transports = _Transports()
        relayed: list[dict[str, Any]] = []
        application = _application(transports)
        application.call(object(), "explain", "x", relayed.append)

        application.close()

        assert relayed[-1]["object"] == "t1" and "error" in relayed[-1]
        assert transports.closed_all == 1
        assert application.ended() is False

    def test_a_call_after_ai_app_ended_launches_it_again(self) -> None:
        transports = _Transports()
        application = _application(transports)
        application.call(object(), "explain", "x", lambda m: None)
        transports.transport.has_ended = True

        held = application.call(object(), "explain", "y", lambda m: None)

        assert held == "t1"
        assert len(transports.launched) == 2
