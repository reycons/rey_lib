"""#1786: cancellation belongs to the executing SQL object, not its caller."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from contextlib import contextmanager

import pytest

from rey_lib.db.database_query import DatabaseQuery, StatementResult
from rey_lib.db._sqlalchemy import ReyConnection, core_connection
from rey_lib.errors.error_utils import DatabaseError


class Driver:
    def __init__(self):
        self.started, self.cancelled = Event(), Event()
        self.cancels = 0

    def cancel_safe(self):
        self.cancels += 1
        self.cancelled.set()


class Adapter:
    def __init__(self, driver):
        self.driver, self.statements = driver, []

    def supports_provider_capability(self, conn, capability):
        return capability == "cancel_execution"

    def cancel_execution(self, conn, driver):
        driver.cancel_safe()

    def split_statements(self, conn, text):
        return text.split(";")

    def execute_statements(self, conn, text, **kwargs):
        with conn.execution():
            core_connection(conn)
            self.statements.append(text)
            if text == "wait":
                self.driver.started.set()
                assert self.driver.cancelled.wait(3)
                raise DatabaseError("native cancellation", cancelled=True)
            return [StatementResult(columns=["n"], rows=[{"n": 1}], row_count=1)]


@pytest.fixture
def operation(monkeypatch):
    driver = Driver()
    adapter = Adapter(driver)
    monkeypatch.setattr("rey_lib.db.database_query._adapter", lambda _: adapter)
    session = SimpleNamespace(connection=SimpleNamespace(driver_connection=driver))
    handle = ReyConnection("postgres", object(), session)
    connection = SimpleNamespace(name="test", handle=lambda: handle)
    return driver, adapter, handle, connection


def test_cancel_interrupts_the_exact_execution_and_terminal_state_is_readable(operation):
    driver, adapter, handle, connection = operation
    query = DatabaseQuery("wait")
    with ThreadPoolExecutor() as workers:
        running = workers.submit(query.run, handle, adapter=adapter)
        assert driver.started.wait(3)
        before = query.projection()["execution"]
        assert before["state"] == "running"
        assert query.cancel(before["id"])["requested"]
        with pytest.raises(DatabaseError, match="native cancellation"):
            running.result(timeout=3)
    assert query.projection()["execution"]["state"] == "cancelled"
    assert driver.cancels == 1


def test_cancel_script_keeps_parent_child_and_stops_the_remaining_statements(operation):
    driver, adapter, handle, connection = operation
    query = DatabaseQuery("first;wait;never", connection=connection, pageable=False)
    changed = Event()
    with ThreadPoolExecutor() as workers:
        running = workers.submit(query.execute, changed=changed.set)
        assert driver.started.wait(3)
        view = query.projection()["execution"]
        assert view["child"]["id"] != view["id"]
        query.cancel(view["id"])
        result = running.result(timeout=3)
    assert adapter.statements == ["first", "wait"]
    assert query.projection()["execution"]["state"] == "cancelled"
    assert result["results"][0]["rows"] == [{"n": 1}]


def test_old_cancel_cannot_hit_the_next_operation_on_a_shared_handle(operation):
    driver, adapter, handle, connection = operation
    first = DatabaseQuery("first")
    first.run(handle, adapter=adapter)
    old_id = first.projection()["execution"]["id"]
    second = DatabaseQuery("wait")
    with ThreadPoolExecutor() as workers:
        running = workers.submit(second.run, handle, adapter=adapter)
        assert driver.started.wait(3)
        assert not first.cancel(old_id)["requested"]
        assert driver.cancels == 0
        second.cancel(second.projection()["execution"]["id"])
        with pytest.raises(DatabaseError):
            running.result(timeout=3)


def test_repeated_and_foreign_cancellation_do_not_send_more_native_requests(operation):
    driver, adapter, handle, connection = operation
    query = DatabaseQuery("wait")
    with ThreadPoolExecutor() as workers:
        running = workers.submit(query.run, handle, adapter=adapter)
        assert driver.started.wait(3)
        identity = query.projection()["execution"]["id"]
        assert not query.cancel("another-execution")["requested"]
        query.cancel(identity)
        query.cancel(identity)
        with pytest.raises(DatabaseError):
            running.result(timeout=3)
    assert driver.cancels == 1


def test_idle_cancel_opens_nothing(operation):
    driver, adapter, handle, connection = operation
    assert not DatabaseQuery("unused", connection=connection).cancel("")["requested"]
    assert driver.cancels == 0
    assert adapter.statements == []


def test_cancellation_during_borrowing_releases_the_borrow_without_running_sql(monkeypatch):
    from rey_lib.db._sqlalchemy import own_connection

    checkout, release = Event(), Event()
    driver = Driver()
    closed = []
    borrowed = SimpleNamespace(connection=SimpleNamespace(driver_connection=driver),
                               close=lambda: closed.append(True))

    class Engine:
        def connect(self):
            checkout.set()
            assert release.wait(3)
            return borrowed

    handle = ReyConnection("postgres", Engine())

    class Paging(Adapter):
        def execute_statements(self, conn, text, **kwargs):
            with conn.execution(), own_connection(conn):
                pytest.fail("cancelled acquisition must not dispatch SQL")

    adapter = Paging(driver)
    monkeypatch.setattr("rey_lib.db.database_query._adapter", lambda _: adapter)
    query = DatabaseQuery("borrowed page")
    with ThreadPoolExecutor() as workers:
        running = workers.submit(query.run, handle, adapter=adapter)
        assert checkout.wait(3)
        assert handle._active is None
        query.cancel(query.projection()["execution"]["id"])
        release.set()
        with pytest.raises(DatabaseError, match="cancelled"):
            running.result(timeout=3)
    assert closed == [True]
    assert driver.cancels == 0


def test_mysql_cancellation_uses_only_kill_query_through_database_query_run(monkeypatch):
    from rey_lib.db.mysql_utils import cancel_execution

    control = object()
    used = []

    class Handle:
        @contextmanager
        def cancellation_connection(self):
            yield control

    monkeypatch.setattr(DatabaseQuery, "run", lambda self, conn:
                        used.append((self.statement, conn)))
    cancel_execution(Handle(), SimpleNamespace(connection_id=123))
    assert used == [("KILL QUERY 123", control)]


def test_cancelled_run_records_one_cancelled_execution_with_its_attribution(operation):
    driver, adapter, handle, connection = operation
    records = []
    log = SimpleNamespace(append=lambda kind, **fields: records.append((kind, fields)))
    query = DatabaseQuery("wait")
    with ThreadPoolExecutor() as workers:
        running = workers.submit(query.run, handle, adapter=adapter, run_log=log,
                                 log_fields={"operation": "ai_query", "connection_name": "governed"})
        assert driver.started.wait(3)
        identity = query.projection()["execution"]["id"]
        query.cancel(identity)
        with pytest.raises(DatabaseError):
            running.result(timeout=3)
    assert len(records) == 1
    kind, record = records[0]
    assert kind == "SQL_EXECUTION"
    assert record["status"] == "cancelled"
    assert record["execution_id"] == identity
    assert record["operation"] == "ai_query"
    assert record["connection_name"] == "governed"


def test_cancel_while_waiting_for_shared_handle_does_not_cancel_its_current_operation(operation):
    driver, adapter, handle, connection = operation
    first, queued = DatabaseQuery("wait"), DatabaseQuery("never")
    queued_started = Event()
    queued._execution_observer = queued_started.set
    with ThreadPoolExecutor() as workers:
        running = workers.submit(first.run, handle, adapter=adapter)
        assert driver.started.wait(3)
        waiting = workers.submit(queued.run, handle, adapter=adapter)
        assert queued_started.wait(3)
        queued.cancel(queued.projection()["execution"]["id"])
        with pytest.raises(DatabaseError, match="cancelled"):
            waiting.result(timeout=3)
        assert driver.cancels == 0
        first.cancel(first.projection()["execution"]["id"])
        with pytest.raises(DatabaseError):
            running.result(timeout=3)
    assert adapter.statements == ["wait"]


def test_successful_run_in_exception_handler_does_not_log_the_callers_exception(operation):
    driver, adapter, handle, connection = operation
    records = []
    log = SimpleNamespace(append=lambda kind, **fields: records.append(fields))
    try:
        raise ValueError("an unrelated caller failure")
    except ValueError:
        DatabaseQuery("first").run(handle, adapter=adapter, run_log=log)
    assert len(records) == 1
    assert records[0]["status"] == "success"
    assert records[0]["error_message"] is None


def test_native_cancel_finishes_before_the_connection_can_be_reused(operation, monkeypatch):
    driver, adapter, handle, connection = operation
    cancelling, release_cancel, next_started = Event(), Event(), Event()

    def pinned_cancel():
        driver.cancels += 1
        driver.cancelled.set()
        cancelling.set()
        assert release_cancel.wait(3)

    monkeypatch.setattr(driver, "cancel_safe", pinned_cancel)
    query, next_query = DatabaseQuery("wait"), DatabaseQuery("after")
    next_query._execution_observer = next_started.set
    with ThreadPoolExecutor() as workers:
        running = workers.submit(query.run, handle, adapter=adapter)
        assert driver.started.wait(3)
        identity = query.projection()["execution"]["id"]
        cancellation = workers.submit(query.cancel, identity)
        assert cancelling.wait(3)
        following = workers.submit(next_query.run, handle, adapter=adapter)
        assert next_started.wait(3)
        assert adapter.statements == ["wait"]
        release_cancel.set()
        assert cancellation.result(timeout=3)["requested"]
        with pytest.raises(DatabaseError):
            running.result(timeout=3)
        following.result(timeout=3)
    assert adapter.statements == ["wait", "after"]
    assert driver.cancels == 1
