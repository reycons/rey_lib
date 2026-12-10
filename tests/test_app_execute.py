"""AppExecute is the one implementation of a run; Run is its compatibility alias.

User decision, 2026-10-16 (backlog console.workflow_map): the run's identity,
start, state, execution, logging and finish are owned by AppExecute, and ``Run``
is literally the same class -- not a wrapper, a subclass or a second
implementation -- so existing callers are unchanged.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from typing import Any

import pytest

import rey_lib
from rey_lib.run import AppExecute, Execution, Run
from rey_lib.run import run as run_module

from tests.support.workflow_runs import RecordingControl

#: The class as the module's source defines it: ownership is read from what the class
#: itself declares, not from what it inherits.
_APP_EXECUTE = next(
    node for node in ast.parse(Path(run_module.__file__).read_text(encoding="utf-8")).body
    if isinstance(node, ast.ClassDef) and node.name == "AppExecute")
_OWN_METHODS = [node for node in _APP_EXECUTE.body if isinstance(node, ast.FunctionDef)]
_OWN_STATE = ["apply", "batch_step_id", "data", "failure_record_id", "log", "log_nest_level",
              "log_parent_run_log_id", "metadata", "step_sequence"]
_INHERITED = ["__repr__", "finish", "write", "observe", "unobserve", "notify", "state",
              "rollback_available", "projection"]
#: The explicit constructor contract: each keyword-only parameter with its annotation and
#: default as the source writes them (the eleven of the accepted baseline d51ac2a, and the
#: one optional ``parent`` by which a child is given the execution that owns it).
_CONSTRUCTOR = [
    ("run_id", "int", None), ("control", "Any", None),
    ("subject_type", "str", "''"), ("subject_id", "str", "''"), ("subject_name", "str", "''"),
    ("app_name", "str", "''"), ("parent_run_id", "Optional[int]", "None"),
    ("settings", "Optional[dict[str, Any]]", "None"), ("status", "str", "Execution.RUNNING"),
    ("started_at", "str", "''"), ("finished_at", "str", "''"),
    ("parent", "Optional['AppExecute']", "None")]


class _Manifest:
    """A Control double that answers one recorded manifest row."""

    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row

    def get_run_manifest(self, run_id: int) -> dict[str, Any] | None:
        return self.row


class _Publication(list):
    """A parent's collection of children that records the child at the instant it is published."""

    def __init__(self, parent: AppExecute) -> None:
        super().__init__()
        self.parent = parent
        self.seen: list[tuple[Any, ...]] = []

    def append(self, child: Any) -> None:
        self.seen.append((child.apply, child.data is self.parent.data,
                          child.metadata is self.parent.metadata, child.log is self.parent.log,
                          child._parent is self.parent, child in self))
        super().append(child)


def test_run_is_literally_app_execute() -> None:
    assert Run is AppExecute
    assert run_module.Run is run_module.AppExecute
    assert AppExecute.__name__ == "AppExecute"


def test_the_run_module_holds_the_execution_and_the_app_execute_and_run_is_not_a_class() -> None:
    # The run module defines exactly two classes: Execution, the complete class of
    # one execution, and AppExecute, the step and application operation. Run is a
    # name bound to AppExecute, never a class of its own. AppExecute derives from
    # Execution (#2616) and is its step and application operation specialization.
    tree = ast.parse(Path(run_module.__file__).read_text(encoding="utf-8"))
    classes = [node.name for node in tree.body if isinstance(node, ast.ClassDef)]
    assert classes == ["Execution", "AppExecute"]
    assert run_module.Run is run_module.AppExecute


def test_the_app_channel_is_not_the_runs() -> None:
    # Backlog 1042: the shared app communication -- the two ends of the channel --
    # is its own, and an application reaches it without going through the Run.
    from rey_lib.run import app_channel

    tree = ast.parse(Path(app_channel.__file__).read_text(encoding="utf-8"))
    classes = [node.name for node in tree.body if isinstance(node, ast.ClassDef)]
    assert classes == ["LaunchedApp", "AttachedApp"]
    for entry in ("launch", "launch_operation", "attach"):
        assert not hasattr(AppExecute, entry), f"AppExecute still offers {entry}"
    assert callable(app_channel.LaunchedApp.launch)
    assert callable(app_channel.LaunchedApp.launch_operation)
    assert callable(app_channel.AttachedApp.attach)


def test_a_run_started_through_the_alias_is_an_app_execute_with_the_hierarchy() -> None:
    control = RecordingControl()
    application = Run.start(control, subject_type="app", subject_id="workflow_app")
    wrapper = Run.start(control, subject_type="workflow", subject_id="wf", parent=application)
    step = Run.start(control, subject_type="step", subject_id="s1", parent=wrapper)

    assert all(isinstance(one, AppExecute) for one in (application, wrapper, step))
    assert wrapper.parent_run_id == application.run_id
    assert step.parent_run_id == wrapper.run_id
    assert len({application.run_id, wrapper.run_id, step.run_id}) == 3


# -- AppExecute is an Execution (#2616) ----------------------------------------


def test_app_execute_derives_from_execution_and_run_is_still_its_alias() -> None:
    assert AppExecute.__bases__ == (Execution,)
    assert issubclass(AppExecute, Execution)
    assert Run is AppExecute


def test_app_execute_declares_only_what_only_an_application_operation_has() -> None:
    assert sorted(node.name for node in _OWN_METHODS) == sorted([
        "__init__", "start", "execute", "_open_step", "skip", "not_released",
        "process_finished", "capture_process_output", "_relay_descriptor"])
    constants = [target.id for node in _APP_EXECUTE.body if isinstance(node, ast.AnnAssign)
                 for target in [node.target] if isinstance(target, ast.Name)]
    assert constants == ["TERMINATION_EXIT_CODES"]


def test_the_constructor_builds_the_execution_then_assigns_only_its_own_state() -> None:
    constructor = next(node for node in _OWN_METHODS if node.name == "__init__")
    assigned = sorted(
        target.attr for node in ast.walk(constructor)
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
        and target.value.id == "self")

    called = constructor.body[1].value

    assert [argument.arg for argument in constructor.args.args] == ["self"]
    assert constructor.args.vararg is None and constructor.args.kwarg is None
    assert ast.unparse(called.func) == "super().__init__" and called.args == []
    assert [(one.arg, ast.unparse(one.value)) for one in called.keywords] == [
        (name, name) for name, _annotation, _default in _CONSTRUCTOR]
    assert assigned == _OWN_STATE


def test_the_constructor_declares_the_explicit_typed_keyword_only_contract() -> None:
    constructor = next(node for node in _OWN_METHODS if node.name == "__init__")
    declared = [(argument.arg, ast.unparse(argument.annotation),
                 None if default is None else ast.unparse(default))
                for argument, default in zip(constructor.args.kwonlyargs,
                                             constructor.args.kw_defaults)]
    parameters = inspect.signature(AppExecute.__init__).parameters
    inherited = inspect.signature(Execution.__init__).parameters

    assert declared == _CONSTRUCTOR
    assert ast.unparse(constructor.returns) == "None"
    assert [name for name in parameters if name != "self"] == [name for name, *_ in _CONSTRUCTOR]
    assert all(parameter.kind is inspect.Parameter.KEYWORD_ONLY
               for name, parameter in parameters.items() if name != "self")
    assert [name for name, parameter in parameters.items()
            if parameter.default is inspect.Parameter.empty and name != "self"] == [
        "run_id", "control"]
    assert [(name, parameter.kind, parameter.default) for name, parameter in parameters.items()
            if name != "self"] == [
        (name, parameter.kind, parameter.default) for name, parameter in inherited.items()
        if name != "self"]


def test_the_class_has_no_nested_function_lambda_static_method_or_forwarding_method() -> None:
    nested = [node for method in _OWN_METHODS for node in ast.walk(method)
              if node is not method and isinstance(
                  node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))]
    decorated = {method.name: [ast.unparse(one) for one in method.decorator_list]
                 for method in _OWN_METHODS if method.decorator_list}

    assert nested == []
    assert decorated == {"start": ["classmethod"],
                         "capture_process_output": ["contextlib.contextmanager"]}
    assert not set(_INHERITED + ["open", "_tell"]) & {node.name for node in _OWN_METHODS}


def test_every_inherited_member_is_executions_own_and_nothing_is_redefined() -> None:
    for name in _INHERITED:
        assert name not in vars(AppExecute)
        assert getattr(AppExecute, name) is getattr(Execution, name)
    assert "open" not in vars(AppExecute)
    assert AppExecute.open.__func__ is Execution.open.__func__
    assert "_tell" not in dir(AppExecute)
    assert not hasattr(run_module, "_text")


def test_the_constructor_contract_is_executions_and_the_default_status_is_executions() -> None:
    control = RecordingControl()
    run = AppExecute(run_id="7", control=control, subject_type="step", settings={"k": 1})

    assert run.run_id == 7 and run.status == Execution.RUNNING
    assert run.settings == {"k": 1} and run.detail == "" and run.error is None
    assert (run.apply, run.data, run.metadata, run.log) == (False, {}, {}, None)
    with pytest.raises(TypeError):
        AppExecute(run_id=1, control=control, unknown=1)
    with pytest.raises(TypeError):
        AppExecute(control=control)
    with pytest.raises(TypeError):
        AppExecute(1, control)


def test_start_returns_an_app_execute_registered_with_the_parent_that_owns_it() -> None:
    control = RecordingControl()
    parent = AppExecute.start(control, subject_type="workflow", subject_id="w")
    child = AppExecute.start(control, subject_type="step", subject_id="s", parent=parent)

    assert type(child) is AppExecute and child.status == Execution.RUNNING
    assert child.parent_run_id == parent.run_id
    assert [one["run_id"] for one in parent.projection()["children"]] == [child.run_id]
    assert control.rows[1]["subject_name"] == "s"


def test_a_child_works_in_the_execution_inputs_of_its_parent() -> None:
    control = RecordingControl()
    parent = AppExecute.start(control, subject_type="workflow", subject_id="w")
    parent.apply, parent.data, parent.metadata, parent.log = True, {"a": 1}, {"b": 2}, object()
    child = AppExecute.start(control, subject_type="step", subject_id="s", parent=parent)

    assert child.apply is True
    assert child.data is parent.data and child.metadata is parent.metadata
    assert child.log is parent.log


def test_a_child_is_complete_when_its_parent_first_holds_it() -> None:
    control = RecordingControl()
    parent = AppExecute.start(control, subject_type="workflow", subject_id="w")
    parent.apply, parent.data, parent.metadata, parent.log = True, {"a": 1}, {"b": 2}, object()
    parent._children = _Publication(parent)

    child = AppExecute.start(control, subject_type="step", subject_id="s", parent=parent)

    assert parent._children.seen == [(True, True, True, True, True, False)]
    assert list(parent._children) == [child]


def test_a_child_constructed_with_a_parent_works_in_its_context_but_the_parent_does_not_hold_it(
) -> None:
    control = RecordingControl()
    parent = AppExecute(run_id=1, control=control)
    parent.apply, parent.data, parent.metadata, parent.log = True, {"a": 1}, {"b": 2}, object()

    child = AppExecute(run_id=2, control=control, parent=parent)

    assert child._parent is parent and child.apply is True
    assert child.data is parent.data and child.metadata is parent.metadata
    assert child.log is parent.log
    assert parent.projection()["children"] == []


def test_execution_inputs_are_given_to_a_run_that_has_no_parent_and_are_the_same_objects() -> None:
    data, metadata, log = {"a": 1}, {"b": 2}, object()
    run = AppExecute.start(RecordingControl(), subject_type="app", subject_id="a",
                           log=log, apply=True, data=data, metadata=metadata)

    assert run.apply is True and run.log is log
    assert run.data is data and run.metadata is metadata


def test_execution_inputs_given_with_a_parent_are_refused_and_nothing_is_recorded() -> None:
    control = RecordingControl()
    parent = AppExecute.start(control, subject_type="workflow", subject_id="w")
    recorded = len(control.rows)

    with pytest.raises(ValueError, match="cannot also be given"):
        AppExecute.start(control, subject_type="step", subject_id="s", parent=parent,
                         apply=True)
    assert len(control.rows) == recorded
    assert parent.projection()["children"] == []


def test_open_answers_an_app_execute_from_the_manifest_row_alone() -> None:
    row = {"run_manifest_id": 41, "subject_type": "app", "subject_id": "a",
           "subject_name": "A", "app_name": "x", "parent_run_manifest_id": 3,
           "settings": {"k": 1}, "status": "SUCCEEDED", "started_at": "s", "finished_at": None}
    run = AppExecute.open(_Manifest(row), 41)

    assert type(run) is AppExecute
    assert (run.run_id, run.status, run.parent_run_id, run.finished_at) == (41, "SUCCEEDED", 3, "")
    assert AppExecute.open(_Manifest(None), 41) is None


def test_repr_names_the_class_and_observation_is_executions_observe_and_unobserve() -> None:
    run = AppExecute(run_id=5, control=RecordingControl(), subject_type="app", subject_id="a")
    told: list[Any] = []
    observer = told.append

    assert repr(run) == "AppExecute(run_id=5, subject=app:a, status=RUNNING)"
    assert run.observe(observer) is None
    run.write("one")
    run.unobserve(observer)
    run.write("two")
    assert told == [run]


def test_the_projection_takes_a_cursor_only_and_rollback_is_asked_of_the_run() -> None:
    run = AppExecute(run_id=5, control=RecordingControl())

    assert "rollback_available" not in run.projection()
    with pytest.raises(TypeError):
        run.projection(include_rollback=True)


def test_anyio_is_reached_only_through_the_rey_wrapper() -> None:
    # The Rey async wrapper, rey_lib/run/async_runtime.py, is the only module that
    # imports AnyIO.
    root = Path(rey_lib.__file__).parent
    direct = []
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = (
                [alias.name for alias in node.names] if isinstance(node, ast.Import)
                else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            )
            if any(name == "anyio" or name.startswith("anyio.") for name in names):
                direct.append(str(path.relative_to(root)))
    assert sorted(set(direct)) == ["run/async_runtime.py"]
