"""The Rey async wrapper: the one module that reaches AnyIO.

LaunchedApp's execution and communication run on AnyIO (user, 2026-10-16;
backlog console.workflow_map), and only through this module: nothing else in
rey_lib imports AnyIO. It offers exactly what LaunchedApp uses -- a loop that
synchronous callers drive, a child process with its stdout, a localhost TCP
listener and connection, and a stream of plain JSON messages, one per line --
and owns no execution or domain behaviour of its own.

Public API
----------
Loop            An event loop on its own thread, driven from synchronous code.
MessageStream   Plain JSON messages over one connection, one per line.
open_process    Start a child process with its stdout piped.
listen_local    A localhost TCP listener on a free port.
connect_local   Connect to a localhost TCP listener.
"""

from __future__ import annotations

import codecs
import json
import os
import subprocess
import threading

from concurrent.futures import Future
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence

import anyio

from anyio.abc import Listener, Process, SocketAttribute, SocketStream
from anyio.from_thread import start_blocking_portal
from anyio.streams.buffered import BufferedByteReceiveStream

__all__ = [
    "Loop",
    "MessageStream",
    "accept_one",
    "connect_local",
    "drain",
    "listen_local",
    "open_process",
    "read_chunks",
    "release_process",
]

#: The only host the channel binds or connects to.
LOCALHOST = "127.0.0.1"
#: The longest one message may be, framed as one line.
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
#: What sending on a channel raises once it, or the loop driving it, has closed.
CLOSED_ERRORS: tuple[type[BaseException], ...] = (
    anyio.ClosedResourceError, anyio.BrokenResourceError, ConnectionError,
)


class Loop:
    """An AnyIO event loop on its own thread, driven from synchronous code."""

    def __init__(self) -> None:
        self._context = start_blocking_portal()
        self._portal = self._context.__enter__()
        self._tasks: list[Future[Any]] = []

    def call(self, function: Callable[..., Awaitable[Any]], *args: Any) -> Any:
        """Run ``function(*args)`` on the loop and return its result."""
        return self._portal.call(function, *args)

    def start(self, function: Callable[..., Awaitable[Any]], *args: Any) -> Future[Any]:
        """Run ``function(*args)`` on the loop in the background."""
        task = self._portal.start_task_soon(function, *args)
        # Only what still runs is kept for close to cancel: every emit starts a task
        # (#2132), so finished ones must not accumulate for the life of the process.
        self._tasks = [one for one in self._tasks if not one.done()]
        self._tasks.append(task)
        return task

    def close(self) -> None:
        """Cancel what still runs in the background, then stop the loop."""
        for task in self._tasks:
            task.cancel()
        self._context.__exit__(None, None, None)


class MessageStream:
    """Plain JSON objects over one connection, one per line.

    Its writes are its own to keep whole: messages sent together -- one per
    request thread relaying through the loop -- are written one after another,
    never interleaved and never refused for another write in flight (#1280).
    """

    def __init__(self, stream: SocketStream) -> None:
        self._stream = stream
        self._received = BufferedByteReceiveStream(stream)
        self._writing = anyio.Lock()

    async def send(self, message: Mapping[str, Any]) -> None:
        """Send one message, once any message already being written is done."""
        line = json.dumps(dict(message)).encode("utf-8") + b"\n"
        async with self._writing:
            await self._stream.send(line)

    async def receive(self) -> Optional[dict[str, Any]]:
        """The next message, or None once the other end has closed."""
        try:
            line = await self._received.receive_until(b"\n", MAX_MESSAGE_BYTES)
        except (anyio.EndOfStream, anyio.IncompleteRead, anyio.BrokenResourceError,
                anyio.ClosedResourceError):
            return None
        message = json.loads(line.decode("utf-8"))
        return message if isinstance(message, dict) else None

    async def close(self) -> None:
        """Close the connection."""
        await self._stream.aclose()


async def open_process(
    command: Sequence[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Process:
    """Start ``command`` with its output piped: stderr joined to stdout, unbuffered.

    As the Console's existing launcher starts an application: an application's
    log lines are on stderr, and a Python child block-buffers a piped stdout, so
    both are taken together and line by line. stdin is closed.
    """
    return await anyio.open_process(
        list(command), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, cwd=cwd,
        env={**dict(env if env is not None else os.environ), "PYTHONUNBUFFERED": "1"},
    )


async def listen_local() -> tuple[Listener[SocketStream], int]:
    """A TCP listener on a free localhost port, and that port."""
    listener = await anyio.create_tcp_listener(local_host=LOCALHOST, local_port=0)
    return listener, int(listener.extra(SocketAttribute.local_port))


async def accept_one(
    listener: Listener[SocketStream], timeout: Optional[float] = None,
) -> Optional[MessageStream]:
    """Accept the next connection on ``listener``; None when none came within ``timeout``."""
    with anyio.move_on_after(timeout):
        # A localhost listener on one address family is a single listener underneath.
        return MessageStream(await listener.listeners[0].accept())  # type: ignore[attr-defined]
    return None


async def receive_within(
    stream: MessageStream, timeout: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """The next message on ``stream``; None when none came within ``timeout`` or it closed."""
    with anyio.move_on_after(timeout):
        return await stream.receive()
    return None


async def connect_local(port: int) -> MessageStream:
    """Connect to the localhost listener on ``port``."""
    return MessageStream(await anyio.connect_tcp(LOCALHOST, port))


async def release_process(process: Process) -> Optional[int]:
    """Release a finished process's transport on its own loop; keep its output pipe readable.

    Run on the loop that owns the transport, before that loop closes, so nothing is
    left to be closed by a collector after the loop is gone (#1168). Its stdout
    pipe may still have writers this process never owned -- an application handed
    off with this one's output shares it -- so a duplicate of the read end is
    answered first, for :func:`drain`, and only then is the transport closed. The
    transport kills nothing that has already exited.

    The one place this module reaches under AnyIO, to the asyncio transport it
    does not expose.

    Returns:
        The duplicated read end; None when the process has no output pipe, or its
        read side has already reached its end -- every writer gone, nothing to keep.
    """
    transport = process._process._transport  # type: ignore[attr-defined]  # noqa: SLF001
    reader = transport.get_pipe_transport(1)
    kept = None
    if reader is not None and not reader.is_closing():
        kept = os.dup(reader.get_extra_info("pipe").fileno())
    transport.close()
    return kept


def drain(fd: int) -> None:
    """Read ``fd`` to its end and discard it, on a daemon thread; then close it (#1168).

    Keeps a pipe's last reader alive for writers outliving the handle that read it,
    so they neither block on a full pipe nor fail on a reader-less one. It owns the
    descriptor only: it waits for and signals nothing, and a daemon thread holds
    up no shutdown.
    """
    def read() -> None:
        try:
            # A duplicate shares the original's open file description, which the
            # loop made non-blocking; its reader is gone, so this one blocks.
            os.set_blocking(fd, True)
            while os.read(fd, 65536):
                pass
        finally:
            os.close(fd)

    threading.Thread(target=read, name="rey-output-drain", daemon=True).start()


async def read_chunks(process: Process, deliver: Callable[[str], None]) -> None:
    """Hand each chunk of ``process``'s stdout to ``deliver`` until it closes.

    A character the process wrote in parts, read apart, is delivered whole: what is
    complete is delivered at once and the rest waits for its continuation.
    """
    if process.stdout is None:
        return
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    async for chunk in process.stdout:
        text = decoder.decode(chunk)
        if text:
            deliver(text)
    # A character left incomplete when the stream closes is still delivered, as it was.
    text = decoder.decode(b"", final=True)
    if text:
        deliver(text)
