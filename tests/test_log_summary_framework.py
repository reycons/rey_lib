"""Behavior tests for RunLog-owned RESULTS_SUMMARY creation at close."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import make_db_run_log

from rey_lib.logs import (
    log_file_operation,
    log_run_complete,
    log_run_start,
    log_step_end,
    log_step_failure,
    log_step_start,
)
from rey_lib.logs.record_enrichment import log_run_record


def _records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _ctx(tmp_path: Path):
    """The run log these fixtures write through."""
    return make_db_run_log(tmp_path, app="demo_app", run_id="r1",
                        run_timestamp="20260711_120000")


def _completed_run(
    tmp_path: Path,
    status: str = "success",
    *,
    semantic_level: str = "app",
    complete: bool = True,
) -> tuple[SimpleNamespace, Path]:
    run_log = _ctx(tmp_path)
    run_log.set_nest_level(semantic_level)
    log_run_start(run_log, run_started_at="2026-07-11T12:00:00+00:00")
    log_step_start(run_log, "one", 1, step_id="one")
    if status == "failed":
        log_step_failure(run_log, failed_step_id="one", failed_step_name="one", message="boom",
            error_type="RuntimeError", error_message="boom",
            failure_record_id="error-1",
        )
    log_step_end(run_log, "one", status, step_id="one", duration_ms=1200)
    if complete:
        complete_fields = {}
        if status == "failed":
            complete_fields = {
                "failure_record_id": "error-1", "failed_step_id": "one",
                "failed_step_name": "one", "failure_message": "boom",
            }
        log_run_complete(run_log, status, **complete_fields)
    return run_log, Path(run_log.path())


def test_results_summary_is_appended_to_completed_run_log(tmp_path: Path) -> None:
    run_log, log = _completed_run(tmp_path)
    run_log.close()

    records = [r for r in _records(log) if r["record_type"] != "RUN_PHASES"]
    assert records[-1]["record_type"] == "RESULTS_SUMMARY"
    assert records[-1]["status"] == "success"
    assert records[-1]["run_id"] == "r1"
    assert records[-1]["run_log_id"] == records[-2]["run_log_id"] + 1
    assert records[-1]["parent_run_log_id"] is None
    assert records[-1]["nest_level"] == 3


def test_results_summary_requires_terminal_run(tmp_path: Path) -> None:
    run_log, log = _completed_run(tmp_path, complete=False)
    run_log.close()
    assert not any(record["record_type"] == "RESULTS_SUMMARY" for record in _records(log))


def test_failed_summary_preserves_failure_evidence(tmp_path: Path) -> None:
    run_log, log = _completed_run(tmp_path, "failed")
    run_log.close()
    summary = next(r for r in _records(log) if r["record_type"] == "RESULTS_SUMMARY")
    assert summary["record_type"] == "RESULTS_SUMMARY"
    assert summary["status"] == "failed"
    assert "error-1" in summary["diagnostics"]["failure_record_ids"]


def test_a_separately_opened_run_log_uses_authoritative_companion_state(
        tmp_path: Path) -> None:
    """A finalizer that did not write the run still continues its sequence."""
    _, log = _completed_run(tmp_path)
    make_db_run_log(tmp_path, path=str(log)).close()
    assert any(r["record_type"] == "RESULTS_SUMMARY" for r in _records(log))


def test_results_summary_payload_is_unchanged_apart_from_hierarchy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The builder's payload reaches the log, plus what the writer stamps.

    ``app`` is stamped by the run log like it is on every other record. It used
    to be absent here because the summary was written through a second, blank
    run log built for the path -- which is the duplicate ownership this
    migration removed, not a property of the payload.
    """
    run_log, log = _completed_run(tmp_path)
    captured: dict[str, dict] = {}
    from rey_lib.logs import results_summary as summary_module

    original = summary_module.build_results_summary

    def capture(*args: object, **kwargs: object) -> dict:
        built = original(*args, **kwargs)
        captured["built"] = deepcopy(built)
        return built

    monkeypatch.setattr(summary_module, "build_results_summary", capture)
    run_log.close()
    summary = next(r for r in _records(log) if r["record_type"] == "RESULTS_SUMMARY")
    emitted = dict(summary)
    for field in ("run_log_id", "parent_run_log_id", "nest_level", "app"):
        emitted.pop(field)
    assert emitted == captured["built"]
    assert summary in _records(log)


@pytest.mark.parametrize(
    ("semantic_level", "expected_nest"),
    (("pipeline", 1), ("app", 3)),
)
def test_results_summary_uses_active_scope(
    tmp_path: Path, semantic_level: str, expected_nest: int,
) -> None:
    run_log, _ = _completed_run(tmp_path, semantic_level=semantic_level)
    run_log.close()
    summary = next(r for r in _records(Path(run_log.path())) if r["record_type"] == "RESULTS_SUMMARY")
    assert summary["nest_level"] == expected_nest
    assert summary["parent_run_log_id"] is None


def test_results_summary_uses_active_workflow_parentage(tmp_path: Path) -> None:
    run_log = _ctx(tmp_path)
    run_log.set_nest_level("app")
    log_run_start(run_log, run_started_at="2026-07-11T12:00:00+00:00")
    app_record_id = _records(Path(run_log.path()))[0]["run_log_id"]
    run_log.set_nest_level("workflow")
    log_step_start(run_log, "one", 1, step_id="one")
    log_step_end(run_log, "one", "success", step_id="one")
    log_run_complete(run_log, "success")

    run_log.close()
    summary = next(r for r in _records(Path(run_log.path())) if r["record_type"] == "RESULTS_SUMMARY")
    assert summary["nest_level"] == 4
    assert summary["parent_run_log_id"] == app_record_id


def test_durable_result_record_matrix_preserves_hierarchy_invariant(run_log,
    tmp_path: Path,
) -> None:
    run_log, log = _completed_run(tmp_path, semantic_level="pipeline")
    run_log.close()
    assert sum(r["record_type"] == "RESULTS_SUMMARY" for r in _records(log)) == 1

    result_types = (
        "LLM_PACKAGE", "LLM_INTERPRETATION", "LLM_ANALYSIS_FAILURE",
        "DYNAMIC_CONFIGURED_RESULT", "DYNAMIC_CONFIGURED_FAILURE",
        "RUN_SUMMARY", "EMAIL_SUMMARY", "LLM_ANALYSIS_PACKAGE",
        "LLM_ANALYSIS_RESULT", "MANUAL_REVIEW", "POST_MORTEM",
    )
    for record_type in result_types:
        log_run_record(run_log, record_type, record_group="results", value=record_type)
    log_file_operation(run_log, "read", source_path=str(log))

    records = _records(log)
    ids = [record["run_log_id"] for record in records]
    assert ids == list(range(1, len(records) + 1))
    assert len(ids) == len(set(ids))
    preceding_ids: set[int] = set()
    for record in records:
        assert {"run_log_id", "parent_run_log_id", "nest_level"} <= record.keys()
        parent = record["parent_run_log_id"]
        assert parent is None or parent in preceding_ids
        preceding_ids.add(record["run_log_id"])


def test_close_without_jsonl_keeps_database_output_and_skips_summary(tmp_path):
    from tests.conftest import make_run_log

    log = make_run_log(tmp_path, destination="db")
    log_run_start(log)
    log_run_complete(log, "success")
    log.close()
    log.close()
    assert log.is_closed
    assert log.path() is None
    assert [row["record_type"] for row in log.writer._database.rows] == [
        "RUN_START", "RUN_COMPLETE", "RUN_PHASES",
    ]


@pytest.mark.parametrize("broken", ["read", "write"])
def test_close_persistence_failure_is_reported_and_finishes_timeline(
        tmp_path, monkeypatch, broken):
    from rey_lib.errors.error_utils import AppError

    log, path = _completed_run(tmp_path)
    reported = []
    monkeypatch.setattr(AppError, "report", lambda self, context, **kw: reported.append(self))

    def refuse(*args, **kwargs):
        raise OSError("storage failure")

    if broken == "read":
        original_read = Path.read_text

        def read(source, *args, **kwargs):
            if source == path and not log.is_closed:
                refuse()
            return original_read(source, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read)
    else:
        original = log.append

        def append(record_type, **fields):
            if record_type == "RESULTS_SUMMARY":
                refuse()
            return original(record_type, **fields)

        monkeypatch.setattr(log, "append", append)
    log.close()
    log.close()
    assert log.is_closed
    assert log.phases.active_phase() is None
    assert len(reported) == 1
    assert isinstance(reported[0].__cause__, OSError)
    assert [r["record_type"] for r in _records(path)][-1] == "RUN_PHASES"


def test_completion_does_not_record_its_own_read_or_reinterpret_artifacts_in_the_builder(tmp_path, monkeypatch):
    log, path = _completed_run(tmp_path)
    before = _records(path)
    original = log.normalize_artifacts
    seen = []
    def normalize(records):
        seen.append(records)
        return original(records)
    monkeypatch.setattr(log, "normalize_artifacts", normalize)
    log.close()
    after = _records(path)
    assert len(seen) == 1 and seen[0] == before
    assert [r for r in after if r["record_type"] == "FILE_OPERATION"] == [
        r for r in before if r["record_type"] == "FILE_OPERATION"]
    assert [r["record_type"] for r in after[len(before):]] == ["RESULTS_SUMMARY", "RUN_PHASES"]


def test_summary_builder_requires_owner_supplied_normalized_artifacts():
    import inspect
    from rey_lib.logs.results_summary import build_results_summary

    parameter = inspect.signature(build_results_summary).parameters["normalized_artifacts"]
    assert parameter.kind == inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


def test_completion_honors_the_declared_jsonl_output_even_with_a_nonstandard_suffix(tmp_path):
    from tests.conftest import make_run_log
    from rey_lib.logs.record_enrichment import log_run_record

    path = tmp_path / "declared-jsonl.data"
    log = make_run_log(tmp_path, path=path)
    log_run_record(log, "RUN_START")
    log_run_record(log, "RUN_COMPLETE", status="success")
    log.close()
    types = [record["record_type"] for record in _records(path)]
    assert types[-2:] == ["RESULTS_SUMMARY", "RUN_PHASES"]


@pytest.mark.parametrize("status", ["success", "failed"])
def test_records_are_read_from_the_database_with_what_the_jsonl_holds(
    tmp_path: Path, status: str,
) -> None:
    """records() reads the database at any point, without closing it (#1954).

    Each record read back holds what its JSONL line holds: every field with a
    value, the same value, and nothing the line does not have. A null in the
    line is the database's NULL, which is representation, not loss.
    """
    run_log, log = _completed_run(tmp_path, status)
    read, written = run_log.records(), _records(log)

    assert len(read) == len(written)
    for record, line in zip(read, written):
        assert set(record) <= set(line)
        assert {key: value for key, value in line.items() if value is not None} == {
            key: value for key, value in record.items() if value is not None}
    assert [r["record_type"] for r in read][-1] == "RUN_COMPLETE"
    assert not run_log.is_closed


def test_records_is_empty_without_a_control(tmp_path: Path) -> None:
    """A log with no Control has no database to read its records from."""
    from tests.conftest import make_run_log

    log = make_run_log(tmp_path, destination="db")
    log_run_start(log)
    assert log.records() == []


def test_summary_builds_without_persisting(tmp_path: Path) -> None:
    """summary() returns the results summary and writes nothing."""
    run_log, log = _completed_run(tmp_path)
    before = _records(log)
    summary = run_log.summary()
    assert summary is not None
    assert summary["status"] == "success"
    assert summary["run_id"] == "r1"
    assert _records(log) == before
    assert not run_log.is_closed


def test_summary_is_none_without_jsonl(tmp_path: Path) -> None:
    """A log with no JSONL file has nothing to summarize."""
    from tests.conftest import make_run_log

    log = make_run_log(tmp_path, destination="db")
    log_run_start(log)
    log_run_complete(log, "success")
    assert log.summary() is None


def test_generate_summary_persists_one_results_summary(tmp_path: Path) -> None:
    """generate_summary() appends RESULTS_SUMMARY; close() then adds no second one."""
    run_log, log = _completed_run(tmp_path)
    before = _records(log)
    run_log.generate_summary()
    after = _records(log)
    assert [r["record_type"] for r in after[len(before):]] == ["RESULTS_SUMMARY"]
    assert after[-1]["status"] == "success"
    run_log.close()
    types = [r["record_type"] for r in _records(log)]
    assert types.count("RESULTS_SUMMARY") == 1
    assert types[-1] == "RUN_PHASES"


def test_generate_summary_without_jsonl_persists_nothing(tmp_path: Path) -> None:
    """Without a JSONL file generate_summary() returns None and appends nothing."""
    from tests.conftest import make_run_log

    log = make_run_log(tmp_path, destination="db")
    log_run_start(log)
    log_run_complete(log, "success")
    assert log.generate_summary() is None
    assert [row["record_type"] for row in log.writer._database.rows] == [
        "RUN_START", "RUN_COMPLETE",
    ]


def _application_ai(answer: dict) -> tuple[SimpleNamespace, list]:
    """A stand-in ApplicationAI whose run_to_end records each call and answers ``answer``."""
    calls: list = []

    def run_to_end(runtime, task_key, text, **keywords):
        calls.append((runtime, task_key, text, keywords))
        return answer

    return SimpleNamespace(run_to_end=run_to_end), calls


def test_interpret_records_runs_the_governed_task_on_the_records(tmp_path: Path) -> None:
    """interpret_records() sends the records as text with this log's origin."""
    from rey_lib.ai.evidence import INTERPRETATION_TASK

    run_log, log = _completed_run(tmp_path)
    answer = {"status": "COMPLETED"}
    application_ai, calls = _application_ai(answer)
    runtime = SimpleNamespace()

    assert run_log.interpret_records(application_ai, runtime) is answer
    [(sent_runtime, task_key, text, keywords)] = calls
    assert sent_runtime is runtime
    assert task_key == INTERPRETATION_TASK
    assert json.loads(text) == _records(log)
    assert keywords == {"origin": run_log.parent_context()}


def test_interpret_summary_runs_the_governed_task_on_the_summary(tmp_path: Path) -> None:
    """interpret_summary() sends the summary as text and context with this log's origin."""
    from rey_lib.ai.evidence import INTERPRETATION_TASK

    run_log, log = _completed_run(tmp_path)
    before = _records(log)
    answer = {"status": "COMPLETED"}
    application_ai, calls = _application_ai(answer)
    runtime = SimpleNamespace()

    assert run_log.interpret_summary(application_ai, runtime) is answer
    [(sent_runtime, task_key, text, keywords)] = calls
    sent = json.loads(text)
    assert sent_runtime is runtime
    assert task_key == INTERPRETATION_TASK
    assert sent["record_type"] == "RESULTS_SUMMARY"
    assert sent["status"] == "success"
    assert keywords["context"]["record_type"] == "RESULTS_SUMMARY"
    assert json.loads(json.dumps(keywords["context"]["record"], default=str)) == sent
    assert keywords["origin"] == run_log.parent_context()
    assert _records(log) == before


def test_interpretation_without_jsonl(tmp_path: Path) -> None:
    """Without a JSONL file: records are interpreted as empty; no summary is interpreted."""
    from tests.conftest import make_run_log

    log = make_run_log(tmp_path, destination="db")
    log_run_start(log)
    log_run_complete(log, "success")
    application_ai, calls = _application_ai({"status": "COMPLETED"})

    assert log.interpret_summary(application_ai, SimpleNamespace()) is None
    assert calls == []
    log.interpret_records(application_ai, SimpleNamespace())
    [(_, _, text, _)] = calls
    assert json.loads(text) == []
