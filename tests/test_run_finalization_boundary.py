"""A run, once created, always reaches a terminal status (#1182).

Its creator holds it until the context is handed on, and app_runtime holds it from
there: a failure on either side of that hand-over ends the run FAILED rather than
leaving it RUNNING with nobody left to finish it. A run this process did not start
is never finished here.
"""

from __future__ import annotations

import os
import signal
import time

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rey_lib.config import bootstrap
from rey_lib.errors.error_utils import AppError, ConfigError


class _Run:
    """A started run: records the terminal status it is given."""

    def __init__(self) -> None:
        self.run_id = 41
        self.finished: list[str] = []
        self.log: Any = None

    def finish(self, status: str, finished_at: Any = None) -> None:
        self.finished.append(status)


def _started(monkeypatch: pytest.MonkeyPatch, run: _Run) -> None:
    """build_ctx_for_app's collaborators, up to and including starting ``run``."""
    monkeypatch.setattr(bootstrap, "build_connections", lambda ctx: None)
    monkeypatch.setattr(bootstrap, "register_runtime_object", lambda ctx, obj: None)
    monkeypatch.setattr(bootstrap, "connection_owner", lambda: object())
    monkeypatch.setattr(bootstrap, "_open_control", lambda ctx: SimpleNamespace())
    monkeypatch.setattr(bootstrap.Run, "start", staticmethod(lambda *a, **k: run))


def _refuse(*_a: Any, **_k: Any) -> None:
    raise RuntimeError("could not settle the run identity")


class TestTheCreatorHoldsTheRun:
    def test_a_failure_after_the_run_starts_finishes_it_failed(self, monkeypatch) -> None:
        run = _Run()
        _started(monkeypatch, run)
        monkeypatch.setattr(bootstrap, "establish_run_identity", _refuse)

        with pytest.raises(RuntimeError, match="could not settle"):
            bootstrap.build_ctx_for_app(ctx=SimpleNamespace(), app_name="app")

        assert run.finished == ["FAILED"]

    def test_a_run_this_process_adopted_is_not_finished(self, monkeypatch) -> None:
        run = _Run()
        _started(monkeypatch, run)
        monkeypatch.setattr(bootstrap, "establish_run_identity", _refuse)

        with pytest.raises(RuntimeError):
            bootstrap.build_ctx_for_app(ctx=SimpleNamespace(run_id=7), app_name="app")

        assert run.finished == []

    def test_a_run_that_cannot_be_closed_never_replaces_the_failure(
            self, monkeypatch) -> None:
        run = _Run()
        run.finish = lambda *_a, **_k: (_ for _ in ()).throw(OSError("manifest gone"))
        _started(monkeypatch, run)
        monkeypatch.setattr(bootstrap, "establish_run_identity", _refuse)

        with pytest.raises(RuntimeError, match="could not settle"):
            bootstrap.build_ctx_for_app(ctx=SimpleNamespace(), app_name="app")


class TestAppRuntimeHoldsItFromThere:
    def _handed(self, monkeypatch, run: _Run) -> SimpleNamespace:
        ctx = SimpleNamespace(run=run, run_id=run.run_id,
                              run_timestamp="20261021_000000")
        monkeypatch.setattr(bootstrap, "build_ctx_for_app", lambda *a, **k: ctx)
        return ctx

    @pytest.mark.parametrize("failing", ["open_run_log", "register_runtime_object"])
    def test_a_failure_before_the_block_runs_finishes_the_run_failed(
            self, monkeypatch, failing: str) -> None:
        run = _Run()
        self._handed(monkeypatch, run)
        if failing == "register_runtime_object":
            monkeypatch.setattr(bootstrap, "open_run_log",
                                lambda ctx, phase_started=None: SimpleNamespace(close=lambda: None))
        monkeypatch.setattr(bootstrap, failing, _refuse)

        with pytest.raises(AppError, match="unexpected RuntimeError"):
            with bootstrap.app_runtime("cfg", "app", "run"):
                pytest.fail("the block must not run")

        assert run.finished == ["FAILED"]


class TestTerminationPolicy:
    """SIGTERM ends a run as its application's entry point declared (#1182)."""

    def _handed(self, monkeypatch, run: _Run, **ctx_values: Any) -> None:
        ctx = SimpleNamespace(run=run, run_id=run.run_id,
                              run_timestamp="20261021_000000", **ctx_values)
        monkeypatch.setattr(bootstrap, "build_ctx_for_app", lambda *a, **k: ctx)
        monkeypatch.setattr(bootstrap, "open_run_log",
                            lambda ctx, phase_started=None: SimpleNamespace(close=lambda: None))

    @pytest.mark.parametrize("policy, code", [("ABORTED", 143), ("SUCCEEDED", 0)])
    def test_sigterm_finishes_the_run_as_the_policy_says(
            self, monkeypatch, policy: str, code: int) -> None:
        run = _Run()
        self._handed(monkeypatch, run)

        with pytest.raises(bootstrap.Terminated) as ended:
            with bootstrap.app_runtime("cfg", "app", "run", on_terminate=policy):
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(5)

        assert run.finished == [policy]
        assert ended.value.code == code

    def test_a_failure_the_application_reported_never_overrides_the_termination(
            self, monkeypatch) -> None:
        run = _Run()
        self._handed(monkeypatch, run, run_failed=True)

        with pytest.raises(bootstrap.Terminated):
            with bootstrap.app_runtime("cfg", "app", "run", on_terminate="ABORTED"):
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(5)

        assert run.finished == ["ABORTED"]

    def test_the_mechanism_is_in_place_before_the_run_exists(self, monkeypatch) -> None:
        # A SIGTERM while the run is being composed ends it with the policy's status.
        run = _Run()
        _started(monkeypatch, run)

        def _terminated_while_composing(*_a: Any, **_k: Any) -> None:
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)

        monkeypatch.setattr(bootstrap, "establish_run_identity", _terminated_while_composing)

        with pytest.raises(bootstrap.Terminated):
            with bootstrap.app_runtime(ctx=SimpleNamespace(), app_name="app",
                                       on_terminate="ABORTED"):
                pytest.fail("the block must not run")

        assert run.finished == ["ABORTED"]

    def test_what_it_replaced_is_restored(self, monkeypatch) -> None:
        before = signal.getsignal(signal.SIGTERM)
        self._handed(monkeypatch, _Run())

        with bootstrap.app_runtime("cfg", "app", "run", on_terminate="ABORTED"):
            assert signal.getsignal(signal.SIGTERM) is not before

        assert signal.getsignal(signal.SIGTERM) is before

    def test_no_policy_installs_nothing(self, monkeypatch) -> None:
        before = signal.getsignal(signal.SIGTERM)
        self._handed(monkeypatch, _Run())

        with bootstrap.app_runtime("cfg", "app", "run"):
            assert signal.getsignal(signal.SIGTERM) is before

    def test_an_unknown_policy_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="on_terminate"):
            with bootstrap.app_runtime("cfg", "app", "run", on_terminate="CANCELLED"):
                pytest.fail("the block must not run")


@pytest.mark.parametrize("outcome", ["success", "reported_failure", "app_error", "unexpected", "exit_zero", "exit_nonzero"])
@pytest.mark.parametrize("broken", [None, "summary", "phases"])
def test_log_completion_precedes_dependency_collection_and_preserves_outcome(
        monkeypatch, tmp_path, outcome, broken) -> None:
    from tests.conftest import make_run_log
    from rey_lib.logs import results_summary
    from rey_lib.logs.phase_timeline import PhaseTimeline
    from rey_lib.logs.record_enrichment import log_run_record
    from rey_lib.runtime import register_runtime_object
    import json

    events = []
    run = _Run()
    original_finish = run.finish

    def finish(status, finished_at=None):
        events.append("manifest")
        original_finish(status, finished_at)

    run.finish = finish
    log = make_run_log(tmp_path)
    ctx = SimpleNamespace(run=run, run_failed=outcome == "reported_failure")

    def close_dependency():
        assert log.is_closed
        records = [json.loads(line) for line in Path(log.path()).read_text().splitlines()]
        types = [record["record_type"] for record in records]
        assert types.count("RESULTS_SUMMARY") == (broken != "summary")
        assert types.count("RUN_PHASES") == (broken != "phases")
        if broken is None:
            assert types[-2:] == ["RESULTS_SUMMARY", "RUN_PHASES"]
            assert records[-1]["phases"][-1]["phase"] == "summarize"
        assert events == ["manifest"]
        events.append("dependency")

    register_runtime_object(ctx, SimpleNamespace(close=close_dependency))
    monkeypatch.setattr(bootstrap, "build_ctx_for_app", lambda *a, **k: ctx)
    monkeypatch.setattr(bootstrap, "open_run_log", lambda *a, **k: log)
    monkeypatch.setattr(AppError, "report", lambda *a, **k: None)

    def refuse(*a, **k):
        raise OSError("completion failed")

    if broken == "summary":
        monkeypatch.setattr(results_summary, "build_results_summary", refuse)
    elif broken == "phases":
        monkeypatch.setattr(PhaseTimeline, "finish", refuse)

    error = {"app_error": AppError("original"), "unexpected": RuntimeError("original"),
             "exit_zero": SystemExit(0), "exit_nonzero": SystemExit(3)}.get(outcome)
    try:
        with bootstrap.app_runtime("cfg", "app", "run"):
            log_run_record(log, "RUN_START")
            failed = outcome not in ("success", "exit_zero")
            fields = dict(failure_record_id="failure-1", failed_step_id="step-1",
                          failed_step_name="step", failure_message="original") if failed else {}
            log_run_record(log, "RUN_COMPLETE", status="failed" if failed else "success", **fields)
            if error is not None:
                raise error
    except BaseException as raised:
        assert error is not None
        if outcome == "unexpected":
            assert isinstance(raised, AppError)
            assert raised.__cause__ is error
        else:
            assert raised is error
    else:
        assert error is None
    assert run.finished == ["SUCCEEDED" if outcome in ("success", "exit_zero") else "FAILED"]
    assert events == ["manifest", "dependency"]
    assert ctx.runtime_objects == []


def test_finishing_a_child_does_not_close_its_shared_log(tmp_path) -> None:
    from tests.conftest import make_run_log
    from rey_lib.run.run import AppExecute
    from rey_lib.logs.record_enrichment import log_run_record
    import json

    log = make_run_log(tmp_path)
    finished = []
    control = SimpleNamespace(finish_run_manifest=lambda *a, **k: finished.append(a))
    child = AppExecute(run_id=2, control=control, parent_run_id=1)
    child.log = log
    log_run_record(log, "RUN_START")
    child.finish("SUCCEEDED")
    assert finished == [(2, "SUCCEEDED")]
    assert not log.is_closed
    log_run_record(log, "RUN_COMPLETE", status="success")
    assert all(json.loads(line)["record_type"] != "RESULTS_SUMMARY"
               for line in Path(log.path()).read_text().splitlines())
    log.close()
    assert log.is_closed
