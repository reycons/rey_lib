"""
Tests for reading several runs out of one run log.

A run log is one top-level execution artifact, not one run: a pipeline and every
step it spawns share a log, each minting its own ``run_id`` and naming its
``parent_run_id``.

Two readers answer two different questions, and neither replaces the other.
``run_summary`` answers "what is this artifact" -- one row, the top-level run,
counts aggregated across the whole tree. ``runs_in_run_log`` answers "what ran in
here" -- one row per run, with lineage and that run's own counts.
"""

from __future__ import annotations

from rey_lib.logs.run_log import RunLogIdentityError

import json
from pathlib import Path
from typing import Any

import pytest





def _log(tmp_path: Path, records: list[dict[str, Any]]) -> Path:
    """Write records as a run log and return its path."""
    path = tmp_path / "amalgamate.20260821_101500.jsonl"
    path.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")
    return path


def _tree(tmp_path: Path) -> Path:
    """A pipeline, a workflow beneath it, an app beneath that, and a direct app."""
    return _log(tmp_path, [
        {"record_type": "RUN_START", "run_id": "R100", "subject_type": "pipeline",
         "subject_id": "amalgamate", "pipeline_name": "amalgamate", "timestamp": "t1"},
        {"record_type": "RUN_START", "run_id": "R101", "parent_run_id": "R100",
         "subject_type": "workflow", "subject_id": "load_only", "timestamp": "t2"},
        {"record_type": "RUN_START", "run_id": "R102", "parent_run_id": "R101",
         "subject_type": "app", "subject_id": "data_engine", "timestamp": "t3"},
        {"record_type": "ERROR", "run_id": "R102", "timestamp": "t4"},
        {"record_type": "RUN_COMPLETE", "run_id": "R102", "status": "failed",
         "timestamp": "t5"},
        {"record_type": "RUN_COMPLETE", "run_id": "R101", "status": "failed",
         "timestamp": "t6"},
        {"record_type": "RUN_START", "run_id": "R104", "parent_run_id": "R100",
         "subject_type": "app", "subject_id": "ftp_sync", "timestamp": "t7"},
        {"record_type": "WARNING", "run_id": "R104", "timestamp": "t8"},
        {"record_type": "RUN_COMPLETE", "run_id": "R104", "status": "completed",
         "timestamp": "t9"},
        {"record_type": "RUN_COMPLETE", "run_id": "R100", "status": "failed",
         "timestamp": "t10"},
    ])





class TestTheArtifactSummaryStaysOnePerLog:
    """run_summary answers about the artifact, and is not overloaded per run."""

    def test_the_summary_names_the_top_level_run(self, run_log, tmp_path: Path) -> None:
        summary = run_log._run_log_identity((log_path := _tree(tmp_path)), (observed_records := [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]), run_log._run_log_sections(observed_records))

        assert summary["run_id"] == "R100"

    def test_summary_counts_are_tree_wide(self, run_log, tmp_path: Path) -> None:
        summary = run_log._run_log_identity((log_path := _tree(tmp_path)), (observed_records := [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]), run_log._run_log_sections(observed_records))

        # One error from R102 and one warning from R104: the artifact's totals,
        # which is what a reader of a run artifact is asking for.
        assert summary["error_count"] == 1
        assert summary["warning_count"] == 1

    def test_status_comes_from_the_top_level_run_not_the_last_written(self, run_log, tmp_path: Path,
    ) -> None:
        # The parent completes, then a late child finishes after it. Selecting
        # the last RUN_COMPLETE would report the child's status as the run's.
        path = _log(tmp_path, [
            {"record_type": "RUN_START", "run_id": "R100", "timestamp": "t1"},
            {"record_type": "RUN_COMPLETE", "run_id": "R100", "status": "completed",
             "timestamp": "t2"},
            {"record_type": "RUN_START", "run_id": "R101", "parent_run_id": "R100",
             "timestamp": "t3"},
            {"record_type": "RUN_COMPLETE", "run_id": "R101", "status": "failed",
             "timestamp": "t4"},
        ])

        summary = run_log._run_log_identity((log_path := path), (observed_records := [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]), run_log._run_log_sections(observed_records))

        assert summary["run_id"] == "R100"
        assert summary["status"] == "completed"
        assert summary["run_completed_at"] == "t2"

    def test_a_log_whose_first_record_has_no_identity_is_refused(self, run_log, tmp_path: Path,
    ) -> None:
        # There is no legacy history to tolerate, so an unidentified record is
        # malformed. Reading it as legacy would let a broken writer pass silently
        # for as long as nobody noticed runs missing from the tree.
        path = _log(tmp_path, [
            {"record_type": "RUN_START", "timestamp": "t1"},
            {"record_type": "RUN_COMPLETE", "status": "completed", "timestamp": "t2"},
        ])

        with pytest.raises(RunLogIdentityError, match="first record carries no run_id"):
            run_log._run_log_identity((log_path := path), (observed_records := [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]), run_log._run_log_sections(observed_records))

    def test_an_empty_log_is_refused(self, run_log, tmp_path: Path) -> None:
        path = _log(tmp_path, [])

        with pytest.raises(RunLogIdentityError, match="holds no records"):
            run_log._run_log_identity((log_path := path), (observed_records := [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]), run_log._run_log_sections(observed_records))
