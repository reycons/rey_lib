"""An application that emits state and events in quick succession is never stopped by its own
channel (#2537).

A real child is launched through ``LaunchedApp`` and attaches as ``AttachedApp``. On a command
it emits a burst -- a projection and then an event, many times over, straight after one
another from its own thread -- and the launcher must hear every event in order and the projections in order (a later projection may
replace one still waiting). A second command afterwards is still relayed and answered, and its
projection is the last published.

Closing is the channel's own ordered end (#2553): once ``close`` has begun, ``emit`` refuses with
the module's ``StateError`` instead of admitting a write the close has not seen, and every emit
that was admitted is delivered once, in order, before the channel ends.
"""

from __future__ import annotations

import sys
import textwrap
from typing import Any

from rey_lib.run.app_channel import LaunchedApp

#: How long any one wait in these tests may take.
WAIT = 20.0
#: How many projection-and-event pairs one burst emits.
BURST = 300
#: How many events are emitted before a close.
BEFORE = 10
#: How many large events a close has to wait for, and how large (characters) each is: written
#: one after another, they keep the close waiting while the child tries one more emit.
LARGE = 4
LARGE_SIZE = 15_000_000
#: How many threads emit at once, and how many events each, in the concurrent tests (#2554).
THREADS = 16
EACH = 500
#: How many times the first of them repeats, for a projection amid the events.
ROUNDS = 5

CHILD = textwrap.dedent("""
    from rey_lib.run.app_channel import AttachedApp

    channel = AttachedApp.attach(80)
    channel.emit({"event": "attached"})
    for command in channel.commands():
        if command.get("command") == "burst":
            for number in range(%d):
                channel.emit({"projection": {"number": number}})
                channel.emit({"event": number})
            channel.emit({"event": "burst ended"})
        if command.get("command") == "again":
            channel.emit({"projection": {"answered": "again"}})
            channel.emit({"event": "again answered"})
        if command.get("command") == "close":
            break
    channel.close()
""" % BURST)


def _heard_until(events: Any, wanted: Any) -> list[dict[str, Any]]:
    """Every message heard up to and including the first the predicate accepts."""
    heard: list[dict[str, Any]] = []
    for message in events:
        heard.append(message)
        if wanted(message):
            return heard
    raise AssertionError(f"the application went quiet; heard {heard[-5:]}")


def test_a_burst_of_projections_and_events_is_delivered_without_stopping_the_application() -> None:
    app = LaunchedApp.launch([sys.executable, "-c", CHILD])
    try:
        assert app.connected(timeout=WAIT)
        events = app.events(timeout=WAIT)
        assert next(events) == {"event": "attached"}

        app.send({"command": "burst"})
        heard = _heard_until(events, lambda one: one.get("event") == "burst ended")

        numbered = [one["event"] for one in heard if isinstance(one.get("event"), int)]
        # Every event, in the order they were emitted.
        assert numbered == list(range(BURST))
        # Projections are state: the latest is what is published, never one out of order.
        projected = [one["projection"]["number"] for one in heard if "projection" in one]
        assert projected == sorted(projected)
    finally:
        app.close()


def test_the_latest_projection_and_the_next_command_follow_a_burst() -> None:
    app = LaunchedApp.launch([sys.executable, "-c", CHILD])
    try:
        assert app.connected(timeout=WAIT)
        events = app.events(timeout=WAIT)
        next(events)

        app.send({"command": "burst"})
        heard = _heard_until(events, lambda one: one.get("event") == "burst ended")
        app.send({"command": "again"})
        answered = _heard_until(events, lambda one: one.get("event") == "again answered")
        # A projection is state, not an event: it is written beside the events, so it may be
        # heard just before or just after the event that follows it. It is always heard.
        published = answered
        if not any(one.get("projection") == {"answered": "again"} for one in published):
            published += _heard_until(
                events, lambda one: one.get("projection") == {"answered": "again"})

        projected = [one["projection"] for one in heard + published if "projection" in one]
        # The newest projection is the one published last, none out of order.
        assert projected[-1] == {"answered": "again"}
        numbers = [one["number"] for one in projected if "number" in one]
        assert numbers == sorted(numbers)
    finally:
        app.close()


#: A child that emits events, closes its channel, and then tries to emit once more.
CLOSING = textwrap.dedent("""
    import sys
    from rey_lib.errors.error_utils import StateError
    from rey_lib.run.app_channel import AttachedApp

    channel = AttachedApp.attach(80)
    channel.emit({"event": "attached"})
    for command in channel.commands():
        if command.get("command") == "go":
            break
    for number in range(%d):
        channel.emit({"event": number})
    channel.close()
    try:
        channel.emit({"event": "after close"})
        sys.stdout.write("AFTER CLOSE admitted\\n")
    except (StateError, RuntimeError) as refused:
        sys.stdout.write("AFTER CLOSE %%s\\n" %% type(refused).__name__)
""" % BEFORE)

#: A child whose close has large writes to wait for, and which emits once more meanwhile.
CLOSING_AMONG_LARGE_WRITES = textwrap.dedent("""
    import sys
    import threading
    import time
    from rey_lib.errors.error_utils import StateError
    from rey_lib.run.app_channel import AttachedApp

    channel = AttachedApp.attach(80)
    channel.emit({"event": "attached"})
    for command in channel.commands():
        if command.get("command") == "go":
            break
    for number in range(%d):
        channel.emit({"event": number, "padding": "x" * %d})
    closing = threading.Thread(target=channel.close)
    closing.start()
    # The close is under way: it is waiting for the large writes still going out.
    time.sleep(0.02)
    try:
        channel.emit({"event": "late", "padding": "x" * %d})
        sys.stdout.write("LATE admitted\\n")
    except (StateError, RuntimeError) as refused:
        sys.stdout.write("LATE %%s\\n" %% type(refused).__name__)
    closing.join()
""" % (LARGE, LARGE_SIZE, LARGE_SIZE))


def test_an_emit_after_close_is_refused_and_every_earlier_emit_is_delivered() -> None:
    app = LaunchedApp.launch([sys.executable, "-c", CLOSING])
    try:
        assert app.connected(timeout=WAIT)
        events = app.events(timeout=WAIT)
        assert next(events) == {"event": "attached"}

        app.send({"command": "go"})
        heard = [one["event"] for one in events]
        told = "".join(app.output(timeout=WAIT))

        # Each emit made before the close is delivered once, in order; none after it.
        assert heard == list(range(BEFORE))
        assert "AFTER CLOSE StateError" in told, told
    finally:
        app.close()


def test_an_emit_while_the_channel_is_closing_is_refused_or_delivered_never_lost() -> None:
    app = LaunchedApp.launch([sys.executable, "-c", CLOSING_AMONG_LARGE_WRITES])
    try:
        assert app.connected(timeout=WAIT)
        events = app.events(timeout=WAIT)
        assert next(events) == {"event": "attached"}

        app.send({"command": "go"})
        heard = [one["event"] for one in events]
        told = "".join(app.output(timeout=WAIT))

        # What was emitted before the close is delivered once, in order.
        assert [one for one in heard if one != "late"] == list(range(LARGE))
        # What was emitted as it began is refused with StateError, or delivered once: an emit
        # that returned is never discarded by the close that followed it.
        if "late" in heard:
            assert heard.count("late") == 1
        else:
            assert "LATE StateError" in told, told
    finally:
        app.close()


#: A child whose close has large writes to wait for, and which closes a second time as soon as
#: the first close has sealed admission (an emit refused with StateError is its public sign).
CLOSING_TWICE = textwrap.dedent("""
    import sys
    import threading
    import time
    from concurrent.futures import CancelledError
    from rey_lib.errors.error_utils import StateError
    from rey_lib.run.app_channel import AttachedApp

    channel = AttachedApp.attach(80)
    channel.emit({"event": "attached"})
    for command in channel.commands():
        if command.get("command") == "go":
            break
    for number in range(%d):
        channel.emit({"event": number, "padding": "x" * %d})
    raised = []

    def close():
        try:
            channel.close()
        except (RuntimeError, ValueError, CancelledError) as failed:
            raised.append(type(failed).__name__)

    first = threading.Thread(target=close)
    first.start()
    admitted = 0
    sealed = False
    deadline = time.monotonic() + 10
    while not sealed and time.monotonic() < deadline:
        try:
            channel.emit({"event": "probe"})
            admitted += 1
        except StateError:
            sealed = True
    # A second close, while the first is still waiting for the large writes.
    close()
    first.join()
    sys.stdout.write("SEALED %%s ADMITTED %%d RAISED %%s\\n" %% (sealed, admitted, raised))
""" % (LARGE, LARGE_SIZE))


def test_overlapping_closes_do_not_discard_an_admitted_event() -> None:
    app = LaunchedApp.launch([sys.executable, "-c", CLOSING_TWICE])
    try:
        assert app.connected(timeout=WAIT)
        events = app.events(timeout=WAIT)
        assert next(events) == {"event": "attached"}

        app.send({"command": "go"})
        heard = [one["event"] for one in events]
        told = "".join(app.output(timeout=WAIT))

        # Each large event admitted before the closes is delivered once and in order.
        assert [one for one in heard if one != "probe"] == list(range(LARGE)), told
        # What was emitted as the first close began is refused with StateError once admission
        # is sealed, and every emit that returned before then is delivered exactly once.
        admitted = int(told.split("ADMITTED ")[1].split()[0]) if "ADMITTED" in told else -1
        assert "SEALED True" in told, told
        assert heard.count("probe") == admitted, told
    finally:
        app.close()


#: How many requests are waiting when close begins.
WAITING = 200

#: A child whose requests are waiting when close begins. Each is told the channel has closed
#: (AppError) and then emits: what is emitted after that is refused with StateError, never
#: admitted.
RELEASING = textwrap.dedent("""
    import sys
    import threading
    import time
    from rey_lib.errors.error_utils import AppError, StateError
    from rey_lib.run.app_channel import AttachedApp

    channel = AttachedApp.attach(80)
    channel.emit({"event": "attached"})
    for command in channel.commands():
        if command.get("command") == "go":
            break
    admitted = []
    refused = []

    def ask(number):
        try:
            channel.request("nowhere", {"n": number}, timeout=60)
        except AppError:
            try:
                channel.emit({"event": "after-release", "n": number})
                admitted.append(number)
            except StateError:
                refused.append(number)

    threads = [threading.Thread(target=ask, args=(number,)) for number in range(%d)]
    for thread in threads:
        thread.start()
    time.sleep(1.0)
    sys.setswitchinterval(1e-6)
    channel.close()
    for thread in threads:
        thread.join()
    sys.stdout.write("RELEASED admitted %%d refused %%d\\n" %% (len(admitted), len(refused)))
""" % WAITING)


def test_an_emit_after_a_waiting_request_is_told_the_channel_closed_is_refused() -> None:
    app = LaunchedApp.launch([sys.executable, "-c", RELEASING])
    try:
        assert app.connected(timeout=WAIT)
        events = app.events(timeout=WAIT)
        assert next(events) == {"event": "attached"}

        app.send({"command": "go"})
        heard = [one for one in events if one.get("event") == "after-release"]
        told = "".join(app.output(timeout=WAIT))

        # A request told that the channel closed is told after admission is sealed: what its
        # thread then emits is refused with StateError, so none of it is admitted or heard.
        assert "RELEASED admitted 0 refused" in told, told
        assert int(told.split("refused ")[1].split()[0]) > 0, told
        assert heard == [], told
    finally:
        app.close()


#: A child whose transport cancels the write of one event (a stand-in for a send cancelled at
#: the transport boundary: MessageStream.send is the transport's public write), between two
#: ordinary events, and which then closes.
CANCELLING = textwrap.dedent("""
    import asyncio
    import os
    import sys
    import threading
    from concurrent.futures import CancelledError
    from rey_lib.run.app_channel import AttachedApp
    from rey_lib.run.async_runtime import MessageStream

    ordinary = MessageStream.send

    async def cancelling(self, message):
        if message.get("event") == "cancelled":
            # Still in flight when the next event is emitted and when close begins.
            await asyncio.sleep(0.5)
            raise asyncio.CancelledError()
        await ordinary(self, message)

    MessageStream.send = cancelling
    before = set(threading.enumerate())
    channel = AttachedApp.attach(80)
    channel.emit({"event": "attached"})
    for command in channel.commands():
        if command.get("command") == "go":
            break
    channel.emit({"event": 0})
    channel.emit({"event": "cancelled"})
    channel.emit({"event": 2})
    outcome = "returned"
    try:
        channel.close()
    except CancelledError:
        outcome = "CancelledError"
    surviving = [one for one in threading.enumerate()
                 if one not in before and one is not threading.current_thread()]
    sys.stdout.write("CLOSE %s SURVIVING %d\\n" % (outcome, len(surviving)))
    sys.stdout.flush()
    os._exit(0)
""")


def test_a_cancelled_write_does_not_keep_close_from_releasing_the_channel_and_the_loop() -> None:
    app = LaunchedApp.launch([sys.executable, "-c", CANCELLING])
    try:
        assert app.connected(timeout=WAIT)
        events = app.events(timeout=WAIT)
        assert next(events) == {"event": "attached"}

        app.send({"command": "go"})
        heard = [one["event"] for one in events]
        told = "".join(app.output(timeout=WAIT))

        # The writes either side of the cancelled one are each delivered once and in order.
        assert heard == [0, 2], told
        # A write that ended cancelled has finished like one that failed: close returns, and the
        # loop it owns has stopped (no thread of it survives).
        assert "CLOSE returned SURVIVING 0" in told, told
    finally:
        app.close()


#: A child whose threads emit events at once, while it emits one projection among them.
FLOODING = textwrap.dedent("""
    import threading
    from rey_lib.run.app_channel import AttachedApp

    channel = AttachedApp.attach(80)
    channel.emit({"event": "attached"})

    def flood(this, name, emitting):
        for number in range(%d):
            channel.emit({"event": [this, name, number]})
            if number == 50:
                emitting.set()

    for command in channel.commands():
        if command.get("command") == "flood":
            for this in range(%d):
                emitting = [threading.Event() for _ in range(%d)]
                threads = [threading.Thread(target=flood, args=(this, name, emitting[name]))
                           for name in range(%d)]
                for thread in threads:
                    thread.start()
                # The projection is emitted once every thread is in the midst of its events.
                for started in emitting:
                    started.wait()
                channel.emit({"projection": {"round": this}})
                for thread in threads:
                    thread.join()
            break
    channel.close()
""" % (EACH, ROUNDS, THREADS, THREADS))

#: A child whose threads each emit events and projections at once, then one last projection.
PROJECTING = textwrap.dedent("""
    import threading
    from rey_lib.run.app_channel import AttachedApp

    channel = AttachedApp.attach(80)
    channel.emit({"event": "attached"})

    def emit(name):
        for number in range(%d):
            channel.emit({"projection": {"thread": name, "number": number}})
            channel.emit({"event": [name, number]})

    for command in channel.commands():
        if command.get("command") == "project":
            threads = [threading.Thread(target=emit, args=(name,)) for name in range(%d)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            channel.emit({"projection": {"last": "of all"}})
            channel.emit({"event": "projecting ended"})
            break
    channel.close()
""" % (EACH, THREADS))


def test_a_projection_emitted_among_concurrent_events_is_published_among_them() -> None:
    app = LaunchedApp.launch([sys.executable, "-c", FLOODING])
    try:
        assert app.connected(timeout=WAIT)
        events = app.events(timeout=WAIT)
        assert next(events) == {"event": "attached"}

        app.send({"command": "flood"})
        heard = list(events)

        # Each thread's events of each round, once and in order.
        numbers: dict[tuple[int, int], list[int]] = {}
        for one in heard:
            if isinstance(one.get("event"), list):
                this, name, number = one["event"]
                numbers.setdefault((this, name), []).append(number)
        assert sorted(numbers) == [(r, n) for r in range(ROUNDS) for n in range(THREADS)]
        assert all(each == list(range(EACH)) for each in numbers.values())
        for this in range(ROUNDS):
            at = [number for number, one in enumerate(heard)
                  if one == {"projection": {"round": this}}]
            last = max(number for number, one in enumerate(heard)
                       if isinstance(one.get("event"), list) and one["event"][0] == this)
            # Published once, while that round's events were still being emitted: never held
            # back until the last of them, and never lost.
            assert len(at) == 1, f"round {this}: its projection was heard {len(at)} times"
            assert at[0] < last, f"round {this}: its projection was heard after every event"
    finally:
        app.close()


def test_concurrent_projections_are_coalesced_in_order_and_the_last_is_published_last() -> None:
    app = LaunchedApp.launch([sys.executable, "-c", PROJECTING])
    try:
        assert app.connected(timeout=WAIT)
        events = app.events(timeout=WAIT)
        assert next(events) == {"event": "attached"}

        app.send({"command": "project"})
        heard = list(events)

        # Every thread's events were heard once each and in the order that thread emitted them.
        sent: dict[int, list[int]] = {}
        for one in heard:
            if isinstance(one.get("event"), list):
                name, number = one["event"]
                sent.setdefault(name, []).append(number)
        assert sorted(sent) == list(range(THREADS))
        assert all(each == list(range(EACH)) for each in sent.values())
        projected = [one["projection"] for one in heard if "projection" in one]
        # The newest projection is the one published last; none is repeated or out of order.
        assert projected[-1] == {"last": "of all"}
        for name in range(THREADS):
            numbers = [one["number"] for one in projected if one.get("thread") == name]
            assert numbers == sorted(set(numbers))
    finally:
        app.close()
