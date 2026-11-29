"""Token consumption as each engine reports it, never cost (#1754, #1748 S1).

AIUsage holds input, output, cache-read, cache-write and effective input tokens; a
reported zero is a measurement and None is "not reported". The effective input counts
each cached token once: Pydantic AI's input_tokens already includes the cache; the
Claude Agent SDK's input_tokens is the uncached input, so the cache reads and writes
are added to it. The SDK reports usage per query, so the correction queries of one
execution are added together; what was measured is kept when an enveloped answer is
delivered to the conversation instead of its destination (#1714).
"""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("claude_agent_sdk")

from claude_agent_sdk import ResultMessage  # noqa: E402
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart  # noqa: E402
from pydantic_ai.models.function import AgentInfo, FunctionModel  # noqa: E402
from pydantic_ai.usage import RequestUsage, RunUsage  # noqa: E402

from rey_lib.ai import ai as ai_module  # noqa: E402
from rey_lib.ai.ai import AI, _accumulated, _pydantic_usage, _sdk_usage  # noqa: E402
from rey_lib.ai.results import AIUsage  # noqa: E402
from tests.ai_answers import enveloped  # noqa: E402

from tests.test_ai_claude_agent_sdk import _Sessions, _task as _sdk_task  # noqa: E402
from tests.test_ai_claude_agent_sdk import _ai as _sdk_ai  # noqa: E402
from tests.test_ai_task_execution import _task as _local_task  # noqa: E402


def _sdk_result(raw: str, **usage: int) -> ResultMessage:
    """One SDK query's result, with exactly the usage the CLI reported for it."""
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                         num_turns=1, session_id="s", usage=dict(usage), result=raw,
                         total_cost_usd=0.5)


_QUERY = {"input_tokens": 3, "cache_read_input_tokens": 2949, "cache_creation_input_tokens": 680,
          "output_tokens": 17}


class TestAIUsage:
    def test_nothing_reported_is_unknown_never_zero(self) -> None:
        usage = AIUsage()

        assert (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens,
                usage.cache_write_tokens, usage.effective_input_tokens) == (None,) * 5
        assert usage.total_tokens is None

    def test_the_total_is_effective_input_plus_output(self) -> None:
        usage = AIUsage(input_tokens=3, cache_read_tokens=2949, cache_write_tokens=680,
                        effective_input_tokens=3632, output_tokens=17)

        assert usage.total_tokens == 3649

    @pytest.mark.parametrize("missing", ["effective_input_tokens", "output_tokens"])
    def test_the_total_is_unknown_when_either_operand_is(self, missing: str) -> None:
        given = {"effective_input_tokens": 10, "output_tokens": 5, missing: None}

        assert AIUsage(**given).total_tokens is None

    def test_a_reported_zero_is_a_measurement(self) -> None:
        usage = AIUsage(effective_input_tokens=0, output_tokens=0)

        assert usage.total_tokens == 0

    def test_usage_carries_no_cost(self) -> None:
        assert not any("cost" in name for name in AIUsage.__dataclass_fields__)


class TestClaudeAgentSdkAccounting:
    def test_effective_input_adds_the_cache_to_the_uncached_input(self) -> None:
        usage = _sdk_usage(_QUERY)

        assert (usage.input_tokens, usage.cache_read_tokens, usage.cache_write_tokens) == (
            3, 2949, 680)
        assert usage.effective_input_tokens == 3632
        assert usage.output_tokens == 17

    @pytest.mark.parametrize("absent", ["input_tokens", "cache_read_input_tokens",
                                        "cache_creation_input_tokens"])
    def test_an_unreported_input_part_leaves_the_effective_input_unknown(self, absent: str) -> None:
        given = {name: value for name, value in _QUERY.items() if name != absent}

        assert _sdk_usage(given).effective_input_tokens is None

    def test_no_usage_at_all_is_unknown(self) -> None:
        assert _sdk_usage(None) == AIUsage()

    def test_queries_are_added_field_by_field_and_unknown_stays_unknown(self) -> None:
        first = _sdk_usage(_QUERY)
        second = _sdk_usage({**_QUERY, "output_tokens": 40})

        added = _accumulated([first, second])
        assert added.effective_input_tokens == 7264 and added.output_tokens == 57
        assert _accumulated([first, _sdk_usage({"output_tokens": 1})]).input_tokens is None

    def test_one_execution_reports_its_query_unchanged_and_no_cost(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sessions = _Sessions([_sdk_result(enveloped("Hello"), **_QUERY)])

        result = _sdk_ai(sessions, monkeypatch).execute_task(_sdk_task())

        assert result.usage == _sdk_usage(_QUERY)
        assert result.usage.total_tokens == 3649

    def test_a_correction_query_is_added_to_the_first_never_double_counted(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sessions = _Sessions([_sdk_result("prose, not an envelope", **_QUERY)],
                             [_sdk_result(enveloped("Hello"), **_QUERY)])

        # A text-only destination: prose is no text artifact, so it is corrected.
        result = _sdk_ai(sessions, monkeypatch, corrections=1).execute_task(
            _sdk_task(artifact_types=("text",)))

        assert len(sessions.queries) == 2
        assert result.usage.effective_input_tokens == 2 * 3632
        assert result.usage.output_tokens == 2 * 17

    def test_an_undelivered_answer_keeps_every_querys_usage(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#1714: delivered to the conversation instead -- its consumption is not lost."""
        sessions = _Sessions([_sdk_result("prose", **_QUERY)],
                             [_sdk_result("still prose", **_QUERY)])

        result = _sdk_ai(sessions, monkeypatch, corrections=1).execute_task(
            _sdk_task(artifact_types=("text",)))

        assert result.output.notes[0].startswith("UNDELIVERED: ")
        assert result.usage.effective_input_tokens == 2 * 3632
        assert result.usage.output_tokens == 2 * 17


class _LocalEngine:
    """A FunctionModel answering in turn, each response with the usage given for it."""

    def __init__(self, *answers: tuple[str, RequestUsage]) -> None:
        self._answers = list(answers)
        self.model = FunctionModel(self._answer)

    def _answer(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        text, usage = self._answers.pop(0)
        return ModelResponse(parts=[TextPart(text)], usage=usage)


def _local_ai(engine: _LocalEngine, monkeypatch: pytest.MonkeyPatch, corrections: int) -> AI:
    monkeypatch.setattr(ai_module, "_MAX_OUTPUT_CORRECTIONS", corrections)
    ai = AI()
    monkeypatch.setattr(ai, "_model", lambda *engine_facts: engine.model)
    return ai


_REQUEST = RequestUsage(input_tokens=2382, cache_read_tokens=2000, cache_write_tokens=0,
                        output_tokens=20)


class TestPydanticAiAccounting:
    def test_effective_input_is_the_reported_input_which_already_holds_the_cache(self) -> None:
        run = RunUsage()
        run.incr(_REQUEST)

        usage = _pydantic_usage(run)

        assert usage.input_tokens == usage.effective_input_tokens == 2382
        assert (usage.cache_read_tokens, usage.cache_write_tokens) == (2000, 0)
        assert usage.total_tokens == 2402

    def test_a_run_reports_the_librarys_own_total(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _LocalEngine((enveloped("Hello"), _REQUEST))

        result = _local_ai(engine, monkeypatch, 0).execute_task(_local_task())

        assert result.usage.effective_input_tokens == 2382
        assert result.usage.cache_read_tokens == 2000
        assert result.usage.output_tokens == 20

    def test_an_undelivered_answer_keeps_every_requests_usage(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#1714 on the Pydantic AI path: the responses' usage, summed as the library sums it."""
        engine = _LocalEngine(("prose", _REQUEST), ("still prose", _REQUEST))

        result = _local_ai(engine, monkeypatch, 1).execute_task(
            _local_task(artifact_types=("text",)))

        assert result.output.notes[0].startswith("UNDELIVERED: ")
        assert result.usage.effective_input_tokens == 2 * 2382
        assert result.usage.cache_read_tokens == 2 * 2000
        assert result.usage.output_tokens == 2 * 20


class TestTheRunLogRecord:
    def test_an_unreported_count_is_recorded_as_null_not_zero(self) -> None:
        from types import SimpleNamespace

        from rey_lib.ai.evidence import result_of

        result = SimpleNamespace(
            execution=SimpleNamespace(execution_id="e1", finish_reason="completed",
                                      attempts=(), started_at="", ended_at=""),
            output=SimpleNamespace(media_type="text/markdown", raw="", notes=()),
            value=None, text="answer", usage=AIUsage(output_tokens=0),
            tool_calls=(), tool_results=(), evidence=SimpleNamespace(prompt_digest=""))

        recorded: dict[str, Any] = result_of(SimpleNamespace(), result)

        # Every count as reported, null where unreported (#1748 S2): 0 stays 0.
        assert recorded["usage"] == {"input_tokens": None, "output_tokens": 0,
                                     "cache_read_tokens": None, "cache_write_tokens": None,
                                     "effective_input_tokens": None}
