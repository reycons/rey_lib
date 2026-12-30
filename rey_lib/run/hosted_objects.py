"""The objects one running application hosts: the reusable multi-object contract (#1223).

An application exposes this contract wherever it runs; the invoking context owns
whether and for how long an instance is retained -- a BFF PageRuntime starts one
and reuses it while it lives, a Workflow by its own lifetime, a CLI for one
invocation. The application owns its hosted objects' lifetimes, and a consumer
holds only a reference to one object -- its opaque id, over the instance's
transport::

    invoking context -> one application instance -> HostedObjects -> object A, object B ...
    Panel A -> {transport, object A}        Panel B -> {transport, object B}

The protocol on the application's channel:

    {"command": "open", "subject"?, "identity", "request_id"}
        -> {"object": <id>, "projection": ..., "request_id"}
    {"command": "projection", "object", "request_id"?}
        -> {"object": <id>, "projection": ..., "request_id"?}
    {"command": "release", "object", "request_id"?}
        -> {"object": <id>, "released": true}, then where an id was given
           {"object": <id>, "released": true, "request_id"}
    {"command": <any other>, "object", ...}
        -> answered by that object (its own commands: update, execute, invoke, ...)
    {"command": "dispatch", "object", "payload": <semantic command>}
        -> answered by that object, preserving a payload's internal part selector
    {"command": "close"}            ends serving

Every message an object sends names it, so one transport carries many objects'
messages. A refusal is answered ``{"error", "command", "request_id", "object"?}``;
serving goes on. Releasing an object ends the object, never the application;
when serving ends, every object still held is released.

A HOSTED OBJECT OWNS ITS LIFECYCLE (#3172): state, admission, outstanding work,
messages and release. Its one state only moves forward::

    opening -> open -> closing -> retired -> released
    opening -> retired          (refused, withdrawn or abandoned)

``reason`` is the first cause of closing and ``notice`` the "released" still to be
sent. A closing object accepts nothing and finishes what it accepted; a retired
one publishes no more of the application's messages while counted work ends; a
released one has freed its resources. Every object has its own thread and one
loop. A part lives within its owning object's lifecycle and has no thread.

A MESSAGE IS DECIDED BY APPENDING IT to the object's outbox, in one locked step.
One method drains the outbox, at most one thread is in it, and it holds no lock
while it sends.

HostedObjects manages the collection: it reads the channel, hands commands over,
asks an object to close and waits for it.

AN OPENING MAY BE WITHDRAWN (#3173): where its asker cancels the opening's request,
an object still opening publishes nothing and is released once its construction
returns; one already answered is released, and ``released`` is all it still sends.

Nothing here knows any subject: the application constructs each subject's hosted
object (``Hosted``) from its identity, handing it the ``emit`` its messages go
out through.
"""

from __future__ import annotations

import uuid
import queue
import threading
import time
from concurrent.futures import Future
from functools import partial

from typing import Any, Callable, Mapping, Protocol

from rey_lib.errors.error_utils import AppError, ConfigError
from rey_lib.logs import AppLogger
from rey_lib.run.app_channel import IO_REQUEST_SECONDS, on_request_cancel

__all__ = ["Emit", "Hosted", "HostedObjects", "ServedObject"]

_logger = AppLogger(__name__)
# Where a serving application's time went, apart from its other records (#3180).
_timings = AppLogger(f"{__name__}.timings")

#: At shutdown, what every object has in total before it is asked whether it is
#: overdue, inside the launcher's own limit (#3166 D3b). Counted work is waited for.
_SHUTDOWN_SECONDS = 8.0

#: An object's states, in the only order it moves through them.
_OPENING, _OPEN, _CLOSING, _RETIRED, _RELEASED = range(5)
_STATES = ("opening", "open", "closing", "retired", "released")


def _release_idle_sessions() -> None:
    """Give back every idle database session the runtime's owner holds (#1309)."""
    # rey_lib.run is never an import-time dependency of rey_lib.db.
    from rey_lib.db.connection import connection_owner  # noqa: PLC0415

    connection_owner().release_idle()


#: Sends one message about one hosted object; the object's id is added to it.
Emit = Callable[[dict[str, Any]], None]

#: The commands HostedObjects answers itself; any other goes to the object.
_PROTOCOL = frozenset({"open", "projection", "release", "close", "dispatch"})

#: What a refusal says, each true about whether the command ran (#3172).
_NOT_ACCEPTED = "The object is closing and did not accept this command."
_NOT_RUN = "The object ended before this command started. It was not run."
_FAILED = "The object failed while this command was running. It may have taken effect."
_CONTINUES = ("The object was closed before this command finished. "
              "Its work continues and its result is not reported here.")


class Hosted(Protocol):
    """One hosted object, as its application wraps its canonical object."""

    def projection(self) -> dict[str, Any]:
        """The object's current projection, under its governed presentation."""

    def answer(self, command: dict[str, Any]) -> None:
        """Answer one of the object's own commands, through the emit it was given.

        Raises:
            AppError: When the object refuses the command.
        """

    def release(self) -> None:
        """The object is no longer held: let go of what it holds."""


#: Constructs a subject's hosted object from its identity, with its emit.
Construct = Callable[[str, Mapping[str, Any], Emit], Hosted]


class ServedObject:
    """A serving function's channel, scoped to one HostedObjects object.

    Existing hosts keep their serving loops and workers. This gives them their
    commands and carries their messages to the object that hosts them, which
    owns their lifecycle; it launches no process and owns no domain state.
    """

    def __init__(self, serve: Callable[[Any], None], emit: Emit,
                 project: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> None:
        self._serve = serve
        self._emit = emit
        self._project = project or (lambda value: value)
        self._projection: dict[str, Any] | None = None
        self._object: _HostedThread | None = None
        # For a subclass that keeps its own references across threads.
        self._guard = threading.RLock()

    def _hosting(self) -> _HostedThread:
        """The object that hosts this one.

        Raises:
            ConfigError: When none does.
        """
        if self._object is None:
            raise ConfigError("This hosted object is not being served.")
        return self._object

    def handed_on(self, work: Future) -> Future:
        """Count ``work``, which the serving loop handed to run beside it, until it ends.

        It ends however it ends: returned, failed or cancelled. A submission that
        fails hands nothing on and is never counted.

        Args:
            work: The future the submission returned.

        Returns:
            ``work`` itself.

        Raises:
            ConfigError: When the object takes no more work.
        """
        self._hosting().hand_on(work)
        return work

    def commands(self):
        """The commands of the object, in order, then ``close``."""
        yield from self._hosting().commands()
        yield {"command": "close"}

    def emit(self, message: dict[str, Any]) -> None:
        hosting = self._object
        if hosting is None:
            self._emit(message)
            return
        if hosting.retired():
            return  # work that outlived a closed object reaches nothing released
        part = hosting.part_for(message)
        if part is not None:
            hosting.relay(message, part)
            return
        if isinstance(message.get("projection"), dict):
            try:
                value = self._project(message["projection"])
            except ConfigError:
                if hosting.retired():
                    return  # it closed while this was computed
                raise
            self._projection = value
            if hosting.open(value):
                return
            message = {**message, "projection": value}
        self._emit(message)

    def projection(self) -> dict[str, Any]:
        return dict(self._projection or {})

    def answer(self, command: dict[str, Any]) -> None:
        self.dispatch({key: value for key, value in command.items() if key != "object"})

    def dispatch(self, command: dict[str, Any]) -> None:
        """Carry a semantic command with its own object field without replacing it."""
        if not self._hosting().post(None, command.get("command"), command,
                                    command.get("request_id")):
            raise ConfigError(_NOT_ACCEPTED)

    def part(self, name: str, initial: dict[str, Any], emit: Emit,
             on_release: Callable[[], None] | None = None) -> Hosted:
        """Expose an existing serving loop's addressed child through HostedObjects."""
        # It takes the name when its owner adopts it: one refused takes nothing.
        return _Part(self, name, initial, on_release)

    def release(self) -> None:
        """Its serving function has returned by the time the host releases it."""

    def wait(self) -> None:
        """At application end, wait for this object's existing close/work policy."""
        if self._object is not None:
            self._object.thread.join()

    def ended(self) -> bool:
        return self._object is None or not self._object.alive()


class _Part:
    """A serving loop's addressed child, within its owning object's lifecycle.

    ``held``, then ``closing`` once its release is accepted, ``retired`` while work
    of its own commands outlives that release, and ``released`` once. It has no
    thread, queue, lock or account.
    """

    def __init__(self, parent: ServedObject, name: str, initial: dict[str, Any],
                 on_release: Callable[[], None] | None) -> None:
        self.parent = parent
        self.name = name
        self.id = ""
        self.state = "held"
        self.notice: dict[str, Any] | None = None
        self._initial: dict[str, Any] | None = initial
        self._on_release = on_release

    def adopted(self, object_id: str) -> None:
        """Its owner holds it under ``object_id``."""
        self.id, self.notice = object_id, {"released": True}

    def advance(self, state: str) -> None:
        self.state = state

    def say(self, message: dict[str, Any]) -> None:
        """What it says of itself when released replaces its notice."""
        if self.notice is not None:
            self.notice = message

    def take_notice(self) -> dict[str, Any] | None:
        notice, self.notice = self.notice, None
        return notice

    def projection(self) -> dict[str, Any]:
        if self._initial is not None:
            initial, self._initial = self._initial, None
            return initial
        asked = self.parent._hosting().ask(
            self, "command", {"command": "projection", "object": self.name})
        return asked.result(timeout=IO_REQUEST_SECONDS)["projection"]

    def answer(self, command: dict[str, Any]) -> None:
        if not self.parent._hosting().post(self, command.get("command"),
                                           {**command, "object": self.name},
                                           command.get("request_id")):
            raise ConfigError(_NOT_ACCEPTED)

    def release(self) -> None:
        """Run its release callback; its owner decides when."""
        if self._on_release is not None:
            self._on_release()


class _HostedThread:
    """A hosted object as the host knows it: it owns its whole lifecycle.

    Its thread, state, admission, account of accepted work, answers, outbox, parts
    and release sequence are changed only by its own methods, under its one lock.
    No message is sent, nothing is reported and no application code runs while
    that lock is held.

    Args:
        channel: Where its messages go.
        active: Told +1 and -1 as it starts and stops running.
        announce: How its opening is answered on the channel: None where only
            in-process code asked for it, else the fields of that answer.
    """

    def __init__(self, channel: Emit, active: Callable[[int], None],
                 announce: dict[str, Any] | None) -> None:
        self.object_id = uuid.uuid4().hex
        self.hosted: Any = None
        self.thread: threading.Thread | None = None
        self.guard = threading.RLock()
        self.state = _OPENING
        self.reason = ""
        self.notice: dict[str, Any] | None = None
        #: The first projection, or why there is none.
        self.opening: Future = Future()
        self._channel = channel
        # What the opening is of, when it began and when it was built (#3180).
        self.kind = ""
        self.began = time.monotonic()
        self.constructed: float | None = None
        self._active = active
        self._announce = announce
        self._inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        #: The accepted work whose code has not all ended.
        self._entries: dict[int, dict[str, Any]] = {}
        self._current: dict[str, Any] | None = None
        self._parts: list[_Part] = []  # in the order held
        self._outbox: list[dict[str, Any]] = []
        self._sending = False  # a thread has claimed the outbox

    # -- what others ask of it ---------------------------------------------------------

    def start(self, target: Callable[[], None]) -> None:
        self.thread = threading.Thread(target=target, name="hosted-object", daemon=True)
        self.thread.start()
        if self._announce is not None:
            held = threading.Timer(IO_REQUEST_SECONDS, self._say_held)
            held.daemon = True
            self.opening.add_done_callback(lambda _done: held.cancel())
            held.start()

    def alive(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def retired(self) -> bool:
        """Whether, outside, the object is gone."""
        return self.state >= _RETIRED

    def part(self, object_id: str) -> _Part | None:
        """The part held as ``object_id``, until it is released."""
        with self.guard:
            return next((part for part in self._parts
                         if part.id == object_id and part.state != "released"), None)

    def running(self) -> Future | None:
        """What ends with the command this object's thread, the caller's, is running."""
        if self.thread is not threading.current_thread() or self._current is None:
            return None
        return self._current["ran"]

    def open(self, projection: dict[str, Any]) -> bool:
        """Its first projection, answered in the step that opens it; False afterwards."""
        with self.guard:
            if self.state != _OPENING:
                return False
            self.state = _OPEN
            if self.reason != "shutdown":
                self.notice = self.notice or {"released": True}
            if self._announce is not None:
                self._outbox.append(
                    {"object": self.object_id, "projection": projection, **self._announce})
            if self.reason:  # asked to close while opening
                self._advance_to_closing()
            self.opening.set_result(projection)
        self._record_opening("opened")
        self._flush()
        return True

    def named(self, kind: str) -> None:
        """Say what this opening is of, for its timed record."""
        self.kind = kind

    def _record_opening(self, outcome: str) -> None:
        """One timed record of an opening this application was asked for (#3180)."""
        if self._announce is None:
            return
        now, built = time.monotonic(), self.constructed
        if outcome != "opened":
            outcome += " during " + ("construction" if built is None else "first projection")
        _timings.info(
            "hosted objects: open of %s %s after %.3f s "
            "(construction %.3f s, first projection %.3f s).",
            self.kind or "object", outcome, now - self.began,
            (built or now) - self.began, 0.0 if built is None else now - built)

    def _say_held(self) -> None:
        """Name the step an opening is still in once it is held past the limit (#3180)."""
        if not self.opening.done():
            _timings.warning(
                "hosted objects: open of %s is still in %s after %.0f s.",
                self.kind or "object",
                "construction" if self.constructed is None else "first projection",
                time.monotonic() - self.began)

    def refuse_opening(self, refusal: AppError) -> bool:
        """Refuse the opening where it is still unanswered; False where it is not."""
        with self.guard:
            if self.state != _OPENING:
                return False
            self.state, self.reason = _RETIRED, self.reason or "failed"
            if self._announce is not None:
                self._outbox.append({"error": str(refusal), "command": "open", **self._announce})
            self.opening.set_exception(refusal)
            self._inbox.put({"kind": "close"})
        if self._announce is not None:
            self._record_opening("timed out" if "no initial projection" in str(refusal)
                                 else "failed")
            refusal.report("hosted objects: open", source=__name__)
        self._flush()
        return True

    def end(self) -> None:
        """Close for shutdown: finish and answer what was accepted."""
        with self.guard:
            if self._request() is None:
                self.notice = None
            self._close("shutdown")

    def withdraw(self) -> None:
        """Its asker gave the opening up: publish nothing but the release of an answered one."""
        with self.guard:
            if self.state == _OPENING:
                self.state, self.reason = _RETIRED, self.reason or "withdrawn"
                self.opening.set_exception(ConfigError("The opening was withdrawn."))
            elif self.state == _OPEN:
                self.state, self.reason = _RETIRED, "withdrawn"
                for entry in self._entries.values():
                    entry["answer"] = "none"
            self._inbox.put({"kind": "close"})

        if self.reason == "withdrawn" and self.opening.done() and self.opening.exception():
            self._record_opening("withdrawn")

    def overdue(self, spare: bool) -> bool | None:
        """Answer the shutdown deadline, in one step.

        Returns:
            True where it opened and has counted work, so it is waited for; None
            where ``spare`` and it is an in-process opening, to be asked again;
            False where it has retired silently and is no longer waited for.
        """
        with self.guard:
            opened = self.opening.done() and self.opening.exception() is None
            if opened and self._entries:
                return True
            if spare and not self.opening.done() and self._announce is None:
                return None
            self.state = max(self.state, _RETIRED)
            self.notice = None
            for part in self._parts:
                part.take_notice()
            for entry in self._entries.values():
                entry["answer"] = "none"
            self._outbox.clear()
            if not self.opening.done():
                self.opening.set_exception(ConfigError("The object was abandoned at shutdown."))
            self._inbox.put({"kind": "close"})
        return False

    # -- admission and the account of accepted work -----------------------------------

    def post(self, part: _Part | None, command: Any, message: dict[str, Any],
             request_id: Any, kind: str = "command") -> bool:
        """The channel's entrance: check, count and queue in one step, or take nothing."""
        with self.guard:
            if self.state != _OPEN or (part is not None and part.state != "held"):
                return False
            if kind == "release":
                self.state, self.reason = _CLOSING, self.reason or "release"
            elif kind == "part_release":
                part.advance("closing")
            self._add(kind, part, command, message, request_id)
        return True

    def ask(self, part: _Part | None, kind: str, message: dict[str, Any]) -> Future:
        """Queue work that code already counted asks for; its answer comes back here.

        Raises:
            ConfigError: When the object is gone, or ``part`` is no longer held.
        """
        waiter: Future = Future()
        with self.guard:
            if self.retired() or (part is not None and part.state != "held"):
                raise ConfigError(_NOT_ACCEPTED)
            self._add(kind, part, message.get("command"), message, None, waiter)
        return waiter

    def read(self) -> dict[str, Any]:
        """Its projection, read on its own thread."""
        if self.thread is not threading.current_thread():
            return self.ask(None, "projection", {"command": "projection"}).result()["projection"]
        with self.guard:
            entry = self._entry("projection", None, "projection", {}, None, None)
        try:
            return self.hosted.projection()
        finally:
            self._piece_ended(entry)

    def drop(self, part: _Part) -> None:
        """The application lets a part go; it waits for nothing."""
        with self.guard:
            if part.state != "held" or self.retired():
                return
            part.advance("closing")
            if self.state != _CLOSING:  # a closing object releases it with itself
                self._add("part_release", part, "release", {}, None)

    def adopt(self, part: _Part, object_id: str) -> None:
        """Hold ``part`` under ``object_id``.

        Raises:
            ConfigError: When the object is gone; nothing was announced.
        """
        with self.guard:
            if self.retired():
                raise ConfigError("The object that would hold this part has been closed.")
            part.adopted(object_id)
            self._parts[:] = [one for one in self._parts
                              if not (one.name == part.name and one.state == "released")]
            self._parts.append(part)

    def hand_on(self, work: Future) -> None:
        """Count ``work`` with the command being run, or as its own, until it ends.

        Raises:
            ConfigError: When the object is gone and no command of it is running.
        """
        with self.guard:
            entry = self._current if self.thread is threading.current_thread() else None
            if entry is None:
                if self.retired():
                    raise ConfigError(_NOT_ACCEPTED)
                entry = self._entry("handed", None, None, {}, None, None)
                entry["pieces"] = 0
            entry["pieces"] += 1
        work.add_done_callback(lambda _work: self._piece_ended(entry))

    def _entry(self, kind: str, part: _Part | None, command: Any, message: dict[str, Any],
               request_id: Any, waiter: Future | None) -> dict[str, Any]:
        """Count one piece of work: its own run is its first piece. The lock is held."""
        loop_id = request_id
        if part is not None and command == "projection" and loop_id is None:
            loop_id = uuid.uuid4().hex  # the loop answers by it; it is never published
            message = {**message, "request_id": loop_id}
        entry = {"kind": kind, "part": part, "command": command, "message": message,
                 "request_id": request_id, "loop_id": loop_id, "waiter": waiter,
                 "answer": "none" if request_id is None and waiter is None else "due",
                 "pieces": 1, "ran": Future()}
        self._entries[id(entry)] = entry
        return entry

    def _add(self, kind: str, part: _Part | None, command: Any, message: dict[str, Any],
             request_id: Any, waiter: Future | None = None) -> None:
        """Count and queue. The lock is held."""
        self._inbox.put(self._entry(kind, part, command, message, request_id, waiter))

    def _finish(self, entry: dict[str, Any]) -> None:
        """The thread's own run of ``entry`` has ended."""
        self._current = None
        self._piece_ended(entry)
        entry["ran"].set_result(None)

    def _piece_ended(self, entry: dict[str, Any]) -> None:
        """Uncount ``entry`` when the last piece of its code has ended."""
        with self.guard:
            entry["pieces"] -= 1
            if entry["pieces"] or self._entries.pop(id(entry), None) is None:
                return
            part = entry["part"]
            if (part is not None and part.state == "retired"
                    and not any(one["part"] is part for one in self._entries.values())):
                self._inbox.put({"kind": "part_release", "part": part, "answer": "none",
                                 "pieces": 1, "ran": Future()})
            if self.state != _OPEN and not self._unfinished():
                self._inbox.put({"kind": "wake"})

    def _unfinished(self) -> list[dict[str, Any]]:
        """The counted work, but the release request itself."""
        return [one for one in self._entries.values() if one["kind"] != "release"]

    def _request(self) -> dict[str, Any] | None:
        return next((one for one in self._entries.values() if one["kind"] == "release"), None)

    # -- messages: decided by appending, sent by one method ----------------------------

    def emit(self, message: dict[str, Any]) -> None:
        """What the application's object is constructed with."""
        if isinstance(self.hosted, _Part):
            self.hosted.parent._hosting().relay(message, self.hosted)
        else:
            self.relay(message, None)

    def relay(self, message: dict[str, Any], part: _Part | None) -> None:
        """One message of the object, or of ``part``."""
        if message.get("released") is not True:
            self._publish(message, part)
        elif part is not None:  # it asks for the one release sequence
            part.say(message)
            self.drop(part)
        else:
            with self.guard:
                if self.state <= _OPEN:
                    self.notice = message
                    self._close("release")

    def part_for(self, message: dict[str, Any]) -> _Part | None:
        """The part a serving loop's message is about, or None for the object itself.

        Raises:
            ConfigError: When it names a part that was never held.
        """
        name = str(message.get("object") or "")
        with self.guard:
            addressed = next((one["part"] for one in self._matching(message.get("request_id"))
                              if one["part"] is not None), None)
            if not name or (addressed is not None and addressed.name == name):
                return addressed
            named = next((one for one in reversed(self._parts) if one.name == name), None)
        if named is None and not self.retired():
            raise ConfigError(f"No hosted part is held as {name!r}.")
        return named

    def _matching(self, loop_id: Any) -> list[dict[str, Any]]:
        """The entries the loop knows by ``loop_id``."""
        if loop_id is None:
            return []
        return [one for one in self._entries.values()
                if one["loop_id"] is not None and str(one["loop_id"]) == str(loop_id)]

    def _publish(self, message: dict[str, Any], part: _Part | None) -> None:
        """Decide one of the application's messages, then send it."""
        with self.guard:
            entries = self._matching(message.get("request_id"))
            if self.retired() or any(one["answer"] == "refused" for one in entries):
                return
            if part is None:
                part = next((one["part"] for one in entries if one["part"] is not None), None)
            if part is not None and part.state in ("retired", "released"):
                return
            waiter = next((one["waiter"] for one in entries if one["waiter"] is not None), None)
            for entry in entries:
                if entry["answer"] == "due":
                    entry["answer"] = "answered"
            if waiter is not None:
                if not waiter.done():
                    waiter.set_result(message)
                return
            sent = {**message, "object": self.object_id if part is None else part.id}
            if entries:
                sent.pop("request_id", None)
                if entries[0]["request_id"] is not None:
                    sent["request_id"] = entries[0]["request_id"]
            self._outbox.append(sent)
        self._flush()

    def _refuse(self, entry: dict[str, Any], text: str, own: bool = False) -> None:
        """Decide the refusal of ``entry``. The lock is held.

        Args:
            own: The object's own refusal, sent also where no id asked for one.
        """
        if entry["answer"] != "due" and not (own and entry["answer"] == "none"):
            return
        entry["answer"] = "refused"
        if entry["waiter"] is not None:
            if not entry["waiter"].done():
                entry["waiter"].set_exception(ConfigError(text))
        elif not self.retired():
            part = entry["part"]
            sent = {"error": text, "command": entry["command"],
                    "object": self.object_id if part is None else part.id}
            if entry["request_id"] is not None:
                sent["request_id"] = entry["request_id"]
            self._outbox.append(sent)

    def _answered(self, request: dict[str, Any], refusal: AppError | None = None) -> None:
        """Decide the answer to a release request. The lock is held."""
        if request["answer"] != "due":
            return
        request["answer"] = "answered"
        part = request["part"]
        sent = {"released": True} if refusal is None else {"error": str(refusal),
                                                           "command": "release"}
        self._outbox.append({**sent, "object": self.object_id if part is None else part.id,
                             "request_id": request["request_id"]})

    def _say(self, part: _Part | None) -> None:
        """Decide the notice of ``part`` or of the object, once. The lock is held."""
        if part is not None:
            notice = part.take_notice()
            if notice is not None and self.notice is not None:
                self._outbox.append({**notice, "object": part.id})
        elif self.notice is not None:
            self._outbox.append({**self.notice, "object": self.object_id})
            self.notice = None

    def _flush(self) -> None:
        """Send the outbox; the one method that calls the channel for this object."""
        with self.guard:
            if self._sending:
                return  # its sender takes what was added
            self._sending = True
        while True:
            with self.guard:
                if not self._outbox:
                    self._sending = False
                    if self.state == _RELEASED:
                        self._inbox.put({"kind": "wake"})
                    return
                message = self._outbox.pop(0)
            refusal = HostedObjects._guarded(partial(self._channel, message))
            if refusal is not None:
                refusal.report("hosted objects: send", source=__name__)

    # -- its thread: make, open, serve, settle, release ---------------------------------

    def live(self, make: Callable[[Emit], Hosted]) -> None:
        """The object's whole life, on its own thread."""

        def construct() -> None:
            self.hosted = make(self.emit)
            self.constructed = time.monotonic()

        refusal = HostedObjects._guarded(construct)
        if refusal is not None:
            self.refuse_opening(refusal)
        elif isinstance(self.hosted, _Part):
            # Only the reference was to be made: its owning object decides the rest.
            with self.guard:
                if self.state == _OPENING:
                    self.state = _RETIRED
                    self.opening.set_result(None)
            return
        elif self.state == _OPENING:
            if isinstance(self.hosted, ServedObject):
                self._serve()
            else:
                self._answer_inline()
        self._settle()
        self._release()

    def _serve(self) -> None:
        """Run a serving object's own function until it returns."""
        timer = threading.Timer(IO_REQUEST_SECONDS, self.refuse_opening, [
            ConfigError("The hosted object sent no initial projection.")])
        timer.daemon = True
        self.opening.add_done_callback(lambda _done: timer.cancel())
        timer.start()
        self.hosted._object = self
        failure = HostedObjects._guarded(partial(self.hosted._serve, self.hosted))
        if failure is not None:
            self._fail(failure, served=True)
        elif not self.refuse_opening(ConfigError("The object ended before projecting.")):
            current = self._current
            with self.guard:
                self._close("returned")
                # Returning on a close it was sent is what that command asked.
                if current is not None and current["message"].get("command") != "close":
                    self._refuse(current, _FAILED)
            self._flush()
            if current is not None:
                self._finish(current)

    def _answer_inline(self) -> None:
        """Project an inline object, then run its commands."""
        first: list[dict[str, Any]] = []
        refusal = HostedObjects._guarded(lambda: first.append(self.hosted.projection()))
        if refusal is not None:
            self.refuse_opening(refusal)
            return
        self.open(first[0])

        def answer() -> None:
            for message in self.commands():
                entry = self._current
                try:
                    self.hosted.answer(message)
                except AppError as error:  # its own refusal; it is kept
                    self._refuse_own(entry, error)

        failure = HostedObjects._guarded(answer)
        if failure is not None:
            self._fail(failure, served=False)

    def _fail(self, failure: AppError, *, served: bool) -> None:
        """Close first, then report, then refuse what was running."""
        current = self._current
        if not self.refuse_opening(failure):
            with self.guard:
                self._close("failed")
            name = "hosted object" if served or current is None else (
                f"hosted objects: {current['command']}")
            failure.report(name, source=__name__)
            if served:
                self._publish({"error": str(failure)}, None)
        if current is not None:
            with self.guard:
                self._refuse(current, _FAILED)
            self._flush()
            self._finish(current)

    def commands(self):
        """The one loop: run the host's own entries and yield the rest, in order."""
        while True:
            entry = self._next()
            kind = entry["kind"]
            if kind in ("close", "release"):
                self._retire_unfinished()
                return
            if kind in ("projection", "part_release"):
                self._run_own(entry)
            elif kind == "command":
                self._current = entry
                yield entry["message"]
                self._finish(entry)

    def _next(self) -> dict[str, Any]:
        """Wait at the one waiting place; an open or closing object is idle there."""
        resting = self.state in (_OPEN, _CLOSING)
        if resting:
            self._active(-1)
        entry = self._inbox.get()
        if resting:
            self._active(1)
        return entry

    def _run_own(self, entry: dict[str, Any]) -> None:
        """A projection of the object, or the release of a part."""
        if entry["kind"] == "part_release":
            self._release_part(entry["part"], entry)
            return
        self._current = entry
        try:
            value = self.hosted.projection()
        except AppError as error:
            self._refuse_own(entry, error)
        else:
            if entry["waiter"] is None:
                self._publish({"projection": value, "request_id": entry["loop_id"]}, None)
            elif not entry["waiter"].done():
                entry["waiter"].set_result({"projection": value})
        self._finish(entry)

    def _refuse_own(self, entry: dict[str, Any], error: AppError) -> None:
        """Report and answer a command the object itself refused."""
        error.report(f"hosted objects: {entry['command']}", source=__name__)
        with self.guard:
            self._refuse(entry, str(error), own=True)
        self._flush()

    def _leftover(self, entry: dict[str, Any]) -> None:
        """One queued entry once no loop runs commands."""
        if entry["kind"] == "command":
            with self.guard:
                self._refuse(entry, _NOT_RUN)
            self._flush()
            self._finish(entry)
        elif entry["kind"] in ("projection", "part_release"):
            failure = HostedObjects._guarded(partial(self._run_own, entry))
            if failure is not None:
                self._fail(failure, served=False)

    def _settle(self) -> None:
        """Once the loop has ended: what it had queued, in order."""
        while not self._inbox.empty():
            self._leftover(self._inbox.get())

    # -- release, always on this thread --------------------------------------------------

    def _close(self, reason: str) -> None:
        """Stop accepting, for the first reason given. The lock is held."""
        if self.state > _OPEN:
            return
        self.reason = self.reason or reason
        if self.state == _OPEN:  # one still opening opens straight into closing
            self._advance_to_closing()

    def _advance_to_closing(self) -> None:
        """The lock is held."""
        self.state = _CLOSING
        self._inbox.put({"kind": "close"})

    def _retire_unfinished(self) -> None:
        """Retire now where work is unfinished and the reason is not shutdown: one step.

        A withdrawn opening is retired already: only its notices are left to say.
        """
        with self.guard:
            closing = self.state == _CLOSING and self.reason != "shutdown"
            withdrawn = self.state == _RETIRED and self.reason == "withdrawn"
            if not (closing or withdrawn) or not self._unfinished():
                return
            request = self._request()
            for entry in self._unfinished():
                self._refuse(entry, _CONTINUES)
            for part in self._parts:
                if part.state in ("held", "closing"):
                    part.advance("retired")
                    self._say(part)
            self._say(None)
            if request is not None:  # its code ends here
                self._answered(request)
                del self._entries[id(request)]
            self.state = _RETIRED
        self._flush()

    def _release_part(self, part: _Part, entry: dict[str, Any] | None) -> None:
        """Release a part, or retire it while work of its own commands is unfinished."""
        running = False
        if part.state != "released":
            with self.guard:
                others = [one for one in self._entries.values()
                          if one["part"] is part and one is not entry]
                running = bool(others)
                if running and part.state != "retired":
                    for other in others:
                        self._refuse(other, _CONTINUES)
                    part.advance("retired")
                    self._say(part)
                    if entry is not None:
                        self._answered(entry)
            if not running:
                self._let_go(part, entry)
        self._flush()
        if entry is not None:
            self._finish(entry)

    def _let_go(self, part: _Part, entry: dict[str, Any] | None) -> None:
        """A part's callback, unless a newer part holds its name; then its notice."""
        newest = next((one for one in reversed(self._parts) if one.name == part.name), part)
        refusal = HostedObjects._guarded(part.release) if newest is part else None
        with self.guard:
            self._say(part)
            if entry is not None:
                self._answered(entry, refusal)
            part.advance("released")
        if refusal is not None:
            refusal.report("hosted objects: release", source=__name__)

    def _release(self) -> None:
        """The release sequence."""
        with self.guard:
            self._close("release")
        self._retire_unfinished()
        while True:
            with self.guard:  # retired in the step that finds nothing counted
                if not self._unfinished():
                    self.state = max(self.state, _RETIRED)
                    break
            self._leftover(self._next())
        for part in list(self._parts):
            if part.state != "released":
                self._release_part(part, None)
        refusal = None
        if self.hosted is not None:
            refusal = HostedObjects._guarded(self.hosted.release)
        with self.guard:
            request = self._request()
            asked = request is not None and request["answer"] == "due"
            if refusal is None or not asked:
                self._say(None)
            if request is not None:
                self._answered(request, refusal)
                del self._entries[id(request)]
            self.state = _RELEASED
        if refusal is not None:
            refusal.report("hosted objects: release", source=__name__)
        self._flush()
        while self._sending or self._outbox:  # the thread ends once all has left
            self._inbox.get()
            self._flush()


class HostedObjects:
    """One running application's hosted objects, by opaque id.

    Args:
        construct: How the application constructs a subject's hosted object from
            its identity, given the emit its messages go out through. Refuses
            (``AppError``) a subject or identity it cannot serve.
    """

    def __init__(self, construct: Construct) -> None:
        self._construct = construct
        self._guard = threading.RLock()
        #: Each id to the object that answers it; a part's id to its owning object.
        self._held: dict[str, _HostedThread] = {}
        #: The collection: every object whose thread may still be running.
        self._objects: list[_HostedThread] = []
        # Where the channel this instance serves sends; set when serving begins.
        self._emit: Callable[[dict[str, Any]], None] | None = None
        self._ending = False  # shutdown has begun: nothing more is registered
        # How many objects are running: idle database sessions are given back
        # only when none is (#3172).
        self._activity = threading.Lock()
        self._running = 0

    def open(self, subject: str, identity: Mapping[str, Any],
             emit: Callable[[dict[str, Any]], None]) -> tuple[str, dict[str, Any]]:
        """Construct and hold ``subject``'s object; its new opaque id and its projection.

        Args:
            subject: The governed subject the opening declares, or empty where the
                application forms its subject from the object it constructs.
            identity: Its identity, filters or arguments, as the opening declared.
            emit: Where the application's messages go; each of this object's
                messages carries its id.

        Raises:
            AppError: When the application cannot construct or project it.
        """
        held = _HostedThread(emit, self._active, None)
        self._start(held, partial(self._construct, subject, dict(identity or {})))
        return self._waited(held)

    def hold(self, make: Callable[[Callable[[dict[str, Any]], None]], Hosted],
             ) -> tuple[str, dict[str, Any]]:
        """Hold an object a held object's own behaviour established (#1141).

        Held exactly as an opened object is -- its own opaque id and thread, every
        message it emits carrying that id, addressed and released like any other --
        but made by the application, not constructed from an opening's identity.

        Args:
            make: Builds the object, given the emit its messages go out through.

        Returns:
            Its new opaque id and its projection.

        Raises:
            ConfigError: When this instance is not serving a channel, or serving
                is ending.
        """
        if self._emit is None:
            raise ConfigError("Hosted objects hold an established object only while serving.")
        held = _HostedThread(self._emit, self._active, None)
        with self._guard:
            objects = list(self._objects)
        holding = next((ran for ran in (one.running() for one in objects) if ran is not None),
                       None)
        ran = Future() if holding is None else holding
        # The new object has this work until the command that holds it has run.
        counted: Future = Future()
        held.hand_on(counted)
        ran.add_done_callback(lambda _done: counted.done() or counted.set_result(None))
        try:
            registered = self._start(held, make)
            if not registered:
                counted.cancel()  # never registered: nothing waits for the command
            # A part's thread only makes the reference; a withdrawn one only releases.
            if not registered or (held.opening.exception() is None
                                  and held.opening.result() is None):
                held.thread.join()
            if isinstance(held.hosted, _Part):
                return self._hold_part(held, held.hosted)
            if not registered:
                raise ConfigError("Hosted objects hold nothing while serving ends.")
            if held.opening.exception() is not None:
                counted.cancel()  # never opened: its release must not wait for the command
            return self._waited(held)
        finally:
            if holding is None:
                ran.set_result(None)

    def _hold_part(self, held: _HostedThread, part: _Part) -> tuple[str, dict[str, Any]]:
        """Register a part's id, then have its owning object adopt it.

        Raises:
            ConfigError: When the owner is closed; nothing was announced.
        """
        owner = part.parent._hosting()
        with self._guard:
            self._held[held.object_id] = owner
        try:
            owner.adopt(part, held.object_id)
        except ConfigError:
            with self._guard:  # an owner that has left took its parts' ids with it
                self._held.pop(held.object_id, None)
            raise
        return held.object_id, part.projection()

    def _waited(self, held: _HostedThread) -> tuple[str, dict[str, Any]]:
        """Wait for an in-process opening.

        Raises:
            AppError: When it is refused, once what it built has been released.
        """
        refusal = held.opening.exception()
        if refusal is not None:
            # An abandoned or time-limited opening may never return: it releases itself.
            if held.reason == "failed" and not isinstance(held.hosted, ServedObject):
                held.thread.join()
            raise refusal
        return held.object_id, held.opening.result()

    def projection(self, object_id: str) -> dict[str, Any]:
        """The current projection of the object held as ``object_id``.

        Raises:
            ConfigError: When no object is held under that id.
        """
        held, part = self._lookup(object_id)
        if part is not None:
            return part.projection()
        return held.read()

    def release(self, object_id: str) -> None:
        """Stop holding the object ``object_id``: the object ends, the application does not.

        The object is released on its own thread, after what it has accepted.
        While serving, the caller does not wait for that.

        Raises:
            ConfigError: When no object is held under that id.
        """
        held, part = self._lookup(object_id)
        if part is not None:
            held.drop(part)
            return
        if not held.post(None, "release", {}, None, kind="release"):
            raise ConfigError(_NOT_ACCEPTED)
        with self._guard:
            self._held.pop(held.object_id, None)
        if self._emit is None and held.thread is not threading.current_thread():
            held.thread.join()

    def handed_on(self, hosted: Hosted, work: Future) -> Future:
        """Count ``work`` as accepted work of ``hosted``'s object until it ends.

        Args:
            hosted: The application's object, as this instance holds it.
            work: The future of the work handed to run beside it.

        Returns:
            ``work`` itself.

        Raises:
            ConfigError: When the object is not held, or takes no more work.
        """
        with self._guard:  # a released one may still be ending its thread
            held = next((one for one in self._objects
                         if one.hosted is hosted and one.state < _RELEASED), None)
        if held is None:
            raise ConfigError("The object is not held: its work cannot be counted.")
        held.hand_on(work)
        return work

    def __len__(self) -> int:
        """How many objects are held."""
        with self._guard:
            ids = list(self._held.items())
        return sum(one.object_id == object_id or one.part(object_id) is not None
                   for object_id, one in ids)

    def serve(self, channel: Any, *, opening: tuple[str, Mapping[str, Any]] | None = None) -> None:
        """Answer the protocol on ``channel`` until the launcher detaches or closes.

        Every object still held when serving ends is released.

        Args:
            channel: The application's end of the channel (AttachedApp.attach).
            opening: An initial subject and its launch identity. It is held and
                projected before commands, using the same opaque object contract.
        """
        self._emit = channel.emit
        began = time.monotonic()
        _timings.info("hosted objects: serving.")
        try:
            if opening is not None:
                subject, identity = opening
                held = _HostedThread(channel.emit, self._active, {})
                held.named(str(subject))
                self._start(held, partial(self._construct, subject, dict(identity or {})))
                self._waited(held)
            _timings.info("hosted objects: ready in %.3f s.", time.monotonic() - began)
            for command in channel.commands():
                name = str(command.get("command") or "")
                if name == "close":
                    break
                self._accept(channel, name, command)
            else:
                _logger.info("hosted objects: the launcher detached holding %d object(s).",
                             len(self))
        finally:
            closing = time.monotonic()
            self._shut_down()
            _timings.info("hosted objects: shut down in %.3f s.", time.monotonic() - closing)
            self._emit = None
            self._ending = False

    # -- the command loop: it reads and hands over, and waits for no object ------

    def _accept(self, channel: Any, name: str, command: dict[str, Any]) -> None:
        """Hand one command to the object that answers it."""
        if name == "open":
            self._open_from(channel, command)
            return
        object_id = str(command.get("object") or "")
        request_id = command.get("request_id")
        held = part = None
        if name in ("projection", "release", "dispatch") or (name and name not in _PROTOCOL):
            try:
                held, part = self._lookup(object_id)
            except ConfigError:
                pass  # rejected, and said why, below
        if held is None:
            self._refuse(channel.emit, self._guarded(partial(self._reject, name, object_id)),
                         name, object_id, request_id)
            return
        message = command
        if name == "dispatch":
            message = command.get("payload")
            if not isinstance(message, dict) or not message.get("command"):
                self._refuse(channel.emit,
                             ConfigError("An object dispatch carries one semantic command."),
                             name, object_id, request_id)
                return
        elif part is None and isinstance(held.hosted, ServedObject):
            message = {key: value for key, value in command.items() if key != "object"}
        if part is not None:
            message = {**message, "object": part.name}
        kind = "command"
        if name == "release":
            kind = "release" if part is None else "part_release"
        elif name == "projection" and part is None:
            kind = "projection"
        if not held.post(part, name, message, request_id, kind=kind):
            self._refuse(channel.emit, ConfigError(_NOT_ACCEPTED), name, object_id, request_id)
        elif kind == "release":
            with self._guard:
                self._held.pop(object_id, None)

    def _reject(self, name: str, object_id: str) -> None:
        """Why a command no object can take is refused.

        Raises:
            ConfigError: Always.
        """
        if name in ("projection", "release", "dispatch") or (name and name not in _PROTOCOL):
            self._holding(object_id)
        raise ConfigError(f"Hosted objects do not answer the command {name!r}.")

    def _open_from(self, channel: Any, command: dict[str, Any]) -> None:
        """Begin one opening on its own thread; the object answers it."""
        request_id = command.get("request_id")
        held = _HostedThread(channel.emit, self._active,
                             {} if request_id is None else {"request_id": request_id})
        unregister = None if request_id is None else on_request_cancel(
            str(request_id), partial(self._withdraw, held))
        held.named(str(command.get("subject") or ""))
        self._start(held, partial(self._construct, str(command.get("subject") or ""),
                                  dict(command.get("identity") or {})), unregister)

    def _withdraw(self, held: _HostedThread) -> None:
        """The opening's asker gave it up (#3173). Run on the command loop."""
        with self._guard:
            if self._held.pop(held.object_id, None) is None:
                return
        held.withdraw()

    def _start(self, held: _HostedThread, make: Callable[[Emit], Hosted],
               unregister: Callable[[], None] | None = None) -> bool:
        """Register ``held`` and start its thread, in one step.

        Returns:
            False where shutdown has begun: it is withdrawn before its thread
            starts, so it can publish nothing and releases what it makes.
        """
        run = partial(self._run, held, make, unregister)
        self._reap()
        with self._guard:
            if not self._ending:
                self._held[held.object_id] = held
                self._objects.append(held)
                self._active(1)  # it is running from here, before its thread first is
                held.start(run)
                return True
        held.withdraw()
        self._active(1)
        held.start(run)
        return False

    def _run(self, held: _HostedThread, make: Callable[[Emit], Hosted],
             unregister: Callable[[], None] | None) -> None:
        """One object's thread: its life, then its ids go. It stays in the collection."""
        held.live(make)
        if unregister is not None:
            unregister()
        with self._guard:
            for object_id in [key for key, one in self._held.items() if one is held]:
                del self._held[object_id]
        self._active(-1)

    def _reap(self) -> None:
        """Drop from the collection the objects whose threads have ended."""
        with self._guard:
            objects = list(self._objects)
        ended = {one for one in objects if not one.alive()}  # read with no lock held
        with self._guard:
            self._objects[:] = [one for one in self._objects if one not in ended]

    def _refuse(self, send: Emit, refusal: AppError, name: str, object_id: str,
                request_id: Any) -> None:
        """Report one command no object accepted and answer it to the launcher (rule 79)."""
        refusal.report(f"hosted objects: {name}", source=__name__)
        send({"error": str(refusal), "command": name,
              **({"object": object_id} if object_id else {}),
              **({"request_id": request_id} if request_id is not None else {})})
        self._settle()

    @staticmethod
    def _guarded(work: Callable[[], Any]) -> AppError | None:
        """Run an application's own behaviour; its failure is the refusal answered for it."""
        try:
            work()
        except Exception as error:
            refusal = error if isinstance(error, AppError) else AppError(str(error))
            if refusal is not error:
                refusal.__cause__ = error
            return refusal
        return None

    # -- what runs, and the end of serving --------------------------------------------

    def _active(self, change: int) -> None:
        """One object started or stopped running; the last gives idle sessions back (#1309)."""
        with self._activity:
            self._running += change
            # Teardown at serving's end is not a command: nothing is waited for after it.
            if change < 0 and not self._running and not self._ending:
                _release_idle_sessions()

    def _settle(self) -> None:
        """Idle after what was answered here: no database session is held for the wait."""
        with self._activity:
            if not self._running:
                _release_idle_sessions()

    def _shut_down(self) -> None:
        """Close admission to the collection, ask every object to close, and wait.

        One deadline of ``_SHUTDOWN_SECONDS``; then each object still running is
        asked whether it is overdue. One that opened and has counted work is
        waited for to the end of its thread.
        """
        with self._guard:
            self._ending = True
            objects = list(self._objects)
        deadline = time.monotonic() + _SHUTDOWN_SECONDS
        for held in objects:
            held.end()
        for held in objects:
            held.thread.join(max(0.0, deadline - time.monotonic()))
        pending = [held for held in objects if held.alive()]
        spare = True
        while pending:
            verdicts = [(held, held.overdue(spare)) for held in pending]
            waited = [held for held, verdict in verdicts if verdict]
            for held, verdict in verdicts:
                if verdict is False:
                    _logger.warning(
                        "hosted objects: an unfinished %s (%s) was not waited for at "
                        "shutdown (state %s, reason %s).",
                        "object" if held.opening.exception() is None else "opening",
                        held.object_id, _STATES[held.state], held.reason)
            for held in waited:
                held.thread.join()
            spare = bool(waited)
            pending = [held for held, verdict in verdicts if verdict is None and held.alive()]
        with self._guard:
            self._held.clear()
            self._objects.clear()

    def _holding(self, object_id: str) -> Hosted:
        """What answers to ``object_id``: the application's object, or its part.

        Raises:
            ConfigError: When no object is held under that id.
        """
        held, part = self._lookup(object_id)
        return held.hosted if part is None else part

    def _lookup(self, object_id: str) -> tuple[_HostedThread, _Part | None]:
        """The object that answers ``object_id``, and the part where the id is one's.

        Raises:
            ConfigError: When no object is held under that id.
        """
        with self._guard:
            held = self._held.get(str(object_id or ""))
        part = None
        if held is not None and held.object_id != object_id:
            part = held.part(object_id)
            held = None if part is None else held
        if held is None or held.hosted is None:
            raise ConfigError(f"No object is held as {object_id!r}.")
        return held, part
