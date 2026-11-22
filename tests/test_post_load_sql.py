"""Post-load file ordering, shared-session execution and canonical evidence (#1285)."""

import json
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from rey_lib.errors.error_utils import ConfigError, DatabaseError
from rey_lib.load.load_operation import _execute_post_load_sql


def records(run_log):
    return [json.loads(line) for line in Path(run_log.path()).read_text().splitlines()
            if json.loads(line)["record_type"] == "SQL_EXECUTION"]


def test_post_load_files_follow_declared_order_and_record_each_whole_execution(tmp_path, run_log):
    (tmp_path / "002_first.sql").write_text("CREATE TABLE state(value INTEGER); INSERT INTO state VALUES(1)")
    (tmp_path / "001_second.sql").write_text("INSERT INTO state VALUES(2); INSERT INTO state VALUES(3)")
    source = SimpleNamespace(name="source", post_load_sql=["002_first.sql", "001_second.sql"])
    with duckdb.connect(":memory:") as conn:
        _execute_post_load_sql(None, run_log, conn, source, tmp_path)
        assert conn.execute("SELECT value FROM state ORDER BY value").fetchall() == [(1,), (2,), (3,)]
    evidence = records(run_log)
    assert [r["sql_label"] for r in evidence] == source.post_load_sql
    assert all(r["status"] == "success" and r["operation"] == "post_load_sql"
               and r["data_source"] == "source" and r["contains_sensitive_data"] for r in evidence)
    assert "INSERT INTO" not in json.dumps(evidence)


def test_a_failed_file_records_one_sanitized_failure_and_stops(tmp_path, run_log):
    (tmp_path / "first.sql").write_text("CREATE TABLE state(value INTEGER); INSERT INTO state VALUES(1)")
    (tmp_path / "bad.sql").write_text("SELECT 'private-value'::INTEGER")
    (tmp_path / "last.sql").write_text("INSERT INTO state VALUES(3)")
    source = SimpleNamespace(name="source", post_load_sql=["first.sql", "bad.sql", "last.sql"])
    with duckdb.connect(":memory:") as conn:
        with pytest.raises(DatabaseError):
            _execute_post_load_sql(None, run_log, conn, source, tmp_path)
        assert conn.execute("SELECT value FROM state").fetchall() == [(1,)]
    evidence = records(run_log)
    assert [(r["sql_label"], r["status"]) for r in evidence] == [
        ("first.sql", "success"), ("bad.sql", "failed"),
    ]
    assert "private-value" not in json.dumps(evidence)


def test_a_missing_declared_file_is_refused_before_execution(tmp_path, run_log):
    with duckdb.connect(":memory:") as conn:
        with pytest.raises(ConfigError, match="post_load_sql file not found"):
            _execute_post_load_sql(None, run_log, conn,
                                  SimpleNamespace(name="source", post_load_sql=["absent.sql"]), tmp_path)
        assert conn.execute("SELECT 1").fetchone() == (1,)
    assert not Path(run_log.path()).exists()
