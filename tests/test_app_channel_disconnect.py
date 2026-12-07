"""A launcher ends its channel to a launched application and nothing else (#2495).

A real child is launched through ``LaunchedApp.launch``. ``disconnect`` closes only the
launcher's attached channel, on the handle's own loop: the application sees its commands
end, while its process keeps running and the launcher's handle can still stop it. Before the
application has attached, it raises the same ``StateError`` ``send`` does.
"""

from __future__ import annotations

import sys
import textwrap
import time

import pytest

from rey_lib.errors.error_utils import StateError
from rey_lib.run.app_channel import LaunchedApp

#: How long any one wait in these tests may take.
WAIT = 20.0

#: A child that attaches, serves its commands, and when they end says so and keeps running.
ATTACHING = textwrap.dedent("""
    import sys
    import time
    from types import SimpleNamespace
    from rey_lib.run.app_channel import AttachedApp

    channel = AttachedApp.attach(79, SimpleNamespace())
    channel.emit({"event": "attached"})
    for command in channel.commands():
        channel.emit({"event": "command", "command": command})
    sys.stdout.write("commands ended\\n")
    sys.stdout.flush()
    time.sleep(60)
""")

#: A child that never attaches.
NEVER_ATTACHING = "import time; time.sleep(60)"


def test_disconnect_ends_the_channel_and_leaves_the_application_running() -> None:
    app = LaunchedApp.launch([sys.executable, "-c", ATTACHING])
    try:
        assert app.connected(timeout=WAIT)
        events = app.events(timeout=WAIT)
        assert next(events) == {"event": "attached"}

        app.disconnect()
        told = "".join(app.output(timeout=WAIT))
        time.sleep(0.2)

        assert "commands ended" in told
        assert app.exit_code is None
    finally:
        app.close()


def test_disconnect_before_the_application_attaches_is_refused_as_send_is() -> None:
    app = LaunchedApp.launch([sys.executable, "-c", NEVER_ATTACHING])
    try:
        with pytest.raises(StateError, match="has not attached yet"):
            app.disconnect()
        with pytest.raises(StateError, match="has not attached yet"):
            app.send({"command": "close"})
    finally:
        app.stop()
        app.close()
