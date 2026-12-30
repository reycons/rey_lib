"""Process: an operating-system process this program started (#2998, DEC-4).

The established public model is Java's ``Process``: one object per process the program
started. It holds that process's output, observes its exit, terminates it and releases it.
It is not an execution: whatever starts a process holds its Process as a member (DEC-4.3)
and owns the loop the asynchronous members run on; a Process owns no loop of its own.
AnyIO's process is the primitive underneath (DEC-4.6), reached through the existing
:mod:`rey_lib.run.async_runtime` process functions. Importing this module starts nothing
(DEC-4.8).
"""

from __future__ import annotations

from typing import Callable, Mapping, Optional, Sequence

from rey_lib.run import async_runtime


class Process:
    """One operating-system process this program started (Java ``Process``).

    Made by :meth:`start`, so it always holds a started process. Its asynchronous members
    run on the loop of the object that holds it, :meth:`close` on the loop that started it.
    It reports facts -- its pid, its exit code, whether it is alive -- never an outcome
    (DEC-3.1, DEC-8.2), and it invents no exit code (DEC-6.9).
    """

    @staticmethod
    def identity(pid: int) -> Optional[tuple[str, str]]:
        """Where ``pid`` lives and when that process started (#3181).

        The first value names one boot of one pid space; the second the operating
        system's start time, empty where no such process runs. None where either
        cannot be read, and on a system this is not written for: nothing is then
        known, and nothing is to be settled on it.
        """
        import os
        import platform
        import subprocess

        try:
            if platform.system() == "Linux":
                with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as boot:
                    domain = f"linux:{boot.read().strip()}:{os.readlink('/proc/self/ns/pid')}"
                try:
                    with open(f"/proc/{int(pid)}/stat", encoding="ascii", errors="replace") as stat:
                        fields = stat.read().rsplit(")", 1)[1].split()
                except (FileNotFoundError, ProcessLookupError):
                    return domain, ""
                # A process that has exited and not been reaped is ended.
                return domain, "" if fields[0] == "Z" else fields[19]
            if platform.system() == "Darwin":
                booted = subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.boottime"],
                                        text=True, timeout=5)
                domain = f"darwin:{platform.node()}:{booted.split('}')[0].strip()}"
                try:
                    listed = subprocess.check_output(["/bin/ps", "-o", "stat=,lstart=", "-p", str(int(pid))],
                                            text=True, timeout=5)
                except subprocess.CalledProcessError as missing:
                    return (domain, "") if missing.returncode == 1 else None
                state, _, started = listed.strip().partition(" ")
                return domain, "" if state.startswith("Z") else " ".join(started.split())
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            return None
        return None

    def __init__(self, process: async_runtime.Process, command: Sequence[str]) -> None:
        """Hold ``process``, already started with ``command``; :meth:`start` makes a Process.

        Parameters
        ----------
        process : anyio.abc.Process
            The started operating-system process.
        command : Sequence[str]
            The program and its arguments the process was started with.
        """
        self._process = process
        self._command = tuple(command)
        #: The exit code :meth:`wait` has observed; None until it has (DEC-1.3, DEC-8.7).
        self._exit_code: Optional[int] = None
        #: Whether :meth:`close` has begun; a second close takes no action.
        self._closed = False

    @classmethod
    async def start(
        cls,
        command: Sequence[str],
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> Process:
        """Start ``command`` and answer its Process (Java ``ProcessBuilder.start``).

        Started as the launcher has always started an application
        (:func:`async_runtime.open_process`): stdin closed, stderr joined to stdout,
        unbuffered. A command that cannot start raises its original error: there is then
        no Process and no exit code.

        Parameters
        ----------
        command : Sequence[str]
            The program and its arguments.
        cwd : str | None
            The working directory of the process.
        env : Mapping | None
            The environment of the process; this process's own when None.
        """
        submitted = tuple(command)
        return cls(await async_runtime.open_process(submitted, cwd=cwd, env=env), submitted)

    @property
    def pid(self) -> int:
        """The operating-system id of the process."""
        return self._process.pid

    @property
    def command(self) -> tuple[str, ...]:
        """The program and its arguments the process was started with (Java ``info().command``).

        A copy taken when the process was started: it does not change with the process.
        """
        return self._command

    @property
    def exit_code(self) -> Optional[int]:
        """The exit code :meth:`wait` has observed; None until it has.

        A negative code is the number of the signal that ended the process.
        """
        return self._exit_code

    def is_alive(self) -> bool:
        """Whether the process has not yet been observed to end (Java ``isAlive``)."""
        return self._process.returncode is None

    async def read_output(self, deliver: Callable[[str], None]) -> None:
        """Hand the output to ``deliver`` as it arrives, in whole characters, until it ends.

        The output ends when every writer of it has gone, or when this Process is closed.
        The holder reads it: as Java's Process warns, output nobody reads can block the
        process once the pipe is full.

        Parameters
        ----------
        deliver : Callable[[str], None]
            Called with each piece of text read.
        """
        await async_runtime.read_chunks(self._process, deliver)

    async def wait(self) -> int:
        """Wait for the process to end and answer its exit code (Java ``waitFor``).

        Answers at the end of the process, not of its output: a descendant that holds the
        output open does not hold this.
        """
        self._exit_code = await self._process.wait()
        return self._exit_code

    def destroy(self) -> None:
        """Ask the process to end (SIGTERM); no action once it has ended (Java ``destroy``)."""
        if self.is_alive():
            self._process.terminate()

    def destroy_forcibly(self) -> None:
        """End the process at once (SIGKILL); no action once it has ended.

        Java ``destroyForcibly``.
        """
        if self.is_alive():
            self._process.kill()

    async def close(self) -> None:
        """Wait for the process to end, then release it (Java ``close``).

        Closing neither terminates nor kills: ending the process belongs to
        :meth:`destroy` and :meth:`destroy_forcibly`. The release keeps a reader for writers
        that outlive the process -- a descendant on its output -- so they neither block nor
        fail (#1168); what they write after the release is not delivered. A second close
        takes no action. Run on the loop that started the process, before that loop closes.
        """
        if self._closed:
            return
        self._closed = True
        await self.wait()
        kept = await async_runtime.release_process(self._process)
        if kept is not None:
            async_runtime.drain(kept)
