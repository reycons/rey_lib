"""An Application operation launched from its semantic inputs (backlog 993).

The Application builds the invocation of one of its published operations from
its own configuration, the operation converts its semantic inputs into its
published command-line form, and LaunchedApp launches it. A caller names the
operation and gives semantic inputs; it never spells an executable, a flag or a
parameter.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rey_lib.config.applications import (
    JSON_VALUE_TYPE,
    Application,
    ApplicationCommand,
    ApplicationCommandParameter,
)
from rey_lib.errors.error_utils import ConfigError
from rey_lib.run.app_channel import LaunchedApp
from rey_lib.run.app_transports import AppTransports
from rey_lib.run.run import AppExecute
from tests.support.workflow_runs import RecordingControl

PYTHON = "/venv/bin/python"
CONFIG = "/installations/local/install"

SERVE = ApplicationCommand(name="serve", parameters=(
    ApplicationCommandParameter(name="workflow-id", required=True),
))
FLAGS = ApplicationCommand(name="index", parameters=(
    ApplicationCommandParameter(name="target", positional=True),
    ApplicationCommandParameter(name="dry-run"),
    ApplicationCommandParameter(name="limit"),
))


def _application(shared: bool = True) -> Application:
    return Application(name="workflow_app", app_path="/apps/workflow_app",
                       entry_point="main.py", shared_parameters=shared,
                       commands=(SERVE, FLAGS))


def _ctx(*applications: Application, config_path: Any = CONFIG) -> SimpleNamespace:
    return SimpleNamespace(
        runtime=SimpleNamespace(python=SimpleNamespace(executable=PYTHON)),
        config_path=config_path, applications=applications)


def test_a_semantic_input_becomes_the_published_parameter() -> None:
    assert SERVE.arguments({"workflow_id": 15}) == ["--workflow-id", "15"]


def test_flags_positionals_and_empty_values_take_their_published_form() -> None:
    assert FLAGS.arguments({"target": "repo", "dry_run": True, "limit": ""}) == [
        "repo", "--dry-run"]
    assert FLAGS.arguments({"dry_run": "false", "limit": 5}) == ["--limit", "5"]


def test_a_missing_required_or_unpublished_input_is_refused() -> None:
    with pytest.raises(ConfigError, match="requires 'workflow-id'"):
        SERVE.arguments({})
    with pytest.raises(ConfigError, match="publishes no parameter for workflow_name"):
        SERVE.arguments({"workflow_id": 15, "workflow_name": "x"})


STRUCTURED = ApplicationCommand(name="serve", parameters=(
    ApplicationCommandParameter(name="subject-kind", required=True),
    ApplicationCommandParameter(name="filters", value_type=JSON_VALUE_TYPE),
    ApplicationCommandParameter(name="arguments", value_type=JSON_VALUE_TYPE, required=True),
))


def test_a_json_parameter_is_one_canonical_json_argument() -> None:
    # #1143: a governed structured value travels as one argument, serialized
    # canonically -- sorted keys, no spaces -- never as str() or a Python repr.
    filters = [{"value": 15, "column": "run_id", "operator": "equals"}]
    assert STRUCTURED.arguments({
        "subject_kind": "views", "filters": filters, "arguments": {"b": "é", "a": None},
    }) == [
        "--subject-kind", "views",
        "--filters", '[{"column":"run_id","operator":"equals","value":15}]',
        "--arguments", '{"a":null,"b":"é"}',
    ]


def test_an_empty_structure_is_given_and_none_is_not() -> None:
    assert STRUCTURED.arguments({"subject_kind": "views", "filters": [], "arguments": {}}) == [
        "--subject-kind", "views", "--filters", "[]", "--arguments", "{}"]
    with pytest.raises(ConfigError, match="requires 'arguments'"):
        STRUCTURED.arguments({"subject_kind": "views", "arguments": None})


def test_a_value_that_is_not_json_is_refused() -> None:
    with pytest.raises(ConfigError, match="parameter 'filters' takes JSON"):
        STRUCTURED.arguments({"subject_kind": "views", "filters": [object()], "arguments": {}})
    with pytest.raises(ConfigError, match="parameter 'filters' takes JSON"):
        STRUCTURED.arguments({"subject_kind": "views", "filters": [float("nan")],
                              "arguments": {}})


def test_the_application_builds_its_invocation_from_its_configuration() -> None:
    # The line the Console's legacy build_app_command built for the same call.
    assert _application().command_line(_ctx(), "serve", {"workflow_id": 15}) == [
        PYTHON, "/apps/workflow_app/main.py", "--config-path", CONFIG,
        "serve", "--workflow-id", "15"]
    assert _application(shared=False).command_line(_ctx(), "serve", {"workflow_id": 15}) == [
        PYTHON, "/apps/workflow_app/main.py", "serve", "--workflow-id", "15"]


def test_an_unpublished_operation_or_missing_runtime_is_refused() -> None:
    with pytest.raises(ConfigError, match="publishes no operation 'run'"):
        _application().command_line(_ctx(), "run", {})
    with pytest.raises(ConfigError, match="config_path is required"):
        _application().command_line(_ctx(config_path=None), "serve", {"workflow_id": 1})
    with pytest.raises(ConfigError, match="python.executable is required"):
        _application().command_line(SimpleNamespace(config_path=CONFIG), "serve",
                                    {"workflow_id": 1})


def test_launch_operation_launches_the_applications_own_invocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launched: list[list[str]] = []
    monkeypatch.setattr(LaunchedApp, "launch", classmethod(
        lambda cls, command, **_: launched.append(list(command)) or "handle"))
    other = Application(name="data_engine", commands=(SERVE,))

    handle = LaunchedApp.launch_operation(_ctx(other, _application()), "workflow_app", "serve",
                                          {"workflow_id": 15})

    assert handle == "handle"
    assert launched == [[PYTHON, "/apps/workflow_app/main.py", "--config-path", CONFIG,
                         "serve", "--workflow-id", "15"]]


def test_launch_operation_refuses_an_unconfigured_application() -> None:
    with pytest.raises(ConfigError, match="'workflow_app' is not configured"):
        LaunchedApp.launch_operation(_ctx(), "workflow_app", "serve", {"workflow_id": 15})


@pytest.mark.parametrize(("exit_code", "status"), [(0, "SUCCEEDED"), (7, "FAILED")])
def test_native_process_reports_output_and_exit_to_its_run(
    monkeypatch: pytest.MonkeyPatch, exit_code: int, status: str,
) -> None:
    control = RecordingControl()
    run = AppExecute.start(control, subject_type="app", subject_id="native_fixture",
                           app_name="native_fixture")
    monkeypatch.setenv("REY_APP_EXECUTE_TOKEN", "parent-channel")
    monkeypatch.setenv("REY_TEST_PARENT_MARKER", "parent-environment")
    script = (
        "import os,sys; "
        "assert 'REY_APP_EXECUTE_TOKEN' not in os.environ; "
        "assert 'REY_TEST_PARENT_MARKER' not in os.environ; "
        "print('output', flush=True); "
        "print('diagnostic', file=sys.stderr, flush=True); "
        f"raise SystemExit({exit_code})"
    )
    launched = LaunchedApp.launch([sys.executable, "-c", script], run=run)
    try:
        assert launched.run_id == run.run_id
        assert not launched.connected(timeout=1)
        assert list(launched.events(timeout=1)) == []
        assert launched.wait(timeout=10) == exit_code
        assert "".join(launched.output(timeout=1)) == "output\ndiagnostic\n"
        assert "".join(run.projection()["stdout"]) == "output\ndiagnostic\n"
        assert run.status == status
        assert control.finished == {run.run_id: status}
        assert len(control.rows) == 1
    finally:
        launched.close()


def test_native_process_start_failure_finishes_the_existing_run(tmp_path: Path) -> None:
    control = RecordingControl()
    run = AppExecute.start(control, subject_type="app", subject_id="native_fixture")

    with pytest.raises(FileNotFoundError):
        LaunchedApp.launch([str(tmp_path / "absent-program")], run=run)

    assert len(control.rows) == 1
    assert control.finished == {run.run_id: "FAILED"}


def test_external_application_does_not_construct_a_python_invocation() -> None:
    external = Application(name="external", app_type="external", commands=(SERVE,))

    with pytest.raises(ConfigError, match="tool registry does not declare"):
        external.command_line(_ctx(external), "serve", {"workflow_id": 15})


# -- standalone external Application execution (#2027) ------------------------------------
#
# Real processes and the real Run owner: only the Control that records a manifest row
# is the existing recording test boundary.

ECHO = ApplicationCommand(name="echo", parameters=(
    ApplicationCommandParameter(name="text", positional=True, required=True),))
LIST = ApplicationCommand(name="ls", parameters=(
    ApplicationCommandParameter(name="path", positional=True, required=True),))
EXTERNAL_ECHO = Application(name="external_echo", app_type="external", entry_point="echo",
                            commands=(ECHO,))
EXTERNAL_LS = Application(name="external_ls", app_type="external", entry_point="ls",
                          commands=(LIST,))
TOOLS = {"tools": [{"name": "echo", "command": "echo"}, {"name": "ls", "command": "ls"}]}


@pytest.fixture()
def external_ctx() -> SimpleNamespace:
    """A context holding the external Applications, the executable registry and a Control."""
    return SimpleNamespace(applications=(EXTERNAL_ECHO, EXTERNAL_LS), tools=TOOLS,
                           shared_control=RecordingControl())


def test_an_external_application_builds_the_registered_executable_invocation(
    external_ctx: SimpleNamespace,
) -> None:
    assert EXTERNAL_ECHO.command_line(external_ctx, "echo", {"text": "hello world"}) == [
        "echo", "hello world"]


@pytest.mark.parametrize("tools", [None, {"tools": []},
                                   {"tools": [{"name": "echo", "command": "echo",
                                               "enabled": False}]},
                                   {"tools": [{"name": "echo", "command": "no-such-program-2027"}]}])
def test_an_executable_the_registry_does_not_offer_is_refused_and_starts_no_run(
    external_ctx: SimpleNamespace, tools: Any,
) -> None:
    external_ctx.tools = tools

    with pytest.raises(ConfigError, match="tool registry does not declare"):
        LaunchedApp.launch_operation(external_ctx, "external_echo", "echo", {"text": "x"})

    assert external_ctx.shared_control.rows == []


def test_an_external_application_without_a_control_is_refused() -> None:
    ctx = SimpleNamespace(applications=(EXTERNAL_ECHO,), tools=TOOLS, shared_control=None)

    with pytest.raises(ConfigError, match="installation's control"):
        LaunchedApp.launch_operation(ctx, "external_echo", "echo", {"text": "x"})


def test_a_successful_external_execution_is_one_succeeded_run_with_its_output(
    external_ctx: SimpleNamespace,
) -> None:
    control = external_ctx.shared_control

    launched = LaunchedApp.launch_operation(external_ctx, "external_echo", "echo",
                                            {"text": "hello world"})
    try:
        assert launched.wait(timeout=10) == 0
        assert "".join(launched.output(timeout=5)) == "hello world\n"
    finally:
        launched.close()

    assert len(control.rows) == 1
    row = control.rows[0]
    assert (row["subject_type"], row["subject_id"], row["subject_name"], row["app_name"]) == (
        "app", "external_echo", "echo", "external_echo")
    assert row["settings"] == {"text": "hello world"}
    assert launched.run_id == row["run_id"]
    assert control.finished == {row["run_id"]: "SUCCEEDED"}


def test_an_unsuccessful_external_execution_is_one_failed_run_with_its_output(
    external_ctx: SimpleNamespace, tmp_path: Path,
) -> None:
    control = external_ctx.shared_control
    absent = tmp_path / "absent"

    launched = LaunchedApp.launch_operation(external_ctx, "external_ls", "ls",
                                            {"path": str(absent)})
    try:
        assert launched.wait(timeout=10) != 0
        output = "".join(launched.output(timeout=5))
    finally:
        launched.close()

    assert "No such file or directory" in output and str(absent) in output
    assert len(control.rows) == 1
    assert control.finished == {control.rows[0]["run_id"]: "FAILED"}
    assert launched.run_id == control.rows[0]["run_id"]


def test_the_page_runtime_route_reaches_the_same_run_owner(
    external_ctx: SimpleNamespace,
) -> None:
    control = external_ctx.shared_control
    transports = AppTransports()
    pushed: list[dict[str, Any]] = []

    ref, transport, release = transports.launch(
        external_ctx, "external_echo", "echo", {"text": "via the page runtime"}, pushed.append)
    try:
        deadline = time.monotonic() + 10
        while not transport.ended() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert transport.ended() and transport.exit_code == 0
        assert "".join(str(one.get("stdout", "")) for one in pushed) == "via the page runtime\n"
        assert len(control.rows) == 1
        assert transport.run_id == control.rows[0]["run_id"]
        assert control.rows[0]["subject_id"] == "external_echo"
        assert control.finished == {control.rows[0]["run_id"]: "SUCCEEDED"}
    finally:
        release()
        transports.close(ref)


def test_the_application_run_route_reaches_the_same_run_owner(
    external_ctx: SimpleNamespace,
) -> None:
    control = external_ctx.shared_control
    opened = EXTERNAL_ECHO.for_console(external_ctx)
    opened.update_settings({"values": {"text": "via the application"}})

    started = opened.run(external_ctx, lambda: None)

    deadline = time.monotonic() + 10
    projection = started
    while projection["running"] and time.monotonic() < deadline:
        time.sleep(0.02)
        projection = opened.run_projection()
    assert projection["exit_code"] == 0
    assert projection["stdout"] == "via the application\n"
    assert len(control.rows) == 1
    assert projection["run_id"] == control.rows[0]["run_id"]
    assert control.rows[0]["subject_id"] == "external_echo"
    assert control.finished == {control.rows[0]["run_id"]: "SUCCEEDED"}
