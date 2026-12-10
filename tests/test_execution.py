"""Execution: the contract of one execution, independent of any other class (#2615).

An execution has an identity, a lifecycle, an outcome, an output of its own, a place
in a tree of executions, observers and a settlement. These tests use only
``Execution``, a trivial subclass for the factory, and control doubles, so they hold
whatever else is, or is not yet, derived from it.
"""

from __future__ import annotations

import ast
import inspect
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Sequence

import pytest

from rey_lib.errors.error_utils import AppError
from rey_lib.run import Execution as ExportedExecution
from rey_lib.run import run as run_module
from rey_lib.run.run import Execution


class _Control:
    """Records what an execution records, and answers what an execution reads."""

    def __init__(self, first_id: int = 100) -> None:
        self._next = first_id
        self.rows: list[dict[str, Any]] = []
        self.finished: dict[int, tuple[str, Optional[str], bool]] = {}
        self.manifest: dict[int, dict[str, Any]] = {}
        self.history: dict[int, bool] = {}

    def create_run_manifest(self, **row: Any) -> int:
        run_id = self._next
        self._next += 1
        self.rows.append({"run_id": run_id, **row})
        return run_id

    def finish_run_manifest(self, run_id: int, status: str,
                            finished_at: Optional[str] = None,
                            required: bool = False) -> None:
        self.finished[int(run_id)] = (status, finished_at, required)

    def get_run_manifest(self, run_id: int) -> Optional[dict[str, Any]]:
        return self.manifest.get(int(run_id))

    def request_file_rollback(self, *, run_id: int) -> bool:
        return self.history.get(int(run_id), False)


class _Unrecordable(_Control):
    """A control whose database cannot record a starting execution."""

    def create_run_manifest(self, **row: Any) -> int:
        raise RuntimeError("the manifest could not be written")


class _Unsettleable(_Control):
    """A control whose database cannot record a terminal status."""

    def finish_run_manifest(self, run_id: int, status: str,
                            finished_at: Optional[str] = None,
                            required: bool = False) -> None:
        raise RuntimeError("the manifest could not be settled")


class _CountingControl(_Control):
    """A control that remembers every manifest read and file-history read it was asked for."""

    def __init__(self) -> None:
        super().__init__()
        self.reads: list[int] = []
        self.manifest_reads: list[int] = []

    def get_run_manifest(self, run_id: int) -> Optional[dict[str, Any]]:
        self.manifest_reads.append(int(run_id))
        return super().get_run_manifest(run_id)

    def request_file_rollback(self, *, run_id: int) -> bool:
        self.reads.append(run_id)
        return super().request_file_rollback(run_id=run_id)


class _Stamp:
    """A timestamp value whose ``isoformat`` is present but not callable."""

    isoformat = None

    def __str__(self) -> str:
        return "stamp as text"


class _Writer(threading.Thread):
    """A thread that writes to an execution, one character at a time."""

    def __init__(self, execution: Execution) -> None:
        super().__init__()
        self.execution = execution

    def run(self) -> None:
        for _ in range(200):
            self.execution.write("x")


class _Recorder:
    """An observer that remembers what it was told, as (run id, status) pairs."""

    def __init__(self, label: str = "", order: Optional[list[str]] = None) -> None:
        self.label = label
        self.order = order
        self.told: list[tuple[int, str]] = []

    def __call__(self, changed: Execution) -> None:
        self.told.append((changed.run_id, changed.status))
        if self.order is not None:
            self.order.append(self.label)


class _Reader:
    """An observer that reads the projection of what changed, as a display does."""

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    def __call__(self, changed: Execution) -> None:
        self.seen.append(changed.projection())


class _Breaking:
    """An observer that always fails."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, changed: Execution) -> None:
        self.calls += 1
        raise RuntimeError("observer broke")


class _Detaching:
    """An observer that detaches itself from the execution that tells it."""

    def __init__(self, execution: Execution) -> None:
        self.execution = execution
        self.calls = 0

    def __call__(self, changed: Execution) -> None:
        self.calls += 1
        self.execution.unobserve(self)


class _Reports:
    """Stands in for ``AppError.report`` and remembers what was reported."""

    def __init__(self) -> None:
        self.labels: list[str] = []

    def __call__(self, label: str, *, source: str) -> None:
        self.labels.append(label)


class _Derived(Execution):
    """A class that inherits the base without adding anything."""


class _Completing(Execution):
    """A class that finishes its own construction after the base has constructed."""

    def __init__(self, **facts: Any) -> None:
        super().__init__(**facts)
        self.completed = True


class _Launching(Execution):
    """A class with construction inputs of its own, declared as typed keywords."""

    def __init__(self, *, command: Sequence[str], cwd: Optional[str] = None,
                 **facts: Any) -> None:
        self.recorded_at_construction = len(facts["control"].rows)
        super().__init__(**facts)
        self.command = list(command)
        self.cwd = cwd


class _Registrations(list):
    """A parent's collection of children that records whether each child was complete."""

    def __init__(self) -> None:
        super().__init__()
        self.complete: list[bool] = []

    def append(self, child: Any) -> None:
        self.complete.append(getattr(child, "completed", False))
        super().append(child)


def _started(control: Optional[_Control] = None,
             parent: Optional[Execution] = None, **facts: Any) -> Execution:
    return Execution.start(control or _Control(), subject_type="app",
                           subject_id="sample", parent=parent, **facts)


def _class_node() -> ast.ClassDef:
    tree = ast.parse(Path(run_module.__file__).read_text(encoding="utf-8"))
    return next(node for node in tree.body
                if isinstance(node, ast.ClassDef) and node.name == "Execution")


# -- structure ----------------------------------------------------------------


def test_the_execution_has_exactly_the_members_of_the_contract() -> None:
    methods = [node.name for node in _class_node().body if isinstance(node, ast.FunctionDef)]

    assert sorted(methods) == sorted([
        "__init__", "__repr__", "start", "open", "finish", "write", "observe",
        "unobserve", "notify", "state", "rollback_available", "projection"])


def test_only_the_two_factories_are_decorated_and_both_are_class_methods() -> None:
    decorated = {node.name: [ast.unparse(one) for one in node.decorator_list]
                 for node in _class_node().body
                 if isinstance(node, ast.FunctionDef) and node.decorator_list}

    assert decorated == {"start": ["classmethod"], "open": ["classmethod"]}


def test_the_execution_defines_no_nested_function_no_lambda_and_no_private_method() -> None:
    node = _class_node()
    inner: list[ast.AST] = []
    for method in (one for one in node.body if isinstance(one, ast.FunctionDef)):
        inner.extend(one for one in ast.walk(method)
                     if one is not method and isinstance(
                         one, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)))
    private = [one.name for one in node.body if isinstance(one, ast.FunctionDef)
               and one.name.startswith("_") and not one.name.startswith("__")]

    assert inner == []
    assert private == []


def test_the_execution_uses_no_module_function_and_no_module_status_name() -> None:
    names = {one.id for one in ast.walk(_class_node())
             if isinstance(one, ast.Name) and isinstance(one.ctx, ast.Load)}

    assert "_text" not in names
    assert not names & {"SUCCEEDED", "FAILED", "ABORTED", "SKIPPED", "NOT_RUN"}


def test_the_base_does_not_own_what_belongs_to_a_process_or_a_step() -> None:
    for name in ("process_finished", "TERMINATION_EXIT_CODES", "capture_process_output",
                 "execute", "skip", "apply", "log"):
        assert not hasattr(Execution, name)


def test_the_execution_is_exported_from_the_run_package_and_the_module() -> None:
    assert ExportedExecution is Execution
    assert "Execution" in run_module.__all__


# -- the statuses the execution owns --------------------------------------------


def test_the_execution_owns_the_status_constants() -> None:
    assert (Execution.RUNNING, Execution.SUCCEEDED, Execution.FAILED, Execution.ABORTED) == (
        "RUNNING", "SUCCEEDED", "FAILED", "ABORTED")


def test_the_module_names_are_the_execution_constants_not_second_definitions() -> None:
    tree = ast.parse(Path(run_module.__file__).read_text(encoding="utf-8"))
    bound = {target.id: ast.unparse(node.value) for node in tree.body
             if isinstance(node, ast.Assign) for target in node.targets
             if isinstance(target, ast.Name) and target.id in ("SUCCEEDED", "FAILED", "ABORTED")}

    assert bound == {"SUCCEEDED": "Execution.SUCCEEDED", "FAILED": "Execution.FAILED",
                     "ABORTED": "Execution.ABORTED"}
    assert run_module.SUCCEEDED is Execution.SUCCEEDED
    assert run_module.FAILED is Execution.FAILED
    assert run_module.ABORTED is Execution.ABORTED


def test_the_literal_of_each_owned_status_is_defined_once_in_the_module() -> None:
    owned = ("SUCCEEDED", "FAILED", "ABORTED", "RUNNING")
    tree = ast.parse(Path(run_module.__file__).read_text(encoding="utf-8"))
    assigned = [one.value.value for one in ast.walk(tree)
                if isinstance(one, (ast.Assign, ast.AnnAssign))
                and isinstance(one.value, ast.Constant) and one.value.value in owned]
    defaulted = [(scope.name, function.name, default.value)
                 for scope in tree.body if isinstance(scope, ast.ClassDef)
                 for function in ast.walk(scope) if isinstance(function, ast.FunctionDef)
                 for default in (*function.args.defaults, *function.args.kw_defaults)
                 if isinstance(default, ast.Constant) and default.value in owned]
    defaulted += [("", function.name, default.value)
                  for function in tree.body if isinstance(function, ast.FunctionDef)
                  for default in (*function.args.defaults, *function.args.kw_defaults)
                  if isinstance(default, ast.Constant) and default.value in owned]

    assert sorted(assigned) == ["ABORTED", "FAILED", "RUNNING", "SUCCEEDED"]
    # No class of the module repeats a status literal as a default: AppExecute
    # inherits Execution's construction, and with it the RUNNING default (#2616).
    assert defaulted == []


# -- construction and identity ------------------------------------------------


def test_an_execution_is_constructed_by_keyword_with_the_defaults_of_a_running_one() -> None:
    execution = Execution(run_id=7, control=_Control())

    assert execution.run_id == 7
    assert (execution.subject_type, execution.subject_id, execution.subject_name) == ("", "", "")
    assert execution.app_name == ""
    assert execution.parent_run_id is None
    assert execution.settings == {}
    assert execution.status == "RUNNING"
    assert (execution.started_at, execution.finished_at) == ("", "")
    assert (execution.detail, execution.error, execution.artifacts) == ("", None, [])
    assert execution._parent is None


def test_the_identity_is_an_integer_and_is_given_by_keyword_only() -> None:
    assert Execution(run_id="12", control=_Control()).run_id == 12
    with pytest.raises(TypeError):
        Execution(12, _Control())  # type: ignore[misc]


def test_the_launch_request_is_the_executions_own_copy() -> None:
    request = {"mode": "apply"}
    execution = Execution(run_id=1, control=_Control(), settings=request)

    request["mode"] = "changed"

    assert execution.settings == {"mode": "apply"}


def test_the_backing_attributes_are_the_ones_a_derived_class_will_not_have_to_repeat() -> None:
    control = _Control()
    execution = Execution(run_id=1, control=control)

    assert execution._control is control
    assert execution._stdout == []
    assert isinstance(execution._stdout_guard, type(threading.Lock()))
    assert execution._children == []
    assert execution._parent is None
    assert execution._observers == []


def test_an_execution_identifies_itself_by_its_class_id_subject_and_status() -> None:
    assert repr(_started(_Control(first_id=3))) == (
        "Execution(run_id=3, subject=app:sample, status=RUNNING)")
    assert repr(_Derived.start(_Control(first_id=4), subject_type="app", subject_id="x")) == (
        "_Derived(run_id=4, subject=app:x, status=RUNNING)")


# -- creation and reconstruction ------------------------------------------------


def test_starting_records_the_execution_and_carries_the_identity_it_was_given() -> None:
    control = _Control(first_id=41)

    execution = Execution.start(control, subject_type="workflow", subject_id="wf-1",
                                subject_name="Nightly", app_name="workflow_app",
                                settings={"a": 1})

    assert execution.run_id == 41
    assert control.rows == [{
        "run_id": 41, "subject_type": "workflow", "subject_id": "wf-1",
        "subject_name": "Nightly", "app_name": "workflow_app", "parent_run_id": None,
        "settings": {"a": 1}, "required": True}]
    assert (execution.subject_type, execution.subject_id) == ("workflow", "wf-1")
    assert execution.subject_name == "Nightly"
    assert execution.app_name == "workflow_app"
    assert execution.status == "RUNNING"
    assert execution.settings == {"a": 1}


def test_a_subject_without_a_name_is_named_by_its_identifier() -> None:
    control = _Control()

    execution = _started(control)

    assert execution.subject_name == "sample"
    assert control.rows[0]["subject_name"] == "sample"


def test_an_execution_that_cannot_be_recorded_does_not_start() -> None:
    with pytest.raises(RuntimeError):
        _started(_Unrecordable())


def test_a_class_that_inherits_the_base_is_started_and_opened_as_itself() -> None:
    control = _Control()
    started = _Derived.start(control, subject_type="app", subject_id="x")
    control.manifest[started.run_id] = {"run_manifest_id": started.run_id, "status": "FAILED"}

    assert type(started) is _Derived
    assert type(_Derived.open(control, started.run_id)) is _Derived


def test_open_reconstructs_what_the_manifest_holds_and_nothing_else() -> None:
    control = _Control()
    control.manifest[9] = {
        "run_manifest_id": 9, "subject_type": "app", "subject_id": "sample",
        "subject_name": "Sample", "app_name": "workflow_app",
        "parent_run_manifest_id": 3, "settings": {"k": "v"}, "status": "SUCCEEDED",
        "started_at": "2026-12-01T10:00:00", "finished_at": "2026-12-01T10:05:00"}

    opened = Execution.open(control, 9)

    assert opened is not None
    assert (opened.run_id, opened.subject_type, opened.subject_id) == (9, "app", "sample")
    assert (opened.subject_name, opened.app_name) == ("Sample", "workflow_app")
    assert opened.parent_run_id == 3
    assert opened.settings == {"k": "v"}
    assert opened.status == "SUCCEEDED"
    assert opened.started_at == "2026-12-01T10:00:00"
    assert opened.finished_at == "2026-12-01T10:05:00"
    assert opened.projection()["stdout"] == ""
    assert opened.projection()["children"] == []


def test_open_answers_none_for_an_execution_that_was_never_recorded() -> None:
    assert Execution.open(_Control(), 404) is None


def test_open_renders_a_timestamp_as_text_and_an_absent_one_as_empty() -> None:
    control = _Control()
    control.manifest[5] = {"run_manifest_id": 5, "status": "FAILED",
                           "started_at": datetime(2026, 12, 1, 10, 0, 0), "finished_at": None}
    control.manifest[6] = {"run_manifest_id": 6, "status": "FAILED"}

    opened = Execution.open(control, 5)
    bare = Execution.open(control, 6)

    assert opened is not None and bare is not None
    assert opened.started_at == "2026-12-01T10:00:00"
    assert opened.finished_at == ""
    assert (bare.started_at, bare.finished_at) == ("", "")


def test_open_renders_any_other_timestamp_value_as_its_text() -> None:
    control = _Control()
    control.manifest[7] = {"run_manifest_id": 7, "status": "FAILED",
                           "started_at": _Stamp(), "finished_at": 12345}

    opened = Execution.open(control, 7)

    assert opened is not None
    assert opened.started_at == "stamp as text"
    assert opened.finished_at == "12345"


# -- lifecycle and outcome ----------------------------------------------------


def test_the_state_is_the_durable_facts_in_the_shape_a_reader_polls_for() -> None:
    execution = _started(_Control(first_id=8), subject_name="Sample", app_name="workflow_app",
                         settings={"k": 1})

    assert execution.state() == {
        "run_id": 8, "found": True, "live": False, "status": "RUNNING",
        "subject_type": "app", "subject_id": "sample", "subject_name": "Sample",
        "app_name": "workflow_app", "parent_run_id": None, "settings": {"k": 1},
        "started_at": "", "finished_at": ""}


def test_the_state_hands_out_a_copy_of_the_settings() -> None:
    execution = _started(settings={"k": 1})

    execution.state()["settings"]["k"] = 2

    assert execution.settings == {"k": 1}


def test_the_outcome_is_the_executions_detail_error_and_artifacts() -> None:
    execution = _started()
    execution.detail = "two files"
    execution.error = "one failed"
    execution.artifacts = ["a.csv"]

    projection = execution.projection()

    assert projection["detail"] == "two files"
    assert projection["error"] == "one failed"
    assert projection["artifacts"] == ["a.csv"]


def test_the_projection_hands_out_a_copy_of_the_artifacts() -> None:
    execution = _started()
    execution.artifacts = ["a.csv"]

    execution.projection()["artifacts"].append("b.csv")

    assert execution.artifacts == ["a.csv"]


# -- settlement ---------------------------------------------------------------


def test_settling_records_the_status_then_the_execution_holds_it() -> None:
    control = _Control()
    execution = _started(control)

    execution.finish("SUCCEEDED")

    assert control.finished[execution.run_id] == ("SUCCEEDED", None, True)
    assert execution.status == "SUCCEEDED"
    assert execution.finished_at == ""
    assert execution.state()["status"] == "SUCCEEDED"


def test_a_given_finish_time_is_recorded_and_held() -> None:
    control = _Control()
    execution = _started(control)

    execution.finish("FAILED", "2026-12-01T10:05:00")

    assert control.finished[execution.run_id] == ("FAILED", "2026-12-01T10:05:00", True)
    assert execution.finished_at == "2026-12-01T10:05:00"


def test_an_execution_that_cannot_be_settled_keeps_its_status_and_tells_no_one() -> None:
    execution = _started(_Unsettleable())
    observer = _Recorder()
    execution.observe(observer)

    with pytest.raises(RuntimeError):
        execution.finish("SUCCEEDED")

    assert execution.status == "RUNNING"
    assert observer.told == []


def test_the_settlement_is_recorded_before_the_observers_are_told() -> None:
    control = _Control()
    execution = _started(control)
    reader = _Reader()
    execution.observe(reader)

    execution.finish("SUCCEEDED")

    assert control.finished[execution.run_id][0] == "SUCCEEDED"
    assert [seen["status"] for seen in reader.seen] == ["SUCCEEDED"]


def test_a_settlement_does_not_refuse_a_second_one() -> None:
    control = _Control()
    execution = _started(control)

    execution.finish("FAILED")
    execution.finish("SUCCEEDED")

    assert execution.status == "SUCCEEDED"
    assert control.finished[execution.run_id][0] == "SUCCEEDED"


@pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED", "ABORTED"])
def test_a_settled_execution_with_file_changes_offers_rollback(status: str) -> None:
    control = _Control()
    execution = _started(control)
    control.manifest[execution.run_id] = {"status": status}
    control.history[execution.run_id] = True

    assert execution.rollback_available() is True


@pytest.mark.parametrize("status", ["RUNNING", "SKIPPED", "NOT RUN"])
def test_an_execution_that_is_not_settled_by_a_rollbackable_status_offers_none(
        status: str) -> None:
    control = _Control()
    execution = _started(control)
    control.manifest[execution.run_id] = {"status": status}
    control.history[execution.run_id] = True

    assert execution.rollback_available() is False


def test_a_settled_execution_with_no_file_changes_offers_no_rollback() -> None:
    control = _Control()
    execution = _started(control)
    control.manifest[execution.run_id] = {"status": "SUCCEEDED"}

    assert execution.rollback_available() is False


def test_an_execution_the_manifest_no_longer_holds_offers_no_rollback() -> None:
    assert _started(_Control()).rollback_available() is False


def test_rollback_eligibility_is_read_from_the_manifest_not_from_the_held_status() -> None:
    control = _Control()
    execution = _started(control)
    execution.status = "SUCCEEDED"
    control.manifest[execution.run_id] = {"status": "RUNNING"}
    control.history[execution.run_id] = True

    assert execution.rollback_available() is False


# -- output -------------------------------------------------------------------


def test_written_output_is_held_in_order_and_the_cursor_is_its_end() -> None:
    execution = _started()
    execution.write("first\n")
    execution.write("second\n")

    projection = execution.projection()

    assert projection["stdout"] == "first\nsecond\n"
    assert projection["stdout_cursor"] == len("first\nsecond\n")


def test_a_cursor_returns_only_the_output_written_after_it() -> None:
    execution = _started()
    execution.write("first\n")
    first = execution.projection()
    execution.write("second\n")

    after = execution.projection(first["stdout_cursor"])

    assert after["stdout"] == "second\n"
    assert after["stdout_cursor"] == len("first\nsecond\n")
    assert execution.projection(after["stdout_cursor"])["stdout"] == ""


def test_empty_output_changes_nothing_and_tells_no_one() -> None:
    execution = _started()
    observer = _Recorder()
    execution.observe(observer)

    execution.write("")

    assert execution.projection()["stdout_cursor"] == 0
    assert observer.told == []


def test_output_is_held_as_text() -> None:
    execution = _started()

    execution.write(12)  # type: ignore[arg-type]

    assert execution.projection()["stdout"] == "12"


@pytest.mark.parametrize("cursor", [-1, 1])
def test_a_cursor_the_execution_never_handed_out_is_refused(cursor: int) -> None:
    with pytest.raises(AppError):
        _started().projection(cursor)


def test_a_cursor_at_the_end_of_the_output_is_one_it_handed_out() -> None:
    execution = _started()
    execution.write("abc")

    assert execution.projection(3)["stdout"] == ""


def test_output_after_settlement_is_still_held() -> None:
    execution = _started()
    execution.finish("SUCCEEDED")

    execution.write("late\n")

    assert execution.projection()["stdout"] == "late\n"


def test_an_execution_answered_by_open_accepts_no_cursor_beyond_its_empty_output() -> None:
    control = _Control()
    control.manifest[2] = {"run_manifest_id": 2, "status": "SUCCEEDED"}
    opened = Execution.open(control, 2)
    assert opened is not None

    with pytest.raises(AppError):
        opened.projection(1)


def test_writers_on_different_threads_lose_no_output() -> None:
    execution = _started()
    writers = [_Writer(execution) for _ in range(8)]

    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()

    assert execution.projection()["stdout_cursor"] == 8 * 200


# -- projection ---------------------------------------------------------------


def test_the_projection_is_the_state_the_outcome_the_output_and_the_children_only() -> None:
    execution = _started()

    assert set(execution.projection()) == {
        *execution.state(), "detail", "error", "artifacts", "stdout", "stdout_cursor",
        "children"}


def test_the_projection_takes_a_cursor_and_nothing_else() -> None:
    with pytest.raises(TypeError):
        _started().projection(None, include_rollback=True)  # type: ignore[call-arg]


def test_the_projection_never_reads_the_manifest_or_the_file_history() -> None:
    control = _CountingControl()
    parent = _started(control)
    _started(control, parent=parent)
    control.manifest[parent.run_id] = {"status": "SUCCEEDED"}
    control.history[parent.run_id] = True

    parent.projection()
    parent.projection(0)
    parent.state()

    assert control.manifest_reads == []
    assert control.reads == []


# -- relationships ------------------------------------------------------------


def test_a_child_records_the_identity_of_the_execution_that_owns_it() -> None:
    control = _Control()
    parent = _started(control)

    child = _started(control, parent=parent)

    assert child.parent_run_id == parent.run_id
    assert control.rows[1]["parent_run_id"] == parent.run_id
    assert child.projection()["parent_run_id"] == parent.run_id
    assert child._parent is parent


def test_the_owning_execution_wins_over_a_parent_identity_given_beside_it() -> None:
    control = _Control()
    parent = _started(control)

    child = _started(control, parent=parent, parent_run_id=999)

    assert child.parent_run_id == parent.run_id


def test_a_parent_projects_each_child_it_owns_in_the_order_they_started() -> None:
    control = _Control()
    parent = _started(control)
    first = _started(control, parent=parent)
    second = _started(control, parent=parent)
    first.write("one\n")
    second.write("two\n")

    children = parent.projection()["children"]

    assert [child["run_id"] for child in children] == [first.run_id, second.run_id]
    assert [child["stdout"] for child in children] == ["one\n", "two\n"]


def test_a_child_projects_its_own_children_beneath_it() -> None:
    control = _Control()
    root = _started(control)
    middle = _started(control, parent=root)
    leaf = _started(control, parent=middle)

    middle_view = root.projection()["children"][0]

    assert middle_view["run_id"] == middle.run_id
    assert [grandchild["run_id"] for grandchild in middle_view["children"]] == [leaf.run_id]


def test_each_execution_owns_its_output_and_a_childs_is_never_its_parents() -> None:
    control = _Control()
    parent = _started(control)
    child = _started(control, parent=parent)
    parent.write("parent narration\n")
    child.write("child output\n")

    assert parent.projection()["stdout"] == "parent narration\n"
    assert child.projection()["stdout"] == "child output\n"


def test_an_execution_without_children_projects_none() -> None:
    assert _started().projection()["children"] == []


def test_an_execution_that_is_not_owned_has_no_parent() -> None:
    execution = _started()

    assert execution.parent_run_id is None
    assert execution.projection()["parent_run_id"] is None


def test_an_execution_constructed_with_its_owner_holds_it_and_the_owner_does_not_hold_it_yet(
) -> None:
    owner = Execution(run_id=1, control=_Control())

    owned = Execution(run_id=2, control=_Control(), parent=owner)

    assert owned._parent is owner
    assert owner._children == []
    assert owner.projection()["children"] == []


def test_a_child_is_registered_only_after_its_class_has_finished_constructing_it() -> None:
    control = _Control()
    parent = _started(control)
    parent._children = _Registrations()

    first = _Completing.start(control, subject_type="app", subject_id="a", parent=parent)
    second = _Completing.start(control, subject_type="app", subject_id="b", parent=parent)

    assert parent._children.complete == [True, True]
    assert list(parent._children) == [first, second]
    assert first._parent is parent and second._parent is parent


def test_a_child_that_cannot_be_recorded_is_not_registered_with_its_parent() -> None:
    parent = _started(_Control())

    with pytest.raises(RuntimeError):
        Execution.start(_Unrecordable(), subject_type="app", subject_id="x", parent=parent)

    assert parent.projection()["children"] == []


def test_the_construction_inputs_of_a_class_are_the_keywords_start_forwards_to_it() -> None:
    parameter = inspect.signature(Execution.start).parameters["construction"]

    assert parameter.kind is inspect.Parameter.VAR_KEYWORD
    assert list(inspect.signature(Execution.start).parameters)[-1] == "construction"


def test_a_class_is_given_its_own_construction_inputs_with_the_identity_it_was_recorded_as(
) -> None:
    control = _Control(first_id=7)

    launched = _Launching.start(control, subject_type="app", subject_id="child",
                                command=["python", "main.py"], cwd="/work")

    assert type(launched) is _Launching
    assert (launched.command, launched.cwd) == (["python", "main.py"], "/work")
    assert launched.run_id == 7
    assert [row["run_id"] for row in control.rows] == [7]


def test_the_execution_is_recorded_before_its_class_constructs_it() -> None:
    control = _Control()

    launched = _Launching.start(control, subject_type="app", subject_id="child", command=["x"])

    assert launched.recorded_at_construction == 1


def test_a_class_with_construction_inputs_is_a_child_like_any_other() -> None:
    control = _Control()
    parent = _started(control)

    child = _Launching.start(control, subject_type="app", subject_id="child",
                             parent=parent, command=["x"])

    assert child.parent_run_id == parent.run_id
    assert child._parent is parent
    assert parent._children == [child]


def test_a_class_that_declares_no_construction_input_refuses_one() -> None:
    with pytest.raises(TypeError):
        _Derived.start(_Control(), subject_type="app", subject_id="x", command=["x"])


def test_a_class_started_without_construction_inputs_is_given_none() -> None:
    control = _Control()

    started = _Completing.start(control, subject_type="app", subject_id="x")

    assert started.completed is True
    assert control.rows[0]["subject_id"] == "x"


# -- observation --------------------------------------------------------------


def test_observing_returns_nothing() -> None:
    assert _started().observe(_Recorder()) is None


def test_observers_are_told_of_writes_to_the_execution_and_to_the_ones_it_owns() -> None:
    control = _Control()
    parent = _started(control)
    child = _started(control, parent=parent)
    observer = _Recorder()
    parent.observe(observer)

    parent.write("narration\n")
    child.write("child output\n")

    assert [run_id for run_id, _status in observer.told] == [parent.run_id, child.run_id]


def test_a_childs_observers_are_not_told_of_its_parent() -> None:
    control = _Control()
    parent = _started(control)
    child = _started(control, parent=parent)
    observer = _Recorder()
    child.observe(observer)

    parent.write("narration\n")

    assert observer.told == []


def test_the_observers_of_the_whole_chain_are_told_in_the_order_from_the_child_up() -> None:
    control = _Control()
    root = _started(control)
    leaf = _started(control, parent=_started(control, parent=root))
    order: list[str] = []
    root.observe(_Recorder("root", order))
    leaf.observe(_Recorder("leaf", order))

    leaf.write("x")

    assert order == ["leaf", "root"]


def test_observers_are_told_of_the_settlement_and_read_the_outcome() -> None:
    execution = _started()
    reader = _Reader()
    execution.observe(reader)

    execution.finish("SUCCEEDED")

    assert [seen["status"] for seen in reader.seen] == ["SUCCEEDED"]


def test_a_childs_settlement_tells_the_observers_of_the_execution_that_owns_it() -> None:
    control = _Control()
    parent = _started(control)
    child = _started(control, parent=parent)
    observer = _Recorder()
    parent.observe(observer)

    child.finish("FAILED")

    assert observer.told == [(child.run_id, "FAILED")]


def test_notifying_tells_the_observers_then_the_owner_of_the_execution_that_changed() -> None:
    control = _Control()
    parent = _started(control)
    child = _started(control, parent=parent)
    order: list[str] = []
    parent.observe(_Recorder("parent", order))
    child.observe(_Recorder("child", order))

    child.notify(parent)

    assert order == ["child", "parent"]


def test_unobserving_stops_the_observer_being_told_and_doing_it_twice_is_harmless() -> None:
    execution = _started()
    observer = _Recorder()
    execution.observe(observer)
    execution.write("one")

    assert execution.unobserve(observer) is None
    execution.unobserve(observer)
    execution.write("two")

    assert len(observer.told) == 1


def test_an_observer_that_was_never_observing_is_unobserved_without_effect() -> None:
    execution = _started()
    observing = _Recorder()
    execution.observe(observing)

    execution.unobserve(_Recorder())
    execution.write("x")

    assert len(observing.told) == 1


def test_the_same_observer_observing_twice_is_told_twice_and_unobserved_once_per_call() -> None:
    execution = _started()
    observer = _Recorder()
    execution.observe(observer)
    execution.observe(observer)
    execution.write("x")
    execution.unobserve(observer)
    execution.write("y")

    assert len(observer.told) == 3


def test_an_observer_may_unobserve_itself_while_it_is_being_told() -> None:
    execution = _started()
    detaching = _Detaching(execution)
    other = _Recorder()
    execution.observe(detaching)
    execution.observe(other)

    execution.write("one")
    execution.write("two")

    assert detaching.calls == 1
    assert len(other.told) == 2


def test_an_observer_that_raises_is_detached_reported_once_and_the_others_go_on(
        monkeypatch: pytest.MonkeyPatch) -> None:
    reports = _Reports()
    monkeypatch.setattr(AppError, "report", reports)
    execution = _started()
    broken = _Breaking()
    other = _Recorder()
    execution.observe(broken)
    execution.observe(other)

    execution.write("first\n")
    execution.write("second\n")

    assert broken.calls == 1
    assert len(reports.labels) == 1
    assert len(other.told) == 2
    assert execution.projection()["stdout"] == "first\nsecond\n"


def test_an_observer_that_raises_at_settlement_is_detached_and_the_status_stands() -> None:
    execution = _started()
    broken = _Breaking()
    other = _Recorder()
    execution.observe(broken)
    execution.observe(other)

    execution.finish("SKIPPED")
    execution.write("after\n")

    assert execution.status == "SKIPPED"
    assert broken.calls == 1
    assert [status for _run_id, status in other.told] == ["SKIPPED", "SKIPPED"]


def test_an_observer_that_raises_in_a_child_does_not_stop_the_execution_that_owns_it() -> None:
    control = _Control()
    parent = _started(control)
    child = _started(control, parent=parent)
    observer = _Recorder()
    child.observe(_Breaking())
    parent.observe(observer)

    child.write("x")

    assert observer.told == [(child.run_id, "RUNNING")]
