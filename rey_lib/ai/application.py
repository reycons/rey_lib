"""An application's AI: the governed tasks it declares, run on ai_app's live AI (#1301).

The application-driven execution path (user rulings, #1301):

    application --task_key, text--> ApplicationAI.call --> its own AppTransports
        --> ai_app serve: task, edit, run --> AI.hydrate_task / AI.execute_task
        <-- {event} ... {projection} | {error} <-- relayed to the application's
            own channel under the asking request_id

What is governed: the application's ai_application definition -- its declared
tasks, by application_id, as control.application_installation_vw carries them --
and the installation's configuration (ai.ai_installation_vw). Both are read once,
when the application loads; a task not declared by the application and enabled
in the installation is not available to this application instance (ruling G2).
ai_app hydrates the task from the installation's configuration, so its engine,
tools and defaults are the configured ones (ruling G3); nothing is copied onto
any object and no configuration is stated here.

Communication is the existing common infrastructure, unchanged (rule 113,
application-to-application communication; recipe ai.operate_on_canonical_live_objects
steps 5 and 10): the application holds its own AppTransports, launches ai_app's
serve through it and reaches the live AI through that transport, as rey_bff's
runtime does. ai_app owns the AI and its AITasks; the calling application owns
its live object; this object owns neither. It carries the task's messages back
exactly as ai_app emitted them, reading none of them.
"""

from __future__ import annotations

import json

import threading

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence

from rey_lib.ai.errors import (
    AIConfigurationError, AIError, AIRequestError, AIUnavailableError,
)
from rey_lib.ai.instructions import AIInstructionKind
from rey_lib.ai.task import declared_artifact_types
from rey_lib.artifacts.envelope import ARTIFACT_MEDIA_TYPES
from rey_lib.errors.error_utils import AppError
from rey_lib.logs import AppLogger
from rey_lib.run.app_channel import IO_REQUEST_SECONDS
from rey_lib.run.app_transports import AppTransport, AppTransports

__all__ = ["AIAcceptance", "ApplicationAI", "ApplicationAISubject", "Relay",
           "resolved_destination", "subject_task_input"]

logger = AppLogger(__name__)

#: Where one task's messages go: the calling application's own channel.
Relay = Callable[[dict[str, Any]], None]

#: How often a wait for a task's ending asks whether its ai_app transport, and the
#: applications it depends on, are still running (``ApplicationAI.run_to_end``).
_ALIVE_POLL_SECONDS = 1.0

#: ai_app's published serve, and the governed AI subject it opens: the
#: installation's one live AI.
_AI_APPLICATION = "ai_app"
_AI_OPERATION = "serve"
_AI_SUBJECT = "ai.settings"

#: ApplicationAI's own notice to a task it relays that its ai_app ended before the
#: task did (#1896, #1900): ``{"object", "transport_ended": True}``. A transport
#: outcome, never the task's (#1286, #2363): it carries no error and no projection,
#: so it is never read as the task's failure or refusal.
_TRANSPORT_ENDED = "transport_ended"


def _task_ended(message: Mapping[str, Any], run_under_way: bool = False) -> bool:
    """Whether one message ai_app emitted about a task is that task's ending.

    A refusal or failure of the task's run, as ai_app answers it (an error with no
    projection, answering ``run``), or the task's own projection once its status is
    past idle and running. An error answering any other command -- a refused edit
    or invoke -- is that operation's, not the task's ending: the task goes on
    (#2364). The test a call (``AITaskCall``) applies to what it hears.
    ApplicationAI's transport-ending notice (``_TRANSPORT_ENDED``) is not one: the
    task's outcome is unknown.

    The task's ending is not its Run's: the task's status is past running once its
    execution has answered, while its Run is still written to and then finished. Where
    ``run_under_way`` -- the call has heard a Run under way -- an error answering ``run``
    is not the ending, and the call (``AITaskCall.deliver``) does not end on a projection
    that states its Run still under way: the ending is the final Run projection that
    follows, and what comes before it is evidence the call relays. The one message that
    carries both the error answering ``run`` and the task's projection is the ending
    whatever the task's status (#2564).
    """
    if "error" in message and "projection" not in message:
        return message.get("command") == "run" and not run_under_way
    if "error" in message:
        # The error answering ``run`` carrying the task as it stands is the host's one
        # statement that the Run's settlement failed: the ending whatever the task reads,
        # idle included, as select_task's failure leaves it (#2564).
        return message.get("command") == "run"
    projection = message.get("projection")
    return isinstance(projection, Mapping) and \
        str(projection.get("status") or "") not in ("", "idle", "running")


def resolved_destination(declared: Mapping[str, Sequence[str]],
                         media_type: str) -> "str | AIAcceptance":
    """Which of a subject's own destinations receives a result of ``media_type`` (#1931).

    For the subject's own ``accept``: ``declared`` is its destinations and the media
    types each accepts, as it declares them. The one destination accepting the type,
    or a refusal -- none accepts it, or several do and the subject has not said which.
    """
    accepting = [key for key, types in declared.items() if str(media_type) in types]
    if not accepting:
        accepted = sorted({one for types in declared.values() for one in types})
        return AIAcceptance(False, reason=(
            f"{media_type or 'an undeclared type'} is not accepted here"
            f" (accepts {', '.join(accepted) or 'nothing'})."))
    if len(accepting) > 1:
        return AIAcceptance(False, reason=(
            f"{media_type} is accepted by several destinations ({', '.join(accepting)}); "
            "the result is ambiguous and was not applied."))
    return accepting[0]


def subject_task_input(subject: "ApplicationAISubject | None",
                       inputs: Mapping[str, Any]) -> dict[str, Any]:
    """What ``subject`` supplies for one AI task: its ``subject.task_input`` answer (#1932).

    The subject's own input, as it holds it when asked, in distinct parts:
    ``context`` (``subject.context()``) where it has one, and ``default_input``
    (``subject.default_input(task_key)``) where it provides one -- for SQL, the
    statement as it now stands. A subject that provides no default input says so by
    refusing it (the protocol's AppError); that is no failure and the part is left
    out. Anything else the subject raises is the invocation's failure.

    Raises:
        AIRequestError: When no subject is held, or the inputs name another subject
            than the one it states.
    """
    stated = subject.subject_reference() if subject is not None else None
    if not stated:
        raise AIRequestError("No subject is held here to supply an AI task's input.")
    if dict(inputs.get("subject_reference") or {}) != dict(stated):
        raise AIRequestError("The task input was asked of another subject; none was given.")
    supplied: dict[str, Any] = {}
    context = subject.context()
    if context is not None:
        supplied["context"] = dict(context)
    try:
        supplied["default_input"] = str(subject.default_input(str(inputs.get("task_key") or "")))
    except AppError as none:
        # The subject provides no default input for this task: not a failure (#1932).
        logger.debug("ApplicationAI: the subject gives no default input: %s", none)
    return supplied


def _engines(configured: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    """The installation's enabled engines by profile_key, its default first (#1341).

    As its AI configuration states them: every row carries the installation's
    engines and its default profile.
    """
    first = configured[0] if configured else {}
    keys = sorted(
        str(one.get("profile_key") or "") for one in (first.get("engines") or [])
        if isinstance(one, Mapping) and one.get("is_enabled") is not False
        and str(one.get("profile_key") or "")
    )
    default = str(first.get("default_profile_key") or "")
    return tuple(([default] if default in keys else []) + [one for one in keys if one != default])


@dataclass(frozen=True)
class AIAcceptance:
    """Whether one AI artifact may be given to one destination of the application.

    Delivery, never execution: a refused artifact is still the completed task's
    answer, and the task's status is the AI's. ``text`` is the artifact to apply
    when accepted; ``reason`` says why it is not.
    """

    accepted: bool
    text: str = ""
    reason: str = ""


class ApplicationAISubject(Protocol):
    """What an application supplies for its AI: its subject, its context, its input
    and its handling of accepted output (#1369).

    The application implements it over its own live object. It owns none of the AI
    lifecycle: its tasks run on the page AI (#1932), which asks it only these.
    """

    def subject_reference(self) -> Optional[Mapping[str, Any]]:
        """The governed subject the AI's task and conversation are about; None for none."""

    def context(self) -> Optional[Mapping[str, Any]]:
        """What the live object holds now, given beside the task's input; None for none."""

    def default_input(self, task_key: str) -> str:
        """The task's input when the command gives no text.

        Raises:
            AppError: When the application has no input to give ``task_key``:
                refused before anything launches.
        """

    def accepted_media_types(self) -> Sequence[str]:
        """The media types this subject accepts an AI result as (#1931).

        The subject's own declaration, given without applying anything -- what its
        result capability's contract states. Empty where it accepts no result. A task
        whose contract produces none of them cannot deliver here, so it is not
        offered for this subject.
        """

    def accept(self, media_type: str, text: str) -> AIAcceptance:
        """Receive an AI result of ``media_type``: apply it, or say why not (#1931).

        The subject resolves, from its own declarations, the destination that
        accepts ``media_type`` and applies ``text`` there. It refuses a type none of
        its destinations accepts, and one several accept unless it itself states
        which -- the caller never chooses a destination.
        """


class AITaskCall:
    """One call of an AI task through ApplicationAI, relayed to its observer (#2364).

    It begins when ai_app answers the call's task request with the object it holds
    the task under, and lasts while that task is edited and run once. It ends at
    exactly one of: the run's ending (``_task_ended``: a refusal of the run, or the
    task's projection past idle and running), the transport-ending notice
    (``transport_ended``), or withdrawal (``withdraw``). It is not the task: ai_app
    may hold the task after this call's run has ended, and a refused edit or invoke
    does not end the call. ApplicationAI holds it in its collection of calls,
    routes its messages to it and releases it; the call owns its lifecycle.

    Delivery to the observer. Each message is relayed to ``relay`` as given, with no
    lock held. Relaying a message is COMMITTED under the call's own lock, and only
    while the call has not ended; ending and withdrawal take the same lock. So once
    the call has ended or been withdrawn, no further relaying is committed. A relaying
    committed before then is EXECUTED after the lock is released: it may begin
    executing, and finish, after ``withdraw`` or ``transport_ended`` has returned.
    Nothing waits for it. Messages reach a call one at a time: the calling thread
    delivers the opened answer before the call is registered, and only the transport's
    events pump delivers after that. A notice that falls due while a message is being
    relayed is relayed by that delivering thread once the relay returns, so it is the
    call's last message; a run's ending relayed meanwhile supersedes it.
    """

    def __init__(self, object_id: str, relay: Relay) -> None:
        self._object_id = str(object_id)
        self._relay = relay
        self._lock = threading.Lock()
        self._ended = False
        self._delivering = False
        self._notice_owed = False
        # Whether the Run its task executes in has been heard under way (#2364): the
        # call's ending is the Run's final projection, not the task's earlier status.
        self._run_under_way = False
        # How the task ended, as the call heard it: the ending message's projection, or
        # a refusal of its run. Set when the ending is delivered, before it is relayed.
        self._outcome: dict[str, Any] | None = None

    @property
    def object_id(self) -> str:
        """The object ai_app holds the task under: what its own per-task cancel names (#1897)."""
        return self._object_id

    @property
    def ended(self) -> bool:
        """Whether this call has ended: its run's ending relayed, its transport ended, or
        withdrawn. A relaying committed before may still be executing."""
        with self._lock:
            return self._ended

    @property
    def outcome(self) -> dict[str, Any] | None:
        """How the task ended, once its ending has been delivered: its ended projection, or
        ``{"status": "failed", "error"}`` for a refusal ai_app answered; None until then, and
        where the call ended with no ending heard."""
        with self._lock:
            return None if self._outcome is None else dict(self._outcome)

    def deliver(self, message: Mapping[str, Any]) -> None:
        """Relay one message ai_app emitted about this call's task, unless the call has ended.

        The run's ending ends the call once it has been relayed: the final projection of the
        Run the task executed in, or a refusal of the run where none was under way. What
        precedes it -- the task's own completed status while its Run is still written to, an
        error while its Run is still to be finished -- is relayed and the call goes on. Where
        the host states in one message the error answering ``run`` and the task past running
        while its Run still reads under way, the Run's own finish failed and will not be
        projected: that statement is the ending (#2564). A
        transport-ending notice that fell due meanwhile is relayed after it on this thread,
        unless the message was the run's ending or the call was withdrawn.
        """
        with self._lock:
            if self._ended:
                return
            self._delivering = True
            # The Run the message's projection states, if any: the Execution's own
            # projection of the run the task executes in, carried as ``run``. Its status
            # is the Run's (RUNNING until it finishes), never the task's; under_way is
            # None where the message states no Run.
            projection = message.get("projection")
            run = projection.get("run") if isinstance(projection, Mapping) else None
            under_way = (str(run.get("status") or "").lower() == "running"
                         if isinstance(run, Mapping) else None)
            # A Run whose own finish failed stays RUNNING (Execution leaves an unpersisted
            # settlement open) and is never projected final. The host says so in one message:
            # the error answering ``run`` carrying the task's projection. That message is
            # the call's ending, whatever its Run still reads; the task's status alone, with
            # its Run still RUNNING, is not, and neither is an error heard before it, such as
            # the refusal of a second run (#2564).
            ending = _task_ended(message, self._run_under_way) and (
                not under_way or "error" in message)
            if under_way is not None:
                self._run_under_way = under_way
            if ending:
                self._outcome = (dict(message["projection"]) if "projection" in message else
                                 {"status": "failed", "error": str(message.get("error") or "")})
        try:
            self._relay(dict(message))
        finally:
            with self._lock:
                self._delivering = False
                if ending:
                    self._ended, self._notice_owed = True, False
                owed, self._notice_owed = self._notice_owed, False
            if owed:
                self._relay({"object": self._object_id, _TRANSPORT_ENDED: True})

    def transport_ended(self) -> None:
        """This call's ai_app transport ended before its task did (#1896, #1900).

        Relays the transport-ending notice (``_TRANSPORT_ENDED``) once, unless the call
        has already ended: a transport outcome, not the task's -- no error, no
        projection -- so its outcome is unknown, never its failure or refusal (#2363).
        Where a message is being relayed, the notice is left to the delivering thread
        and nothing waits for it.
        """
        with self._lock:
            if self._ended:
                return
            self._ended = True
            if self._delivering:
                self._notice_owed = True
                return
        # The relay is the calling application's observer, behaviour this call does not
        # control: its failure is reported once through AppError and never stops the caller
        # ending every call (#2548, owner-admitted boundary: this invocation only).
        try:
            self._relay({"object": self._object_id, _TRANSPORT_ENDED: True})
        except Exception as exc:  # noqa: BLE001 -- AITaskCall.transport_ended relay (#2548)
            error = AppError("An AI task call's observer failed on its transport-ending notice.")
            error.__cause__ = exc
            error.report("ai task call observer", source=__name__)

    def withdraw(self) -> None:
        """Its waiter stopped waiting: the call ends with no notice, waiting for nothing.

        No relaying is committed afterwards and an owed notice is not relayed. A
        relaying already committed is not waited for and may still execute.
        """
        with self._lock:
            self._ended = True
            self._notice_owed = False


class ApplicationAI:
    """The AI tasks one application may run, and its own transport to ai_app.

    Args:
        task_keys: The governed tasks available to this application instance,
            resolved at load (``at_load``).
        transports: This application's own AppTransports, which holds the
            ai_app it launches for as long as the application serves.
    """

    def __init__(self, task_keys: Sequence[str], transports: AppTransports,
                 application_id: int | None = None, engines: Sequence[str] = (),
                 task_artifacts: Mapping[str, Sequence[str]] | None = None,
                 selectable: Sequence[str] | None = None) -> None:
        self._task_keys = tuple(str(key) for key in task_keys)
        #: Which available tasks are offered for discovery and selection (#2093), as
        #: their definitions state; None where none was read: every available task.
        #: Selectability never limits a task named explicitly.
        self._selectable = None if selectable is None else frozenset(str(key)
                                                                       for key in selectable)
        #: What each task produces, as its contract declares it (#1931): its artifact
        #: types, or none -- an answer presented, never delivered to a subject.
        self._task_artifacts = {
            str(key): tuple(str(one) for one in (kinds or ()))
            for key, kinds in (task_artifacts or {}).items()
        }
        #: The installation's enabled engines by profile_key, its default first (#1341):
        #: what the reader may choose to run a session's AI on.
        self._engines = tuple(str(key) for key in engines)
        #: The application's own id (code.application), as its declaration row
        #: carries it: what an AI conversation it owns is recorded under (#1338).
        #: None where no declaration was read.
        self.application_id = None if application_id is None else int(application_id)
        self._transports = transports
        self._transport: AppTransport | None = None
        self._ref = ""
        self._guard = threading.Lock()
        # Serializes attaching -- subscribing to the launched transport and opening the AI --
        # alone (#2488). Taken before _guard and the transports' locks; _guard is never held
        # across the open request.
        self._attaching = threading.Lock()
        # The object id ai_app holds its live AI under: its opening's first message,
        # {"object", "projection"} (HostedObjects.serve), and what the task command names.
        self._ai_object = ""
        # The calls this AI relays, by the object id ai_app holds each task under, from
        # registration until each is released (#2364): the call owns its lifecycle.
        self._calls: dict[str, AITaskCall] = {}
        # Told when the applications these transports hold stop running (#1896): an
        # ai_app that ends ends every task it still relays.
        transports.watch(self._watched)

    @classmethod
    def at_load(cls, control: Any, installation: str, installation_id: int | None,
                application: str, *, transports: AppTransports | None = None) -> "ApplicationAI":
        """The tasks available to ``application`` in ``installation``, read once at load.

        A supplied ``transports`` is the invoking execution context's existing
        fabric, so its already-open subject and ai_app share routing. The
        invocation context owns its lifetime; ``close`` ends that invocation.

        The application's declaration (control.application_installation_vw.ai, by
        application_id) names the tasks it supports; the installation's
        configuration (ai.ai_installation_vw) says which are enabled there. A task
        is available only when both say so; a declaration disabled as a whole, or
        absent, makes none available.

        Raises:
            AIConfigurationError: When the installation's id is not resolved -- the
                declaration is read by it, and nothing is guessed.
        """
        if installation_id is None:
            raise AIConfigurationError(
                "An application's AI declaration is read by its installation's id; this "
                "runtime has not resolved one."
            )
        rows = control.get_application_installations(int(installation_id), application)
        declared = (rows[0].get("ai") if rows else None) or {}
        application_id = rows[0].get("application_id") if rows else None
        if declared.get("is_enabled") is False:
            return cls((), transports if transports is not None else AppTransports(),
                       application_id)
        configured = control.ai_configuration(installation)
        enabled = {
            str(row.get("task_key") or "")
            for row in configured
            if row.get("is_enabled") is not False
        }
        keys = [
            str(task.get("task_key") or "")
            for task in (declared.get("tasks") or [])
            if task.get("is_enabled") is not False and str(task.get("task_key") or "") in enabled
        ]
        logger.debug("application %s has AI tasks %s in installation %s",
                     application, keys, installation)
        # WHAT EACH TASK PRODUCES (#1931): what its configured instruction's contract
        # declares -- the same declaration hydration reads -- never a seat binding.
        instructions = {str(one.get("instruction_key") or ""): one
                        for one in control.ai_instructions()}
        artifacts = {}
        for row in configured:
            key = str(row.get("task_key") or "")
            if key in keys:
                instruction = instructions.get(str(row.get("instruction_key") or "")) or {}
                artifacts[key] = declared_artifact_types(
                    AIInstructionKind(str(instruction.get("kind") or "none")),
                    str(instruction.get("body") or ""))
        # WHICH ARE OFFERED FOR SELECTION (#2093): the task definition says so.
        selectable = [key for key in keys
                      if any(str(row.get("task_key") or "") == key
                             and row.get("is_selectable") is not False for row in configured)]
        return cls(keys, transports if transports is not None else AppTransports(),
                   application_id, _engines(configured), artifacts, selectable)

    def task_keys(self) -> tuple[str, ...]:
        """The governed tasks this application may run, in declared order."""
        return self._task_keys

    def applicable_tasks(self, subject: "ApplicationAISubject | None" = None) -> tuple[str, ...]:
        """The available tasks whose result ``subject`` can receive (#1789, #1931).

        The one applicability rule, used alike for the seat's projection, for task
        selection and for a task named explicitly: a task applies when its contract
        declares no artifact (its answer is presented only), or when the subject
        accepts the media type of an artifact it declares (``accepted_media_types``).
        No destination is named here: the subject resolves its own. With no subject,
        every available task, in declared order. Tool availability stays AIToolSet's.
        """
        if subject is None:
            return self._task_keys
        accepted = {str(one) for one in subject.accepted_media_types()}
        return tuple(key for key in self._task_keys
                     if not (kinds := self._task_artifacts.get(key, ()))
                     or any(ARTIFACT_MEDIA_TYPES.get(kind) in accepted for kind in kinds))

    def selectable_tasks(self, subject: "ApplicationAISubject | None" = None) -> tuple[str, ...]:
        """The applicable tasks offered for discovery and selection (#2093).

        ``applicable_tasks`` narrowed to those whose definition makes them selectable:
        what the seat offers and what select_task chooses among. A task named
        explicitly is checked against ``applicable_tasks`` alone.
        """
        return tuple(key for key in self.applicable_tasks(subject)
                     if self._selectable is None or key in self._selectable)

    def produces(self, task_key: str) -> tuple[str, ...]:
        """The artifact types ``task_key``'s contract declares; () where it declares none."""
        return self._task_artifacts.get(str(task_key or ""), ())

    def engines(self) -> tuple[str, ...]:
        """The engines a session's AI may run on, by profile_key, the default first."""
        return self._engines

    def call(self, runtime: Any, task_key: str, text: str, relay: Relay,
             context: Mapping[str, Any] | None = None,
             origin: Mapping[str, Any] | None = None, *,
             subject_reference: Mapping[str, Any] | None = None,
             coordinates: Mapping[str, Any] | None = None,
             engine: str | None = None,
             requested_by_task_run_id: str | None = None,
             subject: "ApplicationAISubject | None" = None) -> AITaskCall:
        """Run one available task on ai_app's live AI with ``text`` as its input.

        The AI's own sequence over its hosted commands: ``task`` opens the governed
        task (correlated, so its refusal is this call's), ``edit`` gives it the
        text as its prompt -- and ``context`` beside it, where the application
        supplies one: what its live object already holds (a database object's own
        definition, #1301), which the task's tools answer from -- ``run`` executes
        it. ``origin`` is the calling application's own place -- its run, the record
        a new record is parented to, its nesting and correlation
        (``RunLog.parent_context``) -- carried to the task as its ``origin_id``
        (#1305): what AI records of the run, the package it was sent and the
        result, is recorded under exactly that, and under nothing else. Every
        message ai_app emits about that task -- its projection after the edit,
        each event as it happens, the projection as it ended, or the refusal --
        goes to ``relay`` as emitted.

        ``subject_reference`` names the already-live governed subject at task
        creation. ``coordinates`` are its transient transport context on this
        same execution fabric, sent only with run and never persisted as identity.
        Neither input opens a subject or selects its owner.

        ``requested_by_task_run_id`` is the request run of the Workbench request that
        handed this request here (#1767), carried to the task unchanged so its
        execution evidence names the request it answers; never interpreted here.

        ``subject``, where the application gives its live subject, limits the call
        to ``applicable_tasks(subject)``: a task named is refused when it cannot
        deliver its answer there, and select_task is offered only those that can.

        Blocks only for the opening; call it off the thread reading commands, as
        any work that outlives a command runs.

        Returns:
            The call (``AITaskCall``), which relays the task's messages to ``relay``
            until it ends; its ``object_id`` is what ai_app's own cancel names.

        Raises:
            AIRequestError: When the task is not available to this application, or
                ai_app refuses to open it.
            AIUnavailableError: When ai_app cannot be launched or does not attach, or
                its transport stopped running before the call was registered.
        """
        key = str(task_key or "")
        if key and key not in self._task_keys:
            raise AIRequestError(
                f"AI task {key!r} is not available to this application; available: "
                f"{', '.join(self._task_keys) or 'none'}."
            )
        applicable = self.applicable_tasks(subject)
        if key and key not in applicable:
            raise AIRequestError(
                f"AI task {key!r} produces {', '.join(self.produces(key))}, which this "
                "subject does not accept."
            )
        # With none named, select_task chooses among the selectable ones only (#2093).
        offered = self.selectable_tasks(subject)
        if not key and not offered:
            raise AIRequestError("This application has no AI tasks available.")
        chosen = str(engine or "")
        if chosen and chosen not in self._engines:
            raise AIRequestError(
                f"AI engine {chosen!r} is not one of this installation's: "
                f"{', '.join(self._engines) or 'none'}."
            )
        if coordinates is not None and not subject_reference:
            raise AIRequestError("Hosted coordinates require a governed subject reference.")
        # What each task's answer may be is its own contract's (#1931): ai_app
        # hydrates the task with the artifact types its contract declares.
        transport = self._ai_app(runtime)
        # A task named runs as named; with none, ai_app chooses among this
        # application's tasks applicable to the subject (#1341, #1789). The engine
        # chosen for the session, where one is, runs both the choice and the task.
        request: dict[str, Any] = (
            {"command": "task", "task_key": key, "object": self._ai_object} if key
            else {"command": "task", "candidates": list(offered),
                  "object": self._ai_object})
        if chosen:
            request["profile_key"] = chosen
        if self.application_id is not None:
            # Who is asking: what the task's verified experience is recalled for (#1344).
            # No present_conversation (#2065): this is the automated and headless path,
            # which takes no part in a user's conversation; its execution, inputs,
            # outputs and errors stay in its run's records.
            request["application_id"] = self.application_id
        if subject_reference is not None:
            request["subject_reference"] = dict(subject_reference)
        if origin is not None:
            # The task's origin is a string fact (AITask.origin_id): the place, as text.
            request["origin_id"] = json.dumps(dict(origin), default=str)
        if requested_by_task_run_id:
            request["requested_by_task_run_id"] = str(requested_by_task_run_id)
        opened = transport.request(request)
        if "error" in opened:
            raise AIRequestError(str(opened["error"]))
        object_id = str((opened.get("opened") or {}).get("object") or "")
        if not object_id:
            raise AIRequestError("ai_app opened the task under no object.")
        task_call = AITaskCall(object_id, relay)
        # The opened answer first, before registration: until then nothing else reaches
        # the call, so this thread alone delivers it and it precedes any notice.
        task_call.deliver(opened)
        with self._guard:
            # Registered only against the transport its task was opened on, while this AI
            # still holds it running (#2364 R3): any later change reaches the call through
            # _watched; an earlier one leaves nothing to register against.
            registered = self._transport is transport and bool(self._ref)
            if registered:
                self._calls[task_call.object_id] = task_call
        if not registered:
            task_call.withdraw()
            raise AIUnavailableError("ai_app stopped running before the task could be followed.")
        changes: dict[str, Any] = {"prompt": text}
        if context is not None:
            changes["context"] = dict(context)
        sent = False
        try:
            transport.send({"command": "edit", "object": object_id, "changes": changes})
            transport.send({"command": "run", "object": object_id,
                            **({"coordinates": dict(coordinates)} if coordinates is not None else {})})
            sent = True
        finally:
            if not sent:
                # A send that failed after registration retires this call as run_to_end does
                # (#2549): withdrawn with no notice and its own registration released; the
                # send's own exception propagates unchanged.
                task_call.withdraw()
                with self._guard:
                    if self._calls.get(task_call.object_id) is task_call:
                        del self._calls[task_call.object_id]
        return task_call

    def seat(self, subject: ApplicationAISubject | None = None) -> dict[str, Any]:
        """This application's AI facts, for its projection (#1369).

        ``ai_tasks`` and ``ai_engines`` where it has tasks applicable to ``subject``
        (``applicable_tasks``, #1789). ``subject_reference`` where the subject states
        one (#1955): its own identity, as it gives it, so a live reference to it
        carries what it is beside where it is held. Nothing where none of these. A
        result returned to the subject (#1931) shows in the subject itself.
        """
        seat: dict[str, Any] = {}
        reference = subject.subject_reference() if subject is not None else None
        if reference:
            seat["subject_reference"] = dict(reference)
        # What is offered for selection (#2093): never an internal task.
        applicable = self.selectable_tasks(subject)
        if applicable:
            seat["ai_tasks"] = list(applicable)
            # The engines the reader may choose to run this session's AI on, the
            # installation's default first (#1341).
            seat["ai_engines"] = list(self._engines)
        return seat

    @staticmethod
    def origin(run_log: Any) -> dict[str, Any] | None:
        """This run's place for the task's evidence (#1305), or None where it has none.

        A run at its top level has no record to parent the task's evidence to, and an
        origin naming none is refused before the task runs; then no origin is sent,
        and ai_app records the evidence under its own run (#1323). No parent is ever
        made up.
        """
        if run_log is None:
            return None
        place = run_log.parent_context()
        if place.get("run_id") in (None, "") or place.get("parent_run_log_id") in (None, ""):
            return None
        return place

    def run_to_end(self, runtime: Any, task_key: str, text: str, *,
                   context: Mapping[str, Any] | None = None,
                   origin: Mapping[str, Any] | None = None,
                   subject_reference: Mapping[str, Any] | None = None,
                   coordinates: Mapping[str, Any] | None = None,
                   observe: Relay | None = None,
                   alive: Callable[[], bool] | None = None) -> dict[str, Any] | None:
        """Run one task (``call``) and wait for it to end; how it ended.

        Returns the task's own ended projection -- where it states its Run, the projection
        that states the Run finished (#2364) -- or ``{"status": "failed", "error"}`` for a
        refusal ai_app answered with no Run under way (``AITaskCall.outcome``). Each
        message also goes to ``observe``, where
        given. Returns None when no ending was heard: the transport to this AI's
        ai_app ended or this application closed (its transport-ending notice,
        ``_TRANSPORT_ENDED``), or -- where ``alive`` is given -- an application
        ``alive`` answers for stopped running. None is a transport outcome, never the
        execution's: how long a task may take is AI's (#1286, #2363).

        Stopping without an ending withdraws its call (``AITaskCall.withdraw``): no
        ``observe`` invocation is committed afterwards, while one committed before may
        still be executing -- or begin executing -- after this returns. It waits for
        neither that invocation nor any transport join. It notices that it should stop
        at its next poll (``_ALIVE_POLL_SECONDS``), once ``alive`` and this AI's own state
        have answered; how long they take to answer is not bounded here.

        Raises:
            AIRequestError: As ``call`` refuses.
            AIUnavailableError: When ai_app cannot be launched or does not attach.
        """
        heard = threading.Event()

        def relay(message: dict[str, Any]) -> None:
            # Whether it is the task's ending, or the transport's notice that no outcome
            # was heard (#2363), is the call's to say (AITaskCall.outcome, .ended): this
            # only wakes the wait for whatever it just heard.
            heard.set()
            if observe is not None:
                observe(message)

        task_call = self.call(runtime, task_key, text, relay, context=context, origin=origin,
                              **({"subject_reference": subject_reference}
                                 if subject_reference is not None else {}),
                              **({"coordinates": coordinates} if coordinates is not None else {}))
        try:
            while task_call.outcome is None:
                if heard.wait(_ALIVE_POLL_SECONDS):
                    heard.clear()
                if task_call.outcome is not None:
                    break
                if task_call.ended or self.ended() or (alive is not None and not alive()):
                    break
        finally:
            # However the wait ends -- an ending heard, or the caller giving up -- it is over:
            # its call is withdrawn and released (#2364), not left registered while its
            # observer still runs. An ending already relayed stands; a notice still owed is
            # not relayed.
            task_call.withdraw()
            with self._guard:
                if self._calls.get(task_call.object_id) is task_call:
                    del self._calls[task_call.object_id]
        # Empty where no ending was heard: the transport-ending notice, or a wait given up.
        return task_call.outcome

    def ended(self) -> bool:
        """Whether this invocation's already-open AI application has ended."""
        with self._guard:
            return self._transport is not None and self._transport.ended()

    def close(self) -> None:
        """The application stops serving: the ai_app it launched ends with it.

        The transports are closed first, joining their pumps -- except both pumps of a
        transport this is called from (an observer closing the AI it is told by,
        #2565): that close returns once the application is closed, and those pumps end
        by themselves; what they still hold reaches a retired call as nothing.
        Every call this AI still relays is then ended (#1900), as when its ai_app ends
        (``AITaskCall.transport_ended``, #1896), whether or not that closing completed:
        each routed request gets its ending
        and releases its cancellation registration. Only this AI's own calls -- another
        hosted object's AI on the same channel is its own ApplicationAI, untouched.
        No call's notice is waited for. An already-admitted launch may still attach after a
        closing that was interrupted (#2488, retained); a repeated close ends it.
        """
        try:
            self._transports.close_all()
        finally:
            # However the transports' closing ends -- interrupted included -- the state is
            # cleared, with no observer called under the lock, and the calls still
            # registered are settled; a repeated close completes what an interrupted one left.
            with self._guard:
                self._transport = None
                self._ref = ""
                self._ai_object = ""
                calls, self._calls = list(self._calls.values()), {}
            for task_call in calls:
                task_call.transport_ended()

    def _ai_app(self, runtime: Any) -> AppTransport:
        """This application's running ai_app, launched through its own transports if new.

        One instance for as long as this application serves (rey_bff's
        ``held_operation`` is the precedent); one that has ended is launched again.

        Launching is the transports' own (``AppTransports.application``): one instance
        per context, a concurrent caller handed the same transport. It runs with no
        lock of this AI held, since the transports tell their watchers -- ``_watched``
        among them -- on the launching thread (#2486). What is this AI's own is
        attaching to that transport, once: subscribing and opening its AI. That is
        serialized by the attach lock alone (#2488), taken before ``_guard`` and the
        transports' locks; ``_guard`` is held only to read and to record, never across
        the open request, so a message ahead of the answer, or the transport's end, is
        never held up by it. A transport is held only while the transports still list
        its ref as running.

        Raises:
            AIUnavailableError: When ai_app cannot be launched, does not attach, or
                opens no AI within the IO bound; an AIError raised meanwhile is raised
                as it was, and anything else that is not an AppError is raised as it
                was, after the attachment has been retired.
        """
        with self._guard:
            if (self._transport is not None and not self._transport.ended()
                    and any(getattr(one, "ref", "") == self._ref
                            for one in self._transports.held())):
                return self._transport
        try:
            ref, transport = self._transports.application(
                runtime, _AI_APPLICATION, _AI_OPERATION)
        except AppError as refused:
            raise AIUnavailableError(f"ai_app could not be launched: {refused}") from refused
        recorded = False
        unsubscribe: Optional[Callable[[], None]] = None
        with self._attaching:
            try:
                with self._guard:
                    running = not transport.ended() and any(
                        getattr(one, "ref", "") == ref for one in self._transports.held())
                    # Another call already attached this very transport: it is held, not
                    # reopened.
                    if self._transport is transport and running and self._ref == ref:
                        recorded = True
                        return transport
                    # An attempt that retired it, or the context that stopped running it, while
                    # this call waited: it is never subscribed to or opened again.
                    if not running:
                        raise AIUnavailableError(
                            "ai_app stopped running before its AI was attached.")
                    self._ai_object = ""
                unsubscribe = transport.subscribe(self._pushed)
                try:
                    answer = transport.request({"command": "open", "subject": _AI_SUBJECT,
                                                "identity": {"kind": "ai"}})
                except AIError:
                    raise
                except AppError as failed:
                    raise AIUnavailableError(
                        f"ai_app did not open its AI: {failed}") from failed
                opened = not (answer.get("error") or not answer.get("object")
                              or not isinstance(answer.get("projection"), dict))
                with self._guard:
                    # Recorded only while the transports still hold it running (#2364 R3):
                    # a change before this is in their running list; one after it is told
                    # to _watched, which runs once this section has recorded the ref.
                    if opened and any(getattr(one, "ref", "") == ref
                                      for one in self._transports.held()):
                        self._ai_object = str(answer["object"])
                        self._transport, self._ref = transport, ref
                        recorded = True
                        return transport
                if opened:
                    raise AIUnavailableError(
                        "ai_app stopped running before its AI was attached.")
                raise AIUnavailableError(str(answer.get("error") or "ai_app opened no AI."))
            finally:
                if not recorded:
                    # Retired with no lock of this AI but the attach lock held, whatever
                    # ended the attempt: closing tells the watchers too.
                    if unsubscribe is not None:
                        unsubscribe()
                    self._transports.close(ref)

    def _watched(self, running: Sequence[Any]) -> None:
        """End every call once this AI's ai_app is no longer running (#1896).

        The transports' own running list (``AppTransports.watch``) says when the
        launched ai_app has stopped running. No task it held can end by itself any
        more, so each call is told so, once (``AITaskCall.transport_ended``): its
        outcome is unknown, never a failure or a refusal (#2363). The ref is retired
        with them, so no call registers against it afterwards (#2364 R3). A requester
        never waits on an execution that has ended.
        """
        with self._guard:
            ref = self._ref
            # What is running now, asked of the transports under this lock: ``running`` is the
            # list as it stood when this was told, and a telling can reach here after a newer
            # ref was attached (#2364). A ref still running is not ended by a late telling.
            if not ref or any(getattr(one, "ref", "") == ref
                              for one in self._transports.held()):
                return
            self._ref = ""
            calls, self._calls = list(self._calls.values()), {}
        for task_call in calls:
            task_call.transport_ended()

    def _pushed(self, message: dict[str, Any]) -> None:
        """Relay only messages of a task this caller opened.

        The AI's own identity comes exclusively from its correlated open answer.
        Unrelated objects on the retained application's channel cannot select it.

        Each message goes to the call that opened its task (``AITaskCall``), which
        relays it unless it has ended; a call that has ended is released (#2364), so
        what ai_app emits for that object afterwards reaches no one -- even where its
        observer failed on the ending, which the call has already recorded. An
        operation's error is not an ending and releases nothing.
        """
        if not isinstance(message, Mapping):
            return
        object_id = str(message.get("object") or "")
        with self._guard:
            task_call = self._calls.get(object_id)
        if task_call is None:
            return
        try:
            task_call.deliver(message)
        finally:
            if task_call.ended:
                with self._guard:
                    if self._calls.get(object_id) is task_call:
                        del self._calls[object_id]
