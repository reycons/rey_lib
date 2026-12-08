"""The signed-in user's database credential travels to a launched application (#1578).

A real child is launched through ``LaunchedApp.launch_operation`` from a context
naming a signed-in user. The credential is sent after the hello -- never in the
environment or the arguments -- and received inside ``AttachedApp.attach``, before
the application runs: presented to the child's own connection owner, its identity
set on the child's context. A refresh and a withdrawal arrive as control messages
the attached end consumes; the application's commands never see them.
"""

from __future__ import annotations

import sys
import textwrap
import time
from types import SimpleNamespace
from typing import Any

import pytest

from rey_lib.db.connection import connection_owner
from rey_lib.db.user_credential import UserCredential
from rey_lib.run.app_channel import LaunchedApp

#: How long any one wait in these tests may take.
WAIT = 20.0
IDENTITY = "identity-of-one-session"

#: A child that attaches with its context and reports what its own process now holds.
CHILD = textwrap.dedent("""
    import os
    import sys
    from types import SimpleNamespace
    from rey_lib.db.connection import DATABASE_IDENTITY_ATTR, connection_owner
    from rey_lib.errors.error_utils import ConfigError
    from rey_lib.run.app_channel import AttachedApp

    ctx = SimpleNamespace()
    channel = AttachedApp.attach(78, ctx)

    def held():
        identity = getattr(ctx, DATABASE_IDENTITY_ATTR, "")
        try:
            form = connection_owner()._credential(identity).channel_form()
        except ConfigError:
            return {"identity": identity, "withdrawn": True}
        return {"identity": identity, "role": form["login"], "token": form["token"]}

    environment = " ".join(list(os.environ.values()) + sys.argv)
    channel.emit({"event": "attached", "held": held(),
                  "token_in_environment": "token-one" in environment})
    for command in channel.commands():
        channel.emit({"event": "command", "command": command, "held": held()})
        if command.get("command") in ("finish", "close"):
            break
    channel.close()
""")


def _credential(token: str, expires_in: float = 300) -> UserCredential:
    return UserCredential(login="user_a", issuer="https://idp.example.test/realms/rey",
                           client_id="rey_bff", token=token, expires_at=time.time() + expires_in)


@pytest.fixture
def launched() -> Any:
    connection_owner().present(IDENTITY, _credential("token-one"))
    ctx = SimpleNamespace(
        database_identity=IDENTITY,
        applications=[SimpleNamespace(
            name="child", app_type="python",
            command_line=lambda _ctx, _op, _inputs: [sys.executable, "-c", CHILD])])
    app = LaunchedApp.launch_operation(ctx, "child", "serve", {})
    yield app
    app.close()
    connection_owner().withdraw(IDENTITY)


def _next(events: Any) -> dict[str, Any]:
    return next(events)


def test_the_credential_arrives_before_the_application_runs(launched: Any) -> None:
    assert launched.connected(timeout=WAIT)
    attached = _next(launched.events(timeout=WAIT))

    assert attached["held"] == {"identity": IDENTITY, "role": "user_a", "token": "token-one"}
    assert attached["token_in_environment"] is False


def test_a_refresh_and_a_withdrawal_reach_it_and_no_command_sees_them(launched: Any) -> None:
    assert launched.connected(timeout=WAIT)
    events = launched.events(timeout=WAIT)
    _next(events)

    connection_owner().present(IDENTITY, _credential("token-two", expires_in=600))
    launched.send({"command": "check"})
    refreshed = _next(events)
    connection_owner().withdraw(IDENTITY)
    launched.send({"command": "check"})
    withdrawn = _next(events)

    assert refreshed["command"] == {"command": "check"}
    assert refreshed["held"]["token"] == "token-two"
    assert withdrawn["command"] == {"command": "check"}
    assert withdrawn["held"] == {"identity": IDENTITY, "withdrawn": True}


def test_nothing_about_the_token_is_in_the_launchers_trace(launched: Any) -> None:
    assert launched.connected(timeout=WAIT)
    _next(launched.events(timeout=WAIT))

    assert all("token-one" not in point for _, point in launched.trace)
