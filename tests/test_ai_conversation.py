"""AIConversation (backlog 1338, #1847): one AI conversation, kept whole and owned.

The Control is a stand-in holding conversations, messages and segments in memory, each
message carrying its run's status as f_ai_conversation_message_get reads it from
control.run_manifest. These tests prove that a new session's conversation is new and a
saved one resumes only by explicit selection under its owner (C4, C5); that an exchange is
recorded against its run without copying anything of the run or inventing an answer,
once; that the whole history is kept and offered within the configured limit; and that
the context a request carries is prepared within its budget (C6), that originals are
retrieved whole (C7), and that stable segments and their condensations are kept and
allocated as K5 states (C8).
"""

from __future__ import annotations

from typing import Any

import pytest

from rey_lib.ai.conversation import (
    AIConversation,
    _exchanges,
    supported_conversation_roles,
    supported_conversation_statuses,
)
from rey_lib.ai.ai import AI
from rey_lib.ai.errors import AIRequestError
from rey_lib.ai.task import AITask
from rey_lib.errors.error_utils import AppError

_SUBJECT = {"kind": "workflow", "workflow_id": 8}


class _Control:
    """Conversations, messages, run statuses and task limits, in memory."""

    def __init__(self, run_statuses: dict[int, str] | None = None,
                 limits: dict[str, Any] | None = None) -> None:
        self.conversations: list[dict[str, Any]] = []
        self.messages: list[dict[str, Any]] = []
        self.run_statuses = dict(run_statuses or {})
        self.limits = dict(limits or {})
        self.statuses: list[tuple[int, str]] = []
        self.segments: list[dict[str, Any]] = []
        self.visible_conversations: set[int] = set()

    def ai_configuration(self, installation: str) -> list[dict[str, Any]]:
        return [{"task_key": key, "conversation_message_limit": limit}
                for key, limit in self.limits.items()]

    def ai_conversations(self, **wanted: Any) -> list[dict[str, Any]]:
        return [dict(one) for one in reversed(self.conversations)
                if all(value is None or one[name] == value for name, value in wanted.items())]

    def ai_conversation_messages(self, conversation_id: int, *,
                                 require_tree_visibility: bool = False) -> list[dict[str, Any]]:
        if require_tree_visibility and conversation_id not in self.visible_conversations:
            raise AIRequestError("The conversation is not visible in Saved Conversations.")
        return [{**one, "run_status": self.run_statuses.get(one["run_id"])}
                for one in self.messages if one["conversation_id"] == conversation_id]

    def create_ai_conversation(self, installation_id: int, application_id: int,
                               subject_identity: dict[str, Any],
                               owner_user_id: Any = None) -> int:
        conversation_id = len(self.conversations) + 1
        self.conversations.append({
            "conversation_id": conversation_id, "installation_id": installation_id,
            "application_id": application_id, "subject_identity": dict(subject_identity),
            "status": "active", "owner_user_id": owner_user_id,
        })
        return conversation_id

    def add_ai_conversation_segments(self, conversation_id: int,
                                     segments: list[dict[str, Any]]) -> int:
        """As ai.p_ai_conversation_segment_ins: an identical range adds nothing; one that
        overlaps a stored range is refused -- established boundaries never change."""
        stored = [one for one in self.segments if one["conversation_id"] == conversation_id]
        for given in segments:
            span = (int(given["first_sequence"]), int(given["last_sequence"]))
            for one in stored:
                held = (one["first_sequence"], one["last_sequence"])
                if held != span and held[0] <= span[1] and span[0] <= held[1]:
                    raise AppError("a segment overlaps an established one")
        added = 0
        for given in segments:
            span = (int(given["first_sequence"]), int(given["last_sequence"]))
            if not any((one["first_sequence"], one["last_sequence"]) == span for one in stored):
                self.segments.append({"segment_id": len(self.segments) + 1,
                                      "conversation_id": conversation_id,
                                      "first_sequence": span[0], "last_sequence": span[1],
                                      "content": None, "produced_run_id": None,
                                      "produced_execution_id": None})
                added += 1
        return added

    def ai_conversation_segments(self, conversation_id: int) -> list[dict[str, Any]]:
        return sorted((dict(one) for one in self.segments
                       if one["conversation_id"] == conversation_id),
                      key=lambda one: one["first_sequence"])

    def set_ai_conversation_condensation(self, segment_id: int, content: str, run_id: int,
                                         execution_id: str) -> bool:
        """As ai.p_ai_conversation_condensation_set: stored whole, once, never overwritten."""
        (segment,) = [one for one in self.segments if one["segment_id"] == segment_id]
        if segment["content"] is not None:
            return False
        segment.update(content=content, produced_run_id=run_id,
                       produced_execution_id=execution_id)
        return True

    def append_ai_conversation_message(self, conversation_id: int, *, run_id: Any,
                                       role: str, content: str, profile_key: Any = None,
                                       task_key: Any = None, engine_key: Any = None,
                                       model_identifier: Any = None, author_user_id: Any = None,
                                       require_tree_visibility: bool = False) -> int:
        if require_tree_visibility and conversation_id not in self.visible_conversations:
            raise AIRequestError("The conversation is not visible in Saved Conversations.")
        sequence = 1 + sum(one["conversation_id"] == conversation_id for one in self.messages)
        self.messages.append({"message_id": len(self.messages) + 1,
                              "conversation_id": conversation_id, "run_id": run_id,
                              "sequence": sequence, "role": role, "content": content,
                              "profile_key": profile_key, "task_key": task_key,
                              "engine_key": engine_key,
                              "model_identifier": model_identifier,
                              "author_user_id": author_user_id})
        return len(self.messages)

    def update_ai_conversation_status(self, conversation_id: int, status: str) -> None:
        if status == "active" and conversation_id not in self.visible_conversations:
            raise AIRequestError("The conversation is not visible in Saved Conversations.")
        conversation = next(row for row in self.conversations
                            if row["conversation_id"] == conversation_id)
        conversation["status"] = status
        self.statuses.append((conversation_id, status))


_OWNER = 42


def _restored(control: _Control) -> AIConversation:
    """A new session's conversation (#2045): new, empty and unsaved, under its owner."""
    return AIConversation(control, 1, 7, _SUBJECT, owner_user_id=_OWNER)


class TestANewSessionAndSelection:
    """C4/C5 (#2045, #2061): a new session is a new conversation; an earlier one resumes
    only when its owner selects it."""

    def test_a_new_session_never_resumes_an_existing_conversation_of_its_subject(self) -> None:
        control = _Control()
        existing = control.create_ai_conversation(1, 7, _SUBJECT, owner_user_id=_OWNER)
        control.append_ai_conversation_message(existing, run_id=1, role="user", content="hi")

        conversation = _restored(control)

        assert (conversation.conversation_id, conversation.messages()) == (None, [])
        conversation.record_exchange(prompt="new", run_id=2, answer=None)
        assert conversation.conversation_id != existing
        assert len(control.conversations) == 2

    def test_the_owner_selects_one_conversation_and_it_resumes_whole(self) -> None:
        control = _Control()
        chosen = control.create_ai_conversation(1, 7, _SUBJECT, owner_user_id=_OWNER)
        control.append_ai_conversation_message(chosen, run_id=1, role="user", content="hi")
        control.append_ai_conversation_message(chosen, run_id=1, role="assistant",
                                               content="hello")

        conversation = AIConversation.selected(control, chosen, 1, _OWNER)

        assert (conversation.conversation_id, conversation.owner_user_id) == (chosen, _OWNER)
        assert [one["content"] for one in conversation.messages()] == ["hi", "hello"]

    @pytest.mark.parametrize("owner, installation, status, user", [
        (7, 1, "active", _OWNER),       # another user's
        (None, 1, "active", _OWNER),    # unowned, never assumed
        (_OWNER, 2, "active", _OWNER),  # another installation's
        (_OWNER, 1, "archived", _OWNER),
        (_OWNER, 1, "active", None),    # a session with no established user
    ], ids=["another_user", "unowned", "another_installation", "archived", "no_user"])
    def test_anything_else_is_refused(self, owner: Any, installation: int, status: str,
                                      user: Any) -> None:
        control = _Control()
        chosen = control.create_ai_conversation(installation, 7, _SUBJECT, owner_user_id=owner)
        control.conversations[-1]["status"] = status

        with pytest.raises(AIRequestError):
            AIConversation.selected(control, chosen, 1, user)

    @pytest.mark.parametrize("owner", [_OWNER, None], ids=["owned_by_another", "unowned"])
    def test_a_visible_archived_conversation_reopens_with_its_history_and_owner(
        self, owner: int | None,
    ) -> None:
        control = _Control()
        conversation_id = control.create_ai_conversation(1, 7, _SUBJECT, owner_user_id=owner)
        control.append_ai_conversation_message(conversation_id, run_id=1, role="user",
                                               content="Original question")
        control.update_ai_conversation_status(conversation_id, "archived")
        original = control.ai_conversation_messages(conversation_id)
        control.visible_conversations.add(conversation_id)

        reopened = AIConversation.selected(control, conversation_id, 1, 7, allow_visible=True)

        assert reopened.conversation_id == conversation_id
        assert reopened.owner_user_id == control.conversations[0]["owner_user_id"] == owner
        assert control.conversations[0]["status"] == "active"
        assert reopened.messages() == original

        reopened.record_exchange(prompt="Follow-up", run_id=2, answer=None)
        assert reopened.messages()[:-1] == original
        assert reopened.messages()[-1]["author_user_id"] == 7

    def test_an_invisible_archived_conversation_stays_archived(self) -> None:
        control = _Control()
        conversation_id = control.create_ai_conversation(1, 7, _SUBJECT, owner_user_id=_OWNER)
        control.update_ai_conversation_status(conversation_id, "archived")

        with pytest.raises(AIRequestError, match="not visible"):
            AIConversation.selected(control, conversation_id, 1, 7, allow_visible=True)

        assert control.conversations[0]["status"] == "archived"
        assert control.statuses == [(conversation_id, "archived")]


class TestRecording:
    def test_visible_contributors_keep_the_original_owner_and_record_their_own_ids(self) -> None:
        control = _Control()
        conversation_id = control.create_ai_conversation(1, 7, _SUBJECT, owner_user_id=_OWNER)
        owner = AIConversation.selected(control, conversation_id, 1, _OWNER)
        owner.record_exchange(prompt="Original question", run_id=1, answer="Original answer")
        with pytest.raises(AIRequestError, match="not visible"):
            AIConversation.selected(control, conversation_id, 1, 7, allow_visible=True)

        control.visible_conversations.add(conversation_id)
        shared = AIConversation.selected(control, conversation_id, 1, 7, allow_visible=True)
        shared.record_exchange(prompt="Follow-up", run_id=2, answer="Follow-up answer")

        assert shared.owner_user_id == control.conversations[0]["owner_user_id"] == _OWNER
        assert [one["author_user_id"] for one in shared.messages()] == [_OWNER, None, 7, None]
        assert [one["is_own"] for one in shared.projection()["messages"] if one["role"] == "user"] == [
            False, True]
        with pytest.raises(AIRequestError, match="Only the owner"):
            shared.archive()
        assert not control.statuses
        control.visible_conversations.clear()
        with pytest.raises(AIRequestError, match="not visible"):
            shared.refresh()
        with pytest.raises(AIRequestError, match="not visible"):
            shared.record_exchange(prompt="Refused", run_id=3, answer=None)
        assert len(control.messages) == 4

    def test_the_first_exchange_begins_the_conversation_with_its_prompt_and_answer(self) -> None:
        control = _Control()
        conversation = _restored(control)

        assert conversation.record_exchange(prompt="Build it", run_id=11, answer="Proposal")

        (saved,) = control.conversations
        assert (saved["installation_id"], saved["application_id"],
                saved["subject_identity"], saved["owner_user_id"]) == (1, 7, _SUBJECT, _OWNER)
        assert [(one["role"], one["content"], one["run_id"]) for one in control.messages] == [
            ("user", "Build it", 11), ("assistant", "Proposal", 11)]

    def test_the_answer_names_the_engine_and_task_that_gave_it_and_the_prompt_neither(
            self) -> None:
        # #1725: every recorded response names its actual engine and task.
        control = _Control()
        conversation = _restored(control)

        conversation.record_exchange(prompt="Build it", run_id=11, answer="Proposal",
                                     profile_key="claude_subscription", task_key="rey_assistant")

        assert [(one["role"], one["profile_key"], one["task_key"])
                for one in control.messages] == [
            ("user", None, None), ("assistant", "claude_subscription", "rey_assistant")]
        assert [(one["role"], one["task_key"]) for one in conversation.messages()] == [
            ("user", None), ("assistant", "rey_assistant")]

    def test_the_answer_names_the_engine_and_model_that_gave_it_when_known_and_the_prompt_neither(
            self) -> None:
        # #2439: the engine and model are the answer's, given when known.
        control = _Control()
        conversation = _restored(control)

        conversation.record_exchange(prompt="Build it", run_id=11, answer="Proposal",
                                     engine_key="claude_code", model_identifier="claude-opus-5-5")
        conversation.record_exchange(prompt="Again", run_id=12, answer="Second")

        assert [(one["role"], one["run_id"], one["engine_key"], one["model_identifier"])
                for one in control.messages] == [
            ("user", 11, None, None), ("assistant", 11, "claude_code", "claude-opus-5-5"),
            ("user", 12, None, None), ("assistant", 12, None, None)]

    def test_a_failed_exchange_keeps_its_prompt_and_run_and_no_answer(self) -> None:
        control = _Control(run_statuses={12: "FAILED"})
        conversation = _restored(control)

        conversation.record_exchange(prompt="Try", run_id=12, answer=None)

        assert [(one["role"], one["run_id"]) for one in control.messages] == [("user", 12)]

    def test_a_run_is_recorded_once(self) -> None:
        control = _Control()
        conversation = _restored(control)

        assert conversation.record_exchange(prompt="a", run_id=11, answer="b")
        assert not conversation.record_exchange(prompt="a", run_id=11, answer="b")
        assert len(control.messages) == 2

    def test_an_exchange_without_a_run_is_refused(self) -> None:
        with pytest.raises(AIRequestError):
            _restored(_Control()).record_exchange(prompt="a", run_id=None, answer=None)

    def test_archiving_a_saved_conversation_sets_its_status(self) -> None:
        control = _Control()
        conversation = _restored(control)
        conversation.record_exchange(prompt="a", run_id=11, answer="b")

        conversation.archive()

        assert control.statuses == [(1, "archived")]


class TestTheContextOffered:
    def test_with_no_limit_the_whole_history_is_offered(self) -> None:
        control = _Control()
        conversation = _restored(control)
        conversation.record_exchange(prompt="one", run_id=1, answer="first")
        conversation.record_exchange(prompt="two", run_id=2, answer="second")

        offered = conversation.context("local", "build_workflow")

        assert (offered["message_count"], offered["message_limit"], offered["omitted"]) == (
            4, None, 0)
        assert [one["content"] for one in offered["messages"]] == [
            "one", "first", "two", "second"]

    def test_a_limit_offers_the_most_recent_and_states_what_was_left_out(self) -> None:
        control = _Control(limits={"build_workflow": 3})
        conversation = _restored(control)
        conversation.record_exchange(prompt="one", run_id=1, answer="first")
        conversation.record_exchange(prompt="two", run_id=2, answer="second")

        offered = conversation.context("local", "build_workflow")

        assert (offered["message_count"], offered["message_limit"], offered["omitted"]) == (
            4, 3, 1)
        assert [one["content"] for one in offered["messages"]] == ["first", "two", "second"]
        assert len(control.messages) == 4

    def test_a_user_message_says_whether_its_run_answered_failed_or_has_not_ended(self) -> None:
        control = _Control(run_statuses={1: "SUCCEEDED", 2: "FAILED", 3: "ABORTED", 4: "RUNNING"})
        conversation = _restored(control)
        conversation.record_exchange(prompt="answered", run_id=1, answer="yes")
        conversation.record_exchange(prompt="failed", run_id=2, answer=None)
        conversation.record_exchange(prompt="aborted", run_id=3, answer=None)
        conversation.record_exchange(prompt="unended", run_id=4, answer=None)

        outcomes = {one["content"]: one.get("outcome")
                    for one in conversation.context("local", "build_workflow")["messages"]}

        assert outcomes == {"answered": "answered", "yes": None, "failed": "failed",
                            "aborted": "failed", "unended": "unanswered"}


def test_the_roles_and_statuses_are_the_tables_own() -> None:
    assert supported_conversation_roles() == ["user", "assistant"]
    assert supported_conversation_statuses() == ["active", "archived"]


class TestOneConversationAcrossSubjectsTasksAndEngines:
    """C4 (#2045): a conversation is independent of subjects, tasks and engines -- its
    application and subject are only where it began."""

    def test_later_tasks_and_engines_append_to_the_one_conversation(self) -> None:
        control = _Control()
        conversation = _restored(control)

        conversation.record_exchange(prompt="A", run_id=1, answer="a",
                                     profile_key="claude_subscription", task_key="explain")
        conversation.record_exchange(prompt="B", run_id=2, answer="b",
                                     profile_key="qwen3-coder-next:latest",
                                     task_key="generate_sql")

        (saved,) = control.conversations
        assert (saved["application_id"], saved["subject_identity"]) == (7, _SUBJECT)
        assert [(one["content"], one["task_key"], one["profile_key"])
                for one in control.messages] == [
            ("A", None, None), ("a", "explain", "claude_subscription"),
            ("B", None, None), ("b", "generate_sql", "qwen3-coder-next:latest")]


def test_conversation_projection_keeps_whole_history_and_pending_without_writing() -> None:
    control = _Control({1: "SUCCEEDED", 2: "RUNNING"})
    conversation = _restored(control)
    conversation.record_exchange(prompt="first", run_id=1, answer="answer")
    before = list(control.messages)
    shown = conversation.projection({"prompt": "second", "run_id": 2})
    assert [one["content"] for one in shown["messages"]] == ["first", "answer", "second"]
    assert shown["messages"][-1]["pending"] is True
    assert shown["messages"][1]["media_type"] == "text/plain"
    assert control.messages == before
    # A finished exchange replaces its pending presentation, never duplicates it.
    conversation.record_exchange(prompt="second", run_id=2, answer="done")
    assert len(conversation.projection({"prompt": "second", "run_id": 2})["messages"]) == 4


@pytest.mark.parametrize("media_type,text,language", [
    ("text/x-sql", "SELECT 1", "sql"),
    ("text/x-python", "print('hi')", "python"),
    ("application/yaml", "key: value", "yaml"),
    ("application/xml", "<item/>", "xml"),
    ("text/html", "<p>hello</p>", "html"),
    ("text/plain", "hello", "text"),
])
def test_supplied_artifact_type_is_projected_from_the_shared_contract(media_type, text, language) -> None:
    control = _Control({1: "SUCCEEDED"})
    conversation = _restored(control)
    conversation.record_exchange(prompt="question", run_id=1, answer=text)
    conversation.present_answer(1, {"text": text, "media_type": media_type,
                                    "tool_results": [{"value": "private tool data"}]})
    artifact = conversation.projection()["messages"][-1]["artifact"]
    assert artifact["content"]["language"] == language
    assert artifact["content"]["text"] == text
    assert "tool_results" not in artifact
    assert control.messages[-1]["content"] == text


def test_conversation_renders_markdown_with_the_existing_safe_formatter_and_formats_json() -> None:
    conversation = _restored(_Control({1: "SUCCEEDED", 2: "SUCCEEDED"}))
    conversation.record_exchange(prompt="format", run_id=1, answer="# Hello\n<script>alert(1)</script>")
    conversation.present_answer(1, {"text": "# Hello\n<script>alert(1)</script>", "media_type": "text/markdown"})
    content = conversation.projection()["messages"][-1]["artifact"]["content"]
    assert "<h1>Hello</h1>" in content["html"]
    assert "<script>" not in content["html"]
    assert content["html_trusted"] is True
    conversation.record_exchange(prompt="json", run_id=2, answer='{"a":1}')
    conversation.present_answer(2, {"text": '{"a":1}', "media_type": "application/json",
                                     "value": {"artifact_type": "json", "content": '{"a":1}'}})
    assert conversation.projection()["messages"][-1]["artifact"]["content"]["text"] == '{\n  "a": 1\n}'


def test_reopening_renders_explicit_markdown_and_keeps_original_messages() -> None:
    control = _Control()
    conversation = _restored(control)
    markdown = ('## Title\n\n- "first"\n\n| Name |\n| --- |\n| Value |\n\n'
                '```sql\nSELECT 1\n```\n\n<script>unsafe()</script>')
    saved = (r'{"artifact_type":"markdown","content":"## Title\n\n- "first"\n\n'
             r'| Name |\n| --- |\n| Value |\n\n```sql\nSELECT 1\n```\n\n'
             r'<script>unsafe()</script>","notes":[]}')
    conversation.record_exchange(prompt=saved, run_id=1, answer=saved)
    conversation.present_answer(1, {"text": markdown, "media_type": "text/markdown"})
    live = conversation.projection()["messages"][-1]["artifact"]["content"]
    plain = "## Plain text stays plain"
    conversation.record_exchange(prompt="again", run_id=2, answer=plain)
    before = conversation.messages()

    reopened = AIConversation.selected(control, conversation.conversation_id, 1, _OWNER)
    prompt, reply, _, plain_reply = reopened.projection()["messages"]

    assert reply["artifact"]["content"] == live
    html = reply["artifact"]["content"]["html"]
    assert all(tag in html for tag in ("<h2>", "<li>", "<table>", "<pre>"))
    assert "<script>" not in html
    assert prompt["content"] == reply["content"] == saved
    assert plain_reply["content"] == plain
    assert prompt["media_type"] == plain_reply["media_type"] == "text/plain"
    assert "artifact" not in prompt and "artifact" not in plain_reply
    assert reopened.messages() == before


@pytest.mark.parametrize("status, expected", [
    ("FAILED", "failed"), ("AbOrTeD", "failed"), ("running", "unanswered"),
    ("SUCCEEDED", "unanswered"), ("unavailable", "unanswered"),
    ("other", "unanswered"), (None, "unanswered"), ("", "unanswered"),
])
def test_projection_and_context_share_the_conversations_exchange_outcome(status, expected):
    control = _Control(run_statuses={1: status})
    conversation = _restored(control)
    conversation.record_exchange(prompt="one", run_id=1, answer=None)
    before = conversation.messages()
    assert conversation.projection()["messages"][0]["outcome"] == expected
    assert conversation.context("local", "task")["messages"][0]["outcome"] == expected
    assert conversation.messages() == before


def test_answer_outside_context_window_still_wins_over_failed_status():
    control = _Control(limits={"task": 1})
    conversation = AIConversation(control, 1, 7, _SUBJECT, messages=[
        {"sequence": 1, "role": "assistant", "run_id": 1, "content": "answer"},
        {"sequence": 2, "role": "user", "run_id": 1, "run_status": "FAILED", "content": "prompt"},
    ])
    offered = conversation.context("local", "task")
    assert offered["omitted"] == 1
    assert offered["messages"] == [{"sequence": 2, "role": "user", "run_id": 1,
                                    "content": "prompt", "outcome": "answered"}]
    assert conversation.projection()["messages"][1]["outcome"] == "answered"


# -- C6 to C8 (#1847): preparation, retrieval and condensation -------------------------

_RETRIEVE = "retrieve_conversation_history"
#: The profile factor the measure divides by (an engine profile's characters_per_token).
_MEASURING = AITask(task_key="explain", model_identifier="ollama:qwen3-coder-next:latest",
                    characters_per_token=4.0)


def _measure(candidate: Any) -> Any:
    """A candidate context as AI measures it for prepare (#2075): the one rendering,
    with its separator, through the one estimate."""
    return AI._estimate(_MEASURING,  # noqa: SLF001 -- the measure AI gives prepare
                        len(AI._history_part(candidate)) + len("\n\n"))["tokens"]


def _segment_measure(messages: list[dict[str, Any]]) -> Any:
    """A segment's originals as AI measures them for establish_segments (#2090)."""
    return AI._estimate(_MEASURING,  # noqa: SLF001
                        len(AI._history_part({"messages": messages})))["tokens"]


def _saved(control: _Control, exchanges: int, size: int = 400) -> AIConversation:
    """A saved conversation of ``exchanges`` answered exchanges, selected by its owner."""
    chosen = control.create_ai_conversation(1, 7, _SUBJECT, owner_user_id=_OWNER)
    for run in range(1, exchanges + 1):
        control.run_statuses[run] = "SUCCEEDED"
        control.append_ai_conversation_message(chosen, run_id=run, role="user",
                                               content=f"question {run} " + "q" * size)
        control.append_ai_conversation_message(chosen, run_id=run, role="assistant",
                                               content=f"answer {run} " + "a" * size)
    return AIConversation.selected(control, chosen, 1, _OWNER)


def _sequences(offered: dict[str, Any]) -> list[int]:
    return [one["sequence"] for one in offered["messages"]]


class TestPreparation:
    """C6 (#2075, #2076, #2079): the context a request carries, chosen within its budget."""

    def test_without_a_budget_or_a_measure_nothing_is_prepared(self) -> None:
        conversation = _saved(_Control(), 2)

        with pytest.raises(AIRequestError):
            conversation.prepare("local", "explain", None, _measure)
        with pytest.raises(AIRequestError):
            conversation.prepare("local", "explain", 10000, None)

    def test_a_history_that_fits_is_offered_whole(self) -> None:
        conversation = _saved(_Control(), 3)

        offered = conversation.prepare("local", "explain", 100000, _measure, _RETRIEVE)

        assert _sequences(offered) == [1, 2, 3, 4, 5, 6]
        assert (offered["omissions"], offered["omitted"]) == ([], 0)

    def test_the_newest_whole_exchanges_fit_the_budget_and_the_rest_is_referenced(
            self) -> None:
        conversation = _saved(_Control(), 10)
        budget = 1000

        offered = conversation.prepare("local", "explain", budget, _measure, _RETRIEVE)

        chosen = _sequences(offered)
        # Whole exchanges, the newest, in order -- never one split.
        assert chosen and chosen[-1] == 20 and chosen[0] % 2 == 1
        assert chosen == list(range(chosen[0], 21))
        # Measured whole, references included, within the budget; one more does not fit.
        assert _measure(offered) <= budget
        assert len(conversation.prepare("local", "explain", _measure(offered) - 1,
                                        _measure, _RETRIEVE)["messages"]) < len(chosen)
        # Everything left out is one range, with its reason and the tool that retrieves it.
        assert offered["omissions"] == [{
            "first_sequence": 1, "last_sequence": chosen[0] - 1,
            "messages": chosen[0] - 1, "exchanges": (chosen[0] - 1) // 2,
            "reason": "budget", "retrieve_with": _RETRIEVE}]

    def test_the_tasks_message_limit_holds_whole_exchanges_and_is_stated(self) -> None:
        conversation = _saved(_Control(limits={"explain": 5}), 4)

        offered = conversation.prepare("local", "explain", 100000, _measure)

        # Five messages hold two whole exchanges, never two and a half.
        assert _sequences(offered) == [5, 6, 7, 8]
        assert offered["omissions"] == [{"first_sequence": 1, "last_sequence": 4,
                                         "messages": 4, "exchanges": 2,
                                         "reason": "message_limit"}]

    def test_when_not_even_the_references_fit_nothing_is_sent_truncated(self) -> None:
        conversation = _saved(_Control(), 4)

        with pytest.raises(AIRequestError):
            conversation.prepare("local", "explain", 5, _measure)


class TestRetrieval:
    """C7 (#2082): the original messages, whole, read from the authoritative history."""

    def test_a_range_is_read_whole_in_pages(self) -> None:
        conversation = _saved(_Control(), 5, size=3000)

        first = conversation.retrieve(3, 8, limit=4)
        rest = conversation.retrieve(first["next_sequence"], 8, limit=4)

        assert [one["sequence"] for one in first["messages"]] == [3, 4, 5, 6]
        assert first["next_sequence"] == 7
        assert [one["sequence"] for one in rest["messages"]] == [7, 8]
        assert rest["next_sequence"] is None
        # Never shortened, and only the original's own fields.
        assert len(first["messages"][0]["content"]) == len("question 2 ") + 3000
        assert set(first["messages"][0]) == {"sequence", "role", "content", "run_id"}

    def test_what_another_session_recorded_since_is_read(self) -> None:
        control = _Control()
        conversation = _saved(control, 1)
        control.append_ai_conversation_message(conversation.conversation_id, run_id=9,
                                               role="user", content="from elsewhere")

        assert [one["content"] for one in conversation.retrieve(3)["messages"]] == [
            "from elsewhere"]

    def test_search_finds_whole_messages_regardless_of_case_from_a_sequence(self) -> None:
        conversation = _saved(_Control(), 4)

        found = conversation.search("ANSWER 3")
        later = conversation.search("answer", first_sequence=5, limit=1)

        assert [one["sequence"] for one in found["messages"]] == [6]
        assert ([one["sequence"] for one in later["messages"]], later["next_sequence"]) == (
            [6], 8)


class TestStableSegments:
    """C8.5 (#2090): segments of whole exchanges, stored once and never recomputed."""

    def test_complete_segments_are_stored_from_the_first_exchange_never_splitting_one(
            self) -> None:
        control = _Control()
        conversation = _saved(control, 10)

        established = conversation.establish_segments(700, _segment_measure)

        stored = control.ai_conversation_segments(conversation.conversation_id)
        assert established and [(one["first_sequence"], one["last_sequence"])
                                for one in stored] == [
            (one["first_sequence"], one["last_sequence"]) for one in established]
        # Contiguous from the first message, each ending on a whole exchange, each within
        # the size as the one measure counts its originals.
        assert stored[0]["first_sequence"] == 1
        for earlier, later in zip(stored, stored[1:]):
            assert later["first_sequence"] == earlier["last_sequence"] + 1
        for one in stored:
            assert one["last_sequence"] % 2 == 0
            originals = conversation.retrieve(one["first_sequence"],
                                              one["last_sequence"])["messages"]
            assert _segment_measure(originals) <= 700
        # The newest, not yet complete segment is not established.
        assert stored[-1]["last_sequence"] < 20

    def test_boundaries_are_never_recomputed_whatever_the_size_later(self) -> None:
        control = _Control()
        conversation = _saved(control, 10)
        conversation.establish_segments(700, _segment_measure)
        before = control.ai_conversation_segments(conversation.conversation_id)

        assert conversation.establish_segments(700, _segment_measure) == []
        conversation.establish_segments(300, _segment_measure)

        after = control.ai_conversation_segments(conversation.conversation_id)
        assert after[:len(before)] == before
        assert all(one["first_sequence"] > before[-1]["last_sequence"]
                   for one in after[len(before):])

    def test_a_boundary_another_session_established_first_is_followed(self) -> None:
        control = _Control()
        conversation = _saved(control, 10)
        # Another session stored a different first segment before this one could.
        control.add_ai_conversation_segments(conversation.conversation_id,
                                             [{"first_sequence": 1, "last_sequence": 2}])

        conversation.establish_segments(700, _segment_measure)

        stored = control.ai_conversation_segments(conversation.conversation_id)
        assert (stored[0]["first_sequence"], stored[0]["last_sequence"]) == (1, 2)
        assert stored[1]["first_sequence"] == 3

    def test_a_refusal_with_no_newer_boundary_stored_is_raised(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        control = _Control()
        conversation = _saved(control, 10)

        def refused(conversation_id: int, segments: list[dict[str, Any]]) -> int:
            raise AppError("the database is unavailable")

        monkeypatch.setattr(control, "add_ai_conversation_segments", refused)
        with pytest.raises(AppError):
            conversation.establish_segments(700, _segment_measure)

    def test_no_configured_size_is_refused(self) -> None:
        with pytest.raises(AIRequestError):
            _saved(_Control(), 2).establish_segments(None, _segment_measure)


class TestCondensedHistory:
    """C8.6/C8.7 (#2091, #2092, #2107): what the reserve wants condensed, how stored
    condensations are allocated (K5), and how one is stored."""

    @staticmethod
    def _segmented(control: _Control, exchanges: int = 12) -> AIConversation:
        conversation = _saved(control, exchanges)
        # Segments of more than one exchange each.
        conversation.establish_segments(700, _segment_measure)
        return conversation

    def test_the_reserve_wants_the_newest_omitted_segments_that_have_none(self) -> None:
        control = _Control()
        conversation = self._segmented(control)
        segments = control.ai_conversation_segments(conversation.conversation_id)

        wanted = conversation.wanted_condensations("local", "explain", 900, _measure,
                                                   _RETRIEVE, 60)

        # Newest first, each wholly before what the budget's selection keeps.
        selected = conversation.prepare("local", "explain", 900, _measure, _RETRIEVE)
        assert wanted and all(one["last_sequence"] < _sequences(selected)[0] for one in wanted)
        firsts = [one["first_sequence"] for one in wanted]
        assert firsts == sorted(firsts, reverse=True)
        assert {one["segment_id"] for one in wanted} <= {one["segment_id"] for one in segments}

    def test_nothing_is_wanted_when_the_history_fits_or_no_output_size_is_configured(
            self) -> None:
        conversation = self._segmented(_Control())

        assert conversation.wanted_condensations("local", "explain", 100000, _measure,
                                                 _RETRIEVE, 60) == []
        assert conversation.wanted_condensations("local", "explain", 900, _measure,
                                                 _RETRIEVE, None) == []

    def test_a_stored_condensation_is_not_wanted_again(self) -> None:
        control = _Control()
        conversation = self._segmented(control)
        (newest, *_) = conversation.wanted_condensations("local", "explain", 900, _measure,
                                                         _RETRIEVE, 60)
        conversation.record_condensation(newest, "condensed", 5, "execution-1")

        again = conversation.wanted_condensations("local", "explain", 900, _measure,
                                                  _RETRIEVE, 60)

        assert newest["segment_id"] not in {one["segment_id"] for one in again}

    def test_a_condensation_is_stored_once_with_the_run_and_the_execution(self) -> None:
        control = _Control()
        conversation = self._segmented(control)
        (segment, *_) = control.ai_conversation_segments(conversation.conversation_id)

        assert conversation.record_condensation(segment, "first", 5, "execution-1") is True
        assert conversation.record_condensation(segment, "second", 6, "execution-2") is False

        (stored, *_) = control.ai_conversation_segments(conversation.conversation_id)
        assert (stored["content"], stored["produced_run_id"],
                stored["produced_execution_id"]) == ("first", 5, "execution-1")
        with pytest.raises(AIRequestError):
            conversation.record_condensation({"first_sequence": 1}, "x", 5, "execution-1")

    def test_allocation_condenses_older_ranges_and_never_sends_an_exchange_twice(
            self) -> None:
        control = _Control()
        conversation = self._segmented(control)
        budget = 900
        for segment in conversation.wanted_condensations("local", "explain", budget,
                                                         _measure, _RETRIEVE, 60):
            conversation.record_condensation(segment, f"summary {segment['first_sequence']}",
                                             5, "execution-1")

        offered = conversation.prepare("local", "explain", budget, _measure, _RETRIEVE,
                                       output_tokens=60)

        chosen = _sequences(offered)
        omissions = offered["omissions"]
        condensed = [one for one in omissions if "condensation" in one]
        assert condensed, "a stored condensation is included"
        # (b) measured whole against the budget.
        assert _measure(offered) <= budget
        # (a) no exchange both condensed and original; every omitted message stated once,
        # oldest first, then the complete exchanges.
        covered = [sequence for one in omissions
                   for sequence in range(one["first_sequence"], one["last_sequence"] + 1)]
        assert covered == list(range(1, chosen[0]))
        assert all(one["last_sequence"] < chosen[0] for one in condensed)
        # Each condensation carries its range and how to retrieve its originals.
        for one in condensed:
            assert one["condensation"] == f"summary {one['first_sequence']}"
            assert one["retrieve_with"] == _RETRIEVE

    def test_without_a_stored_condensation_nothing_is_reserved(self) -> None:
        conversation = self._segmented(_Control())

        assert conversation.prepare("local", "explain", 900, _measure, _RETRIEVE,
                                    output_tokens=60) == conversation.prepare(
            "local", "explain", 900, _measure, _RETRIEVE)

    def test_an_unused_reserve_is_given_back_to_the_newest_exchanges(self) -> None:
        control = _Control()
        conversation = self._segmented(control)
        budget, output = 900, 400
        (newest, *_) = conversation.wanted_condensations("local", "explain", budget,
                                                         _measure, _RETRIEVE, output)
        # One short condensation against a large reserve per segment.
        conversation.record_condensation(newest, "short", 5, "execution-1")
        (included,) = [one for one in control.ai_conversation_segments(
            conversation.conversation_id) if one["content"]]

        offered = conversation.prepare("local", "explain", budget, _measure, _RETRIEVE,
                                       output_tokens=output)

        history = conversation.messages()
        exchanges = _exchanges(history)
        total = len(exchanges)

        def size(count: int, condensed: Any = ()) -> Any:
            return _measure(conversation._offered(  # noqa: SLF001 -- the K5 candidates
                history, exchanges, total, count, None, _RETRIEVE, condensed))

        reserve, _ = conversation._reserve(  # noqa: SLF001
            exchanges, total, budget, size, output)
        within_reserve = max(count for count in range(total + 1)
                             if size(count) <= budget - reserve)
        kept = len(offered["messages"]) // 2
        assert reserve > 0 and _measure(offered) <= budget
        # Step 5: more of the newest exchanges than the reserve left room for...
        assert kept > within_reserve
        # ...as many as fit beside the condensation, never one it already holds.
        newer = sum(1 for one in exchanges
                    if one[0]["sequence"] > included["last_sequence"])
        assert kept == newer or size(kept + 1, [included]) > budget


class _Runtime:
    """The hosting runtime, as AI reads it: its shared Control."""

    def __init__(self, control: Any) -> None:
        self.shared_control = control


class TestTheCondensationTask:
    """C8.6 (#2091, #2107): AI finds the condensation task from configuration, holds it,
    and runs it on a segment's originals through its existing execution."""

    @staticmethod
    def _rows(*sized: str) -> list[dict[str, Any]]:
        return [{"task_key": "explain", "is_enabled": True},
                *({"task_key": key, "is_enabled": True, "condensation_segment_tokens": 24000,
                   "condensation_output_tokens": 4000} for key in sized)]

    @staticmethod
    def _condenser(segment_tokens: int = 24000, output_tokens: int = 4000) -> AITask:
        return AITask(task_key="condense_conversation",
                      model_identifier="ollama:qwen3-coder-next:latest",
                      execution_mechanism="pydantic_ai",
                      condensation_segment_tokens=segment_tokens,
                      condensation_output_tokens=output_tokens, characters_per_token=4.0)

    def test_the_task_stating_condensation_sizes_is_found_and_held_per_installation(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        control = _Control()
        monkeypatch.setattr(control, "ai_configuration",
                            lambda installation: self._rows("condense_conversation"))
        ai = AI()
        hydrated: list[dict[str, Any]] = []
        rehydrated: list[str] = []

        def hydrate(given: Any, installation: str, **facts: Any) -> AITask:
            hydrated.append(facts)
            task = self._condenser()
            ai._tasks[task.id] = task  # noqa: SLF001 -- held as hydrate_task holds it
            return task

        monkeypatch.setattr(ai, "hydrate_task", hydrate)
        monkeypatch.setattr(ai, "rehydrate_task",
                            lambda given, task_id, changes: rehydrated.append(task_id)
                            or ai.task(task_id))

        first = ai._condensation_task("local", _Runtime(control))  # noqa: SLF001
        again = ai._condensation_task("local", _Runtime(control))  # noqa: SLF001

        assert hydrated == [{"task_key": "condense_conversation"}]
        assert again is first and rehydrated == [first.id]

    def test_none_is_configured_or_there_is_no_runtime_then_nothing_is_condensed(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        control = _Control()
        monkeypatch.setattr(control, "ai_configuration", lambda installation: self._rows())

        assert AI()._condensation_task("local", _Runtime(control)) is None  # noqa: SLF001
        assert AI()._condensation_task("local", None) is None  # noqa: SLF001

    def test_two_tasks_stating_condensation_sizes_are_refused_never_chosen(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        from rey_lib.ai.errors import AIConfigurationError

        control = _Control()
        monkeypatch.setattr(control, "ai_configuration",
                            lambda installation: self._rows("one", "two"))

        with pytest.raises(AIConfigurationError):
            AI()._condensation_task("local", _Runtime(control))  # noqa: SLF001

    def _condensing(self, monkeypatch: pytest.MonkeyPatch, answer: Any,
                    condenser: AITask | None = None) -> Any:
        """An AI whose held condenser is rehydrated and executed as recorded."""
        from rey_lib.ai.results import AIExecutionInfo, AIOutput, AIResult

        ai = AI()
        condenser = condenser or self._condenser()
        ai._tasks[condenser.id] = condenser  # noqa: SLF001
        changes: list[dict[str, Any]] = []
        executions: list[dict[str, Any]] = []

        def rehydrate(given: Any, task_id: str, changed: dict[str, Any]) -> AITask:
            # As rehydrate_task: the same identity, the changes applied, started afresh.
            import dataclasses

            changes.append(changed)
            held = dataclasses.replace(ai.task(task_id), input=changed["input"],
                                       origin_id=changed["origin_id"])
            held.record_run("")
            ai._tasks[task_id] = held  # noqa: SLF001
            return held

        def execute(task: AITask, operations: Any, evidence: Any, **given: Any) -> Any:
            executions.append({"run_id": task.run_id, "operations": operations,
                               "evidence": evidence, **given})
            if isinstance(answer, Exception):
                raise answer
            return AIResult(output=AIOutput(text=answer),
                            execution=AIExecutionInfo(execution_id="execution-7"))

        monkeypatch.setattr(ai, "rehydrate_task", rehydrate)
        monkeypatch.setattr(ai, "execute_recorded", execute)
        return ai, condenser, changes, executions

    def test_a_segment_is_condensed_from_its_originals_and_stored_with_both_identities(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        control = _Control()
        conversation = _saved(control, 6)
        conversation.establish_segments(700, _segment_measure)
        (segment, *_) = control.ai_conversation_segments(conversation.conversation_id)
        ai, condenser, changes, executions = self._condensing(monkeypatch, " Condensed. ")
        requesting = AITask(task_key="explain", model_identifier="claude-sonnet-4-6",
                            origin_id="origin-1")
        log = object()

        produced = ai._condense(condenser, conversation, segment, requesting,  # noqa: SLF001
                                _Runtime(control), log, "5416")

        # Given the segment's originals only, in the one rendering, with its output size.
        originals = conversation.retrieve(segment["first_sequence"],
                                          segment["last_sequence"])["messages"]
        (given,) = changes
        assert [(one.kind.value, one.value) for one in given["input"].content] == [
            ("text", AI._history_part({"messages": originals})),
            ("structured", {"condensation_output_tokens": 4000})]
        assert given["origin_id"] == "origin-1"
        # Run through the existing execution, under the served run, with no
        # conversation -- so it can never itself prepare or condense.
        (executed,) = executions
        assert (executed["run_id"], executed["evidence"]) == ("5416", log)
        assert executed["source_record_type"] == "condensation_input"
        assert "conversation" not in executed and executed["operations"] is None
        # Stored whole, with the run it served and the execution that produced it.
        (stored, *_) = control.ai_conversation_segments(conversation.conversation_id)
        assert (stored["content"], stored["produced_run_id"],
                stored["produced_execution_id"]) == ("Condensed.", 5416, "execution-7")
        assert (produced["outcome"], produced["execution_id"]) == ("stored", "execution-7")
        assert produced["duration_ms"] >= 0

    def test_a_failed_production_is_answered_with_its_reason_and_stores_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        from rey_lib.ai.errors import AIProviderError

        control = _Control()
        conversation = _saved(control, 6)
        conversation.establish_segments(700, _segment_measure)
        (segment, *_) = control.ai_conversation_segments(conversation.conversation_id)
        ai, condenser, _, _ = self._condensing(monkeypatch, AIProviderError("engine down"))
        requesting = AITask(task_key="explain", model_identifier="claude-sonnet-4-6")

        produced = ai._condense(condenser, conversation, segment, requesting,  # noqa: SLF001
                                _Runtime(control), object(), "5416")

        assert (produced["outcome"], produced["reason"]) == ("failed", "engine down")
        assert control.ai_conversation_segments(conversation.conversation_id)[0][
            "content"] is None

    def test_an_empty_answer_is_a_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        control = _Control()
        conversation = _saved(control, 6)
        conversation.establish_segments(700, _segment_measure)
        (segment, *_) = control.ai_conversation_segments(conversation.conversation_id)
        ai, condenser, _, _ = self._condensing(monkeypatch, "  ")

        produced = ai._condense(condenser, conversation, segment,  # noqa: SLF001
                                AITask(task_key="explain", model_identifier="m"),
                                _Runtime(control), object(), "5416")

        assert produced["outcome"] == "failed"
        assert control.ai_conversation_segments(conversation.conversation_id)[0][
            "content"] is None

    def test_without_a_served_run_nothing_is_produced(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        control = _Control()
        conversation = _saved(control, 6)
        conversation.establish_segments(700, _segment_measure)
        (segment, *_) = control.ai_conversation_segments(conversation.conversation_id)
        ai, condenser, _, executions = self._condensing(monkeypatch, "Condensed.")

        produced = ai._condense(condenser, conversation, segment,  # noqa: SLF001
                                AITask(task_key="explain", model_identifier="m"),
                                _Runtime(control), object(), "")

        assert produced["outcome"] == "not_produced" and executions == []

    def test_one_a_concurrent_request_stored_first_is_kept(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        control = _Control()
        conversation = _saved(control, 6)
        conversation.establish_segments(700, _segment_measure)
        (segment, *_) = control.ai_conversation_segments(conversation.conversation_id)
        control.set_ai_conversation_condensation(segment["segment_id"], "theirs", 9, "other")
        ai, condenser, _, _ = self._condensing(monkeypatch, "Condensed.")

        produced = ai._condense(condenser, conversation, segment,  # noqa: SLF001
                                AITask(task_key="explain", model_identifier="m"),
                                _Runtime(control), object(), "5416")

        assert produced["outcome"] == "kept_existing"
        (stored, *_) = control.ai_conversation_segments(conversation.conversation_id)
        assert (stored["content"], stored["produced_execution_id"]) == ("theirs", "other")

    def test_a_request_establishes_condenses_includes_and_then_reuses(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The whole path inside one conversing request (#1847 C6-C8): segments
        established, what the reserve wants produced under the served run, included in
        what the engine is given, recorded in the evidence by size and timing only -- and
        reused, never produced again, by the next request."""
        from pydantic_ai.messages import ModelResponse, TextPart
        from pydantic_ai.models.function import FunctionModel

        from rey_lib.ai.content import AIInput
        from tests.ai_answers import enveloped

        received: list[str] = []

        def answer(messages: list[Any], info: Any) -> ModelResponse:
            received.append(messages[-1].parts[-1].content)
            return ModelResponse(parts=[TextPart(enveloped("ok"))])

        monkeypatch.setattr(AI, "_model", lambda self, *given: FunctionModel(answer))
        control = _Control()
        conversation = _saved(control, 12)
        ai, condenser, _, executions = self._condensing(
            monkeypatch, "Condensed.", self._condenser(segment_tokens=700, output_tokens=60))
        # The configured condensation task (its lookup is tested above).
        monkeypatch.setattr(ai, "_condensation_task",
                            lambda installation, runtime: ai.task(condenser.id))

        def request(run_id: str) -> dict[str, Any]:
            task = AITask(task_key="explain", model_identifier="ollama:qwen3-coder-next:latest",
                          execution_mechanism="pydantic_ai", profile_key="local",
                          contract_body="Explain it.", input=AIInput.prompt("What now?"),
                          installation="local", context_window_tokens=2500,
                          output_reserve_tokens=100, characters_per_token=4.0)
            task.record_run(run_id)
            told: list[Any] = []
            ai.execute_task(task, conversation=conversation, evidence=told.append,
                            runtime=_Runtime(control), run_log=object())
            (supplied, *_) = [one.metadata["history"] for one in told
                              if one.kind.value == "engine_session"
                              and "history" in (one.metadata or {})]
            return supplied

        first = request("5416")

        # Produced under the served run, stored with both identities.
        produced = first["condensation"]["productions"]
        assert produced and {one["outcome"] for one in produced} == {"stored"}
        condensed = [one for one in control.ai_conversation_segments(
            conversation.conversation_id) if one["content"]]
        assert {(one["produced_run_id"], one["produced_execution_id"])
                for one in condensed} == {(5416, "execution-7")}
        # Given to the engine, and never over the conversation budget.
        assert "<conversation_history>" in received[-1] and "Condensed." in received[-1]
        assert first["budget"]["conversation"]["tokens"] <= first["budget"][
            "conversation_budget_tokens"]
        # Recorded by size and timing, never by content.
        omissions = first["selection"]["omissions"]
        assert any("condensation_characters" in one for one in omissions)
        assert all("condensation" not in one for one in omissions)
        assert first["condensation"]["overhead_ms"] >= 0
        assert all("duration_ms" in one for one in produced)

        before = len(executions)
        second = request("5417")

        # Reused: nothing produced again, the same condensations included.
        assert len(executions) == before and second["condensation"]["productions"] == []
        assert "Condensed." in received[-1]
