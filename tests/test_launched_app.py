"""LaunchedApp: the launcher's execution of one launched application (#2614).

A LaunchedApp is an Execution. These tests state what it owns beside the base -- the
process, its channel, its output and its exit, the interpretation of that exit -- and what
it no longer holds: an identity of its own, a separate Run, a ``state`` that shadows the
base's. Real child processes are launched through ``Execution.start`` with a control
double that records, and an application double that answers what the class asks of the
Application it launches.
"""

from __future__ import annotations

import inspect
import sys
import textwrap
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from rey_lib.config import bootstrap
from rey_lib.errors.error_utils import ConfigError
from rey_lib.run.app_channel import CONNECTED, EXITED, STARTING, LaunchedApp
from rey_lib.run.run import AppExecute, Execution

#: How long any one wait in these tests may take.
WAIT = 20.0

#: The keywords Execution constructs with, in its order: the first of LaunchedApp's.
_EXECUTION_KEYWORDS = list(inspect.signature(Execution.__init__).parameters)[1:]

#: A native child that attaches under an id of its own, serves, and ends when told to.
ATTACHING = textwrap.dedent("""
    from types import SimpleNamespace
    from rey_lib.run.app_channel import AttachedApp

    channel = AttachedApp.attach(79, SimpleNamespace())
    for command in channel.commands():
        if command.get("command") == "close":
            break
    channel.close()
""")


class _Control:
    """Records what an execution records."""

    def __init__(self, first_id: int = 500) -> None:
        self._next = first_id
        self.rows: list[dict[str, Any]] = []
        self.finished: list[tuple[int, str]] = []

    def create_run_manifest(self, **row: Any) -> int:
        run_id = self._next
        self._next += 1
        self.rows.append({"run_id": run_id, **row})
        return run_id

    def finish_run_manifest(self, run_id: int, status: str,
                            finished_at: Optional[str] = None,
                            required: bool = False) -> None:
        self.finished.append((int(run_id), status))

    def get_run_manifest(self, run_id: int) -> Optional[dict[str, Any]]:
        return None

    def request_file_rollback(self, *, run_id: int) -> bool:
        return False


class _Application:
    """Answers what a LaunchedApp asks of the Application it launches."""

    def __init__(self, command: Any, control: _Control, app_type: str = "external") -> None:
        self.command = command
        self.app_type = app_type
        self.control = control
        self.asked: list[tuple[Any, str, dict[str, Any], int]] = []

    def command_line(self, ctx: Any, operation: str, inputs: Any) -> list[str]:
        self.asked.append((ctx, operation, dict(inputs), len(self.control.rows)))
        if isinstance(self.command, Exception):
            raise self.command
        return list(self.command)


def _launch(control: _Control, command: Any, app_type: str = "external",
            ctx: Any = None, **construction: Any) -> LaunchedApp:
    application = _Application(command, control, app_type)
    launched = LaunchedApp.start(
        control, subject_type="app", subject_id="child", subject_name="serve",
        app_name="child", settings={"k": 1}, application=application,
        ctx=ctx if ctx is not None else SimpleNamespace(), operation="serve", **construction)
    launched.application = application
    return launched


def _ended(launched: LaunchedApp) -> LaunchedApp:
    launched.wait(timeout=WAIT)
    launched.close()
    return launched


# -- what it is --------------------------------------------------------------------


def test_a_launched_app_is_an_execution_and_a_sibling_of_the_app_execute() -> None:
    assert LaunchedApp.__bases__ == (Execution,)
    assert not issubclass(LaunchedApp, AppExecute)
    assert not issubclass(AppExecute, LaunchedApp)


def test_a_launched_app_defines_no_member_the_execution_owns() -> None:
    owned = {name for name in vars(LaunchedApp)
             if name in vars(Execution) and name != "__init__"
             and not (name.startswith("__") and name.endswith("__"))}

    assert owned == set()


def test_the_launcher_has_no_launch_factory_beside_the_execution_start() -> None:
    assert not hasattr(LaunchedApp, "launch")
    assert LaunchedApp.start.__func__ is Execution.start.__func__


def test_the_constructor_is_the_executions_keywords_then_the_launch_inputs_all_by_keyword() -> None:
    parameters = list(inspect.signature(LaunchedApp.__init__).parameters.values())[1:]

    assert [one.name for one in parameters] == [
        *_EXECUTION_KEYWORDS, "application", "ctx", "operation", "cwd", "env"]
    assert {one.kind for one in parameters} == {inspect.Parameter.KEYWORD_ONLY}
    assert [one.name for one in parameters if one.default is inspect.Parameter.empty] == [
        "run_id", "control", "application", "ctx", "operation"]
    assert all(one.annotation is not inspect.Parameter.empty for one in parameters)


def test_the_execution_state_is_not_shadowed_and_the_process_has_a_phase() -> None:
    control = _Control()
    launched = _ended(_launch(control, [sys.executable, "-c", "pass"]))

    assert callable(launched.state)
    assert launched.state()["run_id"] == launched.run_id
    assert launched.phase == EXITED
    assert STARTING != EXITED


# -- identity ------------------------------------------------------------------------


def test_the_execution_is_recorded_before_the_application_builds_its_invocation() -> None:
    control = _Control(first_id=41)

    launched = _ended(_launch(control, [sys.executable, "-c", "pass"]))

    assert launched.application.asked == [(launched.application.asked[0][0], "serve", {"k": 1}, 1)]
    assert launched.run_id == 41
    assert control.rows[0]["subject_id"] == "child"
    assert control.rows[0]["subject_name"] == "serve"
    assert control.rows[0]["settings"] == {"k": 1}


def test_the_identity_of_the_execution_is_the_one_recorded_not_the_one_a_child_says() -> None:
    control = _Control(first_id=41)
    launched = _launch(control, [sys.executable, "-c", ATTACHING], app_type="python")
    try:
        assert launched.connected(timeout=WAIT)
        assert launched.phase == CONNECTED
        assert launched.run_id == 41
    finally:
        launched.close()

    assert control.finished == [(41, "SUCCEEDED")]


# -- output and settlement -----------------------------------------------------------


def test_the_output_of_the_process_is_the_output_of_the_execution() -> None:
    control = _Control()
    launched = _launch(control, [sys.executable, "-c", "import sys; sys.stdout.write('hello')"])

    told = "".join(launched.output(timeout=WAIT))
    _ended(launched)

    assert told == "hello"
    assert launched.projection()["stdout"] == "hello"


def test_an_exit_of_zero_settles_the_execution_succeeded() -> None:
    control = _Control()

    launched = _ended(_launch(control, [sys.executable, "-c", "pass"]))

    assert control.finished == [(launched.run_id, "SUCCEEDED")]
    assert launched.status == "SUCCEEDED"
    assert launched.exit_code == 0


def test_an_exit_the_policy_does_not_name_settles_the_execution_failed_with_the_code() -> None:
    control = _Control()

    launched = _ended(_launch(control, [sys.executable, "-c", "import os; os._exit(3)"]))

    assert control.finished == [(launched.run_id, "FAILED")]
    assert launched.error == "The application process exited with status 3."


@pytest.mark.parametrize("code, status", [(0, "SUCCEEDED"), (143, "ABORTED"), (1, "FAILED"),
                                          (None, "FAILED")])
def test_the_exit_of_a_process_is_read_as_the_status_it_stands_for(
        code: Optional[int], status: str) -> None:
    control = _Control()
    launched = _ended(_launch(control, [sys.executable, "-c", "pass"]))

    launched.process_finished(code)

    assert control.finished[-1] == (launched.run_id, status)
    assert launched.status == status


def test_a_process_that_did_not_start_or_whose_output_cannot_be_read_ends_it_failed() -> None:
    control = _Control()
    launched = _ended(_launch(control, [sys.executable, "-c", "pass"]))

    launched.process_finished(None)
    assert launched.error == "The application process could not start."

    launched.process_finished(0, output_failed=True)
    assert control.finished[-1] == (launched.run_id, "FAILED")
    assert launched.error == "The application process output could not be read."


def test_the_termination_policy_belongs_to_the_launcher_alone() -> None:
    assert LaunchedApp.TERMINATION_EXIT_CODES == {"SUCCEEDED": 0, "ABORTED": 143}
    assert "process_finished" in vars(LaunchedApp)
    assert not hasattr(AppExecute, "TERMINATION_EXIT_CODES")
    assert not hasattr(AppExecute, "process_finished")
    assert bootstrap.TERMINATION_EXIT_CODES is LaunchedApp.TERMINATION_EXIT_CODES


def test_a_process_that_cannot_start_ends_the_recorded_execution_failed(tmp_path) -> None:
    control = _Control()

    with pytest.raises(OSError):
        _launch(control, [str(tmp_path / "absent-program")])

    assert control.finished == [(500, "FAILED")]


def test_an_invocation_the_application_refuses_ends_the_recorded_execution_failed() -> None:
    control = _Control()

    with pytest.raises(ConfigError, match="publishes no such operation"):
        _launch(control, ConfigError("publishes no such operation"))

    assert control.finished == [(500, "FAILED")]
