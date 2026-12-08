"""An application that emits state and events in quick succession is never stopped by its own
channel (#2537).

A real child is launched through ``LaunchedApp`` and attaches as ``AttachedApp``. On a command
it emits a burst -- a projection and then an event, many times over, straight after one
another from its own thread -- and the launcher must hear every event in order and the projections in order (a later projection may
replace one still waiting). A second command afterwards is still relayed and answered, and its
projection is the last published.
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
