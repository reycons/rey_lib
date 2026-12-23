"""AISession: one retained engine session's state, and the rules that keep it (#1725, #2078).

An engine session is what an AI holds for the engine's side of a conversation (or of a retained
stateless execution): the engine it was made for, the last conversation sequence it has, the
runs it served, the instructions it carries, the context the engine reported holding, and the
client and id the engine keeps. Rey owns the conversation; a session is disposable and is made
again from Rey's prepared context whenever what it retains is no longer what Rey would give.

The AI keeps the registry -- the sessions by conversation or retained name, the loop Claude
clients live on -- and creates, releases and orchestrates. A session owns what it retains and
the decisions about that: one request at a time, a delivery consumed once, replacement and
renewal. It persists nothing and knows nothing of the registry.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

__all__ = ["AISession"]


@dataclass(eq=False)
class AISession:
    """One retained engine session.

    Args:
        engine: What the session is for: the execution mechanism, the profile, and -- where
            the engine keeps the system prompt it was created with -- the system-wide
            instructions. Another engine replaces the session.
        stateless: True for a retained stateless execution (named by its caller), False for
            a conversation's session.

    Attributes:
        lock: Held for the length of a request: one request at a time continues the one
            before.
        seen: The last conversation sequence the session has; None until it is established,
            so its first request is given Rey's history.
        runs: The runs the session has served.
        instructions: The instructions last carried in the session; None before any.
        context_tokens: The context the engine reported holding after its last model call
            (#2078); None until it has reported.
        client: The connected engine client, or None.
        session_id: The engine's own id for the session, "" before it has one.
        connected: What the client was connected for, or None.
        toolset: The toolset the engine currently offers, or None.
        delivered: The request reached the engine before a failure (consumed once).
        broken: The engine's session is gone (consumed once).
    """

    engine: Any
    stateless: bool
    lock: Any = field(default_factory=threading.Lock)
    seen: int | None = None
    runs: set[str] = field(default_factory=set)
    instructions: str | None = None
    context_tokens: int | None = None
    client: Any = None
    session_id: str = ""
    connected: Any = None
    toolset: Any = None
    delivered: bool = False
    broken: bool = False

    @property
    def established(self) -> bool:
        """Whether the session has a conversation sequence: a first request, which is given
        Rey's history, has not yet been continued from."""
        return self.seen is not None

    def carries(self, instructions: str | None) -> bool:
        """Whether the session already carries exactly these instructions."""
        return self.instructions == instructions

    def unseen(self, history: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """The messages of ``history`` this session has not been given: after the sequence it
        has, and by a run it did not serve -- what it served it already holds. Each as
        sequence, role, content and run_id. Of an established session only."""
        return [{key: one.get(key) for key in ("sequence", "role", "content", "run_id")}
                for one in history
                if int(one.get("sequence") or 0) > self.seen
                and str(one.get("run_id")) not in self.runs]

    def holds(self, toolset: Any) -> None:
        """Hold the toolset the current execution offers: a held session's calls are carried
        out by the execution it now serves."""
        self.toolset = toolset

    def mark_delivered(self) -> None:
        """The request reached the engine; a failure after it leaves it in the session."""
        self.delivered = True

    def mark_broken(self) -> None:
        """The engine's session is gone, or left in a state Rey cannot know: replace it."""
        self.broken = True

    def identified(self, session_id: str) -> None:
        """Take the identity the engine gave the session: what a reconnection resumes."""
        self.session_id = session_id

    def context_reported(self, tokens: int) -> None:
        """Take the context the engine reported holding after its latest model call (#2078)."""
        self.context_tokens = tokens

    def connect(self, client: Any, connected: Any) -> None:
        """Hold the connected engine client and what it was connected with."""
        self.client, self.connected = client, connected

    def release_client(self) -> Any:
        """Give up the connected client, once: the caller ends it on the loop it lives on."""
        client, self.client = self.client, None
        return client

    def continued(self, seen: int | None, run_id: str, instructions: str | None = None) -> None:
        """What the session now has: the conversation as it stood and this run -- and, on an
        engine whose session carries them, the instructions it was given. A pending delivery
        is settled by it."""
        self.seen = seen
        self.runs.add(run_id)
        if instructions is not None:
            self.instructions = instructions
        self.delivered = False

    def renewed(self) -> None:
        """Forget what the engine held, the next request establishing it again from Rey's
        prepared context (#2078): the conversation's sequence, the runs, the instructions, the
        engine's id, what it was connected for and the context it reported. The engine it is
        for, its lock and its other state are untouched; ending the client is the registry's,
        which knows the loop the client lives on."""
        self.seen = None
        self.runs = set()
        self.instructions = None
        self.session_id = ""
        self.connected = None
        self.context_tokens = None

    def take_delivery(self) -> bool:
        """Whether the last request was delivered to the engine; consumed once."""
        delivered, self.delivered = self.delivered, False
        return delivered

    def take_breakage(self) -> bool:
        """Whether the engine's session is gone; consumed once."""
        broken, self.broken = self.broken, False
        return broken

    def replacement(self, engine: Any, need: Mapping[str, Any] | None = None) -> str | None:
        """Why this session is replaced rather than continued; None to keep it.

        THE ONE DECISION (#1847): an engine session is disposable -- Rey owns the
        conversation and recreates the session from Rey-prepared context whenever its
        retained context is no longer what Rey would give. Another engine; or, for a
        session in use, ``need`` (the AI's held-need statement): the context the engine
        reports it holds -- tool traffic included -- with the whole next request no longer
        fitting the budget (#2078), or the held context unknown, so it cannot be shown to
        fit. A replaced conversation (New, Select) releases its sessions itself (#2060,
        #2061). An unset capacity never reaches here: the request was refused (#2079).
        """
        if self.engine != engine:
            return "engine"
        if need is None or self.seen is None:
            return None
        if need["budget_tokens"] is None or need["request"]["tokens"] is None:
            return None
        if need["held_context"] is None:
            return "context unknown"
        return "budget" if need["needed_tokens"] > need["budget_tokens"] else None
