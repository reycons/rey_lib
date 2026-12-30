"""AppTransports: the common fabric through which Rey applications communicate (#1141).

An execution context -- the Console's PageRuntime is one, a scheduler or other
runtime may be another -- holds one AppTransports. It launches applications
from their semantic inputs, holds each one's AppTransport under an opaque ref,
carries commands to them and what they emit back, correlates requests with
their answers, and ends them with the context (rule
application_communication_is_common_infrastructure_only):

    execution context <-> AppTransports <-> AppTransport (by ref) <-> application

The pre-existing ``route`` envelope (#1196) is still carried, unchanged.

Communication only. It hydrates, directs, watches and executes nothing, holds no
state model of any application's objects, and reads no payload: an opaque ref
names an application transport -- never a subject, an identity or a panel. What
a message means is the applications'. How a consumer presents it -- a browser,
a log, a test -- is the consumer's.
"""

from __future__ import annotations

import queue
import threading
import time
import uuid

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Mapping, Optional

from rey_lib.errors.error_utils import AppError, ConfigError, StateError
from rey_lib.logs import AppLogger
from rey_lib.run.app_channel import (
    IO_REQUEST_SECONDS, REQUEST_CANCEL, REQUEST_END, REQUEST_SENDER, LaunchedApp,
)
from rey_lib.run.async_runtime import CLOSED_ERRORS

__all__ = ["AppTransport", "AppTransports", "HeldTransport", "Listener", "TransportNotHeld",
           "Watcher"]

_logger = AppLogger(__name__)

#: The envelope an application emits to have a request routed to another application's
#: transport in the same execution context (#1196): {"route": {"destination": <transport
#: token>, "payload": {...}}, "request_id": ...}. IO_REQUEST_SECONDS, the one bound for
#: every request the IO layer carries (#1127), is rey_lib.run.app_channel's.
_ROUTE_KEY = "route"
#: How often a waiting request looks to see whether the application has ended.
_REQUEST_POLL_SECONDS = 0.2
#: The most of an ended application's last output line a failure carries.
_LAST_LINE_CHARS = 300

#: One pushed message: an application event as emitted, or ``{"stdout": text}``.
Listener = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class HeldTransport:
    """One running application an execution context holds: its token and what it is.

    A directory entry, never the transport: the token is what a consumer attaches
    to and sends by, through the routes that already take it.
    """

    ref: str
    application: str


#: Told the complete list of running transports, whenever it changes.
Watcher = Callable[[list[HeldTransport]], None]


#: What the application holding the transports answers a request routed to it with
#: (#1325): given the request and its sender ({application, run_id}), the answer.
Answerer = Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]


class TransportNotHeld(AppError):
    """An opaque transport ref names no transport this execution context holds.

    Raised by :meth:`AppTransports.get`. How it is shown is the consumer's: the
    Console answers it as its own ``not_found``.
    """


class AppTransport:
    """The connection to one launched application, held by its execution context.

    Given the application LaunchedApp launched; :meth:`start` begins pushing
    what it emits. Subscribers are told each event the application emits and
    each chunk of its stdout, as they arrive, until it ends. It never launches,
    attaches or holds another application for the one it carries (#1189).

    A message its application emits asking to be routed to another application
    (the ``route`` envelope, #1196) is handed to ``route`` -- its AppTransports'
    routing -- instead of being pushed to subscribers. An answer to one of this
    transport's own requests goes to that request alone.
    """

    def __init__(self, app: Any,
                 route: Optional[Callable[["AppTransport", dict[str, Any]], None]] = None,
                 application: str = "",
                 on_end: Optional[Callable[[], None]] = None) -> None:
        self._listeners: list[Listener] = []
        # Told once, when the last pump returns: the application has ended, however
        # it ended, and everything it emitted has been pushed.
        self._on_end = on_end
        self._pumping = 0
        self._let_go = False
        self._guard = threading.Lock()
        self._app: Any = app
        #: The application this transport's context launched, by name (#1325): who a
        #: request it routes comes from, as the context knows it -- never as it says.
        self.application = str(application or "")
        self._pumps: list[threading.Thread] = []
        self._route = route
        # This transport's own outstanding requests, by request_id.
        self._pending: dict[str, queue.Queue[dict[str, Any]]] = {}
        # Requests followed past their first answer (#1884), by request_id: who is
        # handed each later message, until the request ends.
        self._following: dict[str, Listener] = {}

    @property
    def run_id(self) -> Optional[int]:
        """The application's own Application Run id, once it has attached."""
        return self._app.run_id if self._app is not None else None

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        """Be told each pushed message; answers the call that stops it."""
        with self._guard:
            self._listeners.append(listener)

        def unsubscribe() -> None:
            with self._guard:
                if listener in self._listeners:
                    self._listeners.remove(listener)
        return unsubscribe

    def start(self) -> None:
        """Begin pushing what the application emits.

        Each pump is published to this transport the moment it is running, under the
        guard :meth:`close` takes its snapshot with: a close that begins while the
        pumps are being started sees every pump that has been started, never a
        running pump it does not know of (#2565).
        """
        sources = ((self._app.events, dict), (self._app.output, _stdout))
        with self._guard:
            self._pumping = len(sources)
            for source, wrap in sources:
                pump = threading.Thread(target=self._pump, args=(source, wrap), daemon=True)
                pump.start()
                self._pumps.append(pump)

    @property
    def exit_code(self) -> Optional[int]:
        """The application's exit code, once it has ended."""
        return self._app.exit_code if self._app is not None else None

    def ended(self) -> bool:
        """Whether the application has ended and everything it emitted has been pushed."""
        return (self._app is not None and self._app.exit_code is not None
                and not any(pump.is_alive() for pump in self._pumps))

    def connected(self, timeout: Optional[float] = None) -> bool:
        """Wait until the application has attached; False when refused or timed out."""
        return self._app is not None and self._app.connected(timeout=timeout)

    def send(self, command: Mapping[str, Any]) -> None:
        """Relay one command to the application, as given."""
        self._app.send(command)

    def request(
        self, command: Mapping[str, Any], timeout: float = IO_REQUEST_SECONDS,
        following: Optional[Listener] = None, *,
        withdraw: bool = False,
    ) -> dict[str, Any]:
        """Send one command and answer the message the application pushes for it (#1127).

        Correlation and a bounded wait -- nothing else. The command's own
        ``request_id`` is kept, or one is made; the answer is the first message
        carrying that id, returned exactly as the application emitted it, an
        ``{"error": ...}`` answer included. It belongs to this request alone and is
        not pushed to subscribers (#1141 S3). What the answer means is the
        caller's: nothing here reads the payload, chooses an action or routes
        anything.

        Followed (#1884): where the first answer says ``request_end: false``,
        ``following`` is handed each later message carrying the id -- which still
        reaches every subscriber, as it did -- until one is not marked
        ``request_end: false``, or the application ends (told as an error that ends
        the request). ``timeout`` bounds the first answer only. This returns at
        the first answer either way.

        Pending before the command is sent, so an answer however fast is never
        missed; no longer pending whatever happens.

        WITHDRAWN WHEN GIVEN UP (#3173): with ``withdraw``, a request whose first
        answer does not arrive in time sends its cancellation (``request_cancel``),
        so the application drops what the request asked it to make.

        Raises:
            AppError: When no answer arrives within ``timeout`` seconds, or the
                application ends before answering -- naming the command asked.
        """
        request_id = str(command.get("request_id") or uuid.uuid4().hex)
        name = str(command.get("command") or "")
        answered: queue.Queue[dict[str, Any]] = queue.Queue()
        with self._guard:
            self._pending[request_id] = answered
            if following is not None:
                self._following[request_id] = following
        try:
            self.send({**command, "request_id": request_id})
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if withdraw:
                        self._withdraw(request_id)
                    raise AppError(
                        f"The application did not answer {name!r} within {timeout:g} s."
                    )
                try:
                    first = answered.get(timeout=min(_REQUEST_POLL_SECONDS, remaining))
                except queue.Empty:
                    if self.ended():
                        raise AppError(
                            f"The application ended before answering {name!r}."
                        ) from None
                    continue
                return first
        except AppError:
            with self._guard:
                self._following.pop(request_id, None)
            raise
        finally:
            with self._guard:
                self._pending.pop(request_id, None)

    def _withdraw(self, request_id: str) -> None:
        """Tell the application a request given up on is withdrawn (#3173)."""
        try:
            self.send({REQUEST_CANCEL: True, "request_id": request_id})
        except (StateError, *CLOSED_ERRORS):
            # The application has ended: what the request asked for ended with it.
            _logger.info("A withdrawn request found its application ended.")

    def close(self, *, requested_by: Optional[threading.Thread] = None,
              closed: Optional[Callable[[], None]] = None) -> None:
        """Close the application through LaunchedApp, then release this transport's pumps.

        How the application is ended -- asked, given its grace, stopped -- is
        LaunchedApp's (``close`` on the launched handle); nothing here sequences it.
        ``closed``, where given, is called once the application is closed and before any
        pump is joined: what waits for the application's close, and not for its pumps,
        is told then (#3035).

        Every close returns only once no pump of this transport is alive, except one
        requested from one of this transport's own pumps (#2565): a pump cannot wait
        for itself, so that close returns once the application is closed and joins
        none of this transport's pumps. They keep pushing what they hold until they
        end, as they would have before the close returned. The requester is
        ``requested_by`` -- the thread synchronously waiting for this close, which
        a collection closing on a worker names -- else the calling thread. Name only
        the thread that is waiting for this close.
        """
        if self._app is None:
            return
        released = self._app.close()
        if closed is not None:
            closed()
        if released is False:
            # Let go while still working (#3186): the pumps are not joined. They
            # keep draining, and the last one to end closes again.
            with self._guard:
                self._let_go = True
                over = bool(self._pumps) and self._pumping == 0
            if over:
                self._app.close()
            return
        requester = requested_by if requested_by is not None else threading.current_thread()
        with self._guard:
            pumps = list(self._pumps)
        if requester in pumps:
            return
        for pump in pumps:
            pump.join()

    def _pump(self, source: Callable[[], Iterator[Any]], wrap: Callable[[Any], dict]) -> None:
        """Push each item of ``source`` to every subscriber, until it ends.

        The last pump to return tells ``on_end``: the application has ended.
        """
        try:
            for item in source():
                self._push(wrap(item))
        finally:
            with self._guard:
                self._pumping -= 1
                last = self._pumping == 0
                let_go = last and self._let_go
                followed = list(self._following.items()) if last else []
                if last:
                    self._following.clear()
            # A followed request outlived by its application ends with it (#1884).
            for request_id, follower in followed:
                follower({"error": "The application ended before its request ended.",
                          "request_id": request_id, REQUEST_END: True})
            if last and self._on_end is not None:
                self._on_end()
            if let_go:
                try:
                    self._app.close()
                except Exception as exc:  # noqa: BLE001 -- the pump thread's boundary
                    error = AppError("An application that was let go could not be closed.")
                    error.__cause__ = exc
                    error.report("application transport close", source=__name__)

    def _push(self, message: dict[str, Any]) -> None:
        """Route or answer one message, or tell every subscriber.

        In order: a ``route`` envelope goes to this transport's routing; an answer
        to one of its own pending requests to that request alone; anything else to
        every subscriber.
        """
        if self._route is not None and (isinstance(message.get(_ROUTE_KEY), dict)
                                        or message.get(REQUEST_CANCEL) is True):
            # A routed request, or its asker's cancellation of one (#1897).
            self._route(self, message)
            return
        request_id = message.get("request_id")
        follower: Optional[Listener] = None
        with self._guard:
            # The first answer goes to its request once (#1884): anything after it is
            # the request's follower's and the subscribers', never lost in its queue.
            waiting = self._pending.pop(request_id, None) if isinstance(request_id, str) else None
            if isinstance(request_id, str) and message.get(REQUEST_END) is not False:
                # Ended, or answered once: nothing more is followed.
                follower = None if waiting is not None else self._following.get(request_id)
                self._following.pop(request_id, None)
            elif waiting is None and isinstance(request_id, str):
                follower = self._following.get(request_id)
            listeners = [] if waiting is not None else list(self._listeners)
        if waiting is not None:
            waiting.put(message)
            return
        # A followed request's later message goes to its follower and, as every
        # message not answering a pending request does, to every subscriber (#1884).
        if follower is not None:
            follower(message)
        for listener in listeners:
            # A subscriber is application-owned behaviour this transport does not control: its
            # failure is reported once through AppError and never stops the other subscribers
            # or the pump (#2364, owner-admitted boundary: this invocation only).
            try:
                listener(message)
            except Exception as exc:  # noqa: BLE001 -- AppTransport._push subscriber boundary (#2364)
                error = AppError("A subscriber of the application's messages failed.")
                error.__cause__ = exc
                error.report("application transport subscriber", source=__name__)


def _stdout(chunk: str) -> dict[str, Any]:
    """One chunk of the application's stdout, as a pushed message."""
    return {"stdout": chunk}


class AppTransports:
    """The transports one execution context holds, each by an opaque ref.

    The context owns the lifetime. A transport lives until it is closed, its
    application ends, or the context holding it ends -- then every one it holds
    is closed (``close_all``, #1189). A consumer's stream ending releases only
    that stream.

    It also routes one application's request to another application it holds
    (#1196): a request one transport's application emits is sent, under the
    asker's own request_id, to the transport its ``destination`` token names, and
    the answer is sent back to the asker. Routing reads only the envelope, the
    request_id and the ref; what the request and its answer mean is the
    applications'.
    """

    def __init__(self) -> None:
        self._held: dict[str, AppTransport] = {}
        # The holder's own answers (#1325): what the application holding these
        # transports answers itself, by the ref it handed out for it.
        self._answerers: dict[str, Answerer] = {}
        # Who asked each routed request still outstanding (#1885): by its request_id,
        # the ref of the asking transport. The request's own, never its
        # destination's, so concurrent requests never overwrite each other.
        self._requested_by: dict[str, str] = {}
        # Where each of those requests went (#1897): by its request_id, the ref of the
        # transport answering it, so its asker's cancellation reaches only that one.
        self._routed_to: dict[str, str] = {}
        self._guard = threading.Lock()
        # Who is told the running list when it changes, and which held transports'
        # applications have ended (no longer running, until they are closed).
        self._watchers: list[Watcher] = []
        self._finished: set[str] = set()
        # The applications whose startup is pending, each by the reservation of the startup
        # that holds it: only that startup releases it (#3035).
        self._starting: dict[str, object] = {}
        self._started = threading.Condition(self._guard)
        self._closing = False

    def application(self, runtime: Any, application: str, operation: str,
                    inputs: Mapping[str, Any] | None = None) -> tuple[str, AppTransport]:
        """Retain one application instance in this context, across hosted operations.

        Pending startup is coordinated here, beside the existing held transports;
        unrelated applications and already-held communication remain usable.
        """
        deadline = time.monotonic() + IO_REQUEST_SECONDS
        with self._started:
            while application in self._starting and not self._closing:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AppError(f"{application} did not finish starting within the IO bound.")
                self._started.wait(remaining)
            if self._closing:
                raise AppError("This application context has ended.")
            for ref, transport in self._held.items():
                if transport.application == application and not transport.ended():
                    return ref, transport
            reservation = object()
            self._starting[application] = reservation
        ref = ""
        startup: list[dict[str, Any]] = []
        release: Callable[[], None] = lambda: None
        try:
            ref, transport, release = self.launch(runtime, application, operation,
                                                  dict(inputs or {}), startup.append)
            if not transport.connected(timeout=IO_REQUEST_SECONDS):
                # The pending startup is over once the application that did not attach is
                # closed: what waits for it (close_all, a retry) waits for no pump, which
                # may be an observer waiting on that very close (#3035).
                self.close(ref, closed=lambda: self._startup_over(application, reservation))
                ref = ""
                last_line = ""
                for message in startup:
                    last_line = _last_line(message.get("stdout"), last_line)
                raise AppError(f"{application} did not attach (exit code {transport.exit_code})"
                               + (f": {last_line}" if last_line else "."))
            return ref, transport
        except BaseException:
            if ref:
                self.close(ref, closed=lambda: self._startup_over(application, reservation))
            raise
        finally:
            release()
            self._startup_over(application, reservation)

    def _startup_over(self, application: str, reservation: object) -> None:
        """The pending startup holding ``reservation`` is over: whoever waits for it is told.

        A startup releases only its own reservation, and may do so more than once: once
        released, and a later startup of the same application reserved, a late release
        leaves that one held (#3035).
        """
        with self._started:
            if self._starting.get(application) is reservation:
                del self._starting[application]
            self._started.notify_all()

    def open(self, app: Any, application: str = "") -> tuple[str, AppTransport]:
        """Hold a new transport for the launched ``app``, not yet started; answer its ref.

        ``application`` is the application ``app`` is, as this context launched it.
        """
        ref = uuid.uuid4().hex
        transport = AppTransport(app, route=self._route, application=application,
                                 on_end=lambda: self._ended(ref))
        with self._guard:
            self._held[ref] = transport
        self._tell()
        return ref, transport

    def answer_requests(self, answer: Answerer) -> str:
        """Answer, as the application holding these transports, what they route to it (#1325).

        The application that launched them holds its own live object; an
        application it launched reaches that object by routing a request to the ref
        answered here, exactly as it reaches a transport this context holds. Each
        request is given to ``answer`` with its sender -- the application this
        context launched it as, and its run -- which routing establishes and the
        request cannot state. What ``answer`` returns is the answer, as a held
        transport's would be.
        """
        ref = uuid.uuid4().hex
        with self._guard:
            self._answerers[ref] = answer
        return ref

    def get(self, ref: str) -> AppTransport:
        """The transport held as ``ref``.

        Raises:
            TransportNotHeld: If this context holds no such transport.
        """
        with self._guard:
            transport = self._held.get(str(ref or ""))
        if transport is None:
            raise TransportNotHeld("No application transport is held under that ref.")
        return transport

    def launch(
        self, runtime: Any, application: str, operation: str, inputs: Mapping[str, Any],
        listener: Listener,
    ) -> tuple[str, AppTransport, Callable[[], None]]:
        """Launch one application operation and hold its transport, started (#1138).

        LaunchedApp launches the operation from its semantic inputs
        (``LaunchedApp.launch_operation``), this context holds the transport,
        ``listener`` is subscribed before anything is pushed, and the pumps start.

        Returns:
            The transport's ref, the transport, and the call that unsubscribes
            ``listener``.

        Raises:
            AppError: When the application cannot be launched.
        """
        launched = LaunchedApp.launch_operation(runtime, application, operation, dict(inputs))
        ref, transport = self.open(launched, application)
        release = transport.subscribe(listener)
        transport.start()
        return ref, transport, release

    def establish(
        self, runtime: Any, application: str, operation: str, inputs: Mapping[str, Any],
        *, timeout: float = IO_REQUEST_SECONDS,
    ) -> dict[str, Any]:
        """Launch one application operation and await its first projection (#1138).

        A hosted application sends its projection first (recipe
        app.serve_a_live_object_to_a_panel step 4). Both go back unchanged -- the
        ref a consumer attaches to, and the projection. Nothing here reads it.

        Returns:
            ``{"token": <transport ref>, "projection": <the first projection>}``,
            retaining its opaque ``object`` reference when the application names one.

        Raises:
            AppError: When the application cannot be launched, ends before sending a
                projection, or sends none within ``timeout``; it is closed then.
        """
        pushed: queue.Queue[dict[str, Any]] = queue.Queue()
        ref, transport, release = self.launch(
            runtime, application, operation, inputs, pushed.put)
        # The last line the application wrote, kept only to say why it ended (#1171).
        last_line = ""
        try:
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AppError(f"The application sent no projection within {timeout:g} s.")
                try:
                    message = pushed.get(timeout=min(_REQUEST_POLL_SECONDS, remaining))
                except queue.Empty:
                    if transport.ended():
                        raise AppError(
                            "The application ended before sending its projection "
                            f"(exit code {transport.exit_code})"
                            + (f": {last_line}" if last_line else ".")
                        ) from None
                    continue
                if "projection" in message:
                    return {"token": ref, "projection": message["projection"],
                            **({"object": message["object"]} if "object" in message else {})}
                last_line = _last_line(message.get("stdout"), last_line)
        except AppError:
            self.close(ref)
            raise
        finally:
            release()

    def close(self, ref: str, *, closed: Optional[Callable[[], None]] = None) -> None:
        """Close and drop the transport held as ``ref``.

        Closed from one of that transport's own pumps, it returns once the application
        is closed and joins neither of that transport's pumps (:meth:`AppTransport.close`,
        #2565); from any other thread it waits for the transport's pumps. ``closed`` is
        called once the application is closed, before its pumps are joined
        (:meth:`AppTransport.close`, #3035).
        """
        with self._guard:
            transport = self._held.pop(str(ref or ""), None)
            self._finished.discard(str(ref or ""))
        if transport is not None:
            self._tell()
            transport.close(closed=closed)

    def requested_by(self, request_id: str) -> Optional[str]:
        """The ref of the application that asked the routed request ``request_id``.

        Only while that request is outstanding (#1885): from routing until it ends --
        its one answer, or its ``request_end`` -- or the asker or its target ends.
        None for a request this context did not route, or one already ended. A
        routing fact only: what the request asked is never read.
        """
        with self._guard:
            return self._requested_by.get(str(request_id or ""))

    def held(self) -> list[HeldTransport]:
        """The running applications this context holds, each by its token, in no order
        that means anything.

        Running: held, and not yet ended -- an application that exited, however it
        exited, is gone from the list before it is closed. A directory only:
        nothing here reads what any application says.
        """
        with self._guard:
            return [HeldTransport(ref, transport.application)
                    for ref, transport in self._held.items() if ref not in self._finished]

    def watch(self, watcher: Watcher) -> Callable[[], None]:
        """Be told the complete running list now, and again whenever it changes.

        Changes are a transport opened, closed, or ended. Answers the call that
        stops it -- what a consumer whose own connection closes calls.
        """
        with self._guard:
            self._watchers.append(watcher)
        watcher(self.held())

        def unwatch() -> None:
            with self._guard:
                if watcher in self._watchers:
                    self._watchers.remove(watcher)
        return unwatch

    def _ended(self, ref: str) -> None:
        """A held transport's application ended: it is no longer running."""
        with self._guard:
            if ref not in self._held:
                return
            self._finished.add(ref)
        self._tell()

    def _tell(self) -> None:
        """Tell every watcher the running list as it now stands."""
        with self._guard:
            watchers = list(self._watchers)
        running = self.held()
        for watcher in watchers:
            watcher(running)

    def close_all(self) -> None:
        """Close and drop every transport this context holds: the context has ended.

        Dropped first, all at once under the guard, so from the moment the
        context ends nothing can reattach to a transport being closed, and a
        stream's own cleanup closing one by its ref finds it already gone.

        Then closed together. The transports are independent applications, so
        each closes on its own worker and keeps its own close -- asked, given its
        grace, stopped -- and the context's end takes as long as the slowest of
        them rather than the sum. Every one is attempted; a failure is raised
        once all have returned.

        Closed from one of a held transport's own pumps (an observer closing the
        context it is told by, #2565), the calling thread is named to each close as
        the one waiting: that transport returns once its application is closed and
        joins neither of that transport's pumps, while every other transport is closed and
        waited for as usual. Any other caller waits for every transport's pumps.
        """
        requester = threading.current_thread()
        with self._started:
            self._closing = True
            while self._starting:
                self._started.wait(IO_REQUEST_SECONDS)
            held = list(self._held.values())
            self._held.clear()
            self._finished.clear()
        if not held:
            return
        self._tell()
        with ThreadPoolExecutor(max_workers=len(held),
                                thread_name_prefix="app-transport-close") as closing:
            closed = [closing.submit(transport.close, requested_by=requester)
                      for transport in held]
        for one in closed:
            one.result()

    def _route(self, source: AppTransport, message: dict[str, Any]) -> None:
        """Route one application's request on its own worker, so the asker's pump never waits.

        An asker's cancellation of its outstanding request (#1897) is passed on at once.
        """
        if message.get(REQUEST_CANCEL) is True:
            self._cancel_routed(source, message)
            return
        threading.Thread(target=self._forward, args=(source, message),
                         name="app-transport-route", daemon=True).start()

    def _cancel_routed(self, source: AppTransport, message: dict[str, Any]) -> None:
        """Pass an asker's cancellation to the application answering its request (#1897).

        Only for a request this context routed, still outstanding, asked by ``source``
        itself: the cancellation goes to that request's destination alone, as
        ``{"request_cancel": true, "request_id"}``, and the destination owns cancelling
        its work. The request still ends as the destination ends it (``request_end``),
        which releases its tracking. Anything else -- a request already ended, another
        asker's, or one answered by the holder itself -- is not passed on. No payload is
        read.
        """
        request_id = str(message.get("request_id") or "")
        with self._guard:
            asker = next((ref for ref, one in self._held.items() if one is source), "")
            if not asker or self._requested_by.get(request_id) != asker:
                return
            destination = self._routed_to.get(request_id, "")
        try:
            self.get(destination).send({REQUEST_CANCEL: True, "request_id": request_id})
        except (TransportNotHeld, StateError, *CLOSED_ERRORS):
            # The answering application has ended: its request ends with it (#1884).
            _logger.info("A routed request's cancellation found its destination ended.")

    def _forward(self, source: AppTransport, message: dict[str, Any]) -> None:
        """Send a request to the transport it names and its answer back to the asker (#1196).

        The asker's request_id is kept end to end. A destination this context does
        not hold, a payload that is not a command, a target that does not answer
        within IO_REQUEST_SECONDS or ends first -- each is answered to the asker as
        ``{"error": ..., "request_id": ...}``. An asker that has ended is not
        answered: its request ended with it, and nothing is kept.

        A target that answers with several messages (``request_end: false``, #1884)
        is followed: each later message goes to the asker under the same id, after
        the first and in order, with ``request_end`` in the envelope, until one ends
        the request; the page's subscribers still receive them. IO_REQUEST_SECONDS
        bounds the first answer only. The payload is never read.
        """
        request_id = message.get("request_id")
        if not request_id:
            # Nothing could carry an answer back; the request is malformed at its source.
            _logger.warning("A routed request arrived without a request_id and was not routed.")
            return
        route = message.get(_ROUTE_KEY) or {}
        payload = route.get("payload")
        try:
            if not isinstance(payload, dict):
                raise ConfigError("A routed request carries one command as its payload.")
            named = str(route.get("destination") or "")
            with self._guard:
                answerer = self._answerers.get(named)
            # WHO ASKED, as this context knows it (#1325, #1929): the asking application
            # and its run, established by routing. It travels with the request in the
            # envelope, replacing whatever the payload stated, so the answering
            # application's capabilities see the caller routing identified.
            sender = {"application": source.application, "run_id": source.run_id}
            routed = {**payload, "request_id": request_id, REQUEST_SENDER: sender}
            if answerer is not None:
                # The holder answers it, told who asked.
                answer = {"answer": answerer(routed, sender), "request_id": request_id}
                _answer(source, answer)
                return
            destination = self.get(named)
            # Later messages wait until the first answer has gone, so the asker reads
            # them in the order the target sent them.
            ordering = threading.Lock()
            held_back: list[dict[str, Any]] = []
            first_sent = False
            # The request's origin, while it is outstanding (#1885).
            with self._guard:
                asker = next((ref for ref, one in self._held.items() if one is source), "")
                if asker:
                    self._requested_by[str(request_id)] = asker
                    self._routed_to[str(request_id)] = named

            def relayed(later: dict[str, Any]) -> None:
                # A later message of a request the target answers with several (#1884):
                # to the asker, under the same id, its end said in the envelope.
                ended = later.get(REQUEST_END) is not False
                envelope = {"answer": later, "request_id": request_id, REQUEST_END: ended}
                if ended:
                    self._released(request_id)
                with ordering:
                    if not first_sent:
                        held_back.append(envelope)
                        return
                _answer(source, envelope)

            try:
                first = destination.request(routed, following=relayed)
            except AppError:
                self._released(request_id)
                raise
            if first.get(REQUEST_END) is not False:
                self._released(request_id)
            answer = {"answer": first, "request_id": request_id,
                      **({REQUEST_END: first[REQUEST_END]} if REQUEST_END in first else {})}
            with ordering:
                _answer(source, answer)
                for envelope in held_back:
                    _answer(source, envelope)
                first_sent = True
            return
        except TransportNotHeld:
            answer = {"error": "No application with that transport is held here.",
                      "request_id": request_id}
        except AppError as refused:
            answer = {"error": str(refused), "request_id": request_id}
        _answer(source, answer)


    def _released(self, request_id: Any) -> None:
        """A routed request has ended: its origin is no longer kept (#1885)."""
        with self._guard:
            self._requested_by.pop(str(request_id), None)
            self._routed_to.pop(str(request_id), None)


def _answer(source: AppTransport, answer: dict[str, Any]) -> None:
    """Send ``answer`` to the asking transport, unless its application has ended."""
    if source.ended():
        return
    try:
        source.send(answer)
    except (StateError, *CLOSED_ERRORS):
        # The asker ended between the check and the send; nothing waits for it.
        return


def _last_line(chunk: Any, previous: str) -> str:
    """The last non-empty line of an output chunk, bounded; ``previous`` when it has none."""
    lines = [line.strip() for line in str(chunk or "").splitlines() if line.strip()]
    return lines[-1][:_LAST_LINE_CHARS] if lines else previous
