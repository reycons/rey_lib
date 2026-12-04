"""AI executes a hydrated AITask through Claude tooling (backlog 1136).

Deterministic: the SDK's own message types, with ``ClaudeSDKClient`` replaced by
a scripted session, so no Claude CLI is reached. What is asserted is Rey's side:
the engine's execution mechanism selects the run, the CLI is isolated to the
task, a rejected answer is corrected in the same session, the SDK's messages are
told as canonical AIEvents, a withdrawal interrupts the session, and failures
become Rey's own errors.
"""

from __future__ import annotations

import threading
from typing import Any, AsyncIterator, Callable

import pytest

claude_agent_sdk = pytest.importorskip("claude_agent_sdk")

from claude_agent_sdk import (  # noqa: E402 -- after the extra's presence is known
    AssistantMessage,
    CLINotFoundError,
    ProcessError,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from rey_lib.ai.ai import AI  # noqa: E402
from rey_lib.ai.content import AIInput  # noqa: E402
from rey_lib.ai.errors import (  # noqa: E402
    AICancelled,
    AIConfigurationError,
    AIExecutionError,
    AIOutputError,
    AIProviderError,
)
from rey_lib.ai import ai as ai_module  # noqa: E402
from rey_lib.ai.requests import AIOutputSpec  # noqa: E402
from rey_lib.ai.streaming import AIEvent, AIEventKind  # noqa: E402
from rey_lib.ai.task import AITask  # noqa: E402
from rey_lib.ai.tools import AITool, AIToolSet  # noqa: E402
from rey_lib.errors.error_utils import AppError  # noqa: E402
from rey_lib.artifacts.envelope import build_envelope_instruction  # noqa: E402
from tests.ai_answers import enveloped  # noqa: E402

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
}
QUERY_SCHEMA = {
    "type": "object",
    "properties": {"sql": {"type": "string"}},
    "required": ["sql"],
}
TOOLS = (
    AITool(name="run_query", description="Run one read query.", input_schema=QUERY_SCHEMA,
           replay_safe=False, capability_key="database.query"),
    AITool(name="list_children", description="List a node's children.",
           input_schema={"type": "object", "properties": {"node": {"type": "string"}}},
           replay_safe=True, capability_key="tree.children"),
)


def _task(**facts: Any) -> AITask:
    given: dict[str, Any] = {
        "task_key": "explain", "profile_key": "claude_subscription",
        "model_identifier": "claude-sonnet-4-6",
        "execution_mechanism": "claude_agent_sdk",
        "instruction_key": "explain_v1", "contract_body": "Explain it.",
        "input": AIInput.prompt("What is this?"),
    }
    given.update(facts)
    return AITask(**given)


def _result(text: str | None = None, structured: Any = None, *, subtype: str = "success",
            is_error: bool = False) -> ResultMessage:
    return ResultMessage(
        subtype=subtype, duration_ms=1, duration_api_ms=1, is_error=is_error, num_turns=1,
        session_id="s", usage={"input_tokens": 3, "output_tokens": 2},
        # A text answer is the artifact envelope the model declares it in.
        result=enveloped(text) if text is not None else None, structured_output=structured,
    )


Turn = list[Any] | Callable[[Any], AsyncIterator[Any]]


class _Sessions:
    """Stands in for ClaudeSDKClient: each query answered by the next scripted turn."""

    def __init__(self, *turns: Turn, fails: Exception | None = None) -> None:
        self.turns = list(turns)
        self.fails = fails
        self.options: list[Any] = []
        self.queries: list[str] = []
        self.interrupted = threading.Event()

    def client(self, options: Any) -> "_Sessions._Client":
        self.options.append(options)
        return _Sessions._Client(self)

    class _Client:
        def __init__(self, sessions: "_Sessions") -> None:
            self._sessions = sessions

        async def __aenter__(self) -> "_Sessions._Client":
            if self._sessions.fails is not None:
                raise self._sessions.fails
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

        async def query(self, prompt: str) -> None:
            self._sessions.queries.append(prompt)

        async def get_context_usage(self) -> dict[str, Any]:
            """The CLI's reading of its context (#1849), as the SDK names it."""
            return {"totalTokens": 1000, "maxTokens": 200000,
                    "autoCompactThreshold": 167000, "isAutoCompactEnabled": True}

        async def receive_response(self) -> AsyncIterator[Any]:
            turn = self._sessions.turns.pop(0)
            items = turn(self._sessions) if callable(turn) else turn
            if callable(turn):
                async for item in items:
                    yield item
            else:
                for item in items:
                    yield item

        async def interrupt(self) -> None:
            self._sessions.interrupted.set()


def _ai(sessions: _Sessions, monkeypatch: pytest.MonkeyPatch, corrections: int = 0) -> AI:
    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient",
                        lambda options: sessions.client(options))
    monkeypatch.setattr(ai_module, "_MAX_OUTPUT_CORRECTIONS", corrections)
    return AI()


class _Owner:
    """Stands in for a canonical owner; counts what reached it."""

    def __init__(self, refuses: str = "") -> None:
        self.calls: list[dict[str, Any]] = []
        self._refuses = refuses

    def __call__(self, arguments: dict[str, Any], tool: AITool) -> Any:
        self.calls.append(arguments)
        if self._refuses:
            raise AppError(self._refuses)
        return {"rows": len(self.calls)}


class TestSelection:
    def test_the_engine_mechanism_selects_claude_tooling(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sessions = _Sessions([_result("Hello")])
        task = _task()

        result = _ai(sessions, monkeypatch).execute_task(task)

        assert result.text == "Hello"
        assert (result.usage.input_tokens, result.usage.output_tokens) == (3, 2)
        assert task.status == AITask.COMPLETED
        assert sessions.queries == ["What is this?" + build_envelope_instruction()]

    def test_a_mechanism_ai_does_not_run_fails_the_task(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = _task(execution_mechanism="elsewhere")

        with pytest.raises(AIConfigurationError, match="'elsewhere'"):
            _ai(_Sessions(), monkeypatch).execute_task(task)

        assert task.status == AITask.FAILED

    def test_an_unstated_mechanism_is_pydantic_ai(self) -> None:
        assert AITask(model_identifier="ollama:x").execution_mechanism == "pydantic_ai"

    def test_hydration_carries_the_engine_row_mechanism(self) -> None:
        configuration = [{"default_profile_key": "claude_subscription", "is_enabled": True,
                          "task_key": "any", "profile_key": "claude_subscription", "tools": []}]
        engines = [{"profile_key": "claude_subscription", "is_enabled": True,
                    "model_identifier": "claude-sonnet-4-6",
                    "execution_mechanism": "claude_agent_sdk"}]

        task = AITask.hydrate(configuration, engines, [], installation="local",
                              input=AIInput.prompt("x"))

        assert task.execution_mechanism == "claude_agent_sdk"


class TestIsolation:
    def test_the_cli_is_isolated_to_the_task(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions = _Sessions([_result("Hello")])
        ai = _ai(sessions, monkeypatch)

        ai.execute_task(_task(max_turns=23))

        options = sessions.options[0]
        assert options.model == "claude-sonnet-4-6"
        assert options.system_prompt == "Explain it."
        assert (options.tools, options.setting_sources) == ([], [])
        assert (options.mcp_servers, options.allowed_tools) == ({}, [])
        # No direct access to the estate: unapproved calls refused, no MCP server
        # from user or project configuration.
        assert options.permission_mode == "dontAsk"
        assert options.extra_args == {"strict-mcp-config": None}
        assert options.max_turns == 23
        assert options.output_format is None
        assert options.include_partial_messages is False
        # The SDK starts Rey's launcher, told only which real CLI to exec (#1647).
        assert options.cli_path == str(ai_module._HEADLESS_LAUNCHER)
        assert set(options.env) == {"REY_HEADLESS_CLAUDE_CLI"}
        assert options.env["REY_HEADLESS_CLAUDE_CLI"].endswith("/_bundled/claude")
        # A profile stating no effort passes none: the engine's own default (#1741).
        assert options.effort is None


class TestProfileEffort:
    def test_the_profiles_effort_reaches_the_cli(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The effort hydration took from the engine profile's options (#1741)."""
        sessions = _Sessions([_result("Hello")])

        _ai(sessions, monkeypatch).execute_task(_task(effort="low"))

        assert sessions.options[0].effort == "low"

    def test_hydration_carries_the_effort_to_execution(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        configuration = [{"default_profile_key": "reasoning_profile", "is_enabled": True,
                          "task_key": "any", "tools": []}]
        engines = [{"profile_key": "reasoning_profile", "is_enabled": True,
                    "model_identifier": "claude-sonnet-4-6",
                    "execution_mechanism": "claude_agent_sdk", "options": {"effort": "medium"}}]
        task = AITask.hydrate(configuration, engines, [], installation="local",
                              input=AIInput.prompt("What is this?"))
        sessions = _Sessions([_result("Hello")])

        _ai(sessions, monkeypatch).execute_task(task)

        assert sessions.options[0].effort == "medium"


class TestStructuredAndCorrection:
    def test_structured_output_is_asked_for_and_corrected_in_the_same_session(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sessions = _Sessions([_result(structured={"wrong": 1})],
                             [_result(structured={"answer": "ready"})])

        result = _ai(sessions, monkeypatch, corrections=1).execute_task(
            _task(output=AIOutputSpec.schema_of(SCHEMA)),
        )

        assert result.value == {"answer": "ready"}
        assert len(sessions.options) == 1
        assert sessions.options[0].output_format == {"type": "json_schema", "schema": SCHEMA}
        assert len(sessions.queries) == 2
        assert sessions.queries[1] and sessions.queries[1] != "What is this?"
        assert (result.usage.input_tokens, result.usage.output_tokens) == (6, 4)

    def test_corrections_are_bounded_by_the_allowance(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sessions = _Sessions([_result(structured={"wrong": 1})],
                             [_result(structured={"wrong": 2})])
        task = _task(output=AIOutputSpec.schema_of(SCHEMA))

        with pytest.raises(AIOutputError, match="satisfies its contract"):
            _ai(sessions, monkeypatch, corrections=1).execute_task(task)

        assert len(sessions.queries) == 2
        assert task.status == AITask.FAILED


#: The answer run 7322 gave (#1396): a valid envelope behind narration, in a code fence.
#: An answer with no artifact a text-only destination accepts: it needs correcting.
_NARRATED = "I have enough from my queries. Here are your slides, described in prose."
#: One envelope behind narration and inside a fence: formatting, recovered (#1714).
_ENVELOPE_NARRATED = ("I have enough from my queries. Let me compose it.\n\n```json\n"
                      + enveloped("# Slides") + "\n```")


def _envelope_result(raw: str) -> ResultMessage:
    """A ResultMessage whose text answer is ``raw``, exactly as the model sent it."""
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                         num_turns=1, session_id="s",
                         usage={"input_tokens": 3, "output_tokens": 2}, result=raw)


def _investigation() -> list[Any]:
    """One tool call and its result, as the CLI reports them, before the answer."""
    return [
        AssistantMessage(content=[ToolUseBlock(id="t1", name="mcp__rey__run_query",
                                               input={"sql": "select 1"})],
                         model="claude-sonnet-4-6"),
        UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="1 row")]),
    ]


class TestEnvelopeCorrection:
    """#1396: one correction of a malformed envelope, in the same session.

    Held on a destination that does not accept markdown: there a narrated answer is
    no artifact and is corrected; where markdown is accepted it is the answer (#1714).
    """

    def test_the_governed_allowance_is_one_correction(self) -> None:
        assert ai_module._MAX_OUTPUT_CORRECTIONS == 1

    def test_a_malformed_envelope_then_a_valid_one_completes_in_one_session(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sessions = _Sessions([*_investigation(), _envelope_result(_NARRATED)],
                             [_envelope_result(enveloped("# Slides"))])
        task = _task(artifact_types=("text",))

        result = _ai(sessions, monkeypatch,
                     corrections=ai_module._MAX_OUTPUT_CORRECTIONS).execute_task(task)

        assert result.text == "# Slides"
        assert task.status == AITask.COMPLETED
        # One session: the correction is a second query in it, not a new run.
        assert len(sessions.options) == 1 and len(sessions.queries) == 2
        # What the model is told names the fault and what to return.
        assert "Return only the JSON envelope: nothing before or after it, and no code " \
               "fence around it." in sessions.queries[1]
        # The investigation is not repeated: the one tool call, from the first answer.
        assert [call.name for call in result.tool_calls] == ["run_query"]
        # Both tries recorded: the refused one with its raw output, then the accepted one.
        attempts = result.execution.attempts
        assert [one.failed for one in attempts] == [True, False]
        assert attempts[0].raw_output == _NARRATED
        assert "Expected a JSON envelope" in attempts[0].error
        assert attempts[1].raw_output == enveloped("# Slides")
        assert result.output.raw == enveloped("# Slides")

    def test_two_malformed_answers_reach_the_conversation_undelivered(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """After its one correction, the answer is the reader's, never its destination's."""
        sessions = _Sessions([_envelope_result(_NARRATED)], [_envelope_result(_NARRATED)])
        task = _task(artifact_types=("text",))

        result = _ai(sessions, monkeypatch,
                     corrections=ai_module._MAX_OUTPUT_CORRECTIONS).execute_task(task)

        assert task.status == AITask.COMPLETED
        assert len(sessions.queries) == 2
        assert [one.failed for one in result.execution.attempts] == [True, True]
        assert result.media_type == "text/markdown" and result.text.endswith(_NARRATED)
        assert result.output.notes[0].startswith("UNDELIVERED: ")

    def test_an_envelope_behind_narration_completes_without_a_correction(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Formatting, absorbed (#1714): the narrated envelope is the answer."""
        sessions = _Sessions([_envelope_result(_ENVELOPE_NARRATED)])

        result = _ai(sessions, monkeypatch,
                     corrections=ai_module._MAX_OUTPUT_CORRECTIONS).execute_task(
                         _task(artifact_types=("text",)))

        assert result.text == "# Slides" and len(sessions.queries) == 1

    def test_validation_is_unchanged_a_corrected_answer_is_never_delivered_as_text(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The correction is validated exactly as the first answer: prose is no text
        # artifact, so it reaches the conversation and not the destination.
        sessions = _Sessions([_envelope_result(_NARRATED)],
                             [_envelope_result("Here are your slides.")])

        result = _ai(sessions, monkeypatch,
                     corrections=ai_module._MAX_OUTPUT_CORRECTIONS).execute_task(
                         _task(artifact_types=("text",)))

        assert result.media_type == "text/markdown"
        assert result.output.notes[0].startswith("UNDELIVERED: ")


class TestEvents:
    def test_sdk_messages_are_told_as_canonical_events(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        turn = [
            StreamEvent(uuid="u", session_id="s", event={
                "type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hel"},
            }),
            AssistantMessage(content=[
                TextBlock("Hel"),
                ToolUseBlock(id="t1", name="mcp__rey__run_query", input={"sql": "select 1"}),
            ], model="claude-sonnet-4-6"),
            UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="1 row")]),
            RateLimitEvent(rate_limit_info=RateLimitInfo(
                status="allowed_warning", resets_at=1700000000, rate_limit_type="five_hour",
            ), uuid="u", session_id="s"),
            _result("Hello"),
        ]
        sessions = _Sessions(turn)
        events: list[AIEvent] = []

        _ai(sessions, monkeypatch).execute_task(_task(), observe=events.append)

        assert sessions.options[0].include_partial_messages is True
        # Tool activity and status stream; the text arriving -- the envelope -- does not.
        # Once the engine has answered (#1849): its session facts and its context reading,
        # then what Rey supplied the session, then the ending.
        assert [event.kind for event in events] == [
            AIEventKind.EXECUTION_STARTED,
            AIEventKind.TOOL_CALL_REQUESTED, AIEventKind.TOOL_RESULT_ACCEPTED,
            AIEventKind.RATE_LIMITED, AIEventKind.ENGINE_SESSION,
            AIEventKind.CONTEXT_MEASURED, AIEventKind.ENGINE_SESSION,
            AIEventKind.EXECUTION_COMPLETED,
        ]
        assert events[1].tool_call.name == "run_query"
        assert events[1].tool_call.arguments == {"sql": "select 1"}
        assert (events[2].tool_result.call_id, events[2].tool_result.failed) == ("t1", False)
        assert events[3].metadata == {"status": "allowed_warning", "resets_at": 1700000000,
                                      "rate_limit_type": "five_hour"}
        assert events[3].projection()["kind"] == "rate_limited"


class TestTools:
    def test_the_task_tools_are_served_in_process_and_only_they_are_allowed(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sessions = _Sessions([_result("done")])
        owner = _Owner()

        _ai(sessions, monkeypatch).execute_task(
            _task(tools=TOOLS), {"database.query": owner, "tree.children": owner},
        )

        options = sessions.options[0]
        assert set(options.mcp_servers) == {"rey"}
        assert options.allowed_tools == ["mcp__rey__run_query", "mcp__rey__list_children"]

    def test_a_call_runs_through_invoke_and_is_not_repeated(self) -> None:
        import asyncio

        owner = _Owner()
        run_query = {tool.name: tool for tool in AIToolSet(
            TOOLS, {"database.query": owner, "tree.children": owner},
        ).sdk_tools()}["run_query"]

        first = asyncio.run(run_query.handler({"sql": "select 1"}))
        again = asyncio.run(run_query.handler({"sql": "select 1"}))

        assert first == again == {"content": [{"type": "text", "text": '{"rows": 1}'}]}
        assert owner.calls == [{"sql": "select 1"}]
        assert run_query.input_schema == QUERY_SCHEMA

    def test_broken_arguments_and_refusals_are_error_results(self) -> None:
        import asyncio

        tools = {tool.name: tool for tool in AIToolSet(
            TOOLS, {"database.query": _Owner(refuses="not allowed"), "tree.children": _Owner()},
        ).sdk_tools()}

        broken = asyncio.run(tools["run_query"].handler({}))
        refused = asyncio.run(tools["run_query"].handler({"sql": "drop"}))

        assert broken["is_error"] is True
        assert refused == {"content": [{"type": "text", "text": "not allowed"}], "is_error": True}


class TestCancellation:
    def test_a_withdrawal_interrupts_the_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        under_way = threading.Event()

        async def waiting(sessions: _Sessions) -> AsyncIterator[Any]:
            import asyncio

            under_way.set()
            while not sessions.interrupted.is_set():
                await asyncio.sleep(0.01)
            yield _result(subtype="error_during_execution", is_error=True)

        sessions = _Sessions(waiting)
        ai, task = _ai(sessions, monkeypatch), _task()
        signalled: list[bool] = []

        def cancel() -> None:
            under_way.wait(5)
            signalled.append(ai.cancel_task(task.id))

        canceller = threading.Thread(target=cancel, daemon=True)
        canceller.start()
        events: list[AIEvent] = []

        with pytest.raises(AICancelled, match="was cancelled"):
            ai.execute_task(task, observe=events.append)
        canceller.join(5)

        assert signalled == [True]
        assert sessions.interrupted.is_set()
        assert task.status == AITask.CANCELLED
        assert events[-1].kind is AIEventKind.EXECUTION_CANCELLED
        assert AIEventKind.EXECUTION_FAILED not in [event.kind for event in events]


class TestFailureUsage:
    """A failure keeps what the queries before it measured (#1748 S2)."""

    def test_a_usage_limit_keeps_the_querys_usage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with pytest.raises(AIExecutionError) as raised:
            _ai(_Sessions([_result(subtype="error_max_turns", is_error=True)]),
                monkeypatch).execute_task(_task())

        assert (raised.value.usage.input_tokens, raised.value.usage.output_tokens) == (3, 2)
        assert raised.value.execution_id

    def test_a_session_without_a_result_measured_nothing(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        with pytest.raises(AIProviderError) as raised:
            _ai(_Sessions([]), monkeypatch).execute_task(_task())

        assert raised.value.usage.input_tokens is None
        assert raised.value.usage.output_tokens is None

    def test_a_cancellation_keeps_the_interrupted_querys_usage(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        under_way = threading.Event()

        async def waiting(sessions: _Sessions) -> AsyncIterator[Any]:
            import asyncio

            under_way.set()
            while not sessions.interrupted.is_set():
                await asyncio.sleep(0.01)
            yield _result(subtype="error_during_execution", is_error=True)

        sessions = _Sessions(waiting)
        ai, task = _ai(sessions, monkeypatch), _task()
        canceller = threading.Thread(
            target=lambda: (under_way.wait(5), ai.cancel_task(task.id)), daemon=True)
        canceller.start()

        with pytest.raises(AICancelled) as raised:
            ai.execute_task(task)
        canceller.join(5)

        assert (raised.value.usage.input_tokens, raised.value.usage.output_tokens) == (3, 2)
        assert raised.value.execution_id

    def test_an_unexpected_failure_keeps_the_completed_queries_usage(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def broken(sessions: _Sessions) -> AsyncIterator[Any]:
            raise RuntimeError("the session broke")
            yield  # pragma: no cover -- an async generator

        # The first answer needs a correction; the correction query breaks the session.
        sessions = _Sessions([_result(structured={"wrong": 1})], broken)

        with pytest.raises(AIExecutionError) as raised:
            _ai(sessions, monkeypatch, corrections=1).execute_task(
                _task(output=AIOutputSpec.schema_of(SCHEMA)))

        assert (raised.value.usage.input_tokens, raised.value.usage.output_tokens) == (3, 2)


class TestFailures:
    @pytest.mark.parametrize(("turn", "error"), [
        ([_result(subtype="error_max_turns", is_error=True)], AIExecutionError),
        ([_result(subtype="error_during_execution", is_error=True)], AIProviderError),
        ([], AIProviderError),
    ])
    def test_an_unsuccessful_session_is_a_rey_error(
        self, monkeypatch: pytest.MonkeyPatch, turn: list[Any], error: type[Exception],
    ) -> None:
        task = _task()

        with pytest.raises(error):
            _ai(_Sessions(turn), monkeypatch).execute_task(task)

        assert task.status == AITask.FAILED

    @pytest.mark.parametrize(("fails", "error"), [
        (CLINotFoundError("no claude"), AIConfigurationError),
        (ProcessError("exited", exit_code=1), AIProviderError),
    ])
    def test_a_cli_that_cannot_run_is_a_rey_error(
        self, monkeypatch: pytest.MonkeyPatch, fails: Exception, error: type[Exception],
    ) -> None:
        task = _task()

        with pytest.raises(error):
            _ai(_Sessions(fails=fails), monkeypatch).execute_task(task)

        assert task.status == AITask.FAILED

    def test_a_refusal_keeps_the_engines_own_reason(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An error the engine reports as its result text is the diagnosis; it is kept."""
        refused = ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=True, num_turns=1,
            session_id="s", usage={}, result="Invalid API key · Please run /login",
        )

        with pytest.raises(AIProviderError) as raised:
            _ai(_Sessions([refused]), monkeypatch).execute_task(_task())

        assert "Invalid API key · Please run /login" in str(raised.value)
        assert raised.value.cause == "Invalid API key · Please run /login"
