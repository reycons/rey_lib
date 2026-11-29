"""A request's LLM usage is derivable from the run log, handed-off executions included (#1767).

A request's executions are those under its task_run_id -- routing and the task it
chose, told apart by execution_id -- and those a request handed to another live
object ran under the target's own run, which name the handing request as
requested_by_task_run_id. The fact is carried unchanged through hydration and
rehydration and recorded only where given. request_usage adds every execution
once; a count any execution did not report is unknown for the request.
"""

from __future__ import annotations

from typing import Any

from rey_lib.ai.evidence import package_of, request_usage, result_of
from rey_lib.ai.results import AIUsage
from rey_lib.ai.task import AITask


def _task(**facts: Any) -> AITask:
    return AITask(task_key="explain", profile_key="local", model_identifier="ollama:qwen",
                  **facts)


def _execution(task_run_id: str, execution_id: str, *, requested_by: str = "",
               **counts: Any) -> dict[str, Any]:
    usage = {"input_tokens": 1, "output_tokens": 2, "cache_read_tokens": 3,
             "cache_write_tokens": 4, "effective_input_tokens": 8, **counts}
    return {"task_run_id": task_run_id, "execution_id": execution_id, "usage": usage,
            **({"requested_by_task_run_id": requested_by} if requested_by else {})}


def test_the_handing_request_is_a_task_fact_kept_by_rehydration() -> None:
    task = _task(requested_by_task_run_id="10940")

    assert task.requested_by_task_run_id == "10940"
    assert _task().requested_by_task_run_id == ""


def test_the_evidence_names_the_handing_request_only_where_there_is_one() -> None:
    handed = _task(requested_by_task_run_id="10940")
    here = _task()

    assert package_of(handed, None, "", None)["requested_by_task_run_id"] == "10940"
    assert "requested_by_task_run_id" not in package_of(here, None, "", None)


def test_a_result_names_the_handing_request() -> None:
    from types import SimpleNamespace

    result = SimpleNamespace(
        execution=SimpleNamespace(execution_id="e9", finish_reason="completed", attempts=(),
                                  started_at="", ended_at=""),
        output=SimpleNamespace(media_type="text/plain", raw="", notes=()),
        value=None, text="answer", usage=AIUsage(), tool_calls=(), tool_results=(),
        evidence=SimpleNamespace(prompt_digest=""))
    task = _task(requested_by_task_run_id="10940")

    recorded = result_of(task, result, task_run_id="12001")

    # Its own request run is unchanged; the handing request is beside it.
    assert recorded["task_run_id"] == "12001"
    assert recorded["requested_by_task_run_id"] == "10940"


def test_a_requests_usage_adds_its_direct_and_handed_off_executions_once() -> None:
    executions = [
        # The Workbench request 10940: routing, under its own run.
        _execution("10940", "route"),
        # Handed off: the target ran its own routing and task under run 12001.
        _execution("12001", "target-route", requested_by="10940"),
        _execution("12001", "target-task", requested_by="10940"),
        # The same execution read twice (e.g. a result and a trace) counts once.
        _execution("12001", "target-task", requested_by="10940"),
        # A package carries no usage; another request is not this one.
        {"task_run_id": "10940", "execution_id": "", "task_key": "select_task"},
        _execution("10950", "other"),
    ]

    assert request_usage(executions, "10940") == AIUsage(
        input_tokens=3, output_tokens=6, cache_read_tokens=9, cache_write_tokens=12,
        effective_input_tokens=24)


def test_a_count_one_execution_did_not_report_is_unknown_for_the_request() -> None:
    executions = [_execution("10940", "route"),
                  _execution("12001", "task", requested_by="10940", cache_read_tokens=None)]

    usage = request_usage(executions, "10940")

    assert usage.cache_read_tokens is None
    assert usage.input_tokens == 2


def test_a_view_record_with_a_stripped_count_is_unknown_not_zero() -> None:
    # run_llm_vw strips null counts, so an unreported count is an absent key.
    executions = [{"task_run_id": "10940", "execution_id": "e1",
                   "usage": {"input_tokens": 0, "output_tokens": 5}}]

    usage = request_usage(executions, "10940")

    assert (usage.input_tokens, usage.output_tokens) == (0, 5)
    assert usage.cache_read_tokens is None and usage.effective_input_tokens is None


def test_a_request_with_no_executions_measured_nothing() -> None:
    assert request_usage([], "10940") == AIUsage()


def test_no_request_named_counts_no_execution() -> None:
    executions = [{"execution_id": "e1", "usage": {"input_tokens": 4}}]

    assert request_usage(executions, "") == AIUsage()
