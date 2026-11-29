"""Every LLM execution's evidence names it and keeps what it consumed (#1748 S2).

A failed or cancelled execution's LLM_ANALYSIS_FAILURE record carries the
execution_id the engine ran under -- the one its events carry -- and the token
counts measured before it ended, null where none were; a result carries every
count. The run log writers pass the usage count fields as integers or null and
still mask every other secret-like key. Tokens only: no cost is recorded.
"""

from __future__ import annotations

from typing import Any

import pytest
from rey_lib.ai.errors import AIExecutionError
from rey_lib.ai.evidence import failure_of, result_of, usage_of
from rey_lib.ai.results import AIUsage
from rey_lib.logs.record_enrichment import sanitize_log_value
from tests.test_ai_recording import _Engine, _Evidence, _ai, _task

_UNMEASURED = {"input_tokens": None, "output_tokens": None, "cache_read_tokens": None,
               "cache_write_tokens": None, "effective_input_tokens": None}


def test_a_failed_execution_names_its_execution_and_keeps_unmeasured_usage_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine(fails=RuntimeError("the engine broke"))
    evidence = _Evidence(engine=engine)

    with pytest.raises(AIExecutionError):
        _ai(engine, monkeypatch).execute_recorded(_task(), None, evidence)

    _, record_type, failure = evidence.appended[-1]
    assert record_type == "LLM_ANALYSIS_FAILURE" and failure["status"] == "failed"
    assert failure["execution_id"]
    # No response came back, so nothing was measured: every count is null, never 0.
    # (Streamed, Pydantic AI keeps its own in-progress response, whose unreported
    # counts it states as 0 -- the library's limitation kept as given, #1754.)
    assert failure["usage"] == _UNMEASURED


def test_a_failure_names_the_execution_its_events_name(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _Engine(fails=RuntimeError("the engine broke"))
    evidence = _Evidence(engine=engine)
    told: list[Any] = []

    with pytest.raises(AIExecutionError):
        _ai(engine, monkeypatch).execute_recorded(_task(), None, evidence, observe=told.append)

    _, _, failure = evidence.appended[-1]
    assert failure["execution_id"] == told[-1].execution_id


def test_each_failed_execution_has_its_own_execution_id(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _Engine(fails=RuntimeError("the engine broke"))
    evidence = _Evidence(engine=engine)
    ai = _ai(engine, monkeypatch)

    for _ in range(2):
        with pytest.raises(AIExecutionError):
            ai.execute_recorded(_task(), None, evidence)

    ids = [fields["execution_id"] for _, kind, fields in evidence.appended
           if kind == "LLM_ANALYSIS_FAILURE"]
    assert len(ids) == 2 and len(set(ids)) == 2


def test_a_failure_keeps_what_was_measured_before_it_ended() -> None:
    measured = AIUsage(input_tokens=3, output_tokens=0, cache_read_tokens=2300,
                       cache_write_tokens=0, effective_input_tokens=2303)

    recorded = failure_of(object(), "cancelled", "withdrawn", execution_id="e1",
                          usage=measured)

    assert recorded["execution_id"] == "e1" and recorded["status"] == "cancelled"
    # A measured zero is 0; nothing is estimated or added.
    assert recorded["usage"] == {"input_tokens": 3, "output_tokens": 0,
                                 "cache_read_tokens": 2300, "cache_write_tokens": 0,
                                 "effective_input_tokens": 2303}


def test_a_failure_before_any_execution_names_none() -> None:
    recorded = failure_of(object(), "failed", "refused before the engine")

    assert "execution_id" not in recorded
    assert recorded["usage"] == _UNMEASURED


def test_a_result_records_every_count_and_no_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _Engine()
    evidence = _Evidence(engine=engine)

    result = _ai(engine, monkeypatch).execute_recorded(_task(), None, evidence)

    _, _, answered = evidence.appended[-1]
    assert answered["usage"] == usage_of(result.usage)
    assert set(answered["usage"]) == set(_UNMEASURED)
    assert not any("cost" in str(name) for name in answered)


def test_the_writers_pass_usage_counts_as_integers_or_null_and_mask_the_rest() -> None:
    written = sanitize_log_value({"usage": {
        "input_tokens": 3, "output_tokens": 0, "cache_read_tokens": None,
        "cache_write_tokens": 12, "effective_input_tokens": None,
    }, "refresh_token": "abc", "cache_read_tokens_text": "x"})

    assert written["usage"] == {"input_tokens": 3, "output_tokens": 0,
                                "cache_read_tokens": None, "cache_write_tokens": 12,
                                "effective_input_tokens": None}
    assert written["refresh_token"] == "[REDACTED]"
    assert written["cache_read_tokens_text"] == "[REDACTED]"


@pytest.mark.parametrize("value", ["123", True, -1, 1.5])
def test_a_count_field_that_is_not_a_count_stays_masked(value: Any) -> None:
    assert sanitize_log_value({"cache_read_tokens": value})["cache_read_tokens"] == "[REDACTED]"


def test_result_of_records_the_engines_counts_as_given() -> None:
    from types import SimpleNamespace

    usage = AIUsage(input_tokens=5, output_tokens=7, cache_read_tokens=0,
                    cache_write_tokens=None, effective_input_tokens=None)
    result = SimpleNamespace(
        execution=SimpleNamespace(execution_id="e2", finish_reason="completed", attempts=(),
                                  started_at="", ended_at=""),
        output=SimpleNamespace(media_type="text/plain", raw="", notes=()),
        value=None, text="answer", usage=usage, tool_calls=(), tool_results=(),
        evidence=SimpleNamespace(prompt_digest=""))

    assert result_of(SimpleNamespace(), result)["usage"] == {
        "input_tokens": 5, "output_tokens": 7, "cache_read_tokens": 0,
        "cache_write_tokens": None, "effective_input_tokens": None}


def _answering(*replies: Any) -> Any:
    """A FunctionModel answering each request with the next reply, or raising it."""
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    pending = list(replies)

    def reply(messages: Any, info: Any) -> Any:
        given = pending.pop(0)
        if isinstance(given, Exception):
            raise given
        return ModelResponse(parts=[TextPart(given)])

    return FunctionModel(reply)


def test_a_declined_artifact_keeps_what_its_answer_consumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rey_lib.ai.errors import AIOutputError
    from tests.ai_answers import enveloped

    engine = _Engine()
    engine.model = _answering(enveloped("", "text", ["REJECTED: nothing to interpret"]))
    evidence = _Evidence(engine=engine)

    with pytest.raises(AIOutputError, match="declined"):
        _ai(engine, monkeypatch).execute_recorded(_task(), None, evidence)

    _, record_type, failure = evidence.appended[-1]
    assert record_type == "LLM_ANALYSIS_FAILURE" and failure["execution_id"]
    # The answer was measured; its counts are kept, not nulled.
    assert type(failure["usage"]["input_tokens"]) is int
    assert type(failure["usage"]["output_tokens"]) is int


def test_an_unexpected_failure_after_a_correction_keeps_the_first_requests_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rey_lib.ai import ai as ai_module

    from rey_lib.ai.requests import AIOutputSpec

    schema = {"type": "object", "properties": {"answer": {"type": "string"}},
              "required": ["answer"]}
    engine = _Engine()
    # The first answer does not satisfy the schema; the correction request breaks.
    engine.model = _answering("prose", RuntimeError("the engine broke"))
    evidence = _Evidence(engine=engine)
    ai = _ai(engine, monkeypatch)
    monkeypatch.setattr(ai_module, "_MAX_OUTPUT_CORRECTIONS", 1)

    with pytest.raises(AIExecutionError):
        ai.execute_recorded(_task(output=AIOutputSpec.schema_of(schema)), None, evidence)

    _, _, failure = evidence.appended[-1]
    assert failure["execution_id"]
    assert type(failure["usage"]["input_tokens"]) is int
    assert type(failure["usage"]["output_tokens"]) is int
