"""An application's AI (#1301): its tasks resolved at load, and one call on ai_app.

The transports are the real AppTransports and AppTransport; only the process they
launch is substituted (#2364): an in-process ai_app speaking ai_app's message
contracts stands where ``LaunchedApp.launch_operation``'s process stands, so these
tests launch nothing. They prove the object reads the two governed declarations once,
calls ai_app in the AI's own sequence over its own transports, and relays exactly what
ai_app says about the task, reading none of it.
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Any, Iterator

import pytest

from rey_lib.ai.application import (
    AIAcceptance, ApplicationAI, resolved_destination, subject_task_input,
)
from rey_lib.ai.errors import AIConfigurationError, AIRequestError, AIUnavailableError
from rey_lib.errors.error_utils import ConfigError
from rey_lib.run.app_channel import LaunchedApp
from rey_lib.run.app_transports import AppTransports


class _Control:
    """A stand-in Control: the application's declaration, the installation's tasks and
    their instructions (whose contracts declare what each task produces, #1931)."""

    def __init__(self, declared: dict[str, Any] | None,
                 installation_tasks: list[dict[str, Any]],
                 instructions: list[dict[str, Any]] | None = None) -> None:
        self.declared = declared
        self.installation_tasks = installation_tasks
        self.instructions = list(instructions or [])
        self.asked: list[tuple[str, Any]] = []

    def ai_instructions(self) -> list[dict[str, Any]]:
        return list(self.instructions)

    def get_application_installations(self, installation_id: int,
                                      application: str) -> list[dict[str, Any]]:
        self.asked.append(("declaration", (installation_id, application)))
        return [{"application": application, "application_id": 7, "ai": self.declared}]

    def ai_configuration(self, installation: str) -> list[dict[str, Any]]:
        self.asked.append(("configuration", installation))
        return list(self.installation_tasks)


def _installation(*keys: str, disabled: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    return [{"task_key": key, "is_enabled": key not in disabled} for key in keys]


def _declaration(*keys: str, is_enabled: bool = True,
                 disabled: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"is_enabled": is_enabled,
            "tasks": [{"task_key": key, "is_enabled": key not in disabled} for key in keys]}


class TestTheTasksAreResolvedAtLoad:
    def test_what_each_task_produces_is_read_from_its_contract_at_load(self) -> None:
        """#1931: the artifact type the task's contract declares; none for other kinds."""
        tasks = [{"task_key": "generate_sql", "is_enabled": True, "instruction_key": "gen"},
                 {"task_key": "review_load", "is_enabled": True, "instruction_key": "rev"}]
        control = _Control(_declaration("generate_sql", "review_load"), tasks, instructions=[
            {"instruction_key": "gen", "kind": "contract",
             "body": "contract:\n  artifact_type: sql\n"},
            {"instruction_key": "rev", "kind": "raw", "body": "Review the load."}])

        ai = ApplicationAI.at_load(control, "local", 3, "data_engine")

        assert (ai.produces("generate_sql"), ai.produces("review_load")) == (("sql",), ())

    def test_a_task_is_available_when_declared_and_enabled_in_the_installation(self) -> None:
        control = _Control(_declaration("comment_code", "generate_sql", "create_select"),
                           _installation("comment_code", "generate_sql", "autocomplete"))

        ai = ApplicationAI.at_load(control, "local", 3, "rey_db_admin")

        assert ai.task_keys() == ("comment_code", "generate_sql")
        assert control.asked == [("declaration", (3, "rey_db_admin")), ("configuration", "local")]

    def test_the_application_id_is_kept_from_its_declaration_row(self) -> None:
        """What an AI conversation the application owns is recorded under (#1338)."""
        control = _Control(_declaration("generate_sql"), _installation("generate_sql"))

        assert ApplicationAI.at_load(control, "local", 3, "rey_db_admin").application_id == 7

    def test_a_task_disabled_on_either_side_is_not_available(self) -> None:
        control = _Control(
            _declaration("comment_code", "generate_sql", disabled=("generate_sql",)),
            _installation("comment_code", "generate_sql", disabled=("comment_code",)))

        assert ApplicationAI.at_load(control, "local", 3, "rey_db_admin").task_keys() == ()

    def test_a_declaration_disabled_as_a_whole_or_absent_makes_none_available(self) -> None:
        installation = _installation("comment_code")

        disabled = _Control(_declaration("comment_code", is_enabled=False), installation)
        absent = _Control(None, installation)

        assert ApplicationAI.at_load(disabled, "local", 3, "rey_db_admin").task_keys() == ()
        assert ApplicationAI.at_load(absent, "local", 3, "rey_db_admin").task_keys() == ()
        # Nothing to intersect: the installation's configuration is not read.
        assert ("configuration", "local") not in disabled.asked

    def test_an_unresolved_installation_id_is_refused_not_guessed(self) -> None:
        control = _Control(_declaration("comment_code"), _installation("comment_code"))

        with pytest.raises(AIConfigurationError, match="installation's id"):
            ApplicationAI.at_load(control, "local", None, "rey_db_admin")
        assert control.asked == []


class _AiApp:
    """The launched ai_app, in process: the one boundary these tests substitute (#2364).

    It stands where the process ``LaunchedApp.launch_operation`` launches stands, with
    the surface AppTransport uses (events, output, send, connected, exit_code, close),
    and speaks ai_app's published message contracts: ``open`` answers the live AI and
    ``task`` answers its opening, each under the request's own request_id; a command
    sent without one (``edit``, ``run``) is recorded, and ``run`` emits what the task's
    run emits (``on_run``). What it emits reaches the real AppTransport's pumps;
    ``end`` is the process ending.
    """

    run_id = None

    def __init__(self, opened: dict[str, Any] | None = None, attaches: bool = True,
                 on_run: list[dict[str, Any]] | None = None, ends_on_run: bool = False) -> None:
        self.opened = opened if opened is not None else {"opened": {"object": "t1"}}
        self.attaches = attaches
        self.on_run = list(on_run or ())
        self.ends_on_run = ends_on_run
        self.root_openings: list[dict[str, Any]] = []
        self.requested: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self.exit_code: int | None = None
        self._events: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._ending = threading.Lock()
        if not attaches:
            self.end(1)

    def connected(self, timeout: float | None = None) -> bool:
        return self.attaches

    def send(self, command: dict[str, Any]) -> None:
        command = dict(command)
        request_id = command.pop("request_id", None)
        if request_id is None:
            self.sent.append(command)
            if command.get("command") == "run":
                for message in self.on_run:
                    self.emit(message)
                if self.ends_on_run:
                    self.end()
        elif command.get("command") == "open":
            self.root_openings.append(command)
            self.emit({"object": "ai", "projection": {"the": "AI itself"},
                       "request_id": request_id})
        else:
            self.requested.append(command)
            self.emit(dict(self.opened, request_id=request_id))

    def emit(self, message: dict[str, Any]) -> None:
        """One message on ai_app's events channel."""
        self._events.put(message)

    def say(self, line: str) -> None:
        """One line on ai_app's standard output."""
        self._lines.put(line)

    def events(self) -> Iterator[dict[str, Any]]:
        while (message := self._events.get()) is not None:
            yield message

    def output(self) -> Iterator[str]:
        while (line := self._lines.get()) is not None:
            yield line

    def end(self, exit_code: int = 0) -> None:
        """The process ends: its exit code, then the end of both of its channels."""
        with self._ending:
            if self.exit_code is not None:
                return
            self.exit_code = exit_code
        self._events.put(None)
        self._lines.put(None)

    def close(self) -> None:
        self.closed = True
        self.end()

    def wait(self) -> int | None:
        return self.exit_code


class _Transports(AppTransports):
    """The real AppTransports: nothing of it is replaced (#2364).

    Only the process its launches start is: ``LaunchedApp.launch_operation`` (the
    ``_launching`` fixture) hands out ``transport``, the in-process ai_app -- a fresh
    one for a launch after the last has ended -- or raises ``refuses``, and records
    what each launch was asked in ``launched``.
    """

    def __init__(self, transport: _AiApp | None = None,
                 refuses: Exception | None = None) -> None:
        super().__init__()
        self.transport = transport or _AiApp()
        self.refuses = refuses
        self.launched: list[tuple[Any, str, str, dict[str, Any]]] = []
        _LAUNCHING.append(self)


#: The transports made in the running test, the latest last: whose ai_app a launch starts.
_LAUNCHING: list[_Transports] = []


@pytest.fixture(autouse=True)
def _launching(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The process boundary: a launch starts the latest transports' in-process ai_app."""

    def launch(runtime: Any, application: str, operation: str,
               inputs: dict[str, Any]) -> _AiApp:
        transports = _LAUNCHING[-1]
        if transports.refuses is not None:
            raise transports.refuses
        transports.launched.append((runtime, application, operation, dict(inputs)))
        if transports.transport.attaches and transports.transport.exit_code is not None:
            transports.transport = _AiApp(transports.transport.opened,
                                          on_run=transports.transport.on_run)
        return transports.transport

    _LAUNCHING.clear()
    monkeypatch.setattr(LaunchedApp, "launch_operation", staticmethod(launch))
    yield
    for transports in _LAUNCHING:
        transports.close_all()
    _LAUNCHING.clear()


class TestACallOnAiApp:
    def test_the_call_launches_ai_app_once_and_sends_task_edit_run(self) -> None:
        transports = _Transports()
        ai = ApplicationAI(("comment_code", "generate_sql"), transports)
        runtime = object()
        relayed: list[dict[str, Any]] = []

        ai.call(runtime, "comment_code", "SELECT 1", relayed.append)
        ai.call(runtime, "generate_sql", "/* AI: count */", relayed.append)

        # One ai_app for this application, launched through its own transports.
        assert transports.launched == [(runtime, "ai_app", "serve", {})]
        assert transports.transport.root_openings == [
            {"command": "open", "subject": "ai.settings", "identity": {"kind": "ai"}}]
        # The task command names the live AI's object, as its opening announced it.
        assert transports.transport.requested == [
            {"command": "task", "task_key": "comment_code", "object": "ai"},
            {"command": "task", "task_key": "generate_sql", "object": "ai"},
        ]
        assert transports.transport.sent == [
            {"command": "edit", "object": "t1", "changes": {"prompt": "SELECT 1"}},
            {"command": "run", "object": "t1"},
            {"command": "edit", "object": "t1", "changes": {"prompt": "/* AI: count */"}},
            {"command": "run", "object": "t1"},
        ]
        # The opening's answer is the first thing relayed, as ai_app answered it.
        assert relayed[0] == dict(transports.transport.opened,
                                  request_id=relayed[0]["request_id"])

    def test_a_context_the_application_supplies_travels_with_the_prompt(self) -> None:
        """#1301: what the live object already holds goes beside the prompt, in the
        same edit, as given; no lookup and no second transport."""
        transports = _Transports()
        ai = ApplicationAI(("generate_sql",), transports)
        held = {"identity": {"schema": "control", "name": "batch"},
                "columns": [{"name": "batch_id", "type": "bigint", "nullable": False}]}

        ai.call(object(), "generate_sql", "how many batches are there", lambda m: None,
                context=held)

        assert transports.transport.sent[0] == {
            "command": "edit", "object": "t1",
            "changes": {"prompt": "how many batches are there", "context": held},
        }
        assert transports.transport.sent[1] == {"command": "run", "object": "t1"}

    def test_a_handed_off_requests_run_travels_to_the_task_unchanged(self) -> None:
        """#1767: the handing Workbench request's run goes in the task request as is."""
        transports = _Transports()
        ai = ApplicationAI(("log_interpretation",), transports)

        ai.call(object(), "log_interpretation", "{}", lambda m: None,
                requested_by_task_run_id="10940")
        assert transports.transport.requested[-1]["requested_by_task_run_id"] == "10940"
        # A request made here names none.
        ai.call(object(), "log_interpretation", "{}", lambda m: None)
        assert "requested_by_task_run_id" not in transports.transport.requested[-1]

    def test_the_callers_place_travels_as_the_tasks_origin(self) -> None:
        """#1305: the origin -- the caller's run, record, nesting, correlation -- goes
        in the task request as origin_id, text, so AI records under it."""
        import json

        transports = _Transports()
        ai = ApplicationAI(("log_interpretation",), transports)
        origin = {"run_id": 3981, "parent_run_log_id": 2849915, "nest_level": 4,
                  "correlation_id": "c1", "app": "workflow_app"}

        ai.call(object(), "log_interpretation", "{}", lambda m: None, origin=origin)

        opened = transports.transport.requested[-1]
        assert opened["command"] == "task"
        assert json.loads(opened["origin_id"]) == origin
        # Without one, the request names no origin at all.
        ai.call(object(), "log_interpretation", "{}", lambda m: None)
        assert "origin_id" not in transports.transport.requested[-1]

    def test_what_ai_app_says_about_the_task_is_relayed_unread(self) -> None:
        transports = _Transports()
        ai = ApplicationAI(("comment_code",), transports)
        relayed: list[dict[str, Any]] = []
        ai.call(object(), "comment_code", "SELECT 1", relayed.append)

        transports.transport.emit({"event": {"kind": "started"}, "object": "t1"})
        transports.transport.say("ai_app log line")
        transports.transport.emit({"object": "ai", "projection": {"the": "AI again"}})
        transports.transport.emit({"event": {"kind": "other task"}, "object": "t2"})
        transports.transport.emit({"projection": {"lifecycle": "ended"}, "object": "t1"})
        transports.transport.emit({"error": "refused", "command": "run", "object": "t1"})
        deadline = time.monotonic() + 10
        while len(relayed) < 4 and time.monotonic() < deadline:
            time.sleep(0.01)

        assert relayed[1:] == [
            {"event": {"kind": "started"}, "object": "t1"},
            {"projection": {"lifecycle": "ended"}, "object": "t1"},
            {"error": "refused", "command": "run", "object": "t1"},
        ]

    def test_a_task_not_available_to_this_application_is_refused_before_anything(self) -> None:
        transports = _Transports()
        ai = ApplicationAI(("comment_code",), transports)

        with pytest.raises(AIRequestError, match="not available to this application"):
            ai.call(object(), "create_select", "x", lambda message: None)
        assert transports.launched == []

    def test_ai_apps_refusal_to_open_the_task_is_the_calls_refusal(self) -> None:
        transports = _Transports(
            _AiApp(opened={"error": "AI task 'comment_code' is disabled."}))
        ai = ApplicationAI(("comment_code",), transports)

        with pytest.raises(AIRequestError, match="is disabled"):
            ai.call(object(), "comment_code", "x", lambda message: None)
        assert transports.transport.sent == []

    def test_an_ai_app_that_cannot_be_launched_or_does_not_attach_is_unavailable(self) -> None:
        refusing = _Transports(refuses=ConfigError("application 'ai_app' is not configured."))
        with pytest.raises(AIUnavailableError, match="not configured"):
            ApplicationAI(("comment_code",), refusing).call(object(), "comment_code", "x",
                                                             lambda message: None)

        detached = _Transports(_AiApp(attaches=False))
        with pytest.raises(AIUnavailableError, match="did not attach"):
            ApplicationAI(("comment_code",), detached).call(object(), "comment_code", "x",
                                                             lambda message: None)
        # The launch that never attached is closed and no longer held.
        assert detached.transport.closed and detached.held() == []

    def test_an_ended_ai_app_is_launched_again_and_close_ends_them_all(self) -> None:
        transports = _Transports()
        ai = ApplicationAI(("comment_code",), transports)
        ai.call(object(), "comment_code", "x", lambda message: None)
        transports.transport.end()
        deadline = time.monotonic() + 10
        while not ai.ended() and time.monotonic() < deadline:
            time.sleep(0.01)

        ai.call(object(), "comment_code", "y", lambda message: None)
        assert len(transports.launched) == 2

        ai.close()
        assert transports.transport.closed and transports.held() == []


def test_hosted_subject_and_coordinates_share_the_existing_call_without_persistence():
    transports = _Transports()
    ai = ApplicationAI(('code_investigation',), transports)
    subject = {'kind':'repository_estate','installation':'local'}
    coordinates = {'connection':'existing-estate','object':'held-estate'}
    ai.call(object(),'code_investigation','Trace across applications',lambda msg:None,
            subject_reference=subject,coordinates=coordinates)
    assert transports.transport.requested[0]['subject_reference'] == subject
    assert 'coordinates' not in transports.transport.requested[0]
    assert transports.transport.sent[-1] == {'command':'run','object':'t1','coordinates':coordinates}
    assert 'coordinates' not in transports.transport.sent[0]['changes']
    with pytest.raises(AIRequestError):
        ai.call(object(),'code_investigation','Question',lambda msg:None,coordinates=coordinates)


# -- the reader chooses the engine; ai_app chooses the task (#1341) -------------------

def _with_engines(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Installation rows as ai.ai_installation_vw carries them: its engines on each."""
    engines = [{"profile_key": "qwen3-coder-next:latest", "is_enabled": True},
               {"profile_key": "claude_subscription", "is_enabled": True},
               {"profile_key": "local_reasoning", "is_enabled": False},
               {"profile_key": "local_precision", "is_enabled": True}]
    return [{**row, "engines": engines, "default_profile_key": "qwen3-coder-next:latest"}
            for row in rows]


def test_the_installations_enabled_engines_are_offered_default_first() -> None:
    control = _Control(_declaration("comment_code"), _with_engines(_installation("comment_code")))

    ai = ApplicationAI.at_load(control, "local", 3, "rey_db_admin")

    assert ai.engines() == ("qwen3-coder-next:latest", "claude_subscription", "local_precision")


def test_with_no_task_named_ai_app_is_given_the_applications_tasks_to_choose_from() -> None:
    transports = _Transports()
    ai = ApplicationAI(("comment_code", "generate_sql"), transports,
                       engines=("qwen3-coder-next:latest", "claude_subscription"))

    ai.call(object(), "", "add comments", lambda message: None, engine="claude_subscription")
    ai.call(object(), "", "add comments", lambda message: None)

    assert transports.transport.requested == [
        {"command": "task", "candidates": ["comment_code", "generate_sql"], "object": "ai",
         "profile_key": "claude_subscription"},
        {"command": "task", "candidates": ["comment_code", "generate_sql"], "object": "ai"},
    ]


def test_the_application_and_its_subject_travel_with_the_task_without_coordinates() -> None:
    """#1338: the asking application and its subject travel with the task. A headless
    call takes no part in a conversation (#2065, C5.9): no present_conversation."""
    transports = _Transports()
    ai = ApplicationAI(("generate_sql",), transports, application_id=7)

    ai.call(object(), "generate_sql", "count", lambda message: None,
            subject_reference={"kind": "workflow", "workflow_id": 8})

    assert transports.transport.requested == [
        {"command": "task", "task_key": "generate_sql", "object": "ai",
         "application_id": 7,
         "subject_reference": {"kind": "workflow", "workflow_id": 8}}]
    assert "present_conversation" not in transports.transport.requested[0]
    assert transports.transport.sent[-1] == {"command": "run", "object": "t1"}


def test_a_named_task_runs_on_the_engine_chosen_for_the_session() -> None:
    transports = _Transports()
    ai = ApplicationAI(("generate_sql",), transports, engines=("local_precision",))

    ai.call(object(), "generate_sql", "count", lambda message: None, engine="local_precision")

    assert transports.transport.requested == [
        {"command": "task", "task_key": "generate_sql", "object": "ai",
         "profile_key": "local_precision"}]


@pytest.mark.parametrize("task_keys, engine, refusal", [
    (("generate_sql",), "gpt-anything", "is not one of this installation's"),
    ((), None, "has no AI tasks available"),
], ids=["unknown-engine", "no-tasks"])
def test_a_choice_outside_the_installation_is_refused_before_ai_app_launches(
        task_keys: tuple[str, ...], engine: Any, refusal: str) -> None:
    transports = _Transports()
    ai = ApplicationAI(task_keys, transports, engines=("local_precision",))

    with pytest.raises(AIRequestError, match=refusal):
        ai.call(object(), "", "count", lambda message: None, engine=engine)
    assert transports.launched == []


def test_a_named_task_the_application_does_not_offer_is_refused_and_none_is_chosen() -> None:
    """The task a Workbench's routing chose arrives named (#1400): run as named, or refused
    before ai_app launches -- never replaced by a choice among the application's tasks."""
    transports = _Transports()
    ai = ApplicationAI(("generate_sql", "comment_code"), transports)

    with pytest.raises(AIRequestError, match="'code_investigation' is not available"):
        ai.call(object(), "code_investigation", "explain", lambda message: None)
    assert transports.launched == []



# -- what each task produces, and which tasks apply to a subject (#1789, #1931) ------

def _producing() -> ApplicationAI:
    """A Loader-like AI: two SQL tasks, as their contracts declare them, and a review
    whose answer is presented only."""
    return ApplicationAI(("comment_code", "generate_sql", "review_load"), _Transports(),
                         task_artifacts={"comment_code": ("sql",), "generate_sql": ("sql",)})


class TestWhatATaskProduces:
    """What a task's answer may be is its own contract's (#1931), never a seat binding."""

    def test_a_task_produces_the_artifact_types_its_contract_declares(self) -> None:
        ai = _producing()
        assert ai.produces("comment_code") == ("sql",)

    def test_a_presentation_only_or_unknown_task_produces_none(self) -> None:
        ai = _producing()
        assert (ai.produces("review_load"), ai.produces("unknown")) == ((), ())


class TestApplicability:
    """One rule for the seat, for selection and for a named task: a task applies when its
    contract declares no artifact, or one whose media type the subject accepts."""

    def test_a_subject_accepting_no_result_is_offered_only_presentation_tasks(self) -> None:
        ai, file_like = _producing(), _Subject(accepts=())
        assert ai.applicable_tasks(file_like) == ("review_load",)
        assert ai.seat(file_like)["ai_tasks"] == ["review_load"]

    def test_a_subject_accepting_sql_is_offered_the_sql_tasks(self) -> None:
        ai, loader_like = _producing(), _Subject(accepts=("text/x-sql",))
        assert ai.applicable_tasks(loader_like) == ("comment_code", "generate_sql", "review_load")

    def test_without_a_subject_every_available_task_applies(self) -> None:
        ai = _producing()
        assert ai.applicable_tasks() == ai.task_keys()
        assert ai.seat()["ai_tasks"] == list(ai.task_keys())

    def test_selection_is_offered_only_the_applicable_tasks(self) -> None:
        ai = _producing()
        ai.call(object(), "", "what is this", lambda message: None,
                subject=_Subject(accepts=()))
        requested = ai._transports.transport.requested[0]  # noqa: SLF001
        assert requested["candidates"] == ["review_load"]

    def test_a_named_task_that_cannot_deliver_to_the_subject_is_refused_before_ai_app(
            self) -> None:
        ai = _producing()
        with pytest.raises(AIRequestError, match="produces sql, which this subject"):
            ai.call(object(), "comment_code", "comment it", lambda message: None,
                    subject=_Subject(accepts=()))
        assert ai._transports.launched == []  # noqa: SLF001


class TestTheSubjectResolvesItsDestination:
    """The subject resolves, from its own declaration, where a result goes (#1931);
    the caller never names a destination."""

    DECLARED = {"source.statement": ("text/x-sql",)}

    def test_the_one_destination_accepting_the_type_receives_it(self) -> None:
        assert resolved_destination(self.DECLARED, "text/x-sql") == "source.statement"

    def test_a_type_no_destination_accepts_is_refused_saying_why(self) -> None:
        refused = resolved_destination(self.DECLARED, "text/markdown")
        assert isinstance(refused, AIAcceptance) and refused.accepted is False
        assert refused.reason == "text/markdown is not accepted here (accepts text/x-sql)."

    def test_a_type_several_destinations_accept_is_refused_as_ambiguous(self) -> None:
        refused = resolved_destination({"a": ("text/x-sql",), "b": ("text/x-sql",)},
                                       "text/x-sql")
        assert isinstance(refused, AIAcceptance) and refused.accepted is False
        assert "ambiguous" in refused.reason


# -- the one AI lifecycle every application uses (#1369) -----------------------------

#: What the subject's live object holds, as its context.
_HELD = {"definition": "the object's own"}


class _Subject:
    """An application's AI subject: what it supplies, what it accepts, and what it was
    asked to accept.

    ``accepts`` is the subject's own declaration of the media types it accepts a result
    as (#1931): by default SQL, as a query's statement does.
    """

    def __init__(self, reference: Any = None, refuses_input: bool = False,
                 applies: bool = True, accepts: tuple[str, ...] = ("text/x-sql",)) -> None:
        self.reference = reference if reference is not None else {"kind": "views", "name": "v"}
        self.refuses_input = refuses_input
        self.applies = applies
        self.accepts = accepts
        self.accepted: list[tuple[str, str]] = []

    def accepted_media_types(self) -> tuple[str, ...]:
        return self.accepts

    def subject_reference(self) -> Any:
        return self.reference

    def context(self) -> dict[str, Any]:
        return dict(_HELD)

    def default_input(self, task_key: str) -> str:
        if self.refuses_input:
            raise ConfigError("Enter what you want.")
        return f"the statement, for {task_key}"

    def accept(self, media_type: str, text: str) -> AIAcceptance:
        self.accepted.append((media_type, text))
        return AIAcceptance(True, text=text) if self.applies else AIAcceptance(
            False, reason="not here")


class _Place:
    def __init__(self, parent: Any = 9) -> None:
        self.parent = parent

    def parent_context(self) -> dict[str, Any]:
        return {"run_id": 1, "parent_run_log_id": self.parent}


def test_the_seat_carries_tasks_and_engines_and_no_disposition_before_any_run() -> None:
    ai = ApplicationAI(("comment_code", "analyze_data"), _Transports(),
                       engines=("local", "remote"))
    assert ai.seat() == {"ai_tasks": ["comment_code", "analyze_data"],
                         "ai_engines": ["local", "remote"]}
    assert ApplicationAI((), AppTransports()).seat() == {}


@pytest.mark.parametrize("parent, origin", [
    ("none", None),
    (9, {"run_id": 1, "parent_run_log_id": 9}),
    (None, None),
], ids=["no-run", "nested", "top-level"])
def test_the_origin_is_the_runs_place_and_never_a_made_up_parent(parent: Any,
                                                                 origin: Any) -> None:
    run_log = None if parent == "none" else _Place(parent)
    assert ApplicationAI.origin(run_log) == origin


def test_running_to_the_end_returns_the_ended_projection_and_observes_each_message() -> None:
    ending = {"status": "completed", "run_id": 42, "error": "",
              "answer": {"text": "the commented statement", "media_type": "text/x-sql"}}
    ai = ApplicationAI(("comment_code", "analyze_data"), _Transports(_AiApp(on_run=[
        {"projection": {"status": "running"}, "object": "t1"},
        {"projection": ending, "object": "t1"},
    ])), engines=("local", "remote"))
    seen: list[dict[str, Any]] = []
    ended = ai.run_to_end(object(), "comment_code", "x", observe=seen.append)

    assert ended is not None and ended["status"] == "completed" and ended["run_id"] == 42
    assert len(seen) == 3


def test_running_to_the_end_answers_a_refusal_as_failed() -> None:
    refused = _AiApp(on_run=[{"error": "the engine refused", "command": "run",
                              "object": "t1"}])

    ai = ApplicationAI(("comment_code", "analyze_data"), _Transports(refused),
                       engines=("local", "remote"))
    assert ai.run_to_end(object(), "comment_code", "x") == {
        "status": "failed", "error": "the engine refused"}


def test_running_to_the_end_hears_no_ending_when_the_transport_or_an_application_stops() -> None:
    """#1286: a transport outcome (None), never an execution outcome; no local wait limit."""
    ended = ApplicationAI(("comment_code", "analyze_data"), _Transports(_AiApp(ends_on_run=True)),
                          engines=("local", "remote"))
    assert ended.run_to_end(object(), "comment_code", "x") is None

    ai = ApplicationAI(("comment_code", "analyze_data"), _Transports(),
                       engines=("local", "remote"))
    assert ai.run_to_end(object(), "comment_code", "x", alive=lambda: False) is None


# -- what a subject supplies for one AI task: subject.task_input (#1932) -------------

def test_a_subject_supplies_its_context_and_default_input_as_distinct_parts() -> None:
    subject = _Subject()

    assert subject_task_input(subject, {"subject_reference": {"kind": "views", "name": "v"},
                                        "task_key": "comment_code"}) == {
        "context": _HELD, "default_input": "the statement, for comment_code"}


def test_a_subject_giving_no_default_input_supplies_its_context_alone() -> None:
    supplied = subject_task_input(_Subject(refuses_input=True),
                                  {"subject_reference": {"kind": "views", "name": "v"},
                                   "task_key": "build_workflow"})

    assert supplied == {"context": _HELD}


@pytest.mark.parametrize("subject, asked", [
    (None, {"kind": "views", "name": "v"}),
    (_Subject(reference={}), {}),
    (_Subject(), {"kind": "views", "name": "another"}),
], ids=["no-subject-held", "no-reference-stated", "another-subject-named"])
def test_the_input_is_refused_for_no_subject_or_another(subject: Any, asked: Any) -> None:
    with pytest.raises(AIRequestError):
        subject_task_input(subject, {"subject_reference": asked, "task_key": "comment_code"})

