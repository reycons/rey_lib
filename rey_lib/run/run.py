"""
Execution and StepExecution: one execution, identified by the manifest row that records it.

:class:`Execution` is the complete class of one execution -- its identity,
lifecycle, outcome, own output, place in a tree, observation and settlement --
and the owner of the ``SUCCEEDED``, ``FAILED`` and ``ABORTED`` statuses.
:class:`StepExecution` derives from it and is the individual-step execution: one
attempt of a Workflow step. It adds what only that is -- the execution context a
step's handler receives (``apply``, ``data``, ``metadata``, ``log``), the step's
place in its log, the attempt itself (:meth:`~StepExecution.execute`,
:meth:`~StepExecution.not_released`) (user, 2026-10-16; backlog
console.workflow_map; the names ``AppExecute`` and ``Run`` are retired, #2849).

A run exists because a row exists. ``Execution.start`` inserts into
``control.run_manifest``, the database generates ``run_manifest_id``, and that
value *is* the Run identity -- the application calls it ``run_id``. There is no
separately minted id and no translation table: one value, two vocabularies, and
the procedure map binding is the only place the two names meet.

That is what makes a finished run knowable. Before this, a run was reconstructed
by reading its JSONL log, so a run whose log was unreachable was unreachable
itself, and a client had to carry a path to ask about one. The durable row
outlives the process, so a poll that arrives after the process is gone is
answered from the row rather than failing.

The active run and its stdout (#1311)
-------------------------------------
Execution owns the identity, lifecycle, settlement, output, observers and child
executions of each run. StepExecution inherits these responsibilities and adds the
inputs and behavior of an application step. A child owns its
own output; the parent receives notifications and projects the child without
copying its output. The application's objects decide what is logged and write
their output to their own run (:meth:`Execution.write`).
:meth:`Execution.projection` is the live run as this object holds it -- identity
and parent, lifecycle status and timestamps, detail, error and artifacts, and the
stdout after a cursor with the cursor that follows it.

What this is not
----------------
Not a reader of execution evidence. It does not interpret log records, count
steps or derive metrics: a workflow's progress, current step and step metrics
are the Workflow's own projection. Nor does it reconstruct a historical run:
:meth:`open` answers a finished run from its manifest row alone, and telling a
caller the run has finished needs only that row.

Layering
--------
``rey_lib.run`` owns the Run domain, and two shortcuts are prohibited: it must
not reach the DB adapter directly, and ``rey_lib.logs`` must not reach up into
it. So the manifest is reached through ``Control`` -- the same chain every other
control operation uses -- and nothing in the logging layer imports this module.

Execution of a workflow step (backlog 950)
------------------------------------------
A Workflow creates one child Run for every WorkflowStep it releases, under the
parent Run it was given. The child Run is the step's execution instance: it
executes the step's bound operation (:meth:`execute`), or records the step as
skipped (:meth:`skip`), and finishes its own lifecycle with ``SUCCEEDED``,
``FAILED`` or ``SKIPPED``. It is the execution context the operation's handler
receives -- ``apply``, ``data`` and ``metadata`` -- and a child Run works in its
parent's ``data`` and ``metadata``, so what one step writes a later step under
the same parent reads.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any, Callable, Optional

from rey_lib.errors.error_utils import (
    AppError,
    ConfigError,
    DatabaseError,
    build_safe_error_payload,
)
from rey_lib.logs import (
    log_step_end,
    log_step_failure,
    log_step_start,
    monotonic_ms,
)

__all__ = ["Execution", "StepExecution"]

#: The reason recorded for a NOT RUN step.
NOT_RELEASED = "not released"


class Execution:
    """One execution: an identity, a lifecycle, an outcome, an output and its place in a tree.

    An execution has exactly one identity -- the manifest row that records it --
    and one lifetime, and it is the single owner of what happened in it: its
    status and timestamps, its detail, error and artifacts, its own output, the
    executions it owns and the one that owns it, who observes it, and its
    settlement.

    The class is complete on its own and is the single owner of the statuses an
    execution passes through. :class:`StepExecution` derives from it and inherits all
    of it. The module-level status names are bindings to the constants defined here.
    """

    #: The status an execution has from the moment it is recorded.
    RUNNING = "RUNNING"
    #: The terminal statuses an execution is settled with (:meth:`finish`).
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    #: An execution its application abandoned, by the termination policy its entry
    #: point declared.
    ABORTED = "ABORTED"
    #: A step released for execution and then skipped.
    SKIPPED = "SKIPPED"
    #: A step that received a Run record without being released for execution.
    NOT_RUN = "NOT RUN"
    #: Historical terminal values retained for reading existing manifests.
    ROLLED_BACK = "ROLLED_BACK"
    PARTIAL_ROLLBACK = "PARTIAL_ROLLBACK"

    NONTERMINAL = frozenset({RUNNING})
    OUTCOMES = frozenset({SUCCEEDED, FAILED, ABORTED, SKIPPED, NOT_RUN})
    HISTORICAL = frozenset({ROLLED_BACK, PARTIAL_ROLLBACK})
    TERMINAL = OUTCOMES | HISTORICAL

    def __init__(
        self,
        *,
        run_id: int,
        control: Any,
        subject_type: str = "",
        subject_id: str = "",
        subject_name: str = "",
        app_name: str = "",
        parent_run_id: Optional[int] = None,
        settings: Optional[dict[str, Any]] = None,
        status: str = RUNNING,
        started_at: str = "",
        finished_at: str = "",
        parent: Optional["Execution"] = None,
    ) -> None:
        """Bind an identity to the Control that recorded it.

        Constructed by :meth:`start` or :meth:`open` rather than directly: an
        execution without a manifest row behind it has an identity nothing else
        can resolve.

        Parameters
        ----------
        run_id : int
            The manifest's ``run_manifest_id``.
        control : Any
            The ``Control`` this execution reaches its manifest through.
        subject_type, subject_id, subject_name : str
            What ran -- kind, identifier and display name. Creation facts,
            supplied by the launch site, never recovered later from evidence.
        app_name : str
            The executing owner, which is not the subject.
        parent_run_id : int | None
            The execution this one belongs to, for a child execution.
        settings : dict | None
            The launch request, recorded once at creation.
        status, started_at, finished_at : str
            Lifecycle facts as the manifest holds them.
        parent : Execution | None
            The execution that owns this one, for a child execution. It is the owner
            this one answers to; the parent holds this one only once :meth:`start`
            registers it, after the execution is complete.
        """
        self.run_id = int(run_id)
        self._control = control
        self.subject_type = subject_type
        self.subject_id = subject_id
        self.subject_name = subject_name
        self.app_name = app_name
        self.parent_run_id = parent_run_id
        self.settings = dict(settings or {})
        self.status = status
        self.started_at = started_at
        self.finished_at = finished_at
        #: The outcome, besides the terminal ``status``: what happened, why it
        #: failed, what it produced and the STEP_FAILURE record id when the step
        #: failed in execution. Only the settlement (:meth:`finish`) sets them.
        self.detail: str = ""
        self.error: Optional[str] = None
        self.artifacts: list[Any] = []
        self.failure_record_id: Any = None
        #: This execution's own output, in the order it was written. A child's is
        #: its own and is never its parent's.
        self._stdout: list[str] = []
        #: Orders the threads that write output, observe, and project: the
        #: objects writing and the reader projecting are on different threads. It
        #: guards the output, the observers and the children together.
        self._stdout_guard = threading.Lock()
        #: Orders settlement: the first valid terminal settlement stands, and a
        #: later attempt finds the status already terminal.
        self._lifecycle = threading.Lock()
        #: The executions this one owns, in the order they started, and the one
        #: that owns this one (``start(parent=...)``): a parent projects its
        #: children, each with its own identity and output.
        self._children: list["Execution"] = []
        self._parent: Optional["Execution"] = parent
        #: Told after every write to, and settlement of, this execution or any it
        #: owns (:meth:`observe`).
        self._observers: list[Callable[["Execution"], None]] = []

    def __repr__(self) -> str:
        """Identify the execution by its class, id, subject and status."""
        return (f"{type(self).__name__}(run_id={self.run_id}, subject={self.subject_type}:"
                f"{self.subject_id}, status={self.status})")

    # -- creation -----------------------------------------------------------

    @classmethod
    def start(
        cls,
        control: Any,
        *,
        subject_type: str,
        subject_id: str,
        subject_name: str = "",
        app_name: str = "",
        parent_run_id: Optional[int] = None,
        settings: Optional[dict[str, Any]] = None,
        parent: Optional["Execution"] = None,
        **construction: Any,
    ) -> "Execution":
        """Record a starting execution and return it, carrying the id it was given.

        Recording is what creates the identity, so this is the first thing a
        launch does and everything downstream receives the result. A failure
        here is a failure to start: there is no id to run under, so it raises
        rather than degrading to an unrecorded execution. The instance is built
        by ``cls`` with the constructor keywords above, ``parent`` included, and
        the ``construction`` inputs its class declares, and is registered with its
        parent only once it is built: a parent never holds an execution its class
        has not finished constructing. When a class cannot construct the execution
        it was recorded as, one required ``FAILED`` settlement is attempted through
        Control and the construction error is raised. A ``ConfigError`` or
        ``DatabaseError`` refusing that attempt is added as a note to the
        construction error, which stays the raised error, and the manifest may be
        left ``RUNNING``; any other error, or a second interrupt, while settling is
        raised with the construction error as its context.

        Parameters
        ----------
        control : Any
            The ``Control`` for this installation's control database.
        subject_type : str
            What kind of thing ran: ``workflow``, ``pipeline``, ``app``.
        subject_id : str
            Its identifier, stable across runs of the same subject.
        subject_name : str
            Display name; falls back to ``subject_id``.
        app_name : str
            The executing owner application.
        parent_run_id : int | None
            The parent execution, by identity, for a child execution.
        settings : dict | None
            The launch request as configured.
        parent : Execution | None
            The execution that owns the one started. The child records
            ``parent.run_id`` as its ``parent_run_id``, the parent holds and
            projects it, and the parent's observers are told of what happens in it.
        **construction : Any
            The construction inputs of the class started, by keyword. They are the
            inputs only that class has -- the typed keyword-only parameters of its own
            constructor -- and reach it unchanged, after the run id this call records
            and with the keywords above. A class that declares none is given none.

        Returns
        -------
        Execution
            The started execution, with ``run_id`` set from the manifest.

        Raises
        ------
        DatabaseError
            If the execution could not be recorded, and therefore has no identity.
        """
        if parent is not None:
            parent_run_id = parent.run_id
        run_id = int(control.create_run_manifest(
            subject_type=subject_type,
            subject_id=subject_id,
            subject_name=subject_name or subject_id,
            app_name=app_name,
            parent_run_id=parent_run_id,
            settings=settings,
            required=True,
        ))
        constructed = False
        try:
            execution = cls(
                run_id=run_id,
                control=control,
                subject_type=subject_type,
                subject_id=subject_id,
                subject_name=subject_name or subject_id,
                app_name=app_name,
                parent_run_id=parent_run_id,
                settings=settings,
                parent=parent,
                **construction,
            )
            constructed = True
        finally:
            if not constructed:
                # The identity is recorded, so it is settled: one required attempt
                # through the settlement Control already owns. The construction
                # error stays the primary one; a Control failure is noted on it, and
                # any other error raised here is raised with it as its context.
                original = sys.exception()
                try:
                    control.finish_run_manifest(run_id, Execution.FAILED, required=True)
                except (ConfigError, DatabaseError) as unsettled:
                    original.add_note(
                        f"execution {run_id} could not be settled {Execution.FAILED}: "
                        f"{type(unsettled).__name__}: {unsettled}")
        if parent is not None:
            # The parent owns its child executions: it holds and projects them, and
            # holds this one only now that its class has finished constructing it.
            parent.register_child(execution)
        return execution

    def register_child(self, child: "Execution") -> None:
        """Hold ``child`` as an execution this one owns, after the order of those it holds.

        The one way an execution gains a child: the owner changes its own state, and
        :meth:`start` calls it only once the class of ``child`` has finished
        constructing it. A held child is projected (:meth:`projection`) and its
        writes and settlement tell this execution's observers. Nothing is held, and
        nothing is changed, when ``child`` is refused.

        Parameters
        ----------
        child : Execution
            The fully constructed execution that records this one as its owner.

        Raises
        ------
        TypeError
            If ``child`` is not an execution.
        ValueError
            If ``child`` is this execution, does not record this execution as its
            owner (it is unbound, or another execution owns it, whatever the
            identity of that one), or is already held.
        """
        if not isinstance(child, Execution):
            raise TypeError(f"an execution's child is an Execution, not {type(child).__name__}")
        with self._stdout_guard:
            if child is self:
                raise ValueError(f"execution {self.run_id} cannot be its own child")
            if child._parent is not self:
                raise ValueError(
                    f"execution {child.run_id} does not record execution {self.run_id} "
                    f"as its owner")
            if any(held is child for held in self._children):
                raise ValueError(
                    f"execution {child.run_id} is already a child of execution {self.run_id}")
            self._children.append(child)

    @classmethod
    def open(cls, control: Any, run_id: int) -> Optional["Execution"]:
        """Return the durable execution for ``run_id``, or None if it was never recorded.

        No process, no log path and no evidence: the row is the whole answer.
        This is what a poll falls through to once the live execution is gone, and
        keeping it to the row is why a finished execution stays knowable for as
        long as the manifest keeps it. The manifest's timestamps are rendered as
        ISO text, and an absent one as an empty string.

        Parameters
        ----------
        control : Any
            The ``Control`` for this installation's control database.
        run_id : int
            The manifest's ``run_manifest_id``.

        Returns
        -------
        Execution | None
            The reconstructed execution, or None when none was recorded.
        """
        row = control.get_run_manifest(int(run_id))
        if not row:
            return None
        started_at, finished_at = (
            "" if value is None
            else value.isoformat() if callable(getattr(value, "isoformat", None))
            else str(value)
            for value in (row.get("started_at"), row.get("finished_at"))
        )
        return cls(
            run_id=int(row.get("run_manifest_id") or run_id),
            control=control,
            subject_type=str(row.get("subject_type") or ""),
            subject_id=str(row.get("subject_id") or ""),
            subject_name=str(row.get("subject_name") or ""),
            app_name=str(row.get("app_name") or ""),
            parent_run_id=row.get("parent_run_manifest_id"),
            settings=row.get("settings") or {},
            status=str(row.get("status") or ""),
            started_at=started_at,
            finished_at=finished_at,
        )

    # -- settlement ---------------------------------------------------------

    @classmethod
    def settle_ended(cls, control: Any, process_id: Optional[int] = None,
                     status: str = "ABORTED") -> int:
        """Settle the RUNNING Runs of processes that have ended; answer how many (#3181).

        A Run is settled only where it records this installation, this process
        domain and a process that is certainly not the one now holding its id.
        Everything missing or unreadable is left as it is. The Run is opened
        again after that is known, and settled only if still running.
        ``process_id`` narrows the search to one process whose exit was seen.
        """
        from rey_lib.run.process import Process

        installation = getattr(control, "installation_id", None)
        me = None if installation is None else Process.identity(os.getpid())
        if me is None:
            return 0
        rows = control.find_run_manifest(status=cls.RUNNING, process_domain=me[0],
                                         process_id=process_id, limit=10000)
        settled = 0
        for row in rows:
            pid, started = row.get("process_id"), row.get("process_started")
            if (row.get("installation_id") != installation
                    or row.get("process_domain") != me[0] or not pid or not started
                    or (process_id is not None and int(pid) != process_id)):
                continue
            now = Process.identity(int(pid))
            if now is None or now[1] == started:
                continue
            execution = cls.open(control, int(row["run_manifest_id"]))
            if execution is not None and execution.status == cls.RUNNING:
                execution.finish(status)
                settled += 1
        return settled

    def finish(
        self,
        status: str,
        finished_at: Optional[str] = None,
        *,
        error: Optional[str] = None,
        detail: str = "",
        artifacts: Optional[list[Any]] = None,
        failure_record_id: Any = None,
    ) -> None:
        """Record the terminal status, after which the live execution may disappear.

        Written before the live execution is released, so there is never a moment
        when neither it nor the manifest can answer for this id. The settlement is
        a change observers hold a display of, as a write is: they are told after
        the status is recorded, so what they read is the outcome.

        A status outside :attr:`OUTCOMES` -- RUNNING, a historical status the
        execution never produces, or a word it does not declare -- raises
        ``ValueError`` before the lock and before anything is written.

        The first valid terminal settlement stands. An execution already in a
        terminal status refuses any later attempt, even with the same status:
        nothing is written, changed or announced, and the attempt is reported once
        as a lifecycle violation. A settlement that could not be persisted is not
        a settlement, and leaves the execution open to a valid one.

        The settlement carries the whole outcome: the execution holds it only from
        an accepted settlement, so a refused or unpersisted one leaves ``error``,
        ``detail``, ``artifacts`` and ``failure_record_id`` as they were. The
        outcome is taken (``artifacts`` read in full) before anything is persisted,
        so an argument that cannot be taken raises and settles nothing; the
        execution keeps the items it was given in a list of its own, and a
        projection hands out a new list of those items.

        Parameters
        ----------
        status : str
            The terminal status supplied by the executing owner. Common examples
            are ``SUCCEEDED``, ``FAILED`` and ``ABORTED``; an application step can
            also supply a step status such as ``SKIPPED``.
        finished_at : str | None
            When it ended; the database stamps the current time when omitted.
        error : str | None
            Why it failed, when it did.
        detail : str
            What happened, in the executing owner's words.
        artifacts : list | None
            What it produced.
        failure_record_id : Any
            The STEP_FAILURE record id when the step failed in execution.
        """
        if status not in self.OUTCOMES:
            raise ValueError(
                f"Run {self.run_id}: {status!r} is not an outcome an execution settles as; "
                f"expected one of {sorted(self.OUTCOMES)}")
        with self._lifecycle:
            settled = self.status in self.TERMINAL
        if not settled:
            # A settled run is refused before its outcome is touched. Otherwise the
            # artifacts are taken before anything is written, so that an argument that
            # cannot be taken is not a settlement. As a future holds its result, the
            # execution keeps the items it was given, in a list of its own.
            held = list(artifacts or [])
            with self._lifecycle:
                # An attempt that prepared while another settled finds it settled here.
                settled = self.status in self.TERMINAL
                if not settled:
                    self._control.finish_run_manifest(
                        self.run_id, status, finished_at=finished_at, required=True)
                    # The status last: whoever reads a terminal status reads the whole outcome.
                    self.error = error
                    self.detail = detail
                    self.artifacts = held
                    self.failure_record_id = failure_record_id
                    if finished_at:
                        self.finished_at = finished_at
                    self.status = status
        if settled:
            AppError(
                f"Run {self.run_id} is already settled as {self.status}; "
                f"a second settlement ({status}) was refused"
            ).report(f"run {self.run_id} settled again", source=__name__)
            return
        self.notify(self)

    # -- output and observation ---------------------------------------------

    def write(self, text: str) -> None:
        """Append ``text`` to this execution's own output, and tell its observers.

        Called by the objects executing in it, and by whatever carries the output
        of a process it owns. Nothing is copied to a parent; the parent is told,
        because it owns this one.

        Parameters
        ----------
        text : str
            Output, exactly as it was written; an empty string changes nothing.
        """
        if not text:
            return
        with self._stdout_guard:
            self._stdout.append(str(text))
        self.notify(self)

    def observe(self, observer: Callable[["Execution"], None]) -> None:
        """Be told after every write to, and settlement of, this execution or any it owns.

        ``observer`` receives the execution that changed. It is told on the thread
        that wrote or settled it and must not write output or settle the execution
        itself. One that raises is detached (:meth:`unobserve`), then reported once.
        The same ``observer`` observing twice is told twice.

        Parameters
        ----------
        observer : Callable[[Execution], None]
            What to tell.
        """
        with self._stdout_guard:
            self._observers.append(observer)

    def unobserve(self, observer: Callable[["Execution"], None]) -> None:
        """Stop telling ``observer``: removes one observation of it.

        An ``observer`` that is not observing changes nothing, so saying it again
        is harmless.

        Parameters
        ----------
        observer : Callable[[Execution], None]
            What was passed to :meth:`observe`.
        """
        with self._stdout_guard:
            if observer in self._observers:
                self._observers.remove(observer)

    def notify(self, changed: "Execution") -> None:
        """Tell this execution's observers, then its owner's, that ``changed`` changed.

        An observer that raises is detached and reported once; the observers after
        it and the owner are still told.

        Parameters
        ----------
        changed : Execution
            The execution that was written to or settled: this one or one it owns.
        """
        with self._stdout_guard:
            observers = list(self._observers)
        for observer in observers:
            try:
                observer(changed)
            except Exception as exc:  # noqa: BLE001 -- an observer is external behaviour
                self.unobserve(observer)
                error = AppError(f"Run {self.run_id}: an output observer failed.")
                error.__cause__ = exc
                error.report(f"run {self.run_id} output observer", source=__name__)
        if self._parent is not None:
            self._parent.notify(changed)

    # -- reporting ----------------------------------------------------------

    def state(self) -> dict[str, Any]:
        """Return this execution's durable state, in the shape a reader polls for.

        The durable facts only. A finished execution reports what its manifest
        holds. Read under the settlement's lock, so a settlement is read whole or
        not at all.
        """
        with self._lifecycle:
            status, finished_at = self.status, self.finished_at
        return {
            "run_id":        self.run_id,
            "found":         True,
            "live":          False,
            "status":        status,
            "subject_type":  self.subject_type,
            "subject_id":    self.subject_id,
            "subject_name":  self.subject_name,
            "app_name":      self.app_name,
            "parent_run_id": self.parent_run_id,
            "settings":      dict(self.settings),
            "started_at":    self.started_at,
            "finished_at":   finished_at,
        }

    def rollback_available(self) -> bool:
        """Whether this execution currently offers rollback of its governed file changes.

        The execution owns lifecycle eligibility; Control's existing file-history
        read answers whether mutations remain. Preview and reversal still belong
        to FileManifest/Rollback, never to a Tree row or this execution object.
        """
        # A rollback may outlive the manifest snapshot used to open this execution.
        # Re-read the durable lifecycle before offering or accepting an action.
        row = self._control.get_run_manifest(self.run_id)
        if not row or row.get("status") not in (self.SUCCEEDED, self.FAILED, self.ABORTED):
            return False
        return bool(self._control.request_file_rollback(run_id=self.run_id))

    def projection(self, cursor: Optional[int] = None) -> dict[str, Any]:
        """Return the execution as this object holds it, with its output after ``cursor``.

        The durable facts of :meth:`state`, the detail, error and artifacts, and
        its own output: ``stdout`` is what was written after ``cursor`` (all of it
        when ``cursor`` is None) and ``stdout_cursor`` is the end of the output
        available now, which is the cursor the next read passes. The cursor is an
        offset into this execution's output, not a record id. A finished execution
        still held keeps its final output; one answered by :meth:`open` has none.
        Rollback availability is not part of it: ask :meth:`rollback_available`.

        Parameters
        ----------
        cursor : int | None
            How much of this execution's output the reader already has.

        Returns
        -------
        dict[str, Any]
            ``{**state(), "detail", "error", "artifacts", "stdout", "stdout_cursor",
            "children"}`` -- ``children`` is each execution this one owns, as that
            execution projects itself (all of its output), in the order they started.

        Raises
        ------
        AppError
            When ``cursor`` is negative or past the end of this execution's output:
            a position it never handed out.
        """
        with self._stdout_guard:
            output = "".join(self._stdout)
            children = list(self._children)
        start = 0 if cursor is None else int(cursor)
        if start < 0 or start > len(output):
            raise AppError(
                f"Run {self.run_id}: stdout cursor {start} is outside its output "
                f"(0..{len(output)})."
            )
        # The durable facts and the outcome are read together under the settlement's
        # lock: a settlement is read whole or not at all. The list of artifacts handed out
        # is a new one holding the held items, so it is never this execution's own list.
        with self._lifecycle:
            status, finished_at = self.status, self.finished_at
            detail, error = self.detail, self.error
            artifacts = list(self.artifacts)
        return {
            **self.state(),
            "status":        status,
            "finished_at":   finished_at,
            "detail":        detail,
            "error":         error,
            "artifacts":     artifacts,
            "stdout":        output[start:],
            "stdout_cursor": len(output),
            "children":      [child.projection() for child in children],
        }


#: The module-level names of the statuses Execution owns, for the modules that
#: import them: bindings to the class constants, not second definitions.
SUCCEEDED = Execution.SUCCEEDED
FAILED = Execution.FAILED
ABORTED = Execution.ABORTED
SKIPPED = Execution.SKIPPED
NOT_RUN = Execution.NOT_RUN


class StepExecution(Execution):
    """The execution of one attempt of a Workflow step: the individual-step Execution.

    Everything an execution is -- its identity, lifecycle, outcome, own output, place in a
    tree, observation, settlement and reporting -- is :class:`Execution`'s and is inherited.
    What this class adds is what only a step attempt has: the execution context a step's
    handler receives (``apply``, ``data``, ``metadata``, ``log``), the step's place in its
    log, and the attempt itself (:meth:`execute`, :meth:`not_released`). The step and its
    direction keep their own ownership; this holds the attempt.
    """

    def __init__(
        self,
        *,
        run_id: int,
        control: Any,
        subject_type: str = "",
        subject_id: str = "",
        subject_name: str = "",
        app_name: str = "",
        parent_run_id: Optional[int] = None,
        settings: Optional[dict[str, Any]] = None,
        status: str = Execution.RUNNING,
        started_at: str = "",
        finished_at: str = "",
        parent: Optional["StepExecution"] = None,
        log: Any = None,
        apply: Optional[bool] = None,
        data: Optional[dict[str, Any]] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        """Construct the execution, then the state only an application operation has.

        Parameters
        ----------
        run_id : int
            The manifest's ``run_manifest_id``.
        control : Any
            The ``Control`` this run reaches its manifest through.
        subject_type, subject_id, subject_name : str
            What ran -- kind, identifier and display name. Creation facts,
            supplied by the launch site, never recovered later from evidence.
        app_name : str
            The executing owner, which is not the subject.
        parent_run_id : int | None
            The run this one belongs to, for a child execution.
        settings : dict | None
            The launch request, recorded once at creation.
        status, started_at, finished_at : str
            Lifecycle facts as the manifest holds them.
        parent : StepExecution | None
            The Run that owns this one, for a child execution. A child works in its
            parent's ``apply``, ``data``, ``metadata`` and ``log``: they are its own
            from construction, before its parent holds it.
        log, apply, data, metadata
            Its execution inputs, where its launcher holds them apart from any parent
            Run (#2340), the same objects and not copies. A Run with a parent works in
            its parent's; one given none keeps its own initial ones.
        """
        super().__init__(
            run_id=run_id,
            control=control,
            subject_type=subject_type,
            subject_id=subject_id,
            subject_name=subject_name,
            app_name=app_name,
            parent_run_id=parent_run_id,
            settings=settings,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            parent=parent,
        )
        #: The execution context a step's handler receives (backlog 950).
        #: False is a dry run. A child Run started with ``parent`` works in its
        #: parent's ``data`` and ``metadata``: what one step writes, a later
        #: step under the same parent reads. They are the same objects, not copies.
        self.apply: bool = (
            parent.apply if parent is not None else False if apply is None else apply)
        self.data: dict[str, Any] = (
            parent.data if parent is not None else {} if data is None else data)
        self.metadata: dict[str, Any] = (
            parent.metadata if parent is not None else {} if metadata is None else metadata)
        #: The RunLog this run's records are written through. A child Run
        #: started with ``parent`` writes through its parent's.
        self.log: Any = parent.log if parent is not None else log
        #: The batch step this Run's step opened, and closes (#1989). This Run's
        #: own: steps of a parallel group are open at once on one Control.
        self.batch_step_id: Optional[int] = None
        #: Where this Run's step stands (#1989): its sequence in the direction,
        #: and the nest level and parent record its records are written at.
        self.step_sequence: Optional[int] = None
        self.log_nest_level: int = 0
        self.log_parent_run_log_id: Optional[int] = None

    # -- creation -----------------------------------------------------------

    @classmethod
    def start(
        cls,
        control: Any,
        *,
        subject_type: str,
        subject_id: str,
        subject_name: str = "",
        app_name: str = "",
        parent_run_id: Optional[int] = None,
        settings: Optional[dict[str, Any]] = None,
        parent: Optional["StepExecution"] = None,
        log: Any = None,
        apply: Optional[bool] = None,
        data: Optional[dict[str, Any]] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> "StepExecution":
        """Record a starting run and return it, with the execution inputs it works in.

        :meth:`Execution.start` records the run, builds it with its parent and
        registers it with the parent once it is built. A child Run works in its
        parent's ``apply``, ``data``, ``metadata`` and ``log`` from construction; a
        Run whose launcher holds them apart from any parent is given them here
        (#2340).

        Parameters
        ----------
        control, subject_type, subject_id, subject_name, app_name, parent_run_id, settings
            As for :meth:`Execution.start`.
        parent : StepExecution | None
            The parent Run of a child execution. The child records
            ``parent.run_id`` as its ``parent_run_id``, and works in the
            parent's ``apply``, ``data``, ``metadata`` and ``log``.
        log, apply, data, metadata
            Its execution inputs, where its launcher holds them apart from any
            parent Run (#2340): the RunLog it writes through, whether it applies,
            and the ``data`` and ``metadata`` it works in -- the same objects, not
            copies. Not given, it keeps its own initial ones.

        Returns
        -------
        StepExecution
            The started run, with ``run_id`` set from the manifest.

        Raises
        ------
        DatabaseError
            If the run could not be recorded, and therefore has no identity.
        ValueError
            When execution inputs are given together with ``parent``, whose inputs a
            child works in. Nothing is recorded in that case.
        """
        given = {name: value for name, value in (("log", log), ("apply", apply),
                                                 ("data", data), ("metadata", metadata))
                 if value is not None}
        if parent is not None and given:
            raise ValueError("A child Run works in its parent's execution inputs; "
                             f"{sorted(given)} cannot also be given.")
        run = super().start(
            control,
            subject_type=subject_type,
            subject_id=subject_id,
            subject_name=subject_name,
            app_name=app_name,
            parent_run_id=parent_run_id,
            settings=settings,
            parent=parent,
            **given,
        )
        return run

    # -- step execution (backlog 950) ---------------------------------------

    def execute(
        self,
        step: Any,
        ctx: Any,
        *,
        sequence: int,
        workflow_name: str,
    ) -> None:
        """Execute a released WorkflowStep's bound operation, then finish this Run.

        The canonical execution boundary of an application operation: the
        step's approved implementation is called with this Run as its execution
        context and with the step itself, whose parent process holds the
        application configuration; any exception it raises is caught here, reported through
        AppError, recorded as STEP_FAILURE and STEP_END failed, and finishes
        this Run ``FAILED``. It does not escape. A returned result's status
        finishes it ``FAILED`` (``failed``), ``SKIPPED`` (``skipped``) or
        ``SUCCEEDED``. The indent level is the Workflow's, set before this is
        called; the step records go through the existing logging unchanged.

        Parameters
        ----------
        step : WorkflowStep
            The released step: its implementation, settings, id and label.
        ctx : Any
            Resolved application context, the implementation's domain input.
        sequence : int
            The step's sequence, assigned by the Workflow.
        workflow_name : str
            The workflow running the step, for records and messages.
        """
        run_log = self.log
        step_name = step.label or step.id
        # One monotonic mark, read again at whichever STEP_END the step reaches.
        step_started = time.monotonic()
        status = SUCCEEDED
        error_text: Optional[str] = None
        detail = ""
        artifacts: list[Any] = []
        failure_record_id: Any = None
        # Handler, lifecycle, file and result evidence sits beneath STEP_START, at
        # this Run's own position (#1989).
        self._open_step(run_log, step, step_name, sequence)
        try:
            # The canonical step itself goes too: what its operation needs
            # of its application's configuration is its parent process's
            # (step.process.config), already hydrated (backlog 947).
            from rey_lib.db.connection import workflow_connections

            with workflow_connections(ctx, step):
                result = step.implementation(ctx, run_log, step.settings, self, step)
        except Exception as exc:  # noqa: BLE001 — canonical execution boundary
            error_payload = build_safe_error_payload(
                exc,
                message=f"workflow '{workflow_name}' step '{step.id}' failed",
                failed_step_id=step.id,
                failed_step_name=step_name,
                failed_step_sequence=sequence,
            )
            failure_message = str(error_payload["message"])
            # Handled -- recorded, and settled as a failed Run rather
            # than raised -- so reported here (rule 79).
            error = exc if isinstance(exc, AppError) else AppError(
                f"workflow '{workflow_name}' step '{step.id}' failed")
            if error is not exc:
                error.__cause__ = exc
            error.report(
                f"workflow '{workflow_name}' step '{step.id}'", source=__name__
            )
            failure_record_id = log_step_failure(run_log, run=self, **error_payload)
            log_step_end(run_log, step_name, "failed", message=failure_message,
                         batch_step_id=self.batch_step_id, run=self,
                         duration_ms=monotonic_ms(step_started))
            error_text = failure_message
            status = FAILED
        except SystemExit as ended:
            # An exit is not an error to convert, but it does end this step: the Execution
            # this boundary owns settles as the process boundary reads the same exit
            # (Terminated carries its status; any other exit is FAILED on a non-zero code,
            # otherwise SUCCEEDED), and the exit continues unchanged.
            exit_status = getattr(ended, "status", None) or (FAILED if ended.code else SUCCEEDED)
            exit_error = (f"workflow '{workflow_name}' step '{step.id}' ended by exit "
                          f"status {ended.code}." if exit_status == FAILED else None)
            # The step's own end is recorded, and the batch step it opened closed, as for
            # every other ending. What cannot be persisted is reported and is not raised in
            # the exit's place: the Execution then holds no settlement it did not write.
            # The batch step's close and the settlement are separately fallible: each is
            # attempted once, whichever way the other went.
            try:
                log_step_end(run_log, step_name,
                             "ok" if exit_status == SUCCEEDED else exit_status.lower(),
                             message=exit_error or "", batch_step_id=self.batch_step_id,
                             run=self, duration_ms=monotonic_ms(step_started))
            except (AppError, OSError, RuntimeError) as unclosed:
                unrecorded = unclosed if isinstance(unclosed, AppError) else AppError(
                    f"workflow '{workflow_name}' step '{step.id}' end could not be recorded")
                if unrecorded is not unclosed:
                    unrecorded.__cause__ = unclosed
                unrecorded.report(f"workflow '{workflow_name}' step '{step.id}'", source=__name__)
            try:
                self.finish(exit_status, error=exit_error)
            except (AppError, OSError, RuntimeError) as unpersisted:
                unsettled = unpersisted if isinstance(unpersisted, AppError) else AppError(
                    f"workflow '{workflow_name}' step '{step.id}' exit could not be settled")
                if unsettled is not unpersisted:
                    unsettled.__cause__ = unpersisted
                unsettled.report(f"workflow '{workflow_name}' step '{step.id}'", source=__name__)
            raise
        else:
            returned = (
                str(getattr(result, "status", "ok")) if result is not None else "ok"
            )
            detail = (
                str(getattr(result, "detail", "")) if result is not None else ""
            )
            artifacts = (
                list(getattr(result, "artifacts", []) or [])
                if result is not None else []
            )
            log_step_end(run_log, step_name, returned, message=detail,
                         batch_step_id=self.batch_step_id, run=self,
                         duration_ms=monotonic_ms(step_started))
            if returned not in ("ok", "skipped"):
                failure_message = detail or f"workflow step '{step.id}' failed."
                if returned != "failed":
                    # A status the step contract does not declare is not a success.
                    failure_message = (f"workflow step '{step.id}' returned the "
                                       f"unrecognised status '{returned}'.")
                    error_text = failure_message
                failure_record_id = log_step_failure(run_log,
                    failed_step_id=step.id,
                    failed_step_name=step_name,
                    message=failure_message,
                    error_type=("WorkflowStepFailed" if returned == "failed"
                                else "WorkflowStepUnrecognisedStatus"),
                    error_message=failure_message,
                    sanitized_exception=failure_message,
                    failed_step_sequence=sequence,
                    run=self,
                )
                status = FAILED
            elif returned == "skipped":
                status = SKIPPED
        self.finish(status, error=error_text, detail=detail, artifacts=artifacts,
                    failure_record_id=failure_record_id)

    def _open_step(self, run_log: Any, step: Any, step_name: str, sequence: int) -> None:
        """Write this Run's STEP_START and open its batch step, at its own position (#1989).

        The Run starts where the Workflow placed its steps and, from its STEP_START
        on, writes one level beneath it. Its sequence, logging position and batch
        step are its own, so a step of a parallel group never moves another's.
        """
        self.step_sequence = sequence
        place = run_log.parent_context()
        self.log_nest_level = int(place["nest_level"])
        self.log_parent_run_log_id = place["parent_run_log_id"]
        started, self.batch_step_id = log_step_start(
            run_log, step_name, sequence, step_type=step.process_name, step_id=step.id,
            run=self,
        )
        self.log_nest_level += 1
        self.log_parent_run_log_id = started

    def not_released(
        self,
        *,
        step: Any,
        sequence: int,
        workflow_name: str = "",
    ) -> None:
        """Record a WorkflowStep that was never released, then finish ``NOT RUN``.

        For a step a run-time release rule held back (backlog 964): it gets a
        Run record, but it is not executed and not skipped. The reason, "not
        released", is recorded in this Run's log the way a skipped step's is --
        STEP_START, then STEP_END with the status and the reason -- and the
        manifest holds ``NOT RUN``.
        """
        run_log = self.log
        step_name = step.label or step.id
        step_started = time.monotonic()
        self._open_step(run_log, step, step_name, sequence)
        log_step_end(run_log, step_name, "not run", message=NOT_RELEASED,
                     batch_step_id=self.batch_step_id, run=self,
                     duration_ms=monotonic_ms(step_started))
        self.finish(NOT_RUN, detail=NOT_RELEASED)
