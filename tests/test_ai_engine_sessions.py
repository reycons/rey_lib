"""A conversation's engine session, kept by the engine across requests and tasks (#1725).

Deterministic: the Claude Agent SDK's client is replaced by a scripted one that records
what it was connected with, what it was asked and when it was ended; Pydantic AI runs a
scripted ``FunctionModel`` that records each request it receives. Rey's conversation is
the real ``AIConversation``. What is asserted is Rey's side of the owner's decision:

- the engine keeps its session across requests and task changes;
- the session's system prompt is fixed and task-neutral;
- the task's instructions are carried whole whenever they change, never when unchanged;
- Rey's history is given once, when a session is new; afterwards only what the session
  has not seen;
- a change of execution settings or tools resumes the same session natively;
- only the current execution's tools carry a call out;
- another engine, a failure, a release or serving's end ends the session;
- task selection keeps one client, reset before each selection (#1737).
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

import pytest

claude_agent_sdk = pytest.importorskip("claude_agent_sdk")

from claude_agent_sdk import AssistantMessage, ResultMessage  # noqa: E402

from rey_lib.ai import ai as ai_module  # noqa: E402
from rey_lib.ai.ai import AI  # noqa: E402
from rey_lib.ai.content import AIInput  # noqa: E402
from rey_lib.ai.conversation import AIConversation  # noqa: E402
from rey_lib.ai.errors import AIProviderError  # noqa: E402
from rey_lib.ai.requests import AIOutputSpec  # noqa: E402
from rey_lib.ai.task import AITask  # noqa: E402
from rey_lib.ai.tools import AITool, AIToolSet  # noqa: E402
from rey_lib.errors.error_utils import AppError  # noqa: E402
from tests.ai_answers import enveloped  # noqa: E402

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}},
          "required": ["answer"]}
RUN_QUERY = AITool(name="run_query", description="Run one read query.",
                   input_schema={"type": "object", "properties": {"sql": {"type": "string"}}},
                   replay_safe=True, capability_key="database.query")
LIST_CHILDREN = AITool(name="list_children", description="List a node's children.",
                       input_schema={"type": "object",
                                     "properties": {"node": {"type": "string"}}},
                       replay_safe=True, capability_key="tree.children")


class _Control:
    """The AI configuration a conversation's history limit is read from (none), and the
    conversation's stored history, which each request reads again (#2064)."""

    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self.messages = messages

    def ai_configuration(self, installation: str) -> list[dict[str, Any]]:
        return []

    def ai_conversation_messages(self, conversation_id: int) -> list[dict[str, Any]]:
        return [dict(one) for one in self.messages]


def _conversation(*messages: tuple[str, str, int]) -> AIConversation:
    """Rey's conversation, as restored: (role, content, run_id) in order."""
    stored = [{"sequence": number, "role": role, "content": content, "run_id": run_id}
              for number, (role, content, run_id) in enumerate(messages, 1)]
    return AIConversation(_Control(stored), 1, 7, {"kind": "workbench"}, conversation_id=3,
                          messages=stored)


def _stored(conversation: AIConversation) -> list[dict[str, Any]]:
    """The conversation's history as the database holds it."""
    return conversation._control.messages  # noqa: SLF001 -- the stand-in's store


def _record(conversation: AIConversation, run_id: int, prompt: str, answer: str) -> None:
    """An exchange recorded on the conversation, as ai_app records each ended run: in the
    database, from which the next request reads it (#2064)."""
    stored = _stored(conversation)
    base = len(stored)
    stored.extend([{"sequence": base + 1, "role": "user", "content": prompt,
                    "run_id": run_id},
                   {"sequence": base + 2, "role": "assistant", "content": answer,
                    "run_id": run_id}])


def _task(run_id: str = "", **facts: Any) -> AITask:
    given: dict[str, Any] = {
        "task_key": "explain", "profile_key": "claude_subscription",
        "model_identifier": "claude-sonnet-4-6", "execution_mechanism": "claude_agent_sdk",
        "instruction_key": "explain_v1", "contract_body": "Explain it.",
        "input": AIInput.prompt("What is this?"),
        # The engine profile's capacity (#2044, #2079): claude_subscription as configured.
        "context_window_tokens": 200000, "output_reserve_tokens": 32000,
        "compaction_threshold_tokens": 167000, "characters_per_token": 3.0,
    }
    given.update(facts)
    task = AITask(**given)
    if run_id:
        task.record_run(run_id)
    return task


def _result(text: str = "done", session_id: str = "session-1") -> ResultMessage:
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                         num_turns=1, session_id=session_id,
                         usage={"input_tokens": 3, "output_tokens": 2},
                         result=enveloped(text), structured_output=None)


class _Engine:
    """Stands in for ClaudeSDKClient: every client made, each answered as scripted."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.clients: list[_Engine.Client] = []

    def client(self, options: Any) -> "_Engine.Client":
        made = _Engine.Client(self, options)
        self.clients.append(made)
        return made

    class Client:
        def __init__(self, engine: "_Engine", options: Any) -> None:
            self.engine, self.options = engine, options
            self.queries: list[str] = []
            self.connected = self.disconnected = False

        async def connect(self) -> None:
            self.connected = True

        async def disconnect(self) -> None:
            self.disconnected = True

        async def interrupt(self) -> None:
            """Nothing runs long enough here to be interrupted."""

        async def query(self, prompt: str) -> None:
            self.queries.append(prompt)

        async def get_context_usage(self) -> dict[str, Any]:
            """The CLI's reading of its context (#1849), as the SDK names it."""
            return {"totalTokens": 1000, "maxTokens": 200000,
                    "autoCompactThreshold": 167000, "isAutoCompactEnabled": True}

        async def receive_response(self) -> AsyncIterator[Any]:
            if self.queries[-1] == ai_module._CLEAR:  # noqa: SLF001 -- the reset's reply
                return
            answer = self.engine.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            # As the CLI answers (#2043, #2078): the model call with its usage -- what the
            # session then holds -- before the query's result.
            yield AssistantMessage(content=[], model="claude-sonnet-4-6",
                                   message_id=f"call-{len(self.queries)}",
                                   usage={"input_tokens": 3, "cache_read_input_tokens": 1000,
                                          "cache_creation_input_tokens": 0,
                                          "output_tokens": 2})
            yield answer


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> _Engine:
    scripted = _Engine(*[_result(f"answer {number}") for number in range(1, 9)])
    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", scripted.client)
    return scripted


@pytest.fixture
def ai() -> Any:
    live = AI()
    yield live
    live.release_sessions()


class TestOneLiveSession:
    def test_follow_ups_continue_one_client_and_send_only_the_request(
            self, engine: _Engine, ai: AI) -> None:
        conversation = _conversation(("user", "What is Rey?", 1), ("assistant", "A platform.", 1))

        ai.execute_task(_task("10"), conversation=conversation)
        _record(conversation, 10, "What is this?", "answer 1")
        ai.execute_task(_task("11", input=AIInput.prompt("And this?")),
                        conversation=conversation)

        (client,) = engine.clients
        first, second = client.queries
        # The session's own system prompt is fixed and task-neutral.
        assert client.options.system_prompt == ai_module._SESSION_SYSTEM_PROMPT  # noqa: SLF001
        assert client.options.resume is None
        # Established: the task's instructions whole, then Rey's history once.
        assert first.startswith("<governing_instructions>\nExplain it.\n")
        assert "<conversation_history>" in first and "A platform." in first
        # Continued: the request alone -- no instructions, no history, nothing it has.
        assert "<governing_instructions>" not in second
        assert "<conversation_history>" not in second
        assert "<conversation_update>" not in second
        assert "And this?" in second and "A platform." not in second

    def test_a_task_change_keeps_the_session_and_carries_the_new_instructions_whole(
            self, engine: _Engine, ai: AI) -> None:
        conversation = _conversation()

        ai.execute_task(_task("10"), conversation=conversation)
        _record(conversation, 10, "What is this?", "answer 1")
        ai.execute_task(_task("11", task_key="comment_code", contract_body="Comment it."),
                        conversation=conversation)
        _record(conversation, 11, "What is this?", "answer 2")
        ai.execute_task(_task("12", task_key="comment_code", contract_body="Comment it."),
                        conversation=conversation)

        (client,) = engine.clients
        _, changed, unchanged = client.queries
        # The latest instructions, whole -- the earlier ones are superseded, not repeated.
        assert changed.startswith("<governing_instructions>\nComment it.\n")
        assert "Explain it." not in changed
        assert "<governing_instructions>" not in unchanged

    def test_a_saved_instruction_edit_is_carried_on_the_next_request(
            self, engine: _Engine, ai: AI) -> None:
        conversation = _conversation()

        ai.execute_task(_task("10"), conversation=conversation)
        _record(conversation, 10, "What is this?", "answer 1")
        ai.execute_task(_task("11", contract_body="Explain it, briefly."),
                        conversation=conversation)

        (client,) = engine.clients
        assert client.queries[1].startswith(
            "<governing_instructions>\nExplain it, briefly.\n")

    def test_shared_instructions_and_contract_are_carried_in_their_order(
            self, engine: _Engine, ai: AI) -> None:
        task = _task("10", instructions=({"instruction_key": "rey", "body": "Be Rey."},))

        ai.execute_task(task, conversation=_conversation())

        (query,) = engine.clients[0].queries
        assert query.startswith("<governing_instructions>\nBe Rey.\n\nExplain it.\n")

    def test_system_wide_instructions_are_the_sessions_and_task_ones_travel(
            self, engine: _Engine, ai: AI) -> None:
        # #1725 item 1: an instruction the installation does not narrow applies to every
        # task -- the session keeps it; a narrowed one goes with its task.
        task = _task("10", instructions=(
            {"instruction_key": "rey", "body": "Be Rey.", "narrowed": False},
            {"instruction_key": "dev", "body": "Follow the rules.", "narrowed": True}))

        ai.execute_task(task, conversation=_conversation())

        (client,) = engine.clients
        assert client.options.system_prompt == (
            ai_module._SESSION_SYSTEM_PROMPT + "\n\nBe Rey.")  # noqa: SLF001
        assert client.queries[0].startswith(
            "<governing_instructions>\nFollow the rules.\n\nExplain it.\n")
        assert "Be Rey." not in client.queries[0]

    def test_a_changed_system_wide_instruction_is_a_new_session_from_reys_history(
            self, engine: _Engine, ai: AI) -> None:
        # A resumed Claude session keeps its creation system prompt (#1725 probe 1).
        conversation = _conversation()

        ai.execute_task(_task("10", instructions=(
            {"instruction_key": "rey", "body": "Be Rey.", "narrowed": False},)),
            conversation=conversation)
        _record(conversation, 10, "What is this?", "answer 1")
        ai.execute_task(_task("11", instructions=(
            {"instruction_key": "rey", "body": "Be Rey, briefly.", "narrowed": False},)),
            conversation=conversation)

        first, second = engine.clients
        assert first.disconnected and second.options.resume is None
        assert second.options.system_prompt.endswith("Be Rey, briefly.")
        assert "<conversation_history>" in second.queries[0]

    def test_what_the_session_did_not_serve_is_carried_once_as_an_update(
            self, engine: _Engine, ai: AI) -> None:
        conversation = _conversation()

        ai.execute_task(_task("10"), conversation=conversation)
        _record(conversation, 10, "What is this?", "answer 1")
        # An exchange this session did not serve: a refusal recorded by selection.
        _record(conversation, 20, "Do something", "No available AI task fits this request.")
        ai.execute_task(_task("21"), conversation=conversation)
        _record(conversation, 21, "What is this?", "answer 2")
        ai.execute_task(_task("22"), conversation=conversation)

        _, updated, settled = engine.clients[0].queries
        assert "<conversation_update>" in updated
        assert "No available AI task fits this request." in updated
        assert "answer 1" not in updated
        assert "<conversation_update>" not in settled


class TestSettingsAndToolsResume:
    @pytest.mark.parametrize("changed", [
        {"tools": (LIST_CHILDREN,)},
        {"output": AIOutputSpec.schema_of(SCHEMA)},
        {"effort": "low"},
        {"max_turns": 3},
        {"model_identifier": "claude-opus-4-6"},
    ], ids=["tools", "output", "effort", "turns", "model"])
    def test_a_changed_connection_resumes_the_same_session_with_only_the_new_settings(
            self, engine: _Engine, ai: AI, changed: dict[str, Any]) -> None:
        conversation = _conversation()
        bound = {"database.query": lambda arguments, tool: "rows",
                 "tree.children": lambda arguments, tool: "children"}

        ai.execute_task(_task("10", tools=(RUN_QUERY,)), bound, conversation=conversation)
        _record(conversation, 10, "What is this?", "answer 1")
        if "output" in changed:
            engine.answers[0] = ResultMessage(
                subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                num_turns=1, session_id="session-1", usage={"input_tokens": 3},
                result=None, structured_output={"answer": "yes"})
        ai.execute_task(_task("11", **{"tools": (RUN_QUERY,), **changed}), bound,
                        conversation=conversation)

        first, resumed = engine.clients
        # The previous connection is ended; the new one resumes the engine's own session.
        assert first.disconnected and resumed.connected
        assert resumed.options.resume == "session-1"
        assert resumed.options.system_prompt == ai_module._SESSION_SYSTEM_PROMPT  # noqa: SLF001
        # Nothing of the previous connection: its tools, schema, effort, turns, model.
        expected_tools = ["mcp__rey__" + tool.name
                          for tool in changed.get("tools", (RUN_QUERY,))]
        assert resumed.options.allowed_tools == expected_tools
        if "output" in changed:
            assert resumed.options.output_format == {"type": "json_schema", "schema": SCHEMA}
        if "effort" in changed:
            assert resumed.options.effort == "low"
        if "max_turns" in changed:
            assert resumed.options.max_turns == 3
        if "model_identifier" in changed:
            assert resumed.options.model == "claude-opus-4-6"
        # Resumed, not re-established: no history, and the unchanged instructions not resent.
        assert "<conversation_history>" not in resumed.queries[0]
        assert "<governing_instructions>" not in resumed.queries[0]

    def test_held_and_resumed_clients_keep_reys_isolation(
            self, engine: _Engine, ai: AI) -> None:
        # #1725 item 6: what governs a fresh execution governs a session's connections.
        conversation = _conversation()
        bound = {"database.query": lambda arguments, tool: "rows",
                 "tree.children": lambda arguments, tool: "children"}

        ai.execute_task(_task("10", tools=(RUN_QUERY,)), bound, conversation=conversation)
        _record(conversation, 10, "q", "a")
        ai.execute_task(_task("11", tools=(LIST_CHILDREN,)), bound, conversation=conversation)

        for client, granted in zip(engine.clients, ("run_query", "list_children")):
            options = client.options
            assert options.tools == [] and options.setting_sources == []
            assert options.permission_mode == "dontAsk"
            assert options.extra_args == {"strict-mcp-config": None}
            assert set(options.mcp_servers) == {"rey"}
            assert options.allowed_tools == [f"mcp__rey__{granted}"]
            assert options.env == {ai_module._HEADLESS_CLI_VARIABLE:  # noqa: SLF001
                                   options.env[ai_module._HEADLESS_CLI_VARIABLE]}  # noqa: SLF001

    def test_unchanged_settings_and_tools_keep_the_connection(
            self, engine: _Engine, ai: AI) -> None:
        conversation = _conversation()
        bound = {"database.query": lambda arguments, tool: "rows"}

        ai.execute_task(_task("10", tools=(RUN_QUERY,)), bound, conversation=conversation)
        _record(conversation, 10, "q", "a")
        ai.execute_task(_task("11", tools=(RUN_QUERY,)), bound, conversation=conversation)

        assert len(engine.clients) == 1


class TestOnlyTheCurrentToolsCarryACallOut:
    def test_a_held_tool_calls_the_current_executions_binding(self) -> None:
        earlier = AIToolSet((RUN_QUERY,), {"database.query": lambda arguments, tool: "old"})
        current = AIToolSet((RUN_QUERY,), {"database.query": lambda arguments, tool: "new"})
        (served,) = earlier.sdk_tools(current=lambda: current)

        answered = asyncio.run(served.handler({"sql": "select 1"}))

        assert answered == {"content": [{"type": "text", "text": "new"}]}

    def test_a_tool_the_current_execution_does_not_offer_is_refused(self) -> None:
        earlier = AIToolSet((RUN_QUERY,), {"database.query": lambda arguments, tool: "rows"})
        current = AIToolSet((LIST_CHILDREN,), {"tree.children": lambda arguments, tool: "c"})
        (served,) = earlier.sdk_tools(current=lambda: current)

        refused = asyncio.run(served.handler({"sql": "select 1"}))

        assert refused["is_error"] is True
        assert "No AI tool is offered as 'run_query'" in refused["content"][0]["text"]


class TestASessionEnds:
    def test_another_engine_ends_the_session_and_begins_one_from_reys_history(
            self, engine: _Engine, ai: AI) -> None:
        conversation = _conversation()

        ai.execute_task(_task("10"), conversation=conversation)
        _record(conversation, 10, "What is this?", "answer 1")
        ai.execute_task(_task("11", profile_key="claude_sonnet_low"), conversation=conversation)

        first, second = engine.clients
        assert first.disconnected
        assert second.options.resume is None
        assert "<conversation_history>" in second.queries[0]
        assert "answer 1" in second.queries[0]
        assert second.queries[0].startswith("<governing_instructions>")

    def test_a_failed_request_ends_the_session_and_the_next_is_given_the_history(
            self, monkeypatch: pytest.MonkeyPatch, ai: AI) -> None:
        scripted = _Engine(_result("answer 1"), claude_agent_sdk.ProcessError("gone"),
                           _result("answer 3"))
        monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", scripted.client)
        conversation = _conversation()

        ai.execute_task(_task("10"), conversation=conversation)
        _record(conversation, 10, "What is this?", "answer 1")
        with pytest.raises(AIProviderError):
            ai.execute_task(_task("11"), conversation=conversation)
        ai.execute_task(_task("12"), conversation=conversation)

        first, second = scripted.clients
        assert first.disconnected
        assert second.options.resume is None
        assert "<conversation_history>" in second.queries[0]

    def test_reys_own_refusal_keeps_the_session_with_the_request_in_it(
            self, monkeypatch: pytest.MonkeyPatch, ai: AI) -> None:
        # #1725 item 3: a turn limit is Rey's refusal, not a lost session -- verified live:
        # the engine's session answers the next request (/tmp probe, 2026-12-01).
        limited = ResultMessage(subtype="error_max_turns", duration_ms=1, duration_api_ms=1,
                                is_error=True, num_turns=1, session_id="session-1",
                                usage={"input_tokens": 3}, result=None)
        scripted = _Engine(_result("answer 1"), limited, _result("answer 3"))
        monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", scripted.client)
        conversation = _conversation()

        ai.execute_task(_task("10"), conversation=conversation)
        _record(conversation, 10, "What is this?", "answer 1")
        with pytest.raises(ai_module.AIExecutionError):
            ai.execute_task(_task("11"), conversation=conversation)
        # As ai_app records a failed run: the prompt, no answer.
        stored = _stored(conversation)
        stored.append({"sequence": len(stored) + 1, "role": "user", "content": "What is this?",
                       "run_id": 11})
        ai.execute_task(_task("12"), conversation=conversation)

        (client,) = scripted.clients
        assert not client.disconnected
        # The failed request is in the engine's session: it is not carried again.
        assert "<conversation_update>" not in client.queries[2]
        assert "<conversation_history>" not in client.queries[2]

    def test_releasing_the_conversation_ends_its_session_and_serving_ends_them_all(
            self, engine: _Engine, ai: AI) -> None:
        one, two = _conversation(), _conversation()

        ai.execute_task(_task("10"), conversation=one)
        ai.execute_task(_task("11"), conversation=two)
        ai.release_session(one)

        assert [client.disconnected for client in engine.clients] == [True, False]
        ai.release_sessions()
        assert [client.disconnected for client in engine.clients] == [True, True]


class TestStatelessSelection:
    def test_selection_keeps_one_client_and_clears_it_before_each_selection(
            self, engine: _Engine, ai: AI) -> None:
        ai.execute_task(_task(task_key="select_task", contract_body="Choose."),
                        retained="select_task")
        ai.execute_task(_task(task_key="select_task", contract_body="Choose."),
                        retained="select_task")

        (client,) = engine.clients
        # Its contract is its system prompt, as before; nothing is carried in the request.
        assert client.options.system_prompt == "Choose."
        assert client.queries[1] == ai_module._CLEAR  # noqa: SLF001
        assert "<governing_instructions>" not in client.queries[2]
        assert len(client.queries) == 3

    def test_an_edited_selection_contract_is_a_new_client_never_resumed(
            self, engine: _Engine, ai: AI) -> None:
        ai.execute_task(_task(task_key="select_task", contract_body="Choose."),
                        retained="select_task")
        ai.execute_task(_task(task_key="select_task", contract_body="Choose one."),
                        retained="select_task")

        first, second = engine.clients
        assert first.disconnected
        assert second.options.system_prompt == "Choose one."
        assert second.options.resume is None


class TestPydanticAISession:
    @pytest.fixture
    def requests(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
        """Each request the scripted model receives: its messages and their instructions."""
        from pydantic_ai.messages import ModelResponse, TextPart
        from pydantic_ai.models.function import FunctionModel

        received: list[Any] = []

        def answer(messages: list[Any], info: Any) -> ModelResponse:
            received.append(list(messages))
            return ModelResponse(parts=[TextPart(enveloped(f"answer {len(received)}"))])

        monkeypatch.setattr(AI, "_model", lambda self, *given: FunctionModel(answer))
        return received

    @staticmethod
    def _pydantic(run_id: str, **facts: Any) -> AITask:
        # local_precision's capacity, as configured (#2044).
        return _task(run_id, execution_mechanism="pydantic_ai", profile_key="local_precision",
                     model_identifier="ollama:qwen2.5-coder:32b",
                     **{"context_window_tokens": 32768, "output_reserve_tokens": 4096,
                        "compaction_threshold_tokens": None, "characters_per_token": 3.0,
                        **facts})

    def test_every_request_is_given_the_prepared_context_and_only_the_current_instructions(
            self, requests: list[Any], ai: AI) -> None:
        # A STATELESS ENGINE (#2077, C6.3): each request is given the context Rey prepares,
        # never a replayed message list.
        conversation = _conversation(("user", "What is Rey?", 1), ("assistant", "A platform.", 1))

        ai.execute_task(self._pydantic("10"), conversation=conversation)
        _record(conversation, 10, "What is this?", "answer 1")
        ai.execute_task(self._pydantic("11", task_key="comment_code",
                                       contract_body="Comment it."),
                        conversation=conversation)

        first, second = requests
        assert "<conversation_history>" in first[-1].parts[-1].content
        # The second request alone, nothing replayed; its prepared context holds the whole
        # recorded history, the first exchange included.
        assert len(second) == 1
        given = second[-1].parts[-1].content
        assert "<conversation_history>" in given
        assert "A platform." in given and "answer 1" in given
        # The current task's instructions are the run's; none are carried in the request.
        assert second[-1].instructions == "Comment it."
        assert "<governing_instructions>" not in given
