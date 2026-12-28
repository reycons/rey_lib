"""Verify candidate lessons against the evidence they name (#1344 step 3).

**It decides what the evidence establishes -- and nothing more.** An extraction
proposes lessons; this checks each one: does every evidence item it names exist and
belong to the subject, and does every checkable claim hold in the authoritative
record. A lesson is never promoted beyond what that proves:

- ``validated`` -- an ``observed_fact`` whose evidence all resolves to the subject and
  which carries at least one checkable claim, every one verified. What it establishes
  is its verified claims; the model's statement is kept beside them, never certified.
- ``rejected`` -- a checkable claim the authoritative record contradicts.
- ``candidate`` -- everything else: an inference, too few verifiable claims, a claim
  that cannot be decided, or evidence that does not resolve.

**What each check proves.** An execution proves it ran on this object with that
status -- not that its SQL or its result was right. A conversation message proves it
was said about this object. A ``db_member_present`` claim is verified when the object
resolves to exactly one indexed object, in the named source, that has the column; a
``db_member_absent`` claim when that one object has no column of that name. Both are
the indexed state only, never the live database; either is contradicted only when
the object resolves and the opposite holds; anything else is undecided.

**Where it reads.** The subject's executions and conversations, and the database
index (``code.f_experience_indexed_object`` over ``code.db_object_vw`` and
``code.db_member_vw``, #1360), all through Control's governed reads. The host
resolves Control and hands it in; nothing here reads installation context. Publication enforces admissibility
again on its own (the database never trusts a submitted state).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Final, Mapping

from rey_lib.errors.error_utils import ConfigError

__all__ = [
    "CANDIDATE", "REJECTED", "VALIDATED", "ClaimCheck", "EvidenceCheck",
    "ExperienceVerifier", "VerificationSubject", "VerifiedLesson", "configured_database",
    "equivalent_identities",
]

#: The validation states a verification decides, as ai.ai_experience names them.
VALIDATED: Final = "validated"
CANDIDATE: Final = "candidate"
REJECTED: Final = "rejected"

#: What a claim's check concluded.
VERIFIED: Final = "verified"
CONTRADICTED: Final = "contradicted"
UNDECIDED: Final = "undecided"

#: The only kind a verification validates on its own (user, 2026-11-12).
_OBSERVED_FACT: Final = "observed_fact"
_PRESENT: Final = "db_member_present"
_ABSENT: Final = "db_member_absent"


@dataclass(frozen=True)
class VerificationSubject:
    """The subject the lessons are about: its scope and the database object it is."""

    installation_id: int
    application_id: int
    subject_identity: Mapping[str, Any]

    @property
    def connection(self) -> str:
        """The object's connection: the source its index evidence must be in."""
        return str(self.subject_identity.get("connection") or "")

    @property
    def schema(self) -> str:
        """The object's schema."""
        return str(self.subject_identity.get("schema") or "")

    @property
    def name(self) -> str:
        """The object's name."""
        return str(self.subject_identity.get("name") or "")

    @property
    def target(self) -> str:
        """The object as the index names it: ``schema.object``."""
        return f"{self.schema}.{self.name}"

    @property
    def names_database_object(self) -> bool:
        """Whether the subject states a connection, a schema and a name."""
        return bool(self.connection and self.schema and self.name)


@dataclass(frozen=True)
class EvidenceCheck:
    """One evidence item as proposed, whether it resolved, and the record it named."""

    item: Mapping[str, Any]
    resolved: bool
    reason: str
    #: The record it resolved to: the run_log_id, or the conversation message's id.
    record_id: int | None = None


@dataclass(frozen=True)
class ClaimCheck:
    """One checkable claim as proposed, and what the authoritative record said of it."""

    claim: Mapping[str, Any]
    verdict: str
    reason: str


@dataclass(frozen=True)
class VerifiedLesson:
    """A proposed lesson with what its evidence established."""

    experience_key: str
    statement: str
    knowledge_kind: str
    state: str
    evidence: tuple[EvidenceCheck, ...]
    claims: tuple[ClaimCheck, ...]
    relates_to: Mapping[str, Any] | None = None
    reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def verified_claims(self) -> tuple[Mapping[str, Any], ...]:
        """What the lesson establishes: its claims the record verified, and only those."""
        return tuple(one.claim for one in self.claims if one.verdict == VERIFIED)


@dataclass(frozen=True)
class _Indexed:
    """One object as the index holds it, decided once per verification."""

    objects: int
    in_source: bool
    members: frozenset[str]
    #: The index's own source key for the one object it holds: what publication records.
    source_key: str = ""

    @property
    def resolves(self) -> bool:
        return self.objects == 1 and self.in_source


class ExperienceVerifier:
    """Checks proposed lessons against their evidence, for one subject at a time."""

    def __init__(self, control: Any, connection: Any) -> None:
        """Hold what the host resolved.

        Args:
            control: The host's Control: the subject's executions and conversations.
            connection: The subject's own configured Connection, which the index
                evidence is resolved through (its configured database names the index
                source it reaches); None for a subject that names no connection.
        """
        self._control = control
        self._connection = connection

    def verify(self, subject: VerificationSubject,
               answer: Mapping[str, Any]) -> tuple[VerifiedLesson, ...]:
        """Each lesson the extraction proposed, with what its evidence established.

        Args:
            subject: The subject the extraction was about.
            answer: The extraction's validated answer: ``{"lessons": [...]}``.

        Raises:
            AppError: As Control or the index read raises -- a read that fails is
                never taken for evidence that does not exist.
        """
        return self._verify(subject, answer, None)

    def verify_submission(
        self, subject: VerificationSubject, answer: Mapping[str, Any], *,
        authorized_message_ids: frozenset[int],
    ) -> tuple[VerifiedLesson, ...]:
        """Verify messages scoped by the authenticated submission owner.

        Only the exact authorized message IDs may cross the subject boundary.
        Installation and application boundaries still apply.
        """
        return self._verify(subject, answer, authorized_message_ids)

    def _verify(
        self, subject: VerificationSubject, answer: Mapping[str, Any],
        authorized_message_ids: frozenset[int] | None,
    ) -> tuple[VerifiedLesson, ...]:
        if self._connection is not None:
            configured_database(self._connection)
        # Only a database object has executions to read.
        executions = {
            int(row["run_log_id"]) for row in self._control.sql_executions(
                subject.installation_id, subject.connection, subject.schema, subject.name)
        } if subject.names_database_object else set()
        indexed: dict[tuple[str, str], _Indexed] = {}
        conversations: dict[int, dict[int, int] | None] = {}
        return tuple(
            self._lesson(subject, dict(one), executions, indexed, conversations,
                         authorized_message_ids)
            for one in (answer.get("lessons") or ())
        )

    # -- one lesson ------------------------------------------------------------------

    def _lesson(self, subject: VerificationSubject, lesson: dict[str, Any],
                executions: set[int], indexed: dict[tuple[str, str], _Indexed],
                conversations: dict[int, dict[int, int] | None],
                authorized_message_ids: frozenset[int] | None) -> VerifiedLesson:
        evidence = tuple(self._evidence(subject, dict(item), executions, indexed, conversations,
                                        authorized_message_ids)
                         for item in (lesson.get("evidence") or ()))
        claims = tuple(self._claim(subject, dict(item), indexed)
                       for item in (lesson.get("claims") or ()))
        kind = str(lesson.get("knowledge_kind") or "")
        reasons: list[str] = []
        if any(one.verdict == CONTRADICTED for one in claims):
            state = REJECTED
            reasons.append("a checkable claim is contradicted by the indexed state")
        else:
            if kind != _OBSERVED_FACT:
                reasons.append(f"a {kind or 'kind-less'} lesson is never validated automatically")
            if not claims:
                reasons.append("no checkable claim establishes what it would teach")
            if any(one.verdict != VERIFIED for one in claims):
                reasons.append("not every checkable claim is verified")
            if not evidence or any(not one.resolved for one in evidence):
                reasons.append("not every evidence item resolves to this subject")
            state = CANDIDATE if reasons else VALIDATED
        relates = lesson.get("relates_to")
        return VerifiedLesson(
            experience_key=str(lesson.get("experience_key") or ""),
            statement=str(lesson.get("statement") or ""),
            knowledge_kind=kind, state=state, evidence=evidence, claims=claims,
            relates_to=dict(relates) if isinstance(relates, Mapping) else None,
            reasons=tuple(reasons),
        )

    # -- evidence --------------------------------------------------------------------

    def _evidence(self, subject: VerificationSubject, item: dict[str, Any],
                  executions: set[int], indexed: dict[tuple[str, str], _Indexed],
                  conversations: dict[int, dict[int, int] | None],
                  authorized_message_ids: frozenset[int] | None) -> EvidenceCheck:
        kind = str(item.get("kind") or "")
        if kind == "execution":
            if not subject.names_database_object:
                return EvidenceCheck(item, False, "the subject names no database object, so it "
                                                  "has no executions")
            run_log_id = int(item.get("run_log_id") or 0)
            if run_log_id in executions:
                return EvidenceCheck(item, True, "an execution of this object", run_log_id)
            return EvidenceCheck(item, False, "no execution of this object has that run_log_id")
        if kind == "message":
            if authorized_message_ids is not None:
                return self._submission_message(subject, item, authorized_message_ids)
            messages = self._conversation(subject, int(item.get("conversation_id") or 0),
                                          conversations)
            if messages is None:
                return EvidenceCheck(item, False, "no conversation about this object has that id")
            message_id = messages.get(int(item.get("sequence") or 0))
            if message_id is None:
                return EvidenceCheck(item, False, "the conversation has no message at that sequence")
            return EvidenceCheck(item, True, "a message about this object", message_id)
        if kind in ("db_object", "db_member"):
            target, member = _parts(str(item.get("identity") or ""), kind == "db_member")
            held = self._indexed(subject, str(item.get("source") or ""), target, indexed)
            if not held.resolves:
                return EvidenceCheck(item, False, "the object does not resolve to exactly one "
                                                  "indexed object in that source")
            if member is not None and member not in held.members:
                return EvidenceCheck(item, False, "the indexed object has no such column")
            return EvidenceCheck({**item, "source": held.source_key}, True,
                                 "in the database index")
        return EvidenceCheck(item, False, f"evidence of kind {kind!r} is not one this checks")

    def _submission_message(
        self, subject: VerificationSubject, item: dict[str, Any],
        authorized_message_ids: frozenset[int],
    ) -> EvidenceCheck:
        message_id = item.get("message_id")
        conversation_id = item.get("conversation_id")
        sequence = item.get("sequence")
        source = item.get("subject_identity")
        if (type(message_id) is not int or message_id not in authorized_message_ids
                or type(conversation_id) is not int or type(sequence) is not int
                or not isinstance(source, Mapping)):
            return EvidenceCheck(item, False, "the submission did not authorize this message identity")
        conversations = self._control.ai_conversations(conversation_id=conversation_id)
        matches = [row for row in conversations
                   if row.get("conversation_id") == conversation_id
                   and row.get("installation_id") == subject.installation_id
                   and row.get("application_id") == subject.application_id
                   and row.get("subject_identity") == source]
        if len(matches) != 1:
            return EvidenceCheck(item, False, "the conversation does not match the declared source")
        messages = self._control.ai_conversation_messages(conversation_id)
        if not any(row.get("sequence") == sequence and row.get("message_id") == message_id
                   for row in messages):
            return EvidenceCheck(item, False, "the message does not match the declared source")
        return EvidenceCheck(item, True, "the authorized message resolves to its original source",
                             message_id)

    def _conversation(self, subject: VerificationSubject, conversation_id: int,
                      conversations: dict[int, dict[int, int] | None]) -> dict[int, int] | None:
        """The conversation's messages by sequence -- only if it is this subject's."""
        if conversation_id not in conversations:
            rows = self._control.ai_conversations(conversation_id=conversation_id)
            identities = equivalent_identities(subject.subject_identity, self._connection)
            ours = [row for row in rows
                    if int(row.get("installation_id") or 0) == subject.installation_id
                    and int(row.get("application_id") or 0) == subject.application_id
                    and dict(row.get("subject_identity") or {}) in identities]
            conversations[conversation_id] = (
                {int(one["sequence"]): int(one["message_id"])
                 for one in self._control.ai_conversation_messages(conversation_id)}
                if ours else None
            )
        return conversations[conversation_id]

    # -- claims ----------------------------------------------------------------------

    def _claim(self, subject: VerificationSubject, claim: dict[str, Any],
               indexed: dict[tuple[str, str], _Indexed]) -> ClaimCheck:
        kind = str(claim.get("kind") or "")
        if kind not in (_PRESENT, _ABSENT):
            return ClaimCheck(claim, UNDECIDED, f"a claim of kind {kind!r} is not one this checks")
        target, member = _parts(str(claim.get("identity") or ""), True)
        if target != subject.target:
            return ClaimCheck(claim, UNDECIDED, "the claim is not about this object")
        held = self._indexed(subject, str(claim.get("source") or ""), target, indexed)
        if not held.resolves:
            return ClaimCheck(claim, UNDECIDED, "the object does not resolve to exactly one "
                                                "indexed object in that source")
        present = member in held.members
        if (kind == _PRESENT) == present:
            return ClaimCheck({**claim, "source": held.source_key}, VERIFIED,
                              "the indexed object has the column" if present
                              else "the indexed object has no such column")
        return ClaimCheck(claim, CONTRADICTED,
                          "the indexed object has the column" if present
                          else "the indexed object has no such column")

    # -- the index -------------------------------------------------------------------

    def _indexed(self, subject: VerificationSubject, source: str, target: str,
                 indexed: dict[tuple[str, str], _Indexed]) -> _Indexed:
        """The object as the index holds it; read once per verification."""
        key = (source, target)
        if key not in indexed:
            schema, _, name = target.rpartition(".")
            rows = self._control.experience_indexed_object(schema, name)
            objects = {int(row["code_db_object_id"]): str(row.get("source_key") or "")
                       for row in rows}
            only = next(iter(objects), None)
            # The claim names the subject's connection; the index holds the object under
            # the source of the database that connection is configured to reach (#3146).
            reached = (configured_database(self._connection)
                       if self._connection is not None else "")
            indexed[key] = _Indexed(
                objects=len(objects),
                in_source=(len(objects) == 1 and bool(reached) and reached == objects[only]
                           and source == subject.connection),
                members=frozenset(str(row["member_name"]) for row in rows
                                  if row.get("member_name") is not None
                                  and int(row["code_db_object_id"]) == only),
                source_key=objects[only] if only is not None else "",
            )
        return indexed[key]


def equivalent_identities(subject_identity: Mapping[str, Any],
                          connection: Any) -> tuple[dict[str, Any], ...]:
    """The forms one subject's identity is written in: itself, then its equivalent.

    An empty catalog and the explicit database the subject's configured Connection reaches
    are one subject, in both directions (#3146). Every other part is exact: the connection
    is never substituted, a different catalog is another subject, and an identity that
    carries no catalog (not a database object) has only itself.

    Raises:
        ConfigError: When the identity carries a catalog but the connection names no
            database.
    """
    identity = dict(subject_identity)
    if connection is None or "catalog" not in identity:
        return (identity,)
    database = configured_database(connection)
    catalog = str(identity["catalog"] or "")
    if catalog == "":
        return (identity, {**identity, "catalog": database})
    if catalog == database:
        return (identity, {**identity, "catalog": ""})
    return (identity,)


def configured_database(connection: Any) -> str:
    """The database a configured Connection is configured to reach.

    Raises:
        ConfigError: When the connection names no database: what its index source is
            cannot be resolved, so nothing is verified against it.
    """
    config = getattr(connection, "config", None)
    database = (config.get("database") if isinstance(config, Mapping)
                else getattr(config, "database", None))
    if not database:
        raise ConfigError("The subject's connection names no database, so the index "
                          "source its evidence is in cannot be resolved.")
    return str(database)


def _parts(identity: str, has_member: bool) -> tuple[str, str | None]:
    """``schema.object`` and, for a member, its column name."""
    if not has_member:
        return identity, None
    target, _, member = identity.rpartition(".")
    return target, member
