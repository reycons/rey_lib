"""Isolated host fixtures: a Workflow served by the real workflow_app ``serve`` (#2651, F2).

Everything here only STANDS IN FOR THE TRANSPORT around the host: the channel the launcher
sends commands on, the control that answers the governed presentation, and the hosted
capabilities (never invoked by an ``operate`` command). The host's ``serve`` is the real
dispatcher of a part's declared command, and the Workflow and its parts are the real
objects built through their public constructors. Nothing here switches, sequences or
settles anything: ``serve`` and the parts do that.

The stand-ins carry the same contract as the host's own test stand-ins at workflow_app
68354cd (``tests/test_serve.py`` ``_Channel``, ``_Control``, ``_Capabilities``), which is
used read-only as a test dependency.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Iterator

from workflow_app.serve import serve

from native.fixtures import WorkflowFixture


class HostChannel:
    """The launcher's end of the channel: sends its commands in order, keeps every answer."""

    def __init__(self, commands: list[dict[str, Any]]) -> None:
        """The commands the launcher sends, in order."""
        self._commands = commands
        self.emitted: list[dict[str, Any]] = []

    def commands(self) -> Iterator[dict[str, Any]]:
        """Each command the launcher sends, in order."""
        yield from self._commands

    def emit(self, message: dict[str, Any]) -> None:
        """Keep one message the host sent the launcher."""
        self.emitted.append(message)

    def answers(self, key: str) -> list[dict[str, Any]]:
        """The messages the host sent that carry ``key``."""
        return [one for one in self.emitted if key in one]


class HostControl:
    """The shared Control: the governed presentation of the workflow subject."""

    def subject_panel(self, subject_key: str) -> dict[str, Any]:
        """The workflow subject's governed presentation (#1215)."""
        return {"subject_key": subject_key, "panel": "workflow_panel", "panel_settings": {}}


class HostCapabilities:
    """Hosted capabilities: an ``operate`` command asks none, so asking one is a failure."""

    def invoke(self, capability: str, inputs: Any, caller: Any = None) -> Any:
        """Refuse: the commands pressed here never invoke a capability.

        Raises:
            AssertionError: Always.
        """
        raise AssertionError(f"the host asked the capability {capability!r}")


class ServedParts:
    """One Workflow holding every state of container the switch action is pressed on.

    wf > p > [on_group > [a], partial_group > [b, c(Off)], off_group > [d(Off)], e, f(Off)]
    """

    def __init__(self) -> None:
        """Build the real Workflow through its constructors."""
        fixture = WorkflowFixture(*"abcdef")
        steps = {name: fixture.step(name, enabled=name not in ("c", "d", "f")) for name in "abcdef"}
        self.on_group = fixture.group("on_group", steps["a"])
        self.partial_group = fixture.group("partial_group", steps["b"], steps["c"])
        self.off_group = fixture.group("off_group", steps["d"])
        self.workflow, self.notifications = fixture.workflow(
            self.on_group, self.partial_group, self.off_group, steps["e"], steps["f"],
            control=SimpleNamespace(map_layout=lambda *_args, **_kwargs: None))
        self.by_name: dict[str, Any] = {
            "on_group": self.on_group, "partial_group": self.partial_group,
            "off_group": self.off_group, "workflow": self.workflow}

    def press(self, name: str) -> HostChannel:
        """Press the switch ``name`` offers: the part's own declared command, as the display
        sends it, answered by the host's real ``serve``; the channel it answered on."""
        declared = self.by_name[name].switch_action()["command"]
        channel = HostChannel([dict(declared, request_id="press"), {"command": "close"}])
        serve(channel, self.workflow, None, HostCapabilities(), HostControl())
        return channel
