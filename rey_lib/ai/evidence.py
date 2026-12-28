"""What AI records of an execution it was asked for under a caller's parent (#1305).

An application that asks for a task through ApplicationAI supplies its own place
-- its run, the record a new record is parented to, its nesting and correlation
(``RunLog.parent_context``) -- and the task carries it as its ``origin_id``, a
string fact the task itself never interprets. This module is what interprets it,
for exactly one purpose: AI records what it was sent and what it answered under
that place, and under nothing else.

The package is the one the finalization stage used to write, in its structure
and field names: ``analysis_name``, ``source_record_type``, ``instructions`` (the
task's contract), ``references`` (what the contract declares, loaded) and
``source`` (the record the application sent). What changed is who creates and
records it -- the AI, at the run -- not what it means.
"""

from __future__ import annotations

import json

from dataclasses import asdict, is_dataclass
from typing import Any, Iterable, Mapping, Sequence

from rey_lib.ai.errors import AIRequestError
from rey_lib.config.config_loader import parse_yaml
from rey_lib.errors.error_utils import ConfigError

__all__ = [
    "FAILURE_RECORD",
    "INTERPRETATION_RECORD",
    "INTERPRETATION_TASK",
    "PACKAGE_RECORD",
    "RESULT_RECORD",
    "failure_of",
    "origin_of",
    "package_of",
    "result_of",
    "trace_of",
]

#: The record types AI writes, as the run log already declares them (#1305):
#: the package it was sent; the completed interpretation of a run log; the
#: completed result of any other task; a failed or withdrawn execution.
PACKAGE_RECORD = "LLM_PACKAGE"
INTERPRETATION_RECORD = "LLM_INTERPRETATION"
RESULT_RECORD = "LLM_ANALYSIS_RESULT"
FAILURE_RECORD = "LLM_ANALYSIS_FAILURE"

#: The governed task whose completed answer is an interpretation.
INTERPRETATION_TASK = "log_interpretation"

#: What a caller's origin must name for AI to record under it.
_ORIGIN_REQUIRED = ("run_id", "parent_run_log_id")


def origin_of(task: Any) -> dict[str, Any] | None:
    """The caller's place a task carries as its ``origin_id``, read once, or None.

    None when the task carries no origin: nothing is recorded, and the task runs
    as any other. An origin that is present but is not the execution context it
    must be -- not a mapping, or naming no run or no parent record -- is refused
    before anything runs: evidence is never recorded under a substituted parent.

    Raises:
        AIRequestError: When the origin is malformed or incomplete.
    """
    text = str(getattr(task, "origin_id", "") or "").strip()
    if not text:
        return None
    key = getattr(task, "task_key", "") or "(default)"
    try:
        given = json.loads(text)
    except ValueError as malformed:
        raise AIRequestError(
            f"AI task '{key}' carries an origin that is not an execution context: {text[:80]!r}."
        ) from malformed
    if not isinstance(given, Mapping):
        raise AIRequestError(
            f"AI task '{key}' carries an origin that is not an execution context: {text[:80]!r}."
        )
    missing = [name for name in _ORIGIN_REQUIRED if given.get(name) in (None, "")]
    if missing:
        raise AIRequestError(
            f"AI task '{key}' carries an origin naming no {', '.join(missing)}; "
            "its evidence is recorded under no other run."
        )
    try:
        run_id = int(given["run_id"])
        parent_run_log_id = int(given["parent_run_log_id"])
        nest_level = int(given.get("nest_level") or 0)
    except (TypeError, ValueError) as invalid:
        raise AIRequestError(
            f"AI task '{key}' carries an origin whose run, parent record or nesting is not "
            f"a number: {text[:80]!r}."
        ) from invalid
    return {
        "run_id": run_id,
        "parent_run_log_id": parent_run_log_id,
        "nest_level": nest_level,
        "correlation_id": str(given.get("correlation_id") or ""),
        "app": str(given.get("app") or ""),
    }


def package_of(task: Any, source: Mapping[str, Any] | None, source_record_type: str,
               runtime: Any, *, task_run_id: str = "") -> dict[str, Any]:
    """The LLM package AI is sent, in the structure the finalization stage wrote.

    ``analysis_name`` is the task's instruction (``log_interpreter`` for the log
    interpretation); ``source_record_type`` what the application named its record;
    ``instructions`` the task's contract as the task holds it, parsed as the
    config loader parses governed YAML (a body that is not a mapping is carried as
    its text); ``references`` what that contract declares, loaded through the one
    existing loader, where it declares any; ``source`` the record the application
    sent. Nothing else. ``runtime`` is what resolves a declared reference's path
    (the loader reads its ``paths``); None loads none.
    """
    from rey_lib.logs.llm_package import load_contract_references

    instructions = _contract_of(task)
    package: dict[str, Any] = {
        "analysis_name": str(getattr(task, "instruction_key", "") or ""),
        "source_record_type": str(source_record_type or ""),
        "instructions": instructions,
    }
    declared = instructions.get("references")
    references = (load_contract_references(runtime, declared)
                  if runtime is not None and declared else None)
    if references:
        package["references"] = references
    # THE SHARED INSTRUCTIONS THE MODEL WAS GIVEN (#1337, #1344): each one's identity,
    # version and the body exactly as sent, in the order it was sent -- what the model
    # received, not a pointer to a contract that may change. None given, no key.
    shared = [
        {"instruction_key": str(one.get("instruction_key") or ""),
         "contract_key": str(one.get("contract_key") or ""),
         "contract_version": str(one.get("contract_version") or ""),
         "body": str(one.get("body") or "")}
        for one in (getattr(task, "instructions", ()) or ())
    ]
    if shared:
        package["shared_instructions"] = shared
    # THE VERIFIED EXPERIENCE THE MODEL WAS GIVEN (#1344 bounded recall): what was
    # retrieved before the budget, what was supplied -- ids, generations and the block
    # exactly as sent -- and how it was measured. Recall disabled or nothing retrieved,
    # no key.
    recalled = getattr(task, "experiences", None)
    if recalled is not None and recalled.retrieved:
        package["experience"] = recalled.evidence()
    package["source"] = dict(source) if source is not None else None
    # THE TASK THAT EXECUTED (#1344): the task this package was built for -- after
    # select_task chose, the chosen task, never the launch request. No task, no key.
    executed = str(getattr(task, "task_key", "") or "")
    if executed:
        package["task_key"] = executed
    _correlated(package, task, task_run_id)
    return package


def _correlated(record: dict[str, Any], task: Any, task_run_id: str = "") -> dict[str, Any]:
    """The task run this record belongs to, where the task has one (#1344).

    Filed under the caller's parent or the hosting application's own run alike, the
    record joins its task run, trace and conversation by this id; no run, no key.
    ``task_run_id`` is the run as named before execution began (as ``trace_of``
    takes it): the task's own ``run_id`` is cleared while the engine runs.
    """
    named = str(task_run_id or getattr(task, "run_id", "") or "")
    if named:
        record["task_run_id"] = named
    # THE REQUEST IT WAS HANDED FROM (#1767): the Workbench request run that handed
    # this request to its application, carried unchanged; a request made here, no key.
    requested = str(getattr(task, "requested_by_task_run_id", "") or "")
    if requested:
        record["requested_by_task_run_id"] = requested
    record["task_id"] = str(getattr(task, "id", "") or "")
    record["task_key"] = str(getattr(task, "task_key", "") or "")
    record["model_identifier"] = str(getattr(task, "model_identifier", "") or "")
    record["execution_mechanism"] = str(getattr(task, "execution_mechanism", "") or "")
    # THE ENGINE AS RESOLVED (#1742): the profile the executed task hydrated to, and the
    # effort Rey passes to the SDK -- None when it passes none. What was passed, not what
    # the provider applied, and never what a caller merely requested.
    record["profile_key"] = str(getattr(task, "profile_key", "") or "")
    passed = str(getattr(task, "effort", "") or "")
    record["effort"] = (passed or None) if record["execution_mechanism"] == "claude_agent_sdk" else None
    return record


def result_of(task: Any, result: Any, *, task_run_id: str = "") -> dict[str, Any]:
    """What came back, as the completed execution states it."""
    execution = result.execution
    output = result.output
    finish = getattr(execution, "finish_reason", "")
    return _correlated({
        "execution_id": str(getattr(execution, "execution_id", "") or ""),
        "analysis_name": str(getattr(task, "instruction_key", "") or ""),
        "finish_reason": str(getattr(finish, "value", finish) or ""),
        "media_type": str(getattr(output, "media_type", "") or ""),
        "output": result.value if result.value is not None else result.text,
        # What the model answered, exactly as received, and every try before it.
        "raw_output": str(getattr(output, "raw", "") or ""),
        "attempts": [_attempt(one) for one in getattr(execution, "attempts", ())],
        "usage": usage_of(result.usage),
        "tool_calls": [_plain(call) for call in result.tool_calls],
        "tool_results": [_plain(answer) for answer in result.tool_results],
        # An answer whose artifact could not be delivered says so (#1714).
        **_delivery_of(output),
        **_account_of(getattr(result.evidence, "metadata", {}).get("account")),
        "prompt_digest": str(getattr(result.evidence, "prompt_digest", "") or ""),
        "started_at": str(getattr(execution, "started_at", "") or ""),
        "ended_at": str(getattr(execution, "ended_at", "") or ""),
    }, task, task_run_id)


def _account_of(account: Any) -> dict[str, Any]:
    """Rey's account of what an execution ran (#3219), or nothing."""
    return {"account": account} if account else {}


def _delivery_of(output: Any) -> dict[str, Any]:
    """The artifact delivery failure an answer carries, or nothing (#1714)."""
    from rey_lib.artifacts.envelope import undelivered_reason_from_notes  # noqa: PLC0415

    reason = undelivered_reason_from_notes(tuple(getattr(output, "notes", ()) or ()))
    return {} if reason is None else {"artifact_delivery": {"delivered": False,
                                                            "reason": reason}}


#: The token counts an execution's usage records, in order (#1754, #1748 S2).
_USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                 "effective_input_tokens")


def usage_of(usage: Any) -> dict[str, Any]:
    """An execution's token consumption as the record keeps it (#1754, #1748 S2).

    Each count as the engine reported it, null where it reported none -- an
    unmeasured count is never 0. None at all (nothing was measured) is every count
    null. Tokens only: no cost is recorded.
    """
    return {name: getattr(usage, name, None) for name in _USAGE_FIELDS}


def request_usage(executions: Iterable[Mapping[str, Any]], task_run_id: str) -> Any:
    """One request's token consumption, from its executions' records (#1767).

    ``executions`` are run_llm_vw ``llm_execution`` objects (or the records they
    project). A request's executions are those under its ``task_run_id`` -- the
    routing and the task it chose -- and those a handed-off request ran elsewhere,
    which name it as ``requested_by_task_run_id``. Each execution is counted once
    by its ``execution_id``; a record with no usage (a package) is none. The
    counts are added field by field: a count any execution did not report is
    unknown (None) for the request, never 0.
    """
    from rey_lib.ai.ai import _accumulated  # noqa: PLC0415 -- the one addition (#1754)
    from rey_lib.ai.results import AIUsage  # noqa: PLC0415

    asked = str(task_run_id or "")
    if not asked:
        # No request named: no execution is its, never every unnamed one.
        return AIUsage()
    seen: set[str] = set()
    parts: list[Any] = []
    for one in executions:
        if "usage" not in one or asked not in (
                str(one.get("task_run_id") or ""),
                str(one.get("requested_by_task_run_id") or "")):
            continue
        execution = str(one.get("execution_id") or "")
        if execution:
            if execution in seen:
                continue
            seen.add(execution)
        counted = one.get("usage") or {}
        parts.append(AIUsage(**{name: counted.get(name) for name in _USAGE_FIELDS}))
    return _accumulated(parts)


def failure_of(task: Any, status: str, error: str,
               attempts: Sequence[Any] = (), *, task_run_id: str = "",
               execution_id: str = "", usage: Any = None,
               account: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Why the execution ended without an answer: failed, or cancelled.

    With the tries it made (``AIExecutionInfo.attempts``), the model's last answer
    exactly as received is ``raw_output``, and every try is kept beside it. The
    execution it ended is named by ``execution_id`` and what it consumed before it
    ended is ``usage`` (#1748 S2) -- both as the engine gave them; a failure before
    any execution began names none, and an unmeasured consumption is null.
    """
    tries = list(attempts)
    return _correlated({
        **({"execution_id": str(execution_id)} if execution_id else {}),
        "analysis_name": str(getattr(task, "instruction_key", "") or ""),
        "status": str(status),
        "error": str(error),
        "usage": usage_of(usage),
        **_account_of(account),
        **({"raw_output": str(getattr(tries[-1], "raw_output", "") or ""),
            "attempts": [_attempt(one) for one in tries]} if tries else {}),
    }, task, task_run_id)


def _attempt(attempt: Any) -> dict[str, Any]:
    """One try as the record keeps it: its number, how it ended, what was answered."""
    return {"number": int(getattr(attempt, "number", 0)),
            "failed": bool(getattr(attempt, "failed", False)),
            "error": str(getattr(attempt, "error", "") or ""),
            "raw_output": str(getattr(attempt, "raw_output", "") or "")}


def _contract_of(task: Any) -> dict[str, Any]:
    """The task's contract as the task holds it: its key and version, and its body
    parsed as the config loader parses governed YAML."""
    body = str(getattr(task, "contract_body", "") or "")
    contract: dict[str, Any] = {
        "contract_key": str(getattr(task, "contract_key", "") or ""),
        "contract_version": str(getattr(task, "contract_version", "") or ""),
    }
    parsed: Any = None
    if body.strip():
        try:
            parsed = parse_yaml(body)
        except ConfigError:
            parsed = None
    if isinstance(parsed, Mapping):
        contract.update({str(name): value for name, value in parsed.items()})
    elif body:
        contract["body"] = body
    return contract


def _plain(value: Any) -> Any:
    """A tool call or result as plain data."""
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    return value


def trace_of(task: Any, event: Any, *, task_run_id: str = "") -> dict[str, Any] | None:
    """A canonical tool/lifecycle event for the existing typed run log.

    Content deltas are deliberately not records. Calls, returned evidence and
    terminal outcomes survive failed executions, correlated to the actual task
    run even when the hosting process is the only available logging parent.
    """
    from rey_lib.ai.streaming import AIEventKind
    kinds = {AIEventKind.EXECUTION_STARTED, AIEventKind.TOOL_CALL_REQUESTED,
             AIEventKind.TOOL_RESULT_ACCEPTED, AIEventKind.EXECUTION_COMPLETED,
             AIEventKind.EXECUTION_FAILED, AIEventKind.EXECUTION_CANCELLED}
    if event.kind not in kinds:
        return None
    projected = event.projection()
    projected.pop("result", None)  # the ordinary result record owns the final answer
    return {"task_id": task.id, "task_key": task.task_key,
            "task_run_id": task_run_id or task.run_id, "model_identifier": task.model_identifier,
            "max_turns": task.max_turns, "event": projected}
