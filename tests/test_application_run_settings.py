"""The live Application, not its panel, owns Console run settings (#1255)."""
import threading
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from rey_lib.config.applications import (
    Application, ApplicationCommand, ApplicationCommandParameter as Parameter,
    ApplicationMode, ApplicationModeGroup,
)
from rey_lib.errors.error_utils import ConfigError
from rey_lib.run.app_channel import LaunchedApp


def configured() -> Application:
    return Application(name="sample", commands=(
        ApplicationCommand("run", parameters=(
            Parameter("source-name", value_type="choice", required=True,
                      possible_values=("alpha", "beta")),
            Parameter("dry-run", value_type="flag"),
            Parameter("limit", value_type="integer"),
        )),
        ApplicationCommand("other", parameters=(Parameter("path", value_type="path"),)),
        ApplicationCommand("serve", invocation="hosted"),
    ))


def test_openings_are_independent_of_each_other_and_shared_configuration() -> None:
    shared = configured()
    first, second = shared.for_console(object()), shared.for_console(object())
    first.update_settings({"values": {"source-name": "alpha"}})
    assert first.prepare_run() == {"command": "run", "params": {"source_name": "alpha"}}
    assert second.settings_projection()["values"] == {}
    assert "settings" not in shared.projection()
    assert first.projection()["settings"]["values"] == {"source-name": "alpha"}


def test_switching_commands_retains_values_without_sending_other_commands_fields() -> None:
    live = configured().for_console(object())
    live.update_settings({"values": {"source-name": "alpha"}})
    live.update_settings({"command": "other", "values": {"path": "/tmp/input"}})
    assert live.prepare_run() == {"command": "other", "params": {"path": "/tmp/input"}}
    live.update_settings({"command": "run"})
    assert live.settings_projection()["values"] == {"source-name": "alpha"}


def test_incomplete_and_invalid_drafts_are_visible_but_never_run() -> None:
    live = configured().for_console(object())
    assert live.settings_projection()["can_run"] is False
    live.update_settings({"values": {"source-name": "not-offered"}})
    assert "offers no choice" in live.settings_projection()["error"]
    with pytest.raises(ConfigError, match="offers no choice"):
        live.prepare_run()
    live.update_settings({"values": {"source-name": "alpha", "limit": "bad"}})
    assert "takes integer" in live.settings_projection()["error"]


def test_booleans_numbers_and_semantic_input_names_are_owned_by_application() -> None:
    live = configured().for_console(object())
    live.update_settings({"values": {"source-name": "alpha", "dry-run": "false", "limit": "0"}})
    assert live.prepare_run()["params"] == {"source_name": "alpha", "dry_run": False, "limit": 0}
    assert live.settings_projection()["values"]["dry-run"] is False


def test_modes_control_applicable_fields_and_conditional_requiredness() -> None:
    modes = ApplicationModeGroup(name="shape", default="simple", modes=(
        ApplicationMode(name="simple"), ApplicationMode(name="direct")))
    app = Application(name="sample", commands=(ApplicationCommand("run", mode_groups=(modes,),
        parameters=(Parameter("table", value_type="string", mode_membership=(("shape", ("direct",)),),
                              required_when=(("shape", ("direct",)),)),)),))
    live = app.for_console(object())
    assert live.prepare_run() == {"command": "run", "params": {}}
    live.update_settings({"modes": {"shape": "direct"}})
    assert live.settings_projection()["parameters"] == [{"name": "table", "required": True}]
    assert not live.settings_projection()["can_run"]
    live.update_settings({"values": {"table": "destination"}})
    assert live.prepare_run()["params"] == {"table": "destination"}
    live.update_settings({"modes": {"shape": "simple"}})
    assert live.prepare_run()["params"] == {}
    assert live.settings_projection()["values"]["table"] == "destination"


@pytest.mark.parametrize("changes", [
    {"command": "serve"}, {"command": "missing"}, {"values": {"unknown": 1}},
    {"modes": {"unknown": "choice"}}, {"save": True},
])
def test_undeclared_edits_are_refused_without_changing_state(changes) -> None:
    live = configured().for_console(object())
    before = live.projection()
    with pytest.raises(ConfigError):
        live.update_settings(changes)
    assert live.projection() == before


def test_database_backed_options_refresh_through_the_existing_control_owner() -> None:
    class Control:
        options = ["one"]
        reads = []
        def http_operation(self, installation):
            self.reads.append(installation)
            return [{"adapter_key": name, "is_enabled": True} for name in self.options]
    control = Control()
    ctx = SimpleNamespace(shared_control=control, installation=SimpleNamespace(name="local"))
    shared = Application(name="sample", commands=(ApplicationCommand("run", parameters=(
        Parameter("operation", value_type="choice", _choice_source="http_operations"),)),))
    live = shared.for_console(ctx)
    assert live.command("run").parameters[0].possible_values == ("one",)
    live.update_settings({"values": {"operation": "one"}})
    control.options = ["two"]
    live.refresh_choices(ctx)
    assert live.command("run").parameters[0].possible_values == ("two",)
    assert not live.settings_projection()["can_run"]
    assert shared.command("run").parameters[0].possible_values == ()
    assert control.reads == ["local", "local"]


def test_projected_and_supplied_structured_values_cannot_mutate_the_owner() -> None:
    app = Application(name="sample", commands=(ApplicationCommand("run", parameters=(
        Parameter("settings", value_type="json"),)),)).for_console(object())
    supplied = {"nested": [1]}
    app.update_settings({"values": {"settings": supplied}})
    supplied["nested"].append(2)
    projected = app.settings_projection()
    projected["values"]["settings"]["nested"].append(3)
    assert app.prepare_run()["params"] == {"settings": {"nested": [1]}}
    app.update_settings({"values": {"settings": '{"nested": [4]}'}})
    assert app.prepare_run()["params"] == {"settings": {"nested": [4]}}


def test_the_canonical_argument_builder_keeps_zero_values() -> None:
    command = ApplicationCommand("run", parameters=(Parameter("limit", value_type="integer"),))
    assert command.arguments({"limit": 0}) == ["--limit", "0"]


def test_application_level_parameters_are_a_root_invocation_not_an_invented_subcommand() -> None:
    shared = Application(name="flat", label="Flat", app_path="/apps/flat", parameters=(
        Parameter("connection", value_type="choice", possible_values=("local",)),))
    opened = shared.for_console(object())
    assert opened.projection()["commands"][0]["label"] == "Flat"
    assert opened.settings_projection()["parameters"] == [{"name": "connection", "required": False}]
    opened.update_settings({"values": {"connection": "local"}})
    request = opened.prepare_run()
    assert request == {"command": "", "params": {"connection": "local"}}
    ctx = SimpleNamespace(runtime=SimpleNamespace(python=SimpleNamespace(executable="/python")))
    assert opened.command_line(ctx, request["command"], request["params"]) == [
        "/python", "/apps/flat/main.py", "--connection", "local"]
    assert shared.commands == ()


class _Launched:
    """A launched application stand-in: its hello id, its output and its ending."""

    def __init__(self, chunks: list[str], release: threading.Event) -> None:
        """Hold the output to deliver once released."""
        self.run_id = 4242
        self._chunks = chunks
        self._release = release

    def connected(self) -> None:
        """The application has said hello."""

    def output(self) -> Iterator[str]:
        """Deliver the output once the test releases it."""
        self._release.wait(5)
        yield from self._chunks

    def wait(self) -> int:
        """The application's exit code."""
        return 0

    def close(self) -> None:
        """Nothing to release."""


def _launching(monkeypatch: pytest.MonkeyPatch,
               chunks: list[str]) -> tuple[list[tuple[Any, ...]], threading.Event]:
    """Make the existing launch answer with a stand-in, recording what it was asked."""
    asked: list[tuple[Any, ...]] = []
    release = threading.Event()

    def launch(ctx: Any, application: str, operation: str,
               inputs: dict[str, Any]) -> _Launched:
        asked.append((application, operation, dict(inputs)))
        return _Launched(chunks, release)

    monkeypatch.setattr(LaunchedApp, "launch_operation", staticmethod(launch))
    return asked, release


def test_the_application_runs_its_validated_command_and_projects_the_run(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """#2027: the Application launches what prepare_run validates and holds the run."""
    asked, release = _launching(monkeypatch, ["one\n", "two\n"])
    live = configured().for_console(object())
    live.update_settings({"values": {"source-name": "alpha"}})
    ended = threading.Event()
    changes: list[dict[str, Any]] = []

    def changed() -> None:
        changes.append(live.run_projection())
        if not changes[-1]["running"]:
            ended.set()

    started = live.run(object(), changed)
    assert asked == [("sample", "run", {"source_name": "alpha"})]
    assert started == {"run_id": 4242, "command": "run", "running": True, "exit_code": None,
                       "stdout": "", "stdout_cursor": 0, "children": []}
    with pytest.raises(ConfigError, match="still running"):
        live.run(object(), changed)
    release.set()
    assert ended.wait(5)
    assert [one["stdout"] for one in changes] == ["one\n", "one\ntwo\n", "one\ntwo\n"]
    assert live.run_projection() == {"run_id": 4242, "command": "run", "running": False,
                                     "exit_code": 0, "stdout": "one\ntwo\n",
                                     "stdout_cursor": 8, "children": []}
    assert live.projection()["run"] == live.run_projection()


def test_an_invalid_draft_is_never_launched(monkeypatch: pytest.MonkeyPatch) -> None:
    """#2027: prepare_run refuses before anything is launched, and no run is held."""
    asked, _ = _launching(monkeypatch, [])
    live = configured().for_console(object())
    with pytest.raises(ConfigError):
        live.run(object(), lambda: None)
    assert asked == []
    assert live.run_projection() == {}
    assert "run" not in live.projection()
