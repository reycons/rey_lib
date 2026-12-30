"""
The application channel: the two ends of the connection between a launcher and the
application it launched.

The shared app communication every application uses alike -- workflow_app, ai_app
-- separated from the Run it used to live on (backlog 1042, user 2026-10-17):

    LaunchedApp   the launcher's end, an Execution: launch_operation, the child process,
                  the channel, the application's events and stdout, send, close
    AttachedApp   the application's end: attach(run_id), commands in, emit out
                  (its values made JSON-safe)

An attachment is one listening port and one one-time token, for the one
application its launcher started. An application never launches, attaches or
holds another: a subject it opens follows that subject's own binding (#1189).

It carries plain messages and owns no application's behaviour or state. A Rey
child announces the id of the Run it owns in its hello. The launcher's own
execution, which the LaunchedApp is, records the process's output and exit,
including for a process without a Rey channel.

**The signed-in user's database credential (#1578)** travels only here: when the
launching context names a signed-in user (``DATABASE_IDENTITY_ATTR``), the
launcher sends that user's credential as a control message right after the hello,
and again whenever it is refreshed or withdrawn; the attached end consumes it --
presents it to its own process's ``ConnectionOwner`` -- and never hands it to the
application's commands. It is never in the environment, the arguments, an event,
a routed request or a log; the environment says only that one is coming.
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import os
import queue
import secrets
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any, Callable, Iterator, Mapping, Optional

from rey_lib.errors.error_utils import AppError, ConfigError, StateError
from rey_lib.files.json import json_value
from rey_lib.run import async_runtime
from rey_lib.run.process import Process
from rey_lib.run.run import Execution

if TYPE_CHECKING:
    from rey_lib.config.applications import Application

__all__ = [
    "AttachedApp", "CONNECTED", "EXITED", "IO_REQUEST_SECONDS", "LaunchedApp", "REQUEST_CANCEL",
    "REQUEST_END", "STARTING", "STOPPED", "on_request_cancel",
]

#: Where a launched application finds its launcher, and the token it proves itself with.
_ADDRESS_ENV = "REY_APP_EXECUTE_PORT"
_TOKEN_ENV = "REY_APP_EXECUTE_TOKEN"
#: Set when the launcher sends a signed-in user's database credential after the hello
#: (#1578). Its value says only that one is coming; the credential is never in it.
_DATABASE_LOGIN_ENV = "REY_APP_DATABASE_LOGIN"
#: The control message carrying that credential: its identity, and the credential's
#: channel form, or None when it is withdrawn.
_CREDENTIAL_MESSAGE = "database_credential"

#: How long an application asked to close has to end on its own before it is stopped.
_CLOSE_GRACE_SECONDS = 10.0
#: How long an application stopped with SIGTERM is given to end before it is killed.
_KILL_GRACE_SECONDS = 5.0
#: How long a request waits for its answer: the one bound for every request the IO layer
#: carries (#1127), whichever end asks -- a launcher of its application, or an application
#: of another through its execution context's transports (#1196).
IO_REQUEST_SECONDS = 30.0
#: A request's lifecycle in the transport envelope, beside its request_id (#1884): an
#: answering application that answers one request with several messages marks each but
#: the last ``request_end: false`` and the last ``request_end: true``. A message without
#: it is the request's one answer, as every request was answered before. The answering
#: application alone decides; the transport reads only this flag, never the payload.
#: The end releases the request -- never the application or the object it holds.
REQUEST_END = "request_end"
#: A request's cancellation in the transport envelope (#1897): ``{"request_cancel":
#: true, "request_id"}``, sent by the asker of an outstanding routed request and routed
#: to the application answering it, which owns cancelling the work of that request
#: (``on_request_cancel``). The request still ends as its answerer ends it, with
#: ``request_end``; nothing else is cancelled.
REQUEST_CANCEL = "request_cancel"
#: Who asked a routed request, in the transport envelope (#1929): ``{"application",
#: "run_id"}`` of the asking application, set by the routing context that forwards it
#: (``AppTransports._forward``) and overwriting anything the payload stated -- never
#: something a request can state for itself. The answering application passes it to
#: ``HostedCapabilities.invoke`` as the caller; a command that did not come through
#: routing carries none.
REQUEST_SENDER = "request_sender"
#: How often a waiting request looks to see whether its channel has closed.
_REQUEST_POLL_SECONDS = 0.2

#: A launched execution's lifecycle: the launch and its connection, not the Run.
STARTING = "STARTING"
CONNECTED = "CONNECTED"
EXITED = "EXITED"
STOPPED = "STOPPED"


class LaunchedApp(Execution):
    """The launcher's execution of one launched application.

    An :class:`Execution`: it has the identity, lifecycle, outcome, output of its own,
    observation and settlement every execution has, and they are the base's. What it
    adds is what only a launched application has: the child process, the channel to it,
    its stdout, the events it sends, its trace and exit, and the interpretation of that
    exit (:meth:`process_finished`). Its ``phase`` is the process and its connection,
    not the execution's ``status``.
    """

    #: What SIGTERM ends an application's run as -- its entry point's termination
    #: policy (#1182) -- and the exit code that termination leaves with: the code the
    #: application leaves with. This execution does not read a code back as a status;
    #: :meth:`process_finished` settles from the end it observed and its own
    #: termination intent.
    TERMINATION_EXIT_CODES: dict[str, int] = {Execution.SUCCEEDED: 0, Execution.ABORTED: 143}

    @classmethod
    def launch_operation(
        cls,
        ctx: Any,
        application: str,
        operation: str,
        inputs: Mapping[str, Any],
        parent: Optional[Execution] = None,
    ) -> "LaunchedApp":
        """Launch one published operation of a configured application.

        The execution is recorded through the context's control, which is how an
        execution comes to have an identity (:meth:`Execution.start`), and is then
        built with the application it launches: the application builds its own
        invocation from its configuration and the operation's semantic ``inputs``
        (``Application.command_line``) and says whether it can attach to Rey. A
        ``parent`` execution owns the one launched, as for :meth:`Execution.start`.

        Raises:
            ConfigError: When ``ctx`` configures no such application, or holds no
                control to record the execution through. A refusal of the operation
                or its inputs by the application ends the recorded execution FAILED.
        """
        configured = next(
            (one for one in getattr(ctx, "applications", None) or () if one.name == application),
            None,
        )
        if configured is None:
            raise ConfigError(f"application '{application}' is not configured.")
        control = getattr(ctx, "shared_control", None)
        if control is None:
            raise ConfigError(
                f"application '{application}' cannot be launched: its execution is "
                "recorded through the installation's control, which this context does "
                "not hold."
            )
        # The signed-in user this context works for (#1578): a native application is told
        # a credential is coming, and is sent it after the hello, never in its environment.
        from rey_lib.db.connection import DATABASE_IDENTITY_ATTR  # noqa: PLC0415

        identity = (str(getattr(ctx, DATABASE_IDENTITY_ATTR, "") or "")
                    if configured.app_type == "python" else "")
        launched = cls.start(
            control, subject_type="app", subject_id=application, subject_name=operation,
            app_name=application, settings=dict(inputs), parent=parent,
            application=configured, ctx=ctx,
            operation=operation, env={_DATABASE_LOGIN_ENV: "1"} if identity else None)
        launched.launch()
        if identity:
            launched._carry_credentials(identity)
        return launched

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
        parent: Optional[Execution] = None,
        application: "Application",
        ctx: Any,
        operation: str,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> None:
        """Construct the execution of an application; :meth:`launch` runs it.

        Constructed by :meth:`Execution.start`, which records the execution first, so
        the process never runs under an identity nothing else can resolve. Nothing
        is launched here: construction and process launch are distinct.

        Parameters
        ----------
        run_id, control, subject_type, subject_id, subject_name, app_name, parent_run_id,
        settings, status, started_at, finished_at, parent
            As for :class:`Execution`.
        application : Application
            The application launched. It builds its own invocation
            (``Application.command_line``) and says whether it can attach to Rey
            (``app_type``).
        ctx : Any
            The context the application's invocation is built from.
        operation : str
            The published operation launched.
        cwd : str | None
            The application's working directory.
        env : Mapping | None
            Added to this process's environment for it.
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
        self._io = async_runtime
        self._phase = STARTING
        #: Each lifecycle point reached, with its monotonic time: launch, process
        #: started, accepting, attached, token accepted/refused, hello, connected,
        #: command sent, event, stdout closed, exit observed. Read when a launch has
        #: to be explained.
        self.trace: list[tuple[float, str]] = []
        self._mark("launch")
        self._events: queue.Queue[Optional[dict[str, Any]]] = queue.Queue()
        self._output: queue.Queue[Optional[str]] = queue.Queue()
        self._connected: queue.Queue[bool] = queue.Queue(maxsize=1)
        self._channel: Any = None
        self._process: Any = None
        #: Whether close has released this launch's process transport (#1168).
        self._released = False
        # Whether the application reports work that must finish, how often it
        # has, and whether close let it go while it did (#3186).
        self._working = False
        self._works = 0
        self._let_go = False
        #: The signed-in user's credential carried to the application (#1578): the
        #: message waiting for the hello, the call that stops the carrying, and the
        #: lock that orders a message against the attachment.
        self._credential_message: Optional[dict[str, Any]] = None
        self._uncarry: Any = None
        self._carrying = threading.Lock()
        #: The launch inputs, held for :meth:`launch`; construction runs nothing.
        self._application = application
        self._ctx = ctx
        self._operation = operation
        self._cwd = cwd
        self._env = env
        self._loop: Any = None
        self._listener = None
        #: The accept of the application's attachment, which runs until its event stream
        #: ends. The settlement waits for it (B3); whether this execution has settled is
        #: its own status, which only :meth:`Execution.finish` sets.
        self._attachment: Any = None

    def launch(self) -> None:
        """Launch the application this execution is the execution of.

        Distinct from construction (:meth:`Execution.start` builds and records the
        execution; this runs the process). The application builds its invocation
        (``Application.command_line``), then the process is opened and its output
        and exit are followed. A launch that fails settles this execution FAILED
        once, as a process that could not start (no exit code), releases the loop,
        and raises the launch error unchanged.
        """
        application = self._application
        try:
            self._loop = async_runtime.Loop()
            child_env = dict(self._env or {})
            command = application.command_line(self._ctx, self._operation, self.settings)
            if application.app_type == "python":
                self._token = secrets.token_hex(16)
                listener, port = self._loop.call(async_runtime.listen_local)
                self._listener = listener
                self._attachment = self._loop.start(self._accept, listener)
                child_env = {**os.environ, **child_env,
                             _ADDRESS_ENV: str(port), _TOKEN_ENV: self._token}
            else:
                # A launcher can itself be attached. Its own channel stays private.
                for key in (_ADDRESS_ENV, _TOKEN_ENV, _DATABASE_LOGIN_ENV):
                    child_env.pop(key, None)
                # An external command is a name found on the PATH (#3032): the child is
                # given the parent PATH, so it is found as from the parent, and nothing
                # else of the parent environment. An environment given to the launch wins.
                if "PATH" in os.environ:
                    child_env.setdefault("PATH", os.environ["PATH"])
                self._connected.put(False)
                self._events.put(None)
            self._process = self._loop.call(self._open, list(command), self._cwd, child_env)
        except Exception as launch_error:
            try:
                self.process_finished(None)
            except Exception as recording_error:
                raise launch_error from recording_error
            finally:
                # Nothing to release when the loop itself could not be created.
                if self._loop is not None:
                    self._loop.close()
            raise
        self._mark("process started")
        self._output_reader = self._loop.start(self._process.read_output, self._received_output)
        # The end of the output is said however its reader ends, and is not a fact the
        # settlement waits for (:meth:`_end_output`).
        self._output_reader.add_done_callback(self._end_output)
        self._exited = self._loop.start(self._wait)

    def _end_output(self, reader: Any) -> None:
        """Say the end of the output, however its reader ended; report a read failure once.

        The done-callback of the output reader future, not a task: this execution owns the
        publication of its output and its end, and the reader only reports how it ended --
        finished, failed or cancelled. The end is always said. A read failure is one
        diagnostic, whenever it comes -- before or after the settlement -- and never a
        status; a cancelled reader is not a failure.
        """
        self._output.put(None)
        if reader.cancelled() or reader.exception() is None:
            return
        failure = AppError(f"Run {self.run_id}: the application output could not be read.")
        failure.__cause__ = reader.exception()
        failure.report(f"run {self.run_id} application output", source=__name__)

    async def _open(self, command: list[str], cwd: Optional[str],
                    env: Mapping[str, str]) -> Any:
        return await Process.start(command, cwd=cwd, env=env)

    async def _accept(self, listener: Any) -> None:
        """Accept the application's attachment, check its token, then relay its events.

        One connection is accepted and the listener closed before its hello is
        read: the attachment is spent by the first attempt, refused or not.
        """
        self._mark("accepting")
        try:
            channel = await self._io.accept_one(listener, None)
        except async_runtime.CLOSED_ERRORS:
            # Closed under the accept: the process ended before attaching (#1175).
            channel = None
        finally:
            await listener.aclose()
        if channel is None:
            self._mark("not attached")
            self._refused()
            return
        self._mark("attached")
        # The hello is the first thing an attaching application says: a connection that
        # withholds it is bounded by the lifecycle's grace and refused, so it cannot hold
        # the settlement of an execution whose process has ended.
        hello = await self._io.receive_within(channel, _CLOSE_GRACE_SECONDS)
        if not hello or hello.get("token") != self._token:
            self._mark("token refused")
            await channel.close()
            self._refused()
            return
        self._mark("token accepted, hello received")
        with self._carrying:
            self._channel = channel
            waiting, self._credential_message = self._credential_message, None
        if waiting is not None:
            # Before the application is connected, so it has its credential before
            # any command reaches it (#1578).
            await channel.send(waiting)
        self._phase = CONNECTED
        self._mark("connected")
        self._connected.put(True)
        while (message := await channel.receive()) is not None:
            if isinstance(message, dict) and set(message) == {"working"}:
                # For this launcher alone, never its subscribers (#3186).
                if message["working"]:
                    self._works += 1
                self._working = bool(message["working"])
                continue
            self._mark("event")
            self._events.put(message)
        self._mark("channel closed")
        self._events.put(None)

    def _refused(self) -> None:
        """The application did not attach: say so, and end its events.

        Its events end: no channel will carry any (#1175). Its process's end is
        its own exit.
        """
        self._connected.put(False)
        self._events.put(None)

    def _received_output(self, text: str) -> None:
        self.write(text)
        self._output.put(text)

    async def _wait(self) -> None:
        await self._process.wait()
        self._mark(f"exit observed ({self.exit_code})")
        if self._listener is not None and self._channel is None:
            # Ended before attaching: it can no longer attach, so the attachment is
            # closed and its accept refused -- the launch is over (#1175).
            await self._listener.aclose()
        # Settled when the exit is observed and the application's attachment, where there
        # is one, has been resolved: refused, or its event stream ended. The attempt is
        # resolved whether it is still waiting for its hello or already attached, so no
        # connection becomes active after a settlement that left it out. With none, at the
        # exit. The output is not a fact of the outcome, and is not waited for (a
        # descendant may hold it open). This task ends with the settlement attempt: a
        # failure of it is its result, for every waiter.
        if self._attachment is not None:
            await asyncio.wait([asyncio.wrap_future(self._attachment)])
        self.process_finished(self.exit_code)

    @property
    def exit_code(self) -> Optional[int]:
        """The exit code of the application's process; absent until its exit was observed.

        Read from its :class:`Process`: this execution keeps no copy of it.
        """
        return None if self._process is None else self._process.exit_code

    @property
    def phase(self) -> str:
        """The process and its connection: STARTING, CONNECTED, STOPPED or EXITED.

        STOPPED once this execution asked the process to end (its termination intent), which
        the exit does not change. Otherwise EXITED exactly when the held :class:`Process`
        has an observed exit, and what this execution last was before it: a late hello does
        not reverse an observed exit. This execution stores no copy of the exit.
        """
        if self._phase != STOPPED and self.exit_code is not None:
            return EXITED
        return self._phase

    def connected(self, timeout: Optional[float] = None) -> bool:
        """Wait until the application has attached; False when it was refused or timed out."""
        try:
            return bool(self._connected.get(timeout=timeout))
        except queue.Empty:
            return False

    def send(self, message: Mapping[str, Any]) -> None:
        """Send one plain message -- a command -- to the application.

        Raises:
            StateError: Before the application has attached.
        """
        if self._channel is None:
            raise StateError("the launched application has not attached yet.")
        self._loop.call(self._channel.send, message)
        self._mark("command sent")

    def disconnect(self) -> None:
        """End this launcher's channel to the application and nothing else.

        The application process, its output and any Run it is executing are left
        as they are; the application sees its channel end. The channel's own
        close does the ending, on the loop that owns it. The user's credential is
        no longer carried to it: the watch on it is ended first, as :meth:`close`
        ends it, so a later withdrawal or refresh is not sent to the ended
        channel (#2552).

        Raises:
            StateError: Before the application has attached.
        """
        if self._channel is None:
            raise StateError("the launched application has not attached yet.")
        if self._uncarry is not None:
            self._uncarry()
            self._uncarry = None
        self._loop.call(self._channel.close)
        self._mark("channel disconnected")

    def events(self, timeout: Optional[float] = None) -> Iterator[dict[str, Any]]:
        """The application's events, in order, until its channel closes."""
        while True:
            try:
                event = self._events.get(timeout=timeout)
            except queue.Empty:
                return
            if event is None:
                return
            yield event

    def output(self, timeout: Optional[float] = None) -> Iterator[str]:
        """The application's stdout, chunk by chunk, until it closes."""
        while True:
            try:
                chunk = self._output.get(timeout=timeout)
            except queue.Empty:
                return
            if chunk is None:
                return
            yield chunk

    def stop(self) -> None:
        """Terminate the application."""
        if self.exit_code is None:
            self._phase = STOPPED
            self._process.destroy()

    def wait(self, timeout: Optional[float] = None) -> Optional[int]:
        """Wait for this execution to settle, and answer the application's exit code.

        It answers at the settlement point: the exit observed and the application's
        attachment, where there is one, resolved. The end of the output is not waited
        for: a descendant may hold it open. A settlement that failed is raised, as it
        was raised, to every caller: success is never answered for it.

        Raises:
            TimeoutError: When it has not settled within ``timeout`` seconds.
        """
        self._exited.result(timeout=timeout)
        return self.exit_code

    def _mark(self, point: str) -> None:
        self.trace.append((time.monotonic(), point))

    def _carry_credentials(self, identity: str) -> None:
        """Carry the user ``identity``'s database credential to the application (#1578).

        Told by the connection owner now and on every refresh and withdrawal; sent
        as one control message each, or held for the hello when not yet attached.
        Nothing about it is marked in the trace beyond that a credential was sent.
        """
        from rey_lib.db.connection import connection_owner  # noqa: PLC0415

        def carry(credential: Any) -> None:
            message = {_CREDENTIAL_MESSAGE: {
                "identity": identity,
                "credential": None if credential is None else credential.channel_form()}}
            with self._carrying:
                if self._channel is None:
                    self._credential_message = message
                    return
            self._loop.call(self._channel.send, message)
            self._mark("credential sent")

        self._uncarry = connection_owner().watch(identity, carry)

    def close(self) -> bool:
        """End the application, then release the loop.

        An application that has attached and is still running is asked to close
        (``{"command": "close"}``) and given ``_CLOSE_GRACE_SECONDS`` to end on its
        own; one that has not ended by then, or never attached, is stopped, and
        killed if it has not ended ``_KILL_GRACE_SECONDS`` after that. One
        that has already ended is not asked, nor is one whose channel has ended.

        An application that reported work that must finish, when it was asked or
        during the grace, is not stopped or killed (#3186). This answers False and
        releases nothing; a later close waits for its exit and releases.

        Returns:
            False when the application was let go while still working, else True.
        """
        if self._uncarry is not None:
            self._uncarry()
            self._uncarry = None
        if self._process is None:
            # No process was opened: there is none to end and no exit to invent. A
            # launch that failed settled itself; one never launched is settled here.
            if self._loop is None and self.status not in self.TERMINAL:
                self.finish(self.NOT_RUN, detail="The application was never launched.")
            return True
        let_go = False
        try:
            if self._let_go:
                # Let go before: settled from the real exit, never stopped.
                self.wait()
            works, working = self._works, self._working
            if self._channel is not None and self.exit_code is None:
                try:
                    self.send({"command": "close"})
                except async_runtime.CLOSED_ERRORS:
                    # Its channel has ended (:meth:`disconnect`, or the application's own
                    # end of it): there is no one to ask, so it is stopped below.
                    pass
                else:
                    try:
                        self.wait(timeout=_CLOSE_GRACE_SECONDS)
                    except TimeoutError:
                        # It did not end when asked; it is stopped below.
                        pass
            if self.exit_code is None and (working or self._works > works):
                # Work that must finish was reported when the application was
                # asked, or since: it is neither stopped nor killed (#3186).
                self._let_go = let_go = True
                self._mark("let go while working")
                return False
            self.stop()
            if self.exit_code is None:
                # SIGTERM is cooperative where its application declared a termination
                # policy (#1182): bounded, then killed -- this handle's own process only.
                try:
                    self.wait(timeout=_KILL_GRACE_SECONDS)
                except TimeoutError:
                    self._mark("killed after the termination grace")
                    self._process.destroy_forcibly()
            if self.status not in self.TERMINAL:
                # The process has ended, or is ending: what its settlement still waits for
                # is the application's attachment, still waiting for its hello or its event
                # stream still open. Closing ends that itself, so neither a connection that
                # never says hello nor a stream a descendant holds open can hold this close.
                if self._attachment is not None:
                    self._attachment.cancel()
                self.wait()
        finally:
            # An application let go is still running: it keeps its loop and its
            # output reader, and a later close releases them (#3186).
            if not let_go:
                # What this launch owns is released whatever its settlement did: a settlement
                # that could not be persisted is raised as it was, uncommitted, and leaves no
                # transport or loop behind.
                if not self._released:
                    # The process has ended; its Process releases it on this loop now, not by a
                    # collector after the loop is gone, and whatever still writes to its output
                    # keeps a reader (#1168). This execution keeps its flag only to order its
                    # own lifecycle: a second close makes no call through the closed loop.
                    self._released = True
                    # Output a descendant still holds open is not waited for: the reader is
                    # cancelled, which is not a read failure.
                    self._output_reader.cancel()
                    self._loop.call(self._process.close)
                self._loop.close()
                # Its channel is over with the loop, whatever launched it: whatever reads its
                # events is told so, attached or never, and whatever waits for it to attach
                # is told it never will (#1175). Said again where it was already said.
                self._events.put(None)
                try:
                    self._connected.put_nowait(False)
                except queue.Full:
                    # It had already attached, or been refused: that answer stands.
                    pass
        return True



    def process_finished(self, exit_code: Optional[int]) -> None:
        """Settle this execution from the process's observed end.

        The facts are the process's: no exit code (it could not start) or the end it
        was observed to have. This execution owns the termination intent -- it called
        :meth:`stop` before the end was observed (``phase`` STOPPED); asking the
        application to close is a normal-end request, not intent. An end with code 0
        settles SUCCEEDED. Any other end settles ABORTED under intent and FAILED
        without it; its error records the observed end, a negative code as the signal
        that ended the process. No exit code is invented.
        """
        error: Optional[str] = None
        if exit_code is None:
            status = self.FAILED
            error = "The application process could not start."
        elif exit_code == 0:
            status = self.SUCCEEDED
        else:
            status = self.ABORTED if self.phase == STOPPED else self.FAILED
            error = (f"The application process ended by signal {-exit_code}."
                     if exit_code < 0
                     else f"The application process exited with status {exit_code}.")
        self.finish(status, error=error)
        if exit_code is not None and self._process is not None:
            # What the ended process left running. A failure changes nothing here:
            # the exit is already recorded.
            try:
                Execution.settle_ended(self._control, process_id=self._process.pid)
            except Exception as failure:  # noqa: BLE001
                AppError(f"The Runs of process {self._process.pid} could not be settled: "
                         f"{type(failure).__name__}").report(
                    "settling an ended process", source=__name__)


class AttachedApp:
    """A launched application's end of the channel to its launcher."""

    @classmethod
    def attach(cls, run_id: int, ctx: Any = None) -> "AttachedApp":
        """From inside a launched application: the channel to whoever launched it.

        Connects to the launcher's address with the one-time token it was given,
        and says hello with ``run_id`` -- the id of the Application Run this
        application created, carried as its identity; the Run itself is not
        touched. Commands arrive through :meth:`commands`; events leave through
        :meth:`emit`.

        Where the launcher sends a signed-in user's database credential (#1578),
        it is received here, before this returns: presented to this process's
        connection owner, and the user's identity set on ``ctx``, so the
        application's database work logs in as that user.

        Raises:
            StateError: When this process was not launched through
                :meth:`LaunchedApp.launch`, or a credential said to be coming did
                not arrive within the IO bound.
        """
        return cls(run_id, ctx)

    def __init__(self, run_id: int, ctx: Any = None) -> None:
        port = os.environ.get(_ADDRESS_ENV)
        token = os.environ.get(_TOKEN_ENV)
        if not port or not token:
            raise StateError("this application was not launched through LaunchedApp.launch.")
        self._loop = async_runtime.Loop()
        self._channel: Any = None
        try:
            self._channel = self._loop.call(async_runtime.connect_local, int(port))
            self._loop.call(self._channel.send, {"hello": run_id, "token": token})
        except BaseException:
            # Nothing half-built outlives a failed attach: the channel if one was
            # made, then the loop, whose thread would otherwise keep this process
            # alive after the failure that ended it (#1167).
            if self._channel is not None:
                self._loop.call(self._channel.close)
            self._loop.close()
            raise
        if os.environ.get(_DATABASE_LOGIN_ENV):
            self._receive_credential(ctx)
        # One sender at a time: an application may emit from more than one thread.
        self._sending = threading.Lock()
        # The writes this application has handed to the loop and not seen finish
        # (#2132): emit never waits for them; close lets them finish first.
        self._sends: list[Any] = []
        # Whether close has begun: from then on nothing more is admitted (#2553).
        self._closing = False
        # One close at a time (#2563): the loop is released once, so a close that overlaps
        # another waits for it; emit never takes this lock. Whether a close has finished.
        self._closer = threading.Lock()
        self._closed = False
        # What waits to be written, in order, and the newest entry of each hosted object
        # (None: of the application itself): a later projection replaces that object's
        # waiting one, so an unread launcher holds its latest state, never every state
        # (#2132, #3174), and whether the one writer is at work. Only the loop's thread
        # touches them (#2554).
        self._unsent: collections.deque[list[Any]] = collections.deque()
        self._newest: dict[Optional[str], list[Any]] = {}
        self._projecting = False
        # The requests this application has sent and not yet had answered, by
        # request_id: where commands() hands each answer when it arrives.
        self._pending: dict[str, queue.Queue[Optional[dict[str, Any]]]] = {}
        self._waiting = threading.Lock()
        # The work that must finish before this application is ended (#3186).
        self._unfinished_work = 0
        self._counting = threading.Lock()

    def commands(self) -> Iterator[dict[str, Any]]:
        """The launcher's commands, in order, until it closes the channel.

        An answer to one of this application's own requests (:meth:`request`) is
        not a command: it goes to the request waiting for it, by its request_id,
        and is never yielded. When the channel closes, every request still waiting
        is told so.
        """
        while (message := self._loop.call(self._channel.receive)) is not None:
            if isinstance(message, dict) and _CREDENTIAL_MESSAGE in message:
                # The launcher's, never the application's (#1578).
                _present_credential(message[_CREDENTIAL_MESSAGE])
                continue
            if isinstance(message, dict) and message.get(REQUEST_CANCEL) is True:
                # A cancellation of a request this application is answering (#1897):
                # given to the work registered for it, never yielded as a command.
                self._cancel_request(str(message.get("request_id") or ""))
                continue
            waiter = self._waiter(message)
            if waiter is not None:
                _hand(waiter, message)
                continue
            if isinstance(message, dict) and REQUEST_END in message:
                # A later answer to a request whose asker did not follow it (#1884):
                # an answer, never a command, and no one is waiting for it.
                continue
            yield message
        self._release_waiting()

    def request(
        self,
        destination: str,
        payload: Mapping[str, Any],
        timeout: float = IO_REQUEST_SECONDS,
        following: Optional[Callable[[dict[str, Any]], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> dict[str, Any]:
        """Send one request to another application, and answer what comes back (#1196).

        ``destination`` is the target instance's transport token in this
        application's execution context; ``payload`` is the command the target
        answers. The request travels over this application's own channel -- the
        execution context's transports route it and route the answer back -- under
        a request_id minted here. The answer is returned exactly as it arrived:
        ``{"answer": <the target's message>, "request_id": ...}`` or ``{"error":
        ..., "request_id": ...}``; what it means is the caller's.

        A REQUEST FOLLOWED TO ITS END (#1884): where the target answers with several
        messages (``request_end: false`` on the first), a caller that gives
        ``following`` is handed each later message, in order, as it arrived, and this
        returns the first only once the request has ended -- a message not marked
        ``request_end: false``. ``timeout`` bounds the first answer only; what
        follows is bounded by the request's end, the target's end (answered by
        routing) or this channel closing. Without ``following`` the first answer is
        returned at once, as before, and the later ones are not kept.

        CANCELLED BY ITS ASKER (#1897): once ``cancelled`` -- the caller's own
        withdrawal, any ``() -> bool`` -- answers true, the request's cancellation is
        sent once (``request_cancel``) and the request is still waited on until it
        ends as its answerer ends it: cancelling withdraws the work, never the wait
        for its end.

        The answer is read by :meth:`commands`, so this must be called from a
        thread other than the one iterating it, as any work that outlives a
        command already runs (recipe app.serve_a_live_object_to_a_panel step 4).

        Raises:
            AppError: When no answer arrives within ``timeout`` seconds, or the
                channel closes first -- or, while following, before the request
                ended -- naming the destination asked.
        """
        request_id = uuid.uuid4().hex
        # Unbounded while followed: every later message waits here for the caller.
        answered: queue.Queue[Optional[dict[str, Any]]] = (
            queue.Queue() if following is not None else queue.Queue(maxsize=1))
        with self._waiting:
            self._pending[request_id] = answered
        try:
            self.emit({"route": {"destination": str(destination), "payload": dict(payload)},
                       "request_id": request_id})
            withdrawn = False

            def withdraw() -> None:
                # The asker's cancellation, sent once, the first time it is seen (#1897).
                nonlocal withdrawn
                if not withdrawn and cancelled is not None and cancelled():
                    withdrawn = True
                    self.emit({REQUEST_CANCEL: True, "request_id": request_id})

            deadline = time.monotonic() + timeout
            while True:
                withdraw()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AppError(
                        f"No answer from {destination!r} within {timeout:g} s."
                    )
                try:
                    message = answered.get(timeout=min(_REQUEST_POLL_SECONDS, remaining))
                except queue.Empty:
                    continue
                if message is None:
                    raise AppError(
                        f"The channel closed before {destination!r} answered."
                    )
                break
            if following is not None and message.get(REQUEST_END) is False:
                while True:
                    if cancelled is None:
                        # Nothing can withdraw it: wait for the next message (#1901).
                        later = answered.get()
                    else:
                        # Only a request its caller may cancel looks again (#1897).
                        withdraw()
                        try:
                            later = answered.get(timeout=_REQUEST_POLL_SECONDS)
                        except queue.Empty:
                            continue
                    if later is None:
                        raise AppError(
                            f"The channel closed before {destination!r} ended its request."
                        )
                    following(later)
                    if later.get(REQUEST_END) is not False:
                        break
            return message
        finally:
            with self._waiting:
                self._pending.pop(request_id, None)

    @staticmethod
    def _cancel_request(request_id: str) -> None:
        """Cancel the work registered for ``request_id``; nothing for one already ended."""
        with _CANCELLING:
            cancel = _CANCELLERS.pop(request_id, None)
        if cancel is not None:
            cancel()

    def _receive_credential(self, ctx: Any) -> None:
        """Receive the credential the launcher sends after the hello; present and bind it.

        Raises:
            StateError: When none arrives within the IO bound, or the first message is
                not one.
        """
        message = self._loop.call(async_runtime.receive_within, self._channel, IO_REQUEST_SECONDS)
        if not isinstance(message, dict) or _CREDENTIAL_MESSAGE not in message:
            self._loop.call(self._channel.close)
            self._loop.close()
            raise StateError("the launcher said a database credential was coming and sent none.")
        identity = _present_credential(message[_CREDENTIAL_MESSAGE])
        if ctx is not None and identity:
            from rey_lib.db.connection import DATABASE_IDENTITY_ATTR  # noqa: PLC0415

            setattr(ctx, DATABASE_IDENTITY_ATTR, identity)

    def _waiter(self, message: Any) -> Optional[queue.Queue[Optional[dict[str, Any]]]]:
        """The request waiting for this message, or None when it is a command.

        A command routed to this application always carries the sender routing
        established (``REQUEST_SENDER``, set by ``AppTransports._forward``) and an answer
        never does. Routing keeps the asker's request_id end to end, so a request this
        application sends to an object it hosts itself arrives here as a command under
        the id of its own pending request (#1927): it is a command to answer, never that
        request's answer.
        """
        if not isinstance(message, dict) or REQUEST_SENDER in message:
            return None
        with self._waiting:
            return self._pending.get(str(message.get("request_id") or ""))

    def _release_waiting(self) -> None:
        """Tell every request still waiting that the channel has closed."""
        with self._waiting:
            waiting = list(self._pending.values())
        for answered in waiting:
            _hand(answered, None)

    def emit(self, message: Mapping[str, Any]) -> None:
        """Send one plain message -- state or an event -- to the launcher.

        Its values are made JSON-safe on the way out (``json_value``): a date in
        ISO form, a mapping or a sequence value by value, anything else as its
        text. The message keeps its structure and meaning; nothing in it is
        interpreted.

        Safe from any thread: messages sent at once go one after another, each whole.

        It never waits for delivery (#2132): the write is the loop's, so the object
        emitting -- a Workflow announcing a step's outcome, say -- carries on whether
        the launcher reads, lags or has gone. A message holding only a projection (and
        the hosted object it is of) is state, not an event: while it waits to be written,
        a later one replaces it, so the latest projection is what is published.

        Raises:
            StateError: Once :meth:`close` has begun (#2553): what is emitted after
                that is refused, never admitted and then lost.
        """
        value = json_value(message)
        with self._sending:
            if self._closing:
                raise StateError("the channel is closing or closed; nothing more can be emitted.")
            self._sends = [one for one in self._sends if not one.done()]
            self._sends.append(self._loop.start(self._send_projections, value))

    def finishes(self, work: Any) -> Any:
        """Count ``work`` as work that must finish before this application is ended.

        The launcher is told when the first such work starts and when the last one
        ends, however it ends (#3186). It is told on this channel, never through
        a hosted object, which may be released while its work is still running.

        Args:
            work: The future of the work.

        Returns:
            ``work`` itself.
        """
        def count(step: int) -> None:
            with self._counting:
                before = self._unfinished_work
                self._unfinished_work += step
                if before and self._unfinished_work:
                    return
                try:
                    self.emit({"working": self._unfinished_work > 0})
                except StateError:
                    # The channel is closing: there is no one left to tell.
                    pass

        count(1)
        work.add_done_callback(lambda _work: count(-1))
        return work

    async def _send_projections(self, value: Optional[dict[str, Any]] = None) -> None:
        """Queue one message and write what waits: one writer, in order (#2132, #3174).

        A message holding only a projection, with or without its hosted object, replaces the
        projection of that object still waiting for the writer -- only while nothing else of
        that object was queued after it, so no projection passes an answer, an error, an event
        or a ``released`` of its own object. Different objects never replace each other; every
        other message is written, in the order emitted.

        Run on the loop's own thread, which is the only one to touch what waits (#2554): it
        needs no lock. A write that fails as the transport documents (``CLOSED_ERRORS``) does
        not strand what waits behind it (#2553): the rest is still written, and the first
        failure is raised once none waits, as ``close`` collects it. A cancelled write takes
        with it the projection waiting behind it for the same object, and nothing else. The
        writer is free again on every way out.
        """
        if value is not None:
            owner = str(value["object"]) if "object" in value else None
            state = set(value) in ({"projection"}, {"projection", "object"})
            last = self._newest.get(owner)
            if state and last is not None and last[0]:
                last[1] = value
                return
            entry = [state, value, owner]
            self._unsent.append(entry)
            self._newest[owner] = entry
        if self._projecting:
            return
        self._projecting = True
        failure: Optional[BaseException] = None
        try:
            while self._unsent:
                _state, waiting, owner = entry = self._unsent.popleft()
                if self._newest.get(owner) is entry:
                    del self._newest[owner]
                try:
                    await self._channel.send(waiting)
                except async_runtime.CLOSED_ERRORS as closed:
                    failure = failure or closed
                except asyncio.CancelledError as cancelled:
                    behind = self._newest.get(owner)
                    if behind is not None and behind[0]:
                        self._unsent.remove(behind)
                        del self._newest[owner]
                    failure = failure or cancelled
        finally:
            self._projecting = False
        if failure is not None:
            raise failure

    def close(self) -> None:
        """Close the channel and release the loop; a request still waiting is told so.

        What was emitted is written first (#2132): each write the loop holds is let
        finish -- or fail, where the launcher has gone -- before the channel closes.
        From the moment close begins, :meth:`emit` refuses (#2553), so every write admitted
        before it is among those let finish. The writes stay held, so a second close that
        overlaps this one waits for the same writes before either closes the channel. A
        request still waiting is told only once admission is sealed, so what its thread
        emits on being told is refused. A write the transport cancelled has finished like
        one that failed: it does not keep the channel and the loop from being closed.

        Overlapping and repeated closes are serialised (#2563): a close that arrives while
        another is under way waits for it, and one that arrives after it has finished
        returns at once, the channel being closed. The close counts as finished only once
        the loop has been released. A close that raises before then leaves it unfinished
        and admission sealed, so the next (or waiting) close runs the lifecycle again; if
        the failure came after the loop had already stopped, that retry raises the stopped
        portal's RuntimeError, as a repeated close did before.
        """
        with self._closer:
            if self._closed:
                return
            with self._sending:
                self._closing = True
                # One last turn for the writer: whatever an earlier failure left waiting.
                self._sends.append(self._loop.start(self._send_projections))
                sends = list(self._sends)
            self._release_waiting()
            for send in sends:
                try:
                    send.exception()
                except concurrent.futures.CancelledError:
                    # Over, as a failed write is: the rest are still let finish, then the close.
                    continue
            self._loop.call(self._channel.close)
            self._loop.close()
            self._closed = True


def _present_credential(carried: Any) -> str:
    """Present (or withdraw) the credential a launcher carried, in this process; its identity.

    Raises:
        StateError: When the message names no identity.
    """
    from rey_lib.db.connection import connection_owner  # noqa: PLC0415
    from rey_lib.db.user_credential import UserCredential  # noqa: PLC0415

    identity = str((carried or {}).get("identity") or "") if isinstance(carried, dict) else ""
    if not identity:
        raise StateError("the launcher's database credential names no identity.")
    form = carried.get("credential")
    if form is None:
        connection_owner().withdraw(identity)
    else:
        connection_owner().present(identity, UserCredential.from_channel_form(form))
    return identity


#: What cancels the work of each request this process is answering (#1897), by its
#: request_id: the process's one attached channel hands each ``request_cancel`` here.
_CANCELLERS: dict[str, Callable[[], None]] = {}
_CANCELLING = threading.Lock()


def on_request_cancel(request_id: str, cancel: Callable[[], None]) -> Callable[[], None]:
    """Register what cancels the work of one request this application answers (#1897).

    When that request's asker cancels it (``request_cancel``, routed to this
    application's channel), ``cancel`` is called once -- the application's own
    cancellation of that work -- and nothing else is touched. Answers the call that
    withdraws the registration, which the work makes when its request ends.
    """
    key = str(request_id or "")
    with _CANCELLING:
        _CANCELLERS[key] = cancel

    def withdrawn() -> None:
        with _CANCELLING:
            if _CANCELLERS.get(key) is cancel:
                _CANCELLERS.pop(key, None)
    return withdrawn


def _hand(answered: "queue.Queue[Optional[dict[str, Any]]]",
          message: Optional[dict[str, Any]]) -> None:
    """Give a waiting request its answer, or None for a closed channel -- the first one only.

    A request waits for exactly one message; a second (a duplicate answer, or the
    close arriving after the answer) has no one left to receive it.
    """
    try:
        answered.put_nowait(message)
    except queue.Full:
        pass
