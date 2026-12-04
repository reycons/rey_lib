"""RunLog owns run logging: its state, its transitions, and its writing.

The test that stood here covered a compatibility shim and a locator that took
``ctx``. Both are gone, so this covers the owner instead: it holds what a record
needs, its own methods change what changes during a run, and nothing is read
from an application context.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from rey_lib.logs.run_log import RunLog
from tests.conftest import make_db_run_log, make_run_log, written_records


def _rows(run_log: RunLog) -> list[dict]:
    return written_records(run_log)


class TestItTakesNoContext:
    """The property the whole migration exists for."""

    def test_the_module_never_reads_a_context(self) -> None:
        import ast

        import rey_lib.logs.run_log as module

        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        reads = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Name) and n.id == "ctx"]
        assert reads == []

    def test_a_record_is_built_from_owned_state(self, tmp_path: Path) -> None:
        run_log = make_db_run_log(tmp_path, app="data_engine", workflow="transform")

        run_log.append("ROW_COUNT", count_name="loaded", count=7)

        row = _rows(run_log)[0]
        assert row["app"] == "data_engine"
        assert row["workflow_name"] == "transform"
        assert row["run_id"] == run_log.run_id


class TestItOwnsTheTransitions:
    """State that changes during a run changes through RunLog."""

    def test_lineage_is_bound_and_stamped(self, tmp_path: Path) -> None:
        run_log = make_db_run_log(tmp_path)
        run_log.bind_lineage(parent_run_id="R-parent", subject_type="workflow")

        run_log.append("ROW_COUNT", count_name="a", count=1)

        row = _rows(run_log)[0]
        assert row["parent_run_id"] == "R-parent"
        assert row["subject_type"] == "workflow"

    def test_a_semantic_base_sets_the_nesting_level(self, tmp_path: Path) -> None:
        run_log = make_db_run_log(tmp_path)

        assert run_log.set_nest_level("app") == 3
        assert run_log.nest_level() == 3

    def test_enter_and_exit_move_within_the_scope(self, tmp_path: Path) -> None:
        """A base sets the floor at base + 1, so a return holds there.

        Relative nesting cannot escape into or below its own base; only
        set_nest_level establishes a new one.
        """
        run_log = make_db_run_log(tmp_path)
        run_log.set_nest_level("workflow")   # 4, floor 5

        assert run_log.enter() == 5
        assert run_log.exit() == 5

    def test_exit_never_rises_above_the_established_minimum(self, tmp_path: Path) -> None:
        run_log = make_db_run_log(tmp_path)
        run_log.set_nest_level("pipeline")

        for _ in range(5):
            run_log.exit()

        assert run_log.nest_level() >= 1


class TestSequencing:
    """Unchanged by the ownership move."""

    def test_the_sequence_advances_per_record(self, tmp_path: Path) -> None:
        run_log = make_db_run_log(tmp_path)

        ids = [run_log.append("ROW_COUNT", count_name=f"n{i}", count=i)
               for i in range(4)]

        assert ids == [1, 2, 3, 4]

    def test_a_failed_write_never_raises(self, tmp_path: Path) -> None:
        run_log = make_db_run_log(tmp_path)

        with patch.object(run_log.writer._database, "write",
                          side_effect=OSError("database gone")):
            assert run_log.append("ROW_COUNT", count_name="a", count=1) is None

class TestDestination:
    """The control database is the run log's one output (#1946); RunLog decides nothing (S8)."""

    def test_a_record_is_written_to_the_database(self, tmp_path: Path) -> None:
        run_log = make_run_log(tmp_path)

        assert run_log.append("ROW_COUNT", count_name="a", count=1) == 1

        rows = run_log.writer._database.rows
        assert [row["record_type"] for row in rows] == ["ROW_COUNT"]
        # The envelope is written by column; what the caller supplied for this
        # record type goes to that type's own jsonb column, selected by
        # record_type, with every field that has no column of its own. There is
        # no generic `fields` bucket, and no other payload column is written.
        payload = rows[0]["row_count"]
        assert {"count_name": payload["count_name"], "count": payload["count"]} == {
            "count_name": "a", "count": 1}
        assert "sql_execution" not in rows[0]
        # The database mints the identity; a root record names no parent.
        assert "parent_run_log_id" not in rows[0]

    def test_a_failing_database_write_is_a_write_fault_not_a_crash(self, tmp_path: Path) -> None:
        run_log = make_db_run_log(tmp_path)

        def _unreachable(record):
            raise OSError("database gone")

        run_log.writer._database.write = _unreachable

        assert run_log.append("ROW_COUNT", count_name="a", count=1) is None


class TestTheDatabaseOutputUsesTheGovernedRoutine:
    """control.run_log is written through Control.write_run_log_record (p_run_log_ins)."""

    def test_a_record_reaches_the_routine_with_its_envelope_and_one_payload(
        self, tmp_path: Path,
    ) -> None:
        from rey_lib.logs.log_writer import DatabaseLogWriter, LogWriter
        from tests.conftest import MintingControl, make_run_log

        import inspect

        from rey_lib.control.control import Control

        class _StrictControl(MintingControl):
            """Refuses a call the real Control.write_run_log_record could not take."""

            def write_run_log_record(self, **values):
                inspect.signature(Control.write_run_log_record).bind(self, **values)
                return super().write_run_log_record(**values)

        control = _StrictControl()
        run_log = make_run_log(tmp_path, destination="db", control=control)
        run_log.writer = LogWriter("db", database=DatabaseLogWriter(control))

        assert run_log.append("ROW_COUNT", count_name="a", count=1) == 1

        [row] = control.rows
        assert row["record_type"] == "ROW_COUNT"
        assert row["run_id"] == run_log.run_id
        assert row["nest_level"] == 0 and row["parent_run_log_id"] is None
        # Every field without a column of its own is in the payload: the
        # caller's fields, the event timestamp and run_timestamp (#1960).
        payload = row["payloads"]["row_count"]
        assert set(payload) == {"count_name", "count", "timestamp", "run_timestamp"}
        assert {"count_name": payload["count_name"], "count": payload["count"]} == {
            "count_name": "a", "count": 1}
        assert payload["run_timestamp"] == run_log.run_timestamp
        assert row["payloads"]["sql_execution"] is None
        # A process-level record names no step; Control places it under the batch
        # root. A step's record carries the batch step its Run opened (#1989).
        assert row["batch_step_id"] is None
        assert row["required"] is True

    def test_without_a_control_it_is_a_write_fault_not_a_crash(self, tmp_path: Path) -> None:
        from rey_lib.logs.log_writer import DatabaseLogWriter, LogWriter
        from tests.conftest import make_run_log

        run_log = make_run_log(tmp_path)
        run_log.writer = LogWriter(DatabaseLogWriter(None))

        assert run_log.append("ROW_COUNT", count_name="a", count=1) is None


class TestTheAssemblyHandsOverTheLaunchControl:
    """build_log_writer gives the database output the launch Control, or refuses."""

    def test_the_database_output_holds_the_launch_control(self) -> None:
        from types import SimpleNamespace

        from rey_lib.logs.log_writer import build_log_writer

        control = object()
        writer = build_log_writer(SimpleNamespace(shared_control=control), "run")

        assert writer._database._control is control

    def test_a_launch_without_a_control_refuses(self) -> None:
        from types import SimpleNamespace

        from rey_lib.errors.error_utils import ConfigError
        from rey_lib.logs.log_writer import build_log_writer

        ctx = SimpleNamespace(run_timestamp="20260822_000000",
                              logging=SimpleNamespace(run_store="db"))
        with pytest.raises(ConfigError, match="no Control"):
            build_log_writer(ctx, "run")

    @pytest.mark.parametrize("mode", ["jsonl", "both"])
    def test_a_retired_run_store_is_refused_at_launch(self, mode: str) -> None:
        """jsonl and both are retired (#1946): named, they are refused, never ignored."""
        from types import SimpleNamespace

        from rey_lib.errors.error_utils import ConfigError
        from rey_lib.logs.log_writer import build_log_writer

        ctx = SimpleNamespace(run_timestamp="20260822_000000", shared_control=object(),
                              logging=SimpleNamespace(run_store=mode))
        with pytest.raises(ConfigError, match="run_store"):
            build_log_writer(ctx, "run")


class TestLifecycle:
    """Closed by runtime collection, once."""

    def test_close_is_idempotent(self, tmp_path: Path) -> None:
        run_log = make_db_run_log(tmp_path)

        run_log.close()
        run_log.close()

        assert run_log.is_closed is True
