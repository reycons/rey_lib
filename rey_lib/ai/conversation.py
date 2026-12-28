"""AIConversation: a durable AI conversation about one subject (backlog 1338).

Three things are kept apart:

- **the conversation** -- this object: its identity, its whole message history,
  its persistence through Control, its status, and the history it offers an AI
  task as context;
- **the session** -- which conversation is active: held by the serving session
  that began it (ai_app, #2045), never found again by its subject -- a new session
  begins a new conversation, owned by the session's signed-in config.user;
- **the run** -- one AI task execution, recorded by the run log under its own
  run. A message references its run by ``run_id``; nothing of the run -- its
  package, tool calls, tool results -- is copied here.

Persistence is automatic: every exchange that reached a run is recorded. A
completed one is its prompt and its answer; a failed one is its prompt and its
run, with no answer invented for it. Whether an unanswered prompt failed or is
still unanswered is read from its run's own status.

The whole history is kept. What an AI task is given is chosen here, by the
task's configured ``conversation_message_limit``: its most recent messages, with
what was left out stated; with no limit configured, all of them. Nothing is
dropped without saying so, and nothing is deleted from storage.
"""

from __future__ import annotations

import json
import threading
from typing import Any, Callable, Mapping, Optional, Sequence

from rey_lib.ai.errors import AIRequestError
from rey_lib.errors.error_utils import AppError
from rey_lib.artifacts import (
    ARTIFACT_MEDIA_TYPES, ARTIFACT_TYPE_FIELD, ArtifactEnvelopeError, extract_declared_artifact,
)
from rey_lib.formatting import markdown_to_html

__all__ = ["AIConversation", "RETRIEVAL_CAPABILITY", "supported_conversation_roles",
           "supported_conversation_statuses"]

#: The capability that reads a conversation's originals (#2083): what a tool names to
#: reach :meth:`AIConversation.retrieve` and :meth:`AIConversation.search`.
RETRIEVAL_CAPABILITY = "conversation.retrieve"

#: Who a message is from, as ai.ai_conversation_message.role constrains it.
_ROLES = ("user", "assistant")
_USER, _ASSISTANT = _ROLES

#: What a conversation may be, as ai.ai_conversation.status constrains it.
_STATUSES = ("active", "archived")
_ACTIVE, _ARCHIVED = _STATUSES

#: The recorded run statuses in which an exchange ended without
#: an answer: its prompt is a failed exchange, not an unanswered one.
_ENDED_UNANSWERED = frozenset({"failed", "aborted"})

#: What became of a user message, as the context states it.
_ANSWERED, _FAILED, _UNANSWERED = "answered", "failed", "unanswered"


def supported_conversation_roles() -> list[str]:
    """Every role a conversation message may have."""
    return list(_ROLES)


def supported_conversation_statuses() -> list[str]:
    """Every status a conversation may have."""
    return list(_STATUSES)


def _exchanges(history: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """The history as exchanges, in order: a run's messages together; a message with no run
    is an exchange of its own (#2076).

    An exchange is never split (#2076, #2090, #3031): when sessions holding one conversation
    record at once, another run's messages may lie between a run's prompt and its answer.
    Runs whose messages interleave are then one exchange, so that what is offered, omitted
    or stored as a segment is always a whole run, and no exchange's sequences overlap
    another's.
    """
    last = {message["run_id"]: index for index, message in enumerate(history)
            if message.get("run_id") is not None}
    exchanges: list[list[dict[str, Any]]] = []
    reach = -1
    for index, message in enumerate(history):
        if index > reach:
            exchanges.append([])
            reach = index
        exchanges[-1].append(message)
        run_id = message.get("run_id")
        if run_id is not None:
            reach = max(reach, last[run_id])
    return exchanges


def _complete_segments(exchanges: list[list[dict[str, Any]]], segment_tokens: int,
                       measure: Callable[[list[dict[str, Any]]], Optional[int]],
                       ) -> list[dict[str, Any]]:
    """The complete segments among ``exchanges``, oldest first (#2090).

    Whole exchanges gathered until the next would pass ``segment_tokens`` as ``measure``
    counts the gathered originals (``_original``); an exchange larger than the size alone
    is a segment by itself; the last, incomplete gathering is not a segment. A size that
    cannot be measured ends the gathering.
    """
    complete: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    for exchange in exchanges:
        size = measure([_original(one) for one in current + exchange])
        if size is None:
            break
        if current and size > segment_tokens:
            complete.append({"first_sequence": current[0].get("sequence"),
                             "last_sequence": current[-1].get("sequence")})
            current = list(exchange)
        else:
            current = current + exchange
    return complete


def _within_limit(exchanges: list[list[dict[str, Any]]], limit: int) -> int:
    """How many of the newest exchanges the task's message limit holds, none split (#2076)."""
    held = count = 0
    for exchange in reversed(exchanges):
        if held + len(exchange) > int(limit):
            break
        held += len(exchange)
        count += 1
    return count


def _most(fits: Callable[[int], bool], low: int, high: int) -> int:
    """The largest count from ``low`` to ``high`` that ``fits``; ``low`` fits, and a
    count that does not fit is never followed by a larger one that does (#2076)."""
    while low < high:
        middle = (low + high + 1) // 2
        if fits(middle):
            low = middle
        else:
            high = middle - 1
    return low


def _omission(exchanges: list[list[dict[str, Any]]], reason: str,
              retrieve_with: Optional[str] = None) -> Optional[dict[str, Any]]:
    """One omitted, contiguous range of the history, as the context states it (#2076).

    What C7 retrieves by its sequences and C8 condenses: the range, how much of the
    history it is, why it was left out, and -- where the model is offered it (#2085) --
    the tool that retrieves it. None for an empty range.
    """
    if not exchanges:
        return None
    return {"first_sequence": exchanges[0][0].get("sequence"),
            "last_sequence": exchanges[-1][-1].get("sequence"),
            "messages": sum(len(one) for one in exchanges),
            "exchanges": len(exchanges),
            "reason": reason,
            **({"retrieve_with": retrieve_with} if retrieve_with else {})}


def _original(message: Mapping[str, Any]) -> dict[str, Any]:
    """One original message as it is read out (#2082) and measured (#2091): its sequence,
    role, content and run -- the one projection, so what is measured is what is given."""
    return {key: message.get(key) for key in ("sequence", "role", "content", "run_id")}


def _page(messages: list[dict[str, Any]], limit: Optional[int]) -> dict[str, Any]:
    """Whole messages, at most ``limit`` of them, and where the rest continues (#2082)."""
    shown = messages if limit is None else messages[:max(int(limit), 1)]
    rest = messages[len(shown):]
    return {"messages": [_original(one) for one in shown],
            "next_sequence": rest[0].get("sequence") if rest else None}


class AIConversation:
    """One AI conversation: its history, held and persisted.

    Not saved until its first exchange is recorded: a new conversation is empty
    and has no id, and the first recorded exchange begins it in the database,
    owned by ``owner_user_id``. Its application and subject are where it began;
    the subjects, tasks and engines of later exchanges do not change it (#2045).

    Args:
        control: The Control its persistence goes through.
        installation_id: The installation it belongs to.
        application_id: The application where it began (code.application).
        subject_identity: The canonical identity of the subject where it began.
        conversation_id: Its id once saved; None before.
        messages: Its history in order, as ``f_ai_conversation_message_get``
            returns it.
        owner_user_id: The config.user who owns it (#2045); None where no owner
            was established -- never guessed.
        requester_user_id: The signed-in config.user contributing in this session.
        require_tree_visibility: Whether this session is contributing as a non-owner.
    """

    def __init__(self, control: Any, installation_id: int, application_id: int,
                 subject_identity: Mapping[str, Any], *,
                 conversation_id: Optional[int] = None,
                 messages: Optional[list[Mapping[str, Any]]] = None,
                 owner_user_id: Optional[int] = None,
                 requester_user_id: Optional[int] = None,
                 require_tree_visibility: bool = False) -> None:
        self._control = control
        self.installation_id = int(installation_id)
        self.application_id = int(application_id)
        self.subject_identity: dict[str, Any] = dict(subject_identity)
        # The config.user who owns this conversation (#2045); None where no owner was
        # established -- the conversation is then saved with none.
        self.owner_user_id: Optional[int] = (
            None if owner_user_id is None else int(owner_user_id))
        self._requester_user_id = requester_user_id
        self._require_tree_visibility = require_tree_visibility
        self.conversation_id: Optional[int] = (
            None if conversation_id is None else int(conversation_id))
        self._messages: list[dict[str, Any]] = [dict(one) for one in (messages or [])]
        self._guard = threading.Lock()
        # Typed answer projections supplied by the live task. Stored messages
        # remain unchanged and can carry their own explicit Markdown declaration.
        self._presentations: dict[int, dict[str, Any]] = {}

    @classmethod
    def selected(cls, control: Any, conversation_id: int, installation_id: int,
                 owner_user_id: Optional[int], *, allow_visible: bool = False) -> "AIConversation":
        """Resume the requested conversation in this installation.

        Selection normally uses the requesting user's own conversations (#2061).
        A Saved Conversations opening may also select a visible conversation using
        the signed-in database connection, reopening it if archived and preserving
        its original owner.

        Raises:
            AIRequestError: When there is no owner, no such conversation, or it is
                a different installation, inaccessible, or not active.
            AppError: As Control raises, when it cannot be read.
        """
        if owner_user_id is None:
            raise AIRequestError("A conversation selection requires a signed-in Rey user; this session has "
                                 "no established user.")
        rows = control.ai_conversations(conversation_id=int(conversation_id))
        row = rows[0] if len(rows) == 1 else None
        if row is None or int(row.get("installation_id") or 0) != int(installation_id):
            raise AIRequestError(f"No conversation {int(conversation_id)} in this installation.")
        recorded_owner = row.get("owner_user_id")
        shared = recorded_owner is None or int(recorded_owner) != int(owner_user_id)
        if shared and not allow_visible:
            raise AIRequestError(f"Conversation {int(conversation_id)} is not yours.")
        status = row.get("status")
        if status == _ARCHIVED and allow_visible:
            control.update_ai_conversation_status(int(conversation_id), _ACTIVE)
        elif status != _ACTIVE:
            raise AIRequestError(f"Conversation {int(conversation_id)} is "
                                 f"{status}, not active.")
        visibility = {"require_tree_visibility": True} if shared else {}
        return cls(control, installation_id, int(row["application_id"]),
                   dict(row.get("subject_identity") or {}),
                   conversation_id=int(conversation_id),
                   messages=control.ai_conversation_messages(int(conversation_id), **visibility),
                   owner_user_id=recorded_owner, requester_user_id=int(owner_user_id),
                   require_tree_visibility=shared)

    @staticmethod
    def owned(control: Any, installation_id: int,
              owner_user_id: Optional[int]) -> list[dict[str, Any]]:
        """The active conversations one config.user owns in an installation (#2059).

        Newest first, each with its id, its last update and its first user prompt in
        full, as ``Control.ai_conversation_list`` reads them; only that owner's. None
        for the owner -- a session whose user was not established -- owns none.

        Raises:
            AppError: As Control raises, when they cannot be read.
        """
        if owner_user_id is None:
            return []
        return control.ai_conversation_list(int(installation_id), int(owner_user_id),
                                            status=_ACTIVE)

    def messages(self) -> list[dict[str, Any]]:
        """The whole history in order, as copies."""
        with self._guard:
            return [dict(one) for one in self._messages]

    def where_it_stands(self) -> dict[str, Any]:
        """What task selection is told of this conversation (#1737): where it stands.

        The task that gave the last answer -- as recorded on it (#1725), None where it
        predates that -- and the AI's last message, in the shape the conversation is
        offered in (:meth:`context`), so a follow-up, or an answer to the AI's own
        question, is read with what it follows.
        """
        history = self.messages()
        last = next((one for one in reversed(history) if one.get("role") == "assistant"), None)
        return {
            "conversation_id": self.conversation_id,
            "message_count": len(history),
            "omitted": len(history) - (0 if last is None else 1),
            "previous_task": None if last is None else last.get("task_key"),
            "messages": [] if last is None else [
                {key: last.get(key) for key in ("sequence", "role", "content", "run_id")}],
        }

    def refresh(self) -> None:
        """Read this conversation's history again from the database (#2064).

        The database is authoritative: another session holding the same conversation
        may have recorded exchanges since this copy was last read. Read under this
        conversation's own guard, so a concurrent record_exchange's read-back is never
        overwritten by an older one. A conversation not yet saved has nothing to read.

        Raises:
            AppError: As Control raises, when the history cannot be read.
        """
        with self._guard:
            if self.conversation_id is None:
                return
            visibility = {"require_tree_visibility": True} if self._require_tree_visibility else {}
            self._messages = [
                dict(one) for one in self._control.ai_conversation_messages(
                    self.conversation_id, **visibility)
            ]

    def present_answer(self, run_id: int, answer: Mapping[str, Any]) -> None:
        """Retain the live task's canonical artifact projection for its exchange."""
        artifact = {key: answer[key] for key in ("media_type", "text", "value", "content", "notes")
                    if key in answer}
        media_type = str(answer.get("media_type") or "text/plain")
        language = next((kind for kind, media in ARTIFACT_MEDIA_TYPES.items()
                         if media == media_type), "text")
        content = dict(answer.get("content") or {})
        text = content.get("text", answer.get("text"))
        if language == "json":
            try:
                value = json.loads(text) if isinstance(text, str) else answer.get("value")
                text = json.dumps(value,
                                  indent=2, ensure_ascii=False)
            except (ValueError, TypeError):
                pass
        content.update(text=str(text or ""), language=language)
        if language == "markdown":
            content.update(html=markdown_to_html(str(text or "")), html_trusted=True)
        else:
            content.update(html="", html_trusted=False)
        artifact["content"] = content
        with self._guard:
            self._presentations[int(run_id)] = artifact

    def projection(self, pending: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """The whole conversation, with owner-supplied pending execution if any.

        This is presentation of the canonical history, never the task-context
        window. A saved Markdown envelope uses the live answer renderer.
        Historical text without a usable declaration stays plain.
        """
        with self._guard:
            history = [dict(one) for one in self._messages]
            presentations = dict(self._presentations)
        messages = []
        # One exchange shows one record of what ran (#3219): its answer's, where it has one.
        answered = {one.get("run_id") for one in history
                    if one.get("role") == _ASSISTANT and one.get("run_id") is not None}
        for message in history:
            shown = {**message, "media_type": "text/plain"}
            if message.get("role") == _USER:
                if message.get("run_id") in answered:
                    shown.pop("execution_record", None)
                shown["outcome"] = self._outcome(message, history)
                author = message.get("author_user_id")
                if author is not None or self._require_tree_visibility:
                    shown["is_own"] = author is not None and author == self._requester_user_id
            elif message.get("run_id") in presentations:
                shown["artifact"] = presentations[message["run_id"]]
                shown["media_type"] = shown["artifact"].get("media_type") or "text/plain"
            elif f'"{ARTIFACT_TYPE_FIELD}"' in (answer := str(message.get("content") or "")):
                try:
                    _, text, notes = extract_declared_artifact(
                        answer, ("markdown",), require_declaration=True)
                except ArtifactEnvelopeError:
                    pass
                else:
                    shown["media_type"] = ARTIFACT_MEDIA_TYPES["markdown"]
                    shown["artifact"] = {
                        "media_type": shown["media_type"], "notes": notes,
                        "content": {"text": text, "language": "markdown",
                                    "html": markdown_to_html(text), "html_trusted": True},
                    }
            messages.append(shown)
        if pending and not any(one.get("run_id") == pending.get("run_id")
                               for one in history if pending.get("run_id") is not None):
            messages.append({"role": _USER, "content": str(pending.get("prompt") or ""),
                             "media_type": "text/plain", "pending": True,
                             "run_id": pending.get("run_id")})
        return {"conversation_id": self.conversation_id, "messages": messages}

    def record_exchange(self, *, prompt: str, run_id: Optional[int],
                        answer: Optional[str], profile_key: Optional[str] = None,
                        task_key: Optional[str] = None,
                        engine_key: Optional[str] = None,
                        model_identifier: Optional[str] = None) -> bool:
        """Record one exchange that reached a run; whether anything was recorded.

        The prompt is always recorded with its run; the answer only when there
        is one -- a failed run's exchange has none, and none is made up. Both are
        recorded by one call, so no other session's message can fall between them
        (#3031). Whether the run is already recorded is the database's to say, by
        comparing the exchange: an identical one is not recorded again (False), a
        different one is refused. This session keeps no record of its own. The first
        exchange begins the
        conversation in the database, under its owner (#2045). The answer names
        the engine profile and the task whose execution gave it (#1725), and the
        engine and model when known (#2439); the prompt names none of them.

        Raises:
            AIRequestError: When there is no run to record the exchange against.
            AppError: As Control raises, when it cannot be written.
        """
        if run_id is None:
            raise AIRequestError(
                "An AI exchange is recorded against the run it reached; none was given.")
        run = int(run_id)
        with self._guard:
            if self.conversation_id is None:
                self.conversation_id = int(self._control.create_ai_conversation(
                    self.installation_id, self.application_id, self.subject_identity,
                    owner_user_id=self.owner_user_id))
            visibility = {"require_tree_visibility": True} if self._require_tree_visibility else {}
            recorded = self._control.append_ai_conversation_message(
                self.conversation_id, run_id=run, role=_USER, content=str(prompt or ""),
                author_user_id=self._requester_user_id, exchange=True,
                answer_content=None if answer is None else str(answer),
                answer_profile_key=profile_key or None, answer_task_key=task_key or None,
                answer_engine_key=engine_key or None,
                answer_model_identifier=model_identifier or None, **visibility)
            # Read back, so each message carries its run's status as recorded; a refused
            # exchange raised above and leaves what this session holds as it was.
            self._messages = [
                dict(one) for one in self._control.ai_conversation_messages(
                    self.conversation_id, **visibility)
            ]
            return recorded is not None

    def archive(self) -> None:
        """Archive this conversation until it is reopened from Saved Conversations."""
        with self._guard:
            if self._require_tree_visibility:
                raise AIRequestError("Only the owner can archive this conversation.")
            if self.conversation_id is None:
                return
            self._control.update_ai_conversation_status(self.conversation_id, _ARCHIVED)

    def context(self, installation: str, task_key: str) -> dict[str, Any]:
        """The history offered to one AI task, under that task's configured limit.

        The limit is the task's ``conversation_message_limit`` in this
        installation's AI configuration: its most recent messages are offered,
        and how many were left out is stated. With none configured, every
        message is offered.

        Args:
            installation: The installation whose AI configuration is read.
            task_key: The AI task the history is offered to.
        """
        limit = self._message_limit(installation, task_key)
        with self._guard:
            history = [dict(one) for one in self._messages]
        offered = history if limit is None else history[-limit:]
        messages = []
        for message in offered:
            entry = {key: message.get(key) for key in ("sequence", "role", "content", "run_id")}
            if message.get("role") == _USER:
                entry["outcome"] = self._outcome(message, history)
            messages.append(entry)
        return {
            "conversation_id": self.conversation_id,
            "message_count": len(history),
            "message_limit": limit,
            "omitted": len(history) - len(offered),
            "messages": messages,
        }

    def prepare(self, installation: str, task_key: str,
                budget: Optional[int] = None,
                measure: Optional[Callable[[Mapping[str, Any]], Optional[int]]] = None,
                retrieve_with: Optional[str] = None,
                output_tokens: Optional[int] = None) -> dict[str, Any]:
        """The conversation context one model request carries, as Rey selects it (#1847).

        THE ONE PLACE the conversation part of a request is chosen (#2075, #2076). The
        history is taken as exchanges -- the messages of one run together, never split
        -- and the newest complete exchanges are offered, in chronological order, as
        many as the task's configured message limit permits and as fit within
        ``budget`` tokens as ``measure`` counts the whole candidate -- the omission
        references included. Every exchange left out is stated in ``omissions`` as a
        sequence range with its reason (``message_limit`` or ``budget``): the entries
        C7 makes retrievable (:meth:`retrieve`) and C8 condenses (:meth:`condensations`).
        The whole original history stays as it is whatever is chosen; the whole of it is
        offered when it fits and the limit permits.

        Without a budget or a measure nothing is prepared -- never read as unlimited
        (#2079); AI refuses such a request, naming what its engine profile leaves unset,
        before it asks.

        WITH ``output_tokens`` (the condensation task's configured output size, K5 #2092)
        capacity is kept for condensed older history: (0) a history that fits is offered
        whole; (2) of the newest exchanges C6.2 selects within ``budget``, the complete
        established segments wholly inside what it omits reserve ``output_tokens`` each,
        never more than the budget less the newest exchange; (3) the newest exchanges are
        selected within the budget less that reserve -- the newest is always kept; (4)
        stored condensations of those segments are included newest-first while the whole
        context fits the budget; (5) what of the reserve is unused goes back to the newest
        exchanges, never to one inside an included condensation, so no exchange is both
        condensed and original; (7) each omitted range is presented oldest first, as its
        condensation (with its range and ``retrieve_with``) or as a reference, then the
        complete exchanges. Every size is the whole candidate as ``measure`` counts it,
        and the assembled context is measured against ``budget`` last. Without it, or
        with no condensation stored, nothing is reserved (C6.2).

        Args:
            installation: The installation whose AI configuration is read.
            task_key: The AI task the context is prepared for.
            budget: The tokens the conversation part may take, as AI computes them for
                this request (AI._request_budget); None where it cannot be stated.
            measure: The tokens a candidate context takes as AI would deliver it --
                rendering and separators included; None where it cannot be measured.
                AI owns how it is delivered and counted; this owns what is chosen.
            retrieve_with: The tool this request's model is offered to read originals
                (RETRIEVAL_CAPABILITY, #2085), named in every omission entry; None
                where it is not offered, and the entries name none.
            output_tokens: The condensation task's configured output size per segment
                (K1, K5); None where no condensation task is configured -- nothing is
                reserved or included.

        Raises:
            AIRequestError: When no budget or measure is given, or a candidate cannot
                be measured, or not even the references to the omitted history fit
                within ``budget`` -- reported, never truncated.
        """
        limit = self._message_limit(installation, task_key)
        with self._guard:
            history = [dict(one) for one in self._messages]
        exchanges = _exchanges(history)
        # THE LIMIT (governed per task): the newest exchanges whose messages it holds.
        allowed = len(exchanges) if limit is None else _within_limit(exchanges, limit)

        def offered(count: int, condensed: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
            return self._offered(history, exchanges, allowed, count, limit, retrieve_with,
                                 condensed)

        if budget is None or measure is None or measure(offered(0)) is None:
            raise AIRequestError("A conversation context is prepared within a stated budget, "
                                 "measured as delivered; none was given (#2079).")

        def size(count: int, condensed: Sequence[Mapping[str, Any]] = ()) -> Optional[int]:
            """The context offering ``count`` exchanges, and ``condensed``, as measured whole,
            references included."""
            return measure(offered(count, condensed))

        def fits(count: int, within: int,
                 condensed: Sequence[Mapping[str, Any]] = ()) -> bool:
            """Whether that context fits ``within`` tokens."""
            measured = size(count, condensed)
            return measured is not None and measured <= within

        if not fits(0, budget):
            raise AIRequestError(
                f"Not even the references to this conversation's history fit within the "
                f"{budget} tokens this request leaves for it; nothing is sent truncated.")
        # K5 STEPS 0-2: the C6.2 selection within the budget, and the reserve it leaves.
        reserve, inside = self._reserve(exchanges, allowed, budget, size, output_tokens)
        if not any(segment.get("content") for segment in inside):
            return offered(_most(lambda count: fits(count, budget), 0, allowed))
        # 3 ORIGINALS within the budget less the reserve; the newest is always kept.
        count = _most(lambda count: fits(count, budget - reserve), 0, allowed)
        if count == 0 and allowed and fits(1, budget):
            count = 1
        # 4 CONDENSATIONS newest-first, while the whole context fits the budget.
        included: list[Mapping[str, Any]] = []
        for segment in inside:
            if segment.get("content") and fits(count, budget, [*included, segment]):
                included.append(segment)
        # 5 THE UNUSED RESERVE back to the newest exchanges -- never one an included
        # condensation already holds (owner K5 correction a).
        held = max((int(one["last_sequence"]) for one in included), default=0)
        ceiling = min(allowed, sum(1 for exchange in exchanges
                                   if int(exchange[0].get("sequence") or 0) > held))
        count = _most(lambda more: fits(more, budget, included), count, max(count, ceiling))
        # 7 PRESENTED CHRONOLOGICALLY, and measured whole against the budget last (b).
        return offered(count, included)

    def _reserve(self, exchanges: list[list[dict[str, Any]]], allowed: int, budget: int,
                 size: Callable[[int], Optional[int]], output_tokens: Optional[int],
                 ) -> tuple[int, list[dict[str, Any]]]:
        """K5 steps 0-2 (#2092): the reserve for condensed older history, and the complete
        established segments wholly inside what the C6.2 selection omits, newest first.

        Nothing is reserved where no output size is configured, or the history fits
        whole. The reserve is ``output_tokens`` for each of those segments, never more
        than ``budget`` less the context holding the newest exchange alone, as ``size``
        measures it whole.

        Raises:
            AppError: As Control raises, when the segments cannot be read.
        """
        total = len(exchanges)
        if not output_tokens or int(output_tokens) <= 0 or not exchanges:
            return 0, []

        def fits(count: int) -> bool:
            measured = size(count)
            return measured is not None and measured <= budget

        within = _most(fits, 0, allowed)
        if within == total:
            return 0, []
        boundary = int(exchanges[total - within][0].get("sequence") or 0) if within else None
        inside = [segment for segment in reversed(self.segments())
                  if boundary is None or int(segment["last_sequence"]) < boundary]
        lone = size(1) if allowed else None
        if not inside or lone is None:
            return 0, []
        return max(0, min(len(inside) * int(output_tokens), budget - lone)), inside

    def _offered(self, history: list[dict[str, Any]], exchanges: list[list[dict[str, Any]]],
                 allowed: int, count: int, limit: Optional[int],
                 retrieve_with: Optional[str] = None,
                 condensed: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
        """The context offering the newest ``count`` exchanges, the rest stated as omitted.

        Omitted ranges are stated oldest first: a range ``condensed`` holds as one entry
        carrying its condensation (#2092), every other run of omitted exchanges as a
        reference with its reason (``message_limit`` or ``budget``).
        """
        total = len(exchanges)
        selected = exchanges[total - count:] if count else []
        messages = []
        for exchange in selected:
            for message in exchange:
                entry = {key: message.get(key) for key in ("sequence", "role", "content",
                                                            "run_id")}
                if message.get("role") == _USER:
                    entry["outcome"] = self._outcome(message, history)
                messages.append(entry)
        # Consecutive omitted exchanges with one reason, or within one condensed segment,
        # are one range.
        runs: list[tuple[Any, str, Optional[Mapping[str, Any]], list]] = []
        for index, exchange in enumerate(exchanges[:total - count]):
            first = int(exchange[0].get("sequence") or 0)
            last = int(exchange[-1].get("sequence") or 0)
            segment = next((one for one in condensed if int(one["first_sequence"]) <= first
                            and last <= int(one["last_sequence"])), None)
            reason = "message_limit" if index < total - allowed else "budget"
            key = ("condensed", segment["first_sequence"]) if segment else (reason, None)
            if runs and runs[-1][0] == key:
                runs[-1][3].append(exchange)
            else:
                runs.append((key, reason, segment, [exchange]))
        omissions = []
        for _, reason, segment, run in runs:
            omitted = _omission(run, reason, retrieve_with)
            if segment is not None:
                omitted["condensation"] = str(segment["content"])
            omissions.append(omitted)
        return {
            "conversation_id": self.conversation_id,
            "message_count": len(history),
            "message_limit": limit,
            "omitted": sum(one["messages"] for one in omissions),
            "omissions": omissions,
            "messages": messages,
        }

    def segments(self) -> list[dict[str, Any]]:
        """The established segments of this history, oldest first (#2086, #2090).

        Each a stable range of whole exchanges (first and last sequence), stored when
        first established and never changed, whatever later settings or profile;
        with its condensation where one is stored (#2087), as the database holds them. A
        conversation not yet saved has none.

        Raises:
            AppError: As Control raises, when they cannot be read.
        """
        if self.conversation_id is None:
            return []
        return [dict(one) for one in self._control.ai_conversation_segments(self.conversation_id)]

    def establish_segments(
            self, segment_tokens: Optional[int],
            measure: Optional[Callable[[list[dict[str, Any]]], Optional[int]]],
    ) -> list[dict[str, Any]]:
        """Establish the segments that are now complete, after the last stored one (#2090).

        Forward from the last established boundary, whole exchanges are gathered into a
        segment until the next exchange would take it past ``segment_tokens`` -- the
        configured segment size, as ``measure`` counts the segment's original messages;
        then that segment is complete and stored. An exchange larger than the size on
        its own is a segment by itself: an exchange is never split. The newest, not yet
        complete segment is not established. An exchange whose prompt is unanswered while
        its run has not failed may yet be answered: no segment is established over it or
        after it (#3031). Boundaries already stored are never
        recomputed, whatever the size or the measure now; nothing of the history is
        changed. ``measure`` is given the segment's original messages in their one
        projection (``_original``). Answers the segments established now.

        THE STORED BOUNDARIES ARE AUTHORITATIVE (#2091): a range another session stored
        first, identical, adds nothing; one it stored differently makes the store refuse
        these -- the stored segments are then read again and segmenting continues from the
        latest established boundary. A refusal with no newer boundary stored is a genuine
        failure, and is raised.

        Raises:
            AIRequestError: When no segment size is configured.
            AppError: As Control raises, when segments cannot be read or stored.
        """
        if segment_tokens is None or int(segment_tokens) <= 0:
            raise AIRequestError("Conversation segments are established by a configured "
                                 "segment size; none is configured.")
        if self.conversation_id is None or measure is None:
            return []
        with self._guard:
            history = [dict(one) for one in self._messages]
        exchanges = []
        for exchange in _exchanges(history):
            # An exchange whose run has recorded a prompt and no answer, and has not failed,
            # may still be answered by the session that holds it: a boundary stored over it
            # could lie between its prompt and its answer, and boundaries never change
            # (#3031). Segments are established up to it, never over it.
            if any(one.get("role") == _USER and one.get("run_id") is not None
                   and self._outcome(one, history) == _UNANSWERED for one in exchange):
                break
            exchanges.append(exchange)
        while True:
            after = max((int(one.get("last_sequence") or 0) for one in self.segments()),
                        default=0)
            established = _complete_segments(
                [exchange for exchange in exchanges
                 if int(exchange[0].get("sequence") or 0) > after],
                int(segment_tokens), measure)
            if not established:
                return []
            try:
                self._control.add_ai_conversation_segments(self.conversation_id, established)
                return established
            except AppError:
                latest = max((int(one.get("last_sequence") or 0) for one in self.segments()),
                             default=0)
                if latest <= after:
                    raise

    def condensations(self) -> list[dict[str, Any]]:
        """The stored condensations of established segments, oldest first (#2086).

        Derived from the originals, never replacing them; each references its range.
        None yet (shell).
        """
        return [segment for segment in self.segments() if segment.get("content")]

    def wanted_condensations(self, installation: str, task_key: str, budget: Optional[int],
                             measure: Optional[Callable[[Mapping[str, Any]], Optional[int]]],
                             retrieve_with: Optional[str],
                             output_tokens: Optional[int]) -> list[dict[str, Any]]:
        """The established segments the reserve would hold that have no condensation (#2086).

        K5 steps 1-2 (#2092), as :meth:`prepare` computes them with the same arguments:
        the complete segments wholly inside the history the C6.2 selection within
        ``budget`` omits, newest first, as many as the reserve holds at ``output_tokens``
        each -- those of them with no stored condensation. None where nothing is
        reserved: no budget, measure or output size, or the history fits whole.

        Raises:
            AppError: As Control raises, when the segments cannot be read.
        """
        if budget is None or measure is None or not output_tokens or int(output_tokens) <= 0:
            return []
        limit = self._message_limit(installation, task_key)
        with self._guard:
            history = [dict(one) for one in self._messages]
        exchanges = _exchanges(history)
        allowed = len(exchanges) if limit is None else _within_limit(exchanges, limit)
        reserve, inside = self._reserve(
            exchanges, allowed, budget,
            lambda count: measure(self._offered(history, exchanges, allowed, count, limit,
                                                retrieve_with)),
            output_tokens)
        held = inside[:reserve // int(output_tokens)]
        return [segment for segment in held if not segment.get("content")]

    def record_condensation(self, segment: Mapping[str, Any], content: str,
                            run_id: int, execution_id: str) -> bool:
        """Store one segment's condensation, whole or not at all; whether it was stored.

        Derived from the segment's originals, which stay as they are, and recorded
        against the run whose evidence holds its production and the execution that
        produced it -- two identities, both kept (#2086, #2087, #2091, #2107). A
        segment that already has a condensation keeps it -- one stored first by a
        concurrent request is never overwritten, and this one is not stored (False).

        Raises:
            AIRequestError: When the segment is not an established one.
            AppError: As Control raises, when it cannot be stored.
        """
        if segment.get("segment_id") is None:
            raise AIRequestError("A condensation is stored for an established segment.")
        return bool(self._control.set_ai_conversation_condensation(
            int(segment["segment_id"]), str(content), int(run_id), str(execution_id)))

    def retrieve(self, first_sequence: int, last_sequence: Optional[int] = None,
                 limit: Optional[int] = None) -> dict[str, Any]:
        """One page of the original messages from ``first_sequence`` (#2082).

        Read from the authoritative history (:meth:`refresh` first), whole and in
        order, through ``last_sequence`` (None: to the end), at most ``limit`` of them;
        ``next_sequence`` is where the rest continues, None when nothing is left. A
        message is never shortened.

        Raises:
            AppError: As Control raises, when the history cannot be read.
        """
        last = None if last_sequence is None else int(last_sequence)
        self.refresh()
        with self._guard:
            chosen = [one for one in self._messages
                      if int(one.get("sequence") or 0) >= int(first_sequence)
                      and (last is None or int(one.get("sequence") or 0) <= last)]
        return _page(chosen, limit)

    def search(self, text: str, first_sequence: Optional[int] = None,
               limit: Optional[int] = None) -> dict[str, Any]:
        """One page of the original messages whose content contains ``text`` (#2082).

        Case-insensitive, over the authoritative history (:meth:`refresh` first), from
        ``first_sequence`` on, whole and in order, at most ``limit`` of them;
        ``next_sequence`` is where the rest of the matches continues.

        Raises:
            AppError: As Control raises, when the history cannot be read.
        """
        wanted = str(text or "").casefold()
        start = 0 if first_sequence is None else int(first_sequence)
        self.refresh()
        with self._guard:
            chosen = [one for one in self._messages
                      if int(one.get("sequence") or 0) >= start
                      and wanted in str(one.get("content") or "").casefold()]
        return _page(chosen, limit)

    def _message_limit(self, installation: str, task_key: str) -> Optional[int]:
        """The task's configured history limit, or None for no explicit limit."""
        for row in self._control.ai_configuration(installation):
            if str(row.get("task_key") or "") == str(task_key):
                value = row.get("conversation_message_limit")
                return None if value is None else int(value)
        return None

    def _outcome(self, message: Mapping[str, Any], history: list[dict[str, Any]]) -> str:
        """Classify this conversation's exchange without changing run state."""
        run_id = message.get("run_id")
        if any(one.get("role") == _ASSISTANT and one.get("run_id") == run_id
               for one in history):
            return _ANSWERED
        status = str(message.get("run_status") or "").lower()
        return _FAILED if status in _ENDED_UNANSWERED else _UNANSWERED
