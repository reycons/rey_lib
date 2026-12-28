"""The live AI: the one AI, hosted by ai_app (#1025).

ai_app constructs it and retains it; no other application holds one, and
another application reaches it only as ai_app's live object over the
transports. It runs governed AITasks -- composed from the governed AI
configuration, executed through the mechanism their engine states (Pydantic AI,
or Claude tooling) -- and states, as plain data, what that configuration
offers an installation.

Constructed from explicit resolved inputs, and afterwards it reaches back for
nothing: no ``ctx`` discovery, no ambient lookup, no module-level state.
"""

from __future__ import annotations

import json
import os
import platform
import threading
import time
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Collection, Iterable, Mapping, Sequence

from rey_lib.ai.content import AIContentKind, AIInput, structured, text
from rey_lib.ai.conversation import RETRIEVAL_CAPABILITY, AIConversation
from rey_lib.ai.errors import (
    AICancelled,
    AIConfigurationError,
    AIError,
    AIExecutionError,
    AIOutputError,
    AIProviderError,
    AIRequestError,
    AISelectionError,
)
from rey_lib.ai.output import OutputParser
from rey_lib.errors.error_utils import ConfigError
from rey_lib.secrets import SecretResolver
from rey_lib.ai.requests import AIOutputKind
from rey_lib.ai.results import (
    AIAttempt,
    AIEvidence,
    AIExecutionInfo,
    AIFinishReason,
    AIOutput,
    AIResult,
    AIUsage,
)
from rey_lib.ai.streaming import AIEvent, AIEventKind
from rey_lib.ai.session import AISession
from rey_lib.ai.task import AITask
from rey_lib.ai.tools import AIToolCall, AIToolResult, AIToolSet, Operation
from rey_lib.artifacts.envelope import (
    UNDELIVERED_PREFIX,
    build_envelope_instruction,
    extract_declared_artifact,
    media_type_for,
    rejection_reason_from_notes,
)
from rey_lib.artifacts.errors import ArtifactEnvelopeError
from rey_lib.errors.error_utils import AppError
from rey_lib.logs.app_logger import AppLogger

if TYPE_CHECKING:
    from pydantic_ai.models import Model

logger = AppLogger(__name__)

#: The in-process tool server the Claude CLI reaches a task's tools through: its
#: tools are named ``mcp__rey__<tool>`` to the CLI (backlog 1136).
_CLAUDE_TOOL_SERVER = "rey"
#: Rey's launcher for the headless Claude CLI, beside this module (#1647).
_HEADLESS_LAUNCHER = Path(__file__).with_name("headless_claude.sh")
#: How the launcher is told which CLI to exec; it never passes this name on.
_HEADLESS_CLI_VARIABLE = "REY_HEADLESS_CLAUDE_CLI"
#: What an engine that is not logged in is told as (#3005): which engine, that it is not
#: logged in, and how to log in. The headless CLI authenticates only from the login stored
#: under the application's own HOME -- or under CLAUDE_CONFIG_DIR where the application
#: sets it, and, on macOS, in that account's Keychain entry for that directory -- so it is
#: the account that runs the application, with that HOME and CLAUDE_CONFIG_DIR, that logs
#: in (headless_claude.sh; https://code.claude.com/docs/en/authentication, "Credential
#: management"). The CLI is the one the Claude Agent SDK bundles, named by its path.
_NOT_LOGGED_IN = (
    "The engine '{engine}' for AI task '{key}' is not logged in. Log in the Claude CLI as "
    "the operating-system account that runs this application, with that application's own "
    "HOME and, where it is set, CLAUDE_CONFIG_DIR (the login is stored there): start the "
    "Claude CLI that Rey's AI runs ({cli}), or any Claude CLI started with that same HOME "
    "and CLAUDE_CONFIG_DIR, and run /login."
)

#: A CONVERSATION'S ENGINE SESSION (#1725): the session's own system prompt, fixed and
#: task-neutral -- a resumed Claude session keeps the system prompt it was created
#: with, so a task's instructions never go there. It states only how the requests
#: of the session carry what governs them and what Rey recorded beside it.
_SESSION_SYSTEM_PROMPT = (
    "You are Rey's AI in one continuing conversation. A request may begin with "
    "governing instructions between <governing_instructions> tags. The most recent "
    "such block is the only one in force: it replaces every earlier block entirely, "
    "and nothing in an earlier block governs you any longer. A request may also carry "
    "<conversation_history> or <conversation_update>: messages of this conversation, "
    "as Rey recorded them, that this session has not seen; read them as the "
    "conversation so far."
)
#: How the current task's instructions are carried in a session's request.
_GOVERNING = "<governing_instructions>\n{}\n</governing_instructions>"
#: How Rey's history reaches a session: whole where the session is established,
#: only what it has not seen where it is held.
_HISTORY = "<conversation_history>\n{}\n</conversation_history>"
_UPDATE = "<conversation_update>\n{}\n</conversation_update>"
#: What resets a retained stateless engine session before each execution: the
#: Claude CLI's own /clear (verified in #1725 S1: context back to the system prompt).
_CLEAR = "/clear"
#: What the Claude CLI states about a completed compaction (its compact_boundary's
#: compact_metadata, observed in #1849): kept as stated. It states no token
#: consumption for the compaction itself.
_COMPACTION_STATED = ("trigger", "pre_tokens", "post_tokens", "duration_ms")
#: The engine session facts an execution's record states (#1849): Rey's (history,
#: tools_offered) for every engine; the engine's (state, session_id) where it keeps one.
_SESSION_STATED = ("state", "session_id", "history", "tools_offered")
#: The Claude CLI's context reading (get_context_usage) as Rey names it (#1849).
_CONTEXT_STATED = {"totalTokens": "tokens", "maxTokens": "limit_tokens",
                   "autoCompactThreshold": "compaction_threshold_tokens",
                   "isAutoCompactEnabled": "compaction_enabled"}


def _headless_claude(key: str) -> tuple[str, str]:
    """Rey's launcher and the real Claude CLI it execs, both checked (#1647).

    The real CLI is the one the Claude Agent SDK bundles, where the SDK itself finds
    it (its package's ``_bundled`` folder). The launcher is a POSIX script: the SDK
    refuses a script as the CLI on Windows, so there the headless engine is refused
    rather than run with the inherited environment.

    Raises:
        AIConfigurationError: On Windows, or when the launcher or the bundled CLI is
            missing or not executable.
    """
    import claude_agent_sdk  # noqa: PLC0415 -- AI's dependency only

    if platform.system() == "Windows":
        raise AIConfigurationError(
            f"AI task '{key}' runs through Claude tooling, whose headless launcher runs "
            "on macOS and Linux only; it is not started with the inherited environment."
        )
    cli = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    for needed in (_HEADLESS_LAUNCHER, cli):
        if not (needed.is_file() and os.access(needed, os.X_OK)):
            raise AIConfigurationError(
                f"AI task '{key}' runs through Claude tooling, and {needed} is not an "
                "executable file here."
            )
    return str(_HEADLESS_LAUNCHER), str(cli)

#: How many times a tool call the model got wrong is handed back to it.
_MAX_TOOL_CORRECTIONS = 2
#: How many times an answer that fails its contract is handed back to the model, in
#: the same session (#1396): one correction, so a formatting fault does not throw away
#: a completed investigation. A second invalid answer fails a structured task; an
#: enveloped task's reaches the conversation, undelivered (#1714).
_MAX_OUTPUT_CORRECTIONS = 1


def _pydantic_usage(usage: Any) -> AIUsage:
    """Pydantic AI's token counts as AIUsage (#1754), each in the library's own meaning.

    Its ``input_tokens`` already includes the cached tokens (the library normalizes
    every provider to that), so the effective input is ``input_tokens`` itself and
    the cache counts are not added again. The library reports an unreported count
    as 0; that 0 is kept as given. Its ``cost`` is a price-table estimate and is
    not read.
    """
    return AIUsage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        effective_input_tokens=usage.input_tokens,
    )


def _sdk_usage(spent: Mapping[str, Any] | None) -> AIUsage:
    """One Claude Agent SDK query's token counts as AIUsage (#1754).

    The SDK's ``usage`` keeps the provider's meaning: ``input_tokens`` is the
    uncached input, and the cache reads and writes are reported beside it, so the
    effective input is the three together. A count the SDK did not report is None,
    and so is the effective input that would need it. ``total_cost_usd`` is not read.
    """
    given = dict(spent or {})

    def count(name: str) -> int | None:
        value = given.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    uncached = count("input_tokens")
    read = count("cache_read_input_tokens")
    write = count("cache_creation_input_tokens")
    return AIUsage(
        input_tokens=uncached,
        output_tokens=count("output_tokens"),
        cache_read_tokens=read,
        cache_write_tokens=write,
        effective_input_tokens=(None if None in (uncached, read, write)
                                else uncached + read + write),
    )


def _accumulated(parts: Sequence[AIUsage]) -> AIUsage:
    """Several queries' usage added field by field (#1754): unknown where any part is."""
    def added(name: str) -> int | None:
        values = [getattr(one, name) for one in parts]
        return None if not values or None in values else sum(values)

    return AIUsage(**{name: added(name) for name in (
        "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
        "effective_input_tokens")})


# -- what was submitted, measured (#2043, #1847 C2) ---------------------------------
# MEASUREMENTS ONLY: sizes and counts, never what was said. Characters are measured
# exactly where Rey assembles them; tokens only as an engine reports them. What no
# engine exposes is named unavailable, never estimated.

def _measured(measure: Callable[[], Any]) -> Any:
    """A measurement, or why it could not be taken: never the execution's outcome.

    Measuring reads what was already submitted; one that cannot be read is reported
    unavailable rather than changing how the execution ends.
    """
    try:
        return measure()
    except (TypeError, ValueError, AttributeError, KeyError) as unmeasured:
        return {"unavailable": [f"measurement failed: {type(unmeasured).__name__}"]}


def _characters(value: Any) -> int:
    """The characters ``value`` takes as it is submitted: its text, else its JSON."""
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value)
    return len(json.dumps(value, default=str))


def _system_text(task: AITask, conversing: bool) -> str:
    """The system prompt as it is delivered (#2043, #2075): on a Claude session held for a
    conversation, Rey's session prompt and the system-wide instructions; otherwise the
    task's own system instructions."""
    if conversing:
        return "\n\n".join(part for part in (_SESSION_SYSTEM_PROMPT,
                                              task.system_wide_instructions()) if part)
    return task.system_instructions() or ""


def _tool_characters(toolset: AIToolSet) -> int:
    """The characters the offered tool definitions take as they are submitted (#2043)."""
    return _characters([[tool.name, tool.description, tool.input_schema]
                        for tool in toolset.tools()])


def _rey_submission(task: AITask, toolset: AIToolSet, prompt: str, envelope: str,
                    supplied: Mapping[str, Any], conversing: bool) -> dict[str, Any]:
    """What Rey submits for one execution, by component, in characters (#2043).

    ``prompt`` is the request text exactly as it goes to the engine; its parts are
    measured as ``_prompt_of`` and ``_continuing`` compose them. On a Claude session
    held for a conversation (``conversing``) the system prompt goes once, when the
    session is established; every other engine takes it on every model call.
    """
    structured = [part.value for part in task.input.content
                  if part.kind is AIContentKind.STRUCTURED]

    def rendered(values: Sequence[Any]) -> int:
        # As _prompt_of renders a structured part.
        return sum(len(json.dumps(one, indent=2, default=str)) for one in values)

    def keyed(name: str) -> list[Any]:
        return [one for one in structured if isinstance(one, Mapping) and set(one) == {name}]

    subject_context, default_input = keyed("context"), keyed("default_input")
    other = [one for one in structured
             if not any(one is seen for seen in (*subject_context, *default_input))]
    system = _system_text(task, conversing)
    components = {
        "system_instructions": len(system or ""),
        "governing_instructions": int(supplied.get("governing_characters") or 0),
        "conversation_history": (int(supplied.get("characters") or 0)
                                 if supplied.get("supplied") in ("whole", "update") else 0),
        "subject": len(task.subject or ""),
        "subject_context": rendered(subject_context),
        "default_input": rendered(default_input),
        "other_context": rendered(other),
        "request": sum(len(str(part.value)) for part in task.input.content
                       if part.kind is AIContentKind.TEXT),
        "envelope_instruction": len(envelope),
        "tool_definitions": _tool_characters(toolset),
    }
    return {
        "unit": "characters",
        "components": components,
        # The request text and the system prompt exactly as submitted, and the tools.
        "request_text": len(prompt),
        "total": len(prompt) + components["system_instructions"]
        + components["tool_definitions"],
        "system_instructions_sent": ("once, at session establishment" if conversing
                                     else "with every model call"),
        "unavailable": ["tokens by component (no engine reports them)"],
    }


#: Where each Pydantic AI message part is counted, by its ``part_kind``.
_PART_COMPONENT = {
    "system-prompt": "instructions", "user-prompt": "request",
    "tool-call": "tool_calls", "tool-return": "tool_results",
    "retry-prompt": "corrections", "text": "model_text", "thinking": "model_text",
}


def _pydantic_calls(messages: Sequence[Any]) -> list[dict[str, Any]]:
    """Each Pydantic AI model call of a run: what it resubmitted and what it used (#2043).

    Stateless: every call of the run submits the instructions, the tool definitions and
    the run's own message list before it -- its request (with the conversation context
    Rey prepared, #2077), tool calls, tool results and corrections -- measured here in
    characters, beside the token counts the engine reported for that call. Nothing of
    an earlier run is replayed.
    """
    from pydantic_ai.messages import ModelRequest, ModelResponse

    listed = list(messages)
    calls: list[dict[str, Any]] = []
    for index, message in enumerate(listed):
        if not isinstance(message, ModelResponse):
            continue
        before = listed[:index]
        submitted = dict.fromkeys(("instructions", "request", "tool_calls", "tool_results",
                                   "corrections", "model_text"), 0)
        asked = next((one for one in reversed(before) if isinstance(one, ModelRequest)), None)
        submitted["instructions"] += len(getattr(asked, "instructions", None) or "")
        for earlier in before:
            for part in getattr(earlier, "parts", ()):
                component = _PART_COMPONENT.get(getattr(part, "part_kind", ""), "request")
                submitted[component] += _characters(
                    getattr(part, "content", getattr(part, "args", None)))
        used = message.usage
        call: dict[str, Any] = {
            "call": len(calls) + 1,
            "input_tokens": used.input_tokens, "cache_read_tokens": used.cache_read_tokens,
            "cache_write_tokens": used.cache_write_tokens, "output_tokens": used.output_tokens,
            "submitted_characters": submitted,
            "submitted_total": sum(submitted.values()),
        }
        asked_at, answered_at = getattr(asked, "timestamp", None), message.timestamp
        if asked_at is not None and answered_at is not None:
            call["duration_ms"] = int((answered_at - asked_at).total_seconds() * 1000)
        calls.append(call)
    return calls


def _undelivered(task: AITask, attempt: AIAttempt) -> AIOutput:
    """The model's last answer for the conversation, when its artifact cannot be delivered.

    Markdown, opening with why it was not delivered and what its destination
    accepts; the answer follows -- an envelope's content where one can be read, the
    answer as given otherwise. Its UNDELIVERED note keeps it from every destination
    (ApplicationAI.acceptance) and is what the run log records (#1714).
    """
    reason = str(attempt.error or "").strip() or "its artifact is not one its destination accepts"
    accepts = ", ".join(task.artifact_types) or "the artifact its destination requires"
    shown = str(attempt.raw_output or "")
    try:
        shown = extract_declared_artifact(shown)[1]
    except ArtifactEnvelopeError:
        pass
    text = (f"**This answer was not delivered to its destination.** The destination "
            f"accepts {accepts}, and the answer could not be delivered as that: "
            f"{reason}\n\n---\n\n{shown}")
    return AIOutput(text=text, media_type=media_type_for("markdown"),
                    notes=(f"{UNDELIVERED_PREFIX}: {reason}",), raw=str(attempt.raw_output))

#: The two representations a configured engine may be permitted to receive.
_ACCESS_MODES = frozenset({"redacted", "unredacted"})

#: The scope the group's defaults are addressed by; a task scope is its task_key.
_DEFAULT_SCOPE = "default"
#: The settings a scope may change (#1191). Compose before run is not one of them.
_EDITABLE_SETTINGS = ("profile_id", "instruction_id", "temperature", "representation",
                      "connection", "max_turns")
#: Each editable setting, as the AITask choice a new task takes it as.
_CHOICE_OF_SETTING = {"profile_id": "profile_key", "instruction_id": "instruction_key",
                      "temperature": "temperature", "representation": "representation",
                      "connection": "connection", "max_turns": "max_turns"}
#: Each editable setting, under the name its save hands it to Control by (#1763).
_SETTING_SAVED_AS = {"profile_id": "profile_key", "instruction_id": "instruction_key",
                     "temperature": "temperature", "representation": "representation",
                     "connection": "connection_name", "max_turns": "max_turns"}
#: The settings only the installation's default scope states (#1341): every task
#: inherits them. The engine is not one of them (#1741): a task may configure its own.
_DEFAULT_ONLY_SETTINGS = ("temperature",)
#: Save, declared while an edit is unsaved: the command that persists the settings.
_SAVE_SETTINGS_ACTION = {"role": {"act": "save", "on": "settings"},
                         "command": {"command": "save_settings"}}
#: The governed task an explanation is (#1399, #1925): the AI's own choice, never a caller's.
_EXPLAIN_TASK = "explain_object"
#: What an explanation is asked where the identity names nothing to call it by; the
#: task's contract says what explaining is.
_EXPLAIN_PROMPT = "Explain this object."
#: An identity naming the error a panel's status shows (#1607); the prompt carries it.
_ERROR = "error"
__all__ = ["AI"]


def _explain_prompt(identity: Mapping[str, Any]) -> str:
    """What an explanation of ``identity`` is asked (#1465, #2146): the error it names,
    else the object by the names its identity states, and that identity itself as the
    object declared it -- so the model is told which object it explains and the
    conversation records it; else the plain request with that identity."""
    error = identity.get(_ERROR)
    if isinstance(error, str) and error.strip():
        return f"Explain this error: {error.strip()}"
    if identity.get("column"):
        fields: tuple[str, ...] = ("schema", "object", "column")
    else:
        fields = ("schema", "name")
    name = ".".join(value.strip() for field in fields
                    if isinstance(value := identity.get(field), str) and value.strip())
    if not name:
        name = next((value.strip() for field in ("qualified_name", "label", "relative_path")
                     if isinstance(value := identity.get(field), str) and value.strip()), "")
    stated = json.dumps(dict(identity), sort_keys=True, default=str)
    request = f"Explain {name}." if name else _EXPLAIN_PROMPT
    return f"{request} Its canonical identity: {stated}"


class AI:
    """The live AI of the application that hosts it.

    Args:
        credentials: The shared SecretResolver (#1532) an engine's credential
            reference is resolved through at the moment a model is built. Holds
            no secret and no context.
        connections: The names of the connections a task here may query
            through -- each connection's own declaration, resolved by whatever
            composed this AI. Nothing here opens or holds a connection.
        connection_operations: Per connection name, the operations runtime
            composition bound for it (``capability_key -> operation``), so a
            task's governed connection selects how its tools reach their owners
            (backlog 741). Callables only: no connection is held here.
        parser: How a structured output is checked.
    """

    def __init__(
        self,
        *,
        credentials: SecretResolver | None = None,
        connections: Iterable[str] = (),
        connection_operations: Mapping[str, Mapping[str, Operation]] | None = None,
        parser: OutputParser | None = None,
    ) -> None:
        self._credentials = credentials or SecretResolver()
        self._connection_operations = {
            str(name): dict(operations)
            for name, operations in (connection_operations or {}).items()
        }
        self._connections = frozenset(
            str(name).strip() for name in connections if str(name).strip()
        )
        # The validator for a task this AI executes (backlog 1020): OutputParser
        # stays the owner of validation.
        self._parser = parser or OutputParser()
        # The session's AITasks by id (backlog 1037): composed, edited by
        # rehydration and executed here, within the lifetime of the application
        # session that holds this AI.
        self._tasks: dict[str, AITask] = {}
        # Each running execution's withdrawal, by task id (backlog 1039): a
        # Pydantic AI CancellationToken, fresh per execution and held only while
        # it runs. Typed loosely so Pydantic AI stays an execution-time import.
        # One execution per task id at a time (#1018 D-2): the threads executing
        # tasks and cancel_task read and write it under this lock, which guards
        # only the check, the registration and the release -- never a run.
        self._running: dict[str, Any] = {}
        self._running_lock = threading.Lock()
        # Each running execution's tries, by task id, under the same lock: what the
        # model answered each time and what became of it.
        self._attempts: dict[str, list[AIAttempt]] = {}
        # The installation's AI settings (#1191, #1763) are Control's, and the state of
        # editing them -- the Workbench's selection and task, the unsaved edits -- is its
        # holder's, the hosted object's. This AI keeps none: it answers what the settings
        # are (``saved_settings``), whether an edit is offered (``offered_setting``), what a
        # save must write (``settings_changes``) and what a Workbench task is made from
        # (``workbench_choices``), each from Control's present answers. No task hydrates
        # from an unsaved edit.
        # EACH CONVERSATION'S ENGINE SESSION (#1725), by the conversation it continues --
        # or, for a retained stateless execution (task selection), by the name its
        # caller gave it. What the engine itself keeps is the engine's: a connected
        # Claude client and its session id; Pydantic AI keeps nothing (#2077). Held here
        # only to be continued: on which engine, the instructions last carried, the
        # last conversation sequence the session has, and the runs it served.
        # Released when the engine changes, a request on it fails, its caller releases
        # it, or serving ends (release_sessions).
        self._sessions: dict[Any, AISession] = {}
        # THE CONDENSATION TASK HELD PER INSTALLATION (#2091): one held task, rehydrated
        # against the saved configuration for each segment it condenses.
        self._condensers: dict[str, str] = {}
        self._sessions_lock = threading.Lock()
        # The event loop held Claude sessions live on (rey_lib.run.async_runtime): a
        # connected client is driven on the loop it was connected on. Made when the
        # first held Claude session is.
        self._loop: Any = None

    def projection(self, control: Any, installation: str, *, workbench_scope: str = "",
                   edits: Mapping[str, Mapping[str, Any]] | None = None) -> dict[str, Any]:
        """What this AI offers an installation, as plain data (backlog 1041).

        Every section is read from the governed AI configuration through
        ``control``, each read once. Surveying creates no task.

        The tasks its governed configuration offers, in configured order, each as
        its key, its label and whether it is composed before it runs; the enabled
        engines and the instructions a task's choices may name (backlog 1047,
        D2); and ``settings``, the defaults and each configured task as saved,
        with the ``edits`` its holder has made and the Save they declare (#1191).

        Args:
            workbench_scope: The scope the holder's Workbench is selected on: a
                task_key, or "" for Default.
            edits: The holder's unsaved edits, by scope and field, each value as
                :meth:`offered_setting` gave it. None or empty: nothing is edited.
        """
        configuration = control.ai_configuration(installation)
        engines = control.ai_engine_profiles(installation)
        instructions = control.ai_instructions()
        saved = _stated_scopes(configuration)
        stated = self._with_edits(saved, edits)
        tasks = [
            {
                "task_key": str(row.get("task_key") or ""),
                "label": str(row.get("task_label") or row.get("task_key") or ""),
                "composed_first": bool(row.get("composed_first") or False),
            }
            for row in configuration
            # Offered for selection only where the task definition says so (#2093).
            if row.get("is_enabled") is not False and row.get("is_selectable") is not False
        ]
        return {
            "workbench": {
                "scope": workbench_scope or _DEFAULT_SCOPE,
                "open": {"role": {"act": "open", "on": "workbench"},
                         "command": {"command": "open_workbench"}},
            },
            "settings": self._settings_projection(
                configuration, engines, instructions, stated, stated != saved,
            ),
            "tasks": tasks,
            "engines": [
                {
                    "profile_key": str(row.get("profile_key") or ""),
                    "model_identifier": str(row.get("model_identifier") or ""),
                }
                for row in engines
                if row.get("is_enabled") is not False
            ],
            "instructions": [
                {
                    "instruction_key": str(row.get("instruction_key") or ""),
                    "kind": str(row.get("kind") or ""),
                }
                for row in instructions
            ],
        }

    def _settings_projection(
        self,
        configuration: Iterable[Mapping[str, Any]],
        engines: Iterable[Mapping[str, Any]],
        instructions: Iterable[Mapping[str, Any]],
        stated: Mapping[str, Mapping[str, Any]],
        unsaved: bool,
    ) -> dict[str, Any]:
        """The AI settings this session holds, scope by scope, with what may be done.

        The default scope and each configured task, in the governed rows' order.
        A scope's ``settings`` are what it states for itself -- for a task, empty
        means inherit -- and its ``effective`` values are computed here: a browser
        overlaying one on the other would be a second resolver. Each scope
        declares the edits it takes and, where the Workbench may be selected on
        it (``selectable_scope``, #3191), its selection; Save is declared while
        an edit is unsaved.
        Compose before run is read from the governed rows and is not editable.
        Credentials never leave.

        Raises:
            AIConfigurationError: when a scope names an engine or instruction the
                configuration does not offer, or a contract carries no body.
            AISelectionError: when a scope names a connection no model may use,
                or an engine's access policy is absent or invalid.
        """
        profiles = {str(row.get("profile_key") or "").strip(): row for row in engines}
        offered = _offered_instructions(instructions)
        rows = list(configuration)

        def values(row: Mapping[str, Any], where: str, task: str = "") -> dict[str, Any]:
            held = stated.get(task or _DEFAULT_SCOPE) or {}
            profile_id = str(held.get("profile_id") or "").strip()
            instruction_id = str(held.get("instruction_id") or "").strip()
            connection = str(held.get("connection") or "").strip()
            if profile_id and profile_id not in profiles:
                raise AIConfigurationError(
                    f"AI configuration{where} names profile '{profile_id}', "
                    "which this runtime does not offer."
                )
            if instruction_id and instruction_id not in offered:
                raise AIConfigurationError(
                    f"AI configuration{where} names instruction '{instruction_id}', "
                    "which this runtime does not offer."
                )
            if connection and connection not in self._connections:
                raise AISelectionError(
                    f"No connection is offered to AI as '{connection}'"
                    f"{f' for task {task!r}' if task else ''}."
                )
            temperature = held.get("temperature")
            return {"profile_id": profile_id, "instruction_id": instruction_id,
                    "temperature": None if temperature is None else float(temperature),
                    "max_turns": AITask.turn_limit(held.get("max_turns")),
                    "representation": str(held.get("representation") or "").strip(),
                    "connection": connection,
                    "composed_first": bool(row.get("composed_first") or False)}

        # EVERY ROW CARRIES THE INSTALLATION'S DEFAULTS (ai.ai_installation_vw): the
        # default scope is read off the first row, and each row is one task.
        first = rows[0] if rows else {}
        tasks = rows
        default = values({"composed_first": first.get("default_composed_first")}, ".default")
        scopes: list[dict[str, Any]] = []
        for row in (None, *tasks):
            name = str(row.get("task_key") or "").strip() if row is not None else ""
            scope_stated = (values(row, f".tasks['{name}']", name) if row is not None
                            else dict(default))
            effective = dict(scope_stated)
            if row is not None:
                for field in ("profile_id", "instruction_id", "representation", "connection"):
                    effective[field] = scope_stated[field] or default[field]
                effective["temperature"] = (default["temperature"]
                                            if scope_stated["temperature"] is None
                                            else scope_stated["temperature"])
                effective["max_turns"] = (default["max_turns"] if scope_stated["max_turns"] is None
                                          else scope_stated["max_turns"])
            engine = profiles.get(str(effective["profile_id"])) if effective["profile_id"] else None
            policy = (_access_policy(engine) if engine is not None
                      else {"allowed": [], "default": ""})
            instruction = (offered.get(str(effective["instruction_id"]))
                           if effective["instruction_id"] else None)
            resource = None
            if instruction is not None and instruction["kind"] != "none":
                resource = {"content": instruction["text"],
                            "language": "json" if instruction["kind"] == "contract" else "text",
                            "title": instruction["label"], "read_only": True,
                            "capabilities": {"edit": False, "save": False}}
            label = (str(row.get("task_label") or row.get("task_key") or "")
                     if row is not None else "Default")
            scope_id = name if row is not None else _DEFAULT_SCOPE
            actions = [_set_setting_action(scope_id, field)
                       for field in _EDITABLE_SETTINGS
                       if row is None or field not in _DEFAULT_ONLY_SETTINGS]
            # Selection is declared where selectable_scope accepts it: an internal
            # task (#2093) declares none, so no holder has to know which it is.
            if row is None or row.get("is_selectable") is not False:
                actions.append({"role": {"act": "select", "on": "task"},
                                "command": {"command": "select_task", "scope": scope_id}})
            scopes.append({"id": scope_id,
                           "label": label, "is_default": row is None, "settings": scope_stated,
                           "effective": effective, "representations": list(policy["allowed"]),
                           "instruction": resource,
                           "actions": actions})
        return {"available": True, "read_only": False, "scopes": scopes,
                "actions": [_SAVE_SETTINGS_ACTION] if unsaved else [],
                # Labelled by the profile's own key (user, 2026-11-03): profiles
                # sharing one provider and model are told apart by it.
                "profiles": [{"id": key,
                              "label": key,
                              "provider": str(row.get("provider") or ""),
                              "model": str(row.get("model") or ""),
                              "access_policy": _access_policy(row)}
                             for key, row in profiles.items()],
                "instructions": [{"id": key, "label": one["label"], "kind": one["kind"]}
                                 for key, one in offered.items()],
                "connections": list(self.connections())}

    # -- the installation's AI settings (#1191) -----------------------------

    def selectable_scope(self, control: Any, installation: str, scope: str = "") -> str:
        """The scope a Workbench may be selected on: the task_key, or Default for unset.

        Only a selectable task (#2093: its definition says so) may be selected; an
        internal one still runs when named explicitly, never by this selection. The
        AI keeps no selection: its holder does, and asks here whether one is offered.

        Raises:
            AISelectionError: when the installation holds no such scope, or the task
                is not offered for selection.
        """
        scope = scope or _DEFAULT_SCOPE
        configuration = control.ai_configuration(installation)
        if scope not in _stated_scopes(configuration):
            raise AISelectionError(f"This installation's AI settings hold no scope {scope!r}.")
        if scope != _DEFAULT_SCOPE and any(
                str(row.get("task_key") or "") == scope and row.get("is_selectable") is False
                for row in configuration):
            raise AISelectionError(f"AI task {scope!r} is not offered for selection.")
        return scope

    # -- engine sessions (#1725, #1737) ----------------------------------------

    def release_session(self, conversation: AIConversation) -> None:
        """Release the engine session continuing ``conversation``, once its request ends.

        The conversation stays Rey's and stays held; its next request establishes a
        new engine session from its history.
        """
        with self._sessions_lock:
            held = self._sessions.get(conversation)
        if held is not None:
            with held.lock:
                self._release_session(conversation, held)

    def release_sessions(self) -> None:
        """Release every engine session, and the loop held Claude sessions live on.

        Serving has ended: nothing runs any longer.
        """
        with self._sessions_lock:
            held = list(self._sessions.items())
        for key, session in held:
            with session.lock:
                self._release_session(key, session)
        with self._sessions_lock:
            loop, self._loop = self._loop, None
        if loop is not None:
            loop.close()

    def _session(self, task: AITask, conversation: AIConversation | None,
                 retained: str) -> AISession | None:
        """The engine session this execution continues, made where there is none.

        Kept per conversation, or per retained name where the engine has a session to
        keep (the Claude Agent SDK; Pydantic AI holds nothing between stateless runs).
        One engine -- the task's resolved profile -- per session: another engine
        releases the session and begins its own, given Rey's history.
        """
        key = AI._session_key(task, conversation, retained)
        if key is None:
            return None
        engine = (task.execution_mechanism, task.profile_key or task.model_identifier,
                  # A Claude session keeps the system prompt it was created with, so other
                  # system-wide instructions need a new session (#1725).
                  task.system_wide_instructions()
                  if conversation is not None and task.execution_mechanism == "claude_agent_sdk"
                  else "")
        stale = None
        with self._sessions_lock:
            held = self._sessions.get(key)
            if held is not None and held.replacement(engine) is not None:
                stale = self._sessions.pop(key)
                held = None
            if held is None:
                held = AISession(engine, stateless=conversation is None)
                self._sessions[key] = held
        if stale is not None:
            with stale.lock:
                self._disconnect(stale)
        return held

    @staticmethod
    def _session_key(task: AITask, conversation: AIConversation | None,
                     retained: str) -> Any:
        """What an execution's engine session is kept under, or nothing where it has none.

        The conversation, or the retained name on the engine that keeps a session.
        """
        if conversation is not None:
            return conversation
        if retained and task.execution_mechanism == "claude_agent_sdk":
            return retained
        return None

    def _held_by_the_caller(self, task: AITask, conversation: AIConversation | None,
                            retained: str) -> bool:
        """Whether the session this execution would continue is one its caller holds (#3142).

        The caller is the execution whose tool call is running this one, and the
        executions that called it: each holds its session, and waits for the call. The
        session is the one ``_session`` would use. Another session, or none, is independent.
        """
        holding = AIToolSet.holding()
        key = AI._session_key(task, conversation, retained)
        if not holding or key is None:
            return False
        with self._sessions_lock:
            session = self._sessions.get(key)
        held = session is not None and any(session is one for one in holding)
        if held:
            logger.debug("AI task %s refused: its session is held by the calling execution",
                         task.task_key or "(default)")
        return held

    @staticmethod
    def _held_need(task: AITask, session: AISession, request: str) -> dict[str, Any]:
        """What continuing a held session takes (#2078): the context the engine reported it
        holds after its last model call, and the whole next request as delivered,
        estimated through the one path (``_estimate``), against the request budget
        (``_budget``). The engine's count and Rey's estimate are stated as each."""
        held = session.context_tokens
        asked = AI._estimate(task, len(request))
        budget = AI._budget(task)
        return {"held_context": (None if held is None
                                 else {"tokens": int(held), "count": "engine-reported"}),
                "request": asked, "budget_tokens": budget,
                "needed_tokens": (None if held is None or asked["tokens"] is None
                                  else int(held) + asked["tokens"])}

    def _renew(self, session: AISession) -> None:
        """Replace a held engine session in place (#2078): its client ended, nothing of it
        resumed, the next request establishing it again from Rey's prepared context. The
        conversation and the session's lock are untouched. The caller holds the lock."""
        self._disconnect(session)
        session.renewed()

    @staticmethod
    def _keeps_session(task: AITask) -> bool:
        """Whether the task's engine keeps what it was sent between requests (#2077): the
        Claude CLI's held session does; Pydantic AI keeps nothing between runs."""
        return task.execution_mechanism == "claude_agent_sdk"

    @staticmethod
    def _capacity(task: AITask) -> dict[str, Any]:
        """What the task's engine can be given, from its profile as hydrated (#2044, #2075).

        The ceiling is the configured context window, or the engine's own compaction
        threshold where it states a lower one (owner D2): Rey stays below it so the engine
        never compacts on its own. Less the output reserve, the budget for the whole
        request. A window or reserve left unset is stated unavailable -- never unlimited.
        """
        stated = {"profile_key": task.profile_key}
        missing = [name for name, value in (
            ("context_window_tokens", task.context_window_tokens),
            ("output_reserve_tokens", task.output_reserve_tokens)) if value is None]
        if missing:
            return {**stated, "unavailable": missing}
        ceiling, basis = int(task.context_window_tokens), "context_window_tokens"
        if (task.compaction_threshold_tokens is not None
                and int(task.compaction_threshold_tokens) < ceiling):
            ceiling, basis = int(task.compaction_threshold_tokens), "compaction_threshold_tokens"
        return {**stated, "ceiling_tokens": ceiling, "basis": basis,
                "output_reserve_tokens": int(task.output_reserve_tokens),
                "budget_tokens": ceiling - int(task.output_reserve_tokens)}

    @staticmethod
    def _budget(task: AITask) -> int | None:
        """The tokens one whole request of ``task`` may take (``_capacity``); None where unset."""
        return AI._capacity(task).get("budget_tokens")

    @staticmethod
    def _estimate(task: AITask, characters: int) -> dict[str, Any]:
        """``characters`` of delivered text as tokens, estimated (owner D5, the fallback).

        Divided by the profile's characters_per_token and rounded up, and stated as an
        estimate -- never as a count the engine reported. Without a factor the tokens
        are unavailable.
        """
        factor = task.characters_per_token
        estimated: dict[str, Any] = {"characters": int(characters), "count": "estimated"}
        if factor is None or factor <= 0:
            return {**estimated, "tokens": None, "unavailable": ["characters_per_token"]}
        return {**estimated, "tokens": int(-(-int(characters) // float(factor))),
                "characters_per_token": float(factor)}

    @staticmethod
    def _history_part(offered: Mapping[str, Any]) -> str:
        """Rey's history as a new session is given it: the one rendering, delivered and
        measured alike (#2075)."""
        return _HISTORY.format(json.dumps(offered, indent=2, default=str))

    @staticmethod
    def _request_budget(task: AITask, toolset: AIToolSet, parts: Sequence[str], prompt: str,
                        conversing: bool) -> dict[str, Any]:
        """What the conversation part of one request may take, as delivered (#2075).

        The capacity budget (``_capacity``) less everything else the request delivers: the
        system prompt and tool definitions as the measurement computes them
        (``_system_text``, ``_tool_characters``), and the request text it is composed of
        so far -- governing block, request, envelope -- with its separators. One path with
        the measurement (_rey_submission). ``applied`` says whether the conversation part
        was chosen within it (AIConversation.prepare, #2076): a newly established session
        or, from C6.3, a stateless request; a held session's update is C6.4's.
        """
        capacity = AI._capacity(task)
        delivered = (len(_system_text(task, conversing)) + _tool_characters(toolset)
                     + len("\n\n".join([*parts, prompt])))
        other = AI._estimate(task, delivered)
        budget = capacity.get("budget_tokens")
        return {"capacity": capacity, "non_conversation": other,
                "conversation_budget_tokens": (None if budget is None or other["tokens"] is None
                                               else budget - other["tokens"]),
                "applied": False}

    def _condensation_task(self, installation: str, runtime: Any = None) -> AITask | None:
        """The installation's condensation task, as configured (#2086, #2089, #2091).

        The enabled task whose row states the condensation sizes (#2088: set on the
        condensation task, NULL on every other) -- known from the governed
        configuration, never by its name. Hydrated through the live AI and held, one per
        installation, rehydrated against the saved configuration each request. None
        where none is configured or there is no runtime to run it in -- then nothing is
        reserved or condensed (C6.2 behaviour).

        Raises:
            AIConfigurationError: When more than one task states condensation sizes.
        """
        control = getattr(runtime, "shared_control", None) if runtime is not None else None
        if control is None:
            return None
        rows = [row for row in control.ai_configuration(installation)
                if row.get("is_enabled") and row.get("condensation_segment_tokens") is not None
                and row.get("condensation_output_tokens") is not None]
        if not rows:
            return None
        if len(rows) > 1:
            raise AIConfigurationError(
                "More than one AI task states condensation sizes ("
                + ", ".join(str(row.get("task_key") or "") for row in rows)
                + "); none is chosen.")
        key = str(rows[0].get("task_key") or "")
        held = self.task(self._condensers.get(installation, ""))
        if held is not None and held.task_key == key:
            return self.rehydrate_task(control, held.id, {})
        held = self.hydrate_task(control, installation, task_key=key)
        self._condensers[installation] = held.id
        return held

    def _condense(self, condenser: AITask, conversation: AIConversation,
                  segment: Mapping[str, Any], requesting: AITask, runtime: Any,
                  run_log: Any, served: str) -> dict[str, Any]:
        """Produce one segment's condensation through the existing execution (#2091).

        The condensation task is given the segment's ORIGINAL messages only
        (AIConversation.retrieve over its range) in the one history rendering they were
        measured in (``_history_part``), with its configured output size -- never the
        prepared history of the active conversation -- and runs with no conversation, so
        it can never itself prepare or condense: no recursion. Run by
        AI.execute_recorded under the requesting task's origin and run -- the served
        run's evidence holds the production, as routing's does (#1400) -- and stored
        whole or not at all (AIConversation.record_condensation) against that run, and
        timed on its own. Its production is told apart from the request it served by its
        own execution_id, recorded with it and stored with it (#2107). Without a served
        run nothing is produced: a
        condensation is never stored without its execution evidence. A failed
        production is answered with its reason and stored nowhere -- the segment stays a
        reference, tried again on a later request, never again in this one. One that a
        concurrent request stored first is kept, and this one is not stored. A failed
        store raises.

        Raises:
            AppError: As Control raises, when a produced condensation cannot be stored.
        """
        started = time.monotonic()
        first, last = int(segment["first_sequence"]), int(segment["last_sequence"])
        produced: dict[str, Any] = {"first_sequence": first, "last_sequence": last}
        if not served.isdigit():
            produced.update(outcome="not_produced", reason="no run to record its production")
            produced["duration_ms"] = round((time.monotonic() - started) * 1000, 1)
            return produced
        originals = conversation.retrieve(first, last)["messages"]
        rendering = AI._history_part({"messages": originals})
        produced["characters"] = len(rendering)
        content = ""
        try:
            self.rehydrate_task(runtime.shared_control, condenser.id, {
                "input": AIInput.of(text(rendering), structured(
                    {"condensation_output_tokens": condenser.condensation_output_tokens})),
                "origin_id": requesting.origin_id})
            # Rehydrating starts the task afresh, so the run its evidence names is
            # recorded again -- the served run (as routing's, #1400).
            held = self.task(condenser.id)
            held.record_run(served)
            result = self.execute_recorded(
                held, None, run_log,
                source={"segment": {"first_sequence": first, "last_sequence": last},
                        "characters": len(rendering)},
                source_record_type="condensation_input", runtime=runtime)
            produced["execution_id"] = result.execution.execution_id
            content = str(result.output.text or "").strip()
            if not content:
                produced.update(outcome="failed", reason="the condensation task answered nothing")
        except AIError as failed:
            produced.update(outcome="failed", reason=str(failed))
        if content and "outcome" not in produced:
            stored = conversation.record_condensation(segment, content, int(served),
                                                      produced["execution_id"])
            produced["outcome"] = "stored" if stored else "kept_existing"
        produced["duration_ms"] = round((time.monotonic() - started) * 1000, 1)
        return produced

    def _continuing(self, task: AITask, conversation: AIConversation, session: AISession,
                    prompt: str, toolset: AIToolSet, runtime: Any = None,
                    run_log: Any = None,
                    ) -> tuple[str, int, dict[str, Any]]:
        """The request a conversation's session is sent, the sequence it brings it to,
        and what of Rey's history it carries (#1849).

        The current task's instructions, whole, where the engine's session keeps a fixed
        system prompt (the Claude Agent SDK) and they differ from the last carried --
        another task, or a saved edit; then Rey's history where the session is new, or
        what Rey recorded that the session has not seen (an exchange it did not serve);
        then the request. Nothing the session already has is sent again.

        THE CURRENT HISTORY (#2064): read again from the database before the request is
        prepared, so an exchange another session recorded is in this request's context;
        what is sent is still chosen as above -- the session's unseen messages, never
        the whole history again. The read's duration is recorded with what was supplied.
        """
        started = time.monotonic()
        conversation.refresh()
        history = conversation.messages()
        seen = max((int(one.get("sequence") or 0) for one in history), default=0)
        parts: list[str] = []
        supplied: dict[str, Any] = {"supplied": "none", "message_count": len(history),
                                    "history_read_ms": round(
                                        (time.monotonic() - started) * 1000, 1)}
        if task.execution_mechanism == "claude_agent_sdk":
            instructions = task.task_instructions()
            if not session.carries(instructions):
                parts.append(_GOVERNING.format(instructions or "(none)"))
                # Measured, not changed (#2043): what the governing block took.
                supplied["governing_characters"] = len(parts[-1])
        # THE REQUEST'S BUDGET (#2075), before its conversation part is chosen: what the
        # rest of the request takes, as delivered, and what remains for the conversation.
        budget = AI._request_budget(
            task, toolset, parts, prompt,
            conversing=task.execution_mechanism == "claude_agent_sdk" and not session.stateless)
        supplied["budget"] = budget
        # REQUIRED CAPACITY (#2079): a conversation request is never run on a capacity
        # it cannot state -- never read as unlimited, never a default. What the profile
        # leaves unset, as the budget states it, is named; the compaction threshold is
        # optional. Refused before any history is chosen or any model call is made; the
        # caller keeps the exchange as a failed one, so the conversation keeps it.
        missing = [*budget["capacity"].get("unavailable", ()),
                   *budget["non_conversation"].get("unavailable", ())]
        if missing:
            raise AIConfigurationError(
                f"Engine profile '{task.profile_key}' states no {', '.join(missing)}; a "
                "conversation request is not run without its engine capacity (AI Settings, "
                "ai.ai_engine_profile).")
        remaining = budget["conversation_budget_tokens"]
        if remaining is not None and remaining < 0:
            # THE REQUEST ALONE DOES NOT FIT (#2076): reported, never sent truncated.
            raise AIRequestError(
                f"This request needs about {budget['non_conversation']['tokens']} tokens "
                f"(estimated) before any conversation history, more than the "
                f"{budget['capacity'].get('budget_tokens')} tokens engine profile "
                f"'{task.profile_key}' allows a request; it is not sent truncated.")
        # CONDENSATION (#2086): the segments the reserve would hold that have none are
        # produced first, each timed on its own, the total overhead beside them (owner
        # K5 correction d). No condensation task configured: nothing (C6.2 behaviour).
        condenser = self._condensation_task(task.installation, runtime)
        produced: list[dict[str, Any]] = []
        output_tokens = None if condenser is None else condenser.condensation_output_tokens

        def measure(candidate: Mapping[str, Any]) -> int | None:
            """A candidate context as it is delivered and counted (#2075): the one measure
            of what is chosen, for the reserve (K5) and the selection alike."""
            return AI._estimate(task, len(AI._history_part(candidate)) + len("\n\n"))["tokens"]

        # Each omitted range names the tool that retrieves it, where this run offers the
        # model one (#2085).
        retrieve_with = next((tool.name for tool in toolset.tools()
                              if tool.capability_key == RETRIEVAL_CAPABILITY), None)
        if condenser is not None and (not session.established
                                      or not AI._keeps_session(task)):
            # STABLE SEGMENTS FIRST (#2090): the complete ones after the last stored
            # boundary, at the condensation task's configured size, measured through the
            # one estimate with its engine's factor over the one history rendering.
            conversation.establish_segments(
                condenser.condensation_segment_tokens,
                lambda messages: AI._estimate(
                    condenser, len(AI._history_part({"messages": messages})))["tokens"])
            # K5 STEPS 1-2 (#2092): the segments the reserve holds that have none yet.
            for segment in conversation.wanted_condensations(
                    task.installation, task.task_key, remaining, measure, retrieve_with,
                    output_tokens):
                produced.append(self._condense(condenser, conversation, segment, task,
                                               runtime, run_log, task.run_id))
        supplied["condensation"] = {
            "task": None if condenser is None else condenser.task_key,
            "productions": produced,
            "overhead_ms": round(sum(float(one.get("duration_ms") or 0) for one in produced), 1)}
        # A NEW SESSION, OR AN ENGINE THAT KEEPS NOTHING BETWEEN REQUESTS (#2077), is given
        # the context Rey prepares -- every request, for a stateless engine -- never an
        # update relying on what an engine kept.
        if not session.established or not AI._keeps_session(task):
            if history:
                # Rey chooses what the session is given (#1847): AIConversation.prepare,
                # within the conversation budget, each candidate measured as delivered,
                # with capacity kept for condensed older history (K5, #2092).
                offered = conversation.prepare(
                    task.installation, task.task_key, budget["conversation_budget_tokens"],
                    measure, retrieve_with, output_tokens=output_tokens)
                parts.append(AI._history_part(offered))
                chosen = offered["messages"]
                supplied.update(supplied="whole", messages=len(chosen),
                                omitted=offered["omitted"],
                                message_limit=offered["message_limit"],
                                characters=len(parts[-1]),
                                # WHAT WAS CHOSEN AND WHY THE REST WAS NOT (#2076): the
                                # selected block by its sequences, each omitted range with
                                # its reason, as AIConversation.prepare stated them.
                                selection={
                                    "first_sequence": chosen[0]["sequence"] if chosen else None,
                                    "last_sequence": chosen[-1]["sequence"] if chosen else None,
                                    # A condensation is recorded by its size, never its
                                    # content: evidence never holds what was said.
                                    "omissions": [
                                        {**{key: value for key, value in one.items()
                                            if key != "condensation"},
                                         **({"condensation_characters":
                                             len(one["condensation"])}
                                            if "condensation" in one else {})}
                                        for one in offered.get("omissions") or []]})
                budget["applied"] = remaining is not None
        else:
            unseen = session.unseen(history)
            if unseen:
                parts.append(_UPDATE.format(json.dumps(unseen, indent=2, default=str)))
                supplied.update(supplied="update", messages=len(unseen),
                                characters=len(parts[-1]))
        if supplied["supplied"] in ("whole", "update"):
            # The conversation part as delivered, with its separator, estimated (#2075).
            budget["conversation"] = AI._estimate(task, len(parts[-1]) + len("\n\n"))
        parts.append(prompt)
        return "\n\n".join(parts), seen, supplied

    @staticmethod
    def _continued(task: AITask, session: AISession, seen: int | None) -> None:
        """What a session now has: the conversation as it stood, this run, and -- on an
        engine whose session carries them -- the task's instructions it was given."""
        session.continued(seen, task.run_id,
                          task.task_instructions() if AI._keeps_session(task) else None)

    def _release_session(self, key: Any, session: AISession) -> None:
        """Forget ``session`` under ``key`` and end what its engine holds for it.

        The caller holds the session's lock.
        """
        with self._sessions_lock:
            if self._sessions.get(key) is session:
                del self._sessions[key]
        self._disconnect(session)

    def _disconnect(self, session: AISession) -> None:
        """End a held Claude client, on the loop it lives on."""
        client = session.release_client()
        if client is None or self._loop is None:
            return
        from claude_agent_sdk import ClaudeSDKError

        try:
            self._loop.call(client.disconnect)
        except (ClaudeSDKError, OSError, RuntimeError) as error:
            # The client is gone either way; its end is not the caller's outcome.
            logger.debug("an AI engine session ended uncleanly: %s", error)

    def _held_loop(self) -> Any:
        """The loop held Claude sessions live on, started with the first."""
        from rey_lib.run.async_runtime import Loop

        with self._sessions_lock:
            if self._loop is None:
                self._loop = Loop()
            return self._loop

    def saved_settings(self, control: Any, installation: str) -> dict[str, dict[str, Any]]:
        """The installation's saved settings, by scope, freshly read (#1763).

        Each scope's STATED values -- "default" and each task_key -- as Control holds
        them now. Nothing is remembered: the answer is Control's at this call.
        """
        return _stated_scopes(control.ai_configuration(installation))

    def offered_setting(self, control: Any, installation: str, scope: str, field: str,
                        value: Any) -> Any:
        """One edit of one setting of one scope, validated: the value as it would be kept.

        Nothing is recorded and nothing written: the holder of the edit keeps it, and
        a save persists it. An empty value is no value -- for a task, inheritance of
        the default. An unsaved edit never reaches a task or execution (#1763); only
        its save does.

        Raises:
            AIRequestError: when the field is not an editable setting, or the
                temperature is not a number.
            AISelectionError: when the scope is not one of this installation's,
                or the value names something the configuration does not offer.
        """
        if field not in _EDITABLE_SETTINGS:
            raise AIRequestError(f"AI settings take no editable field {field!r}.")
        if scope not in self.saved_settings(control, installation):
            raise AISelectionError(f"This installation's AI settings hold no scope {scope!r}.")
        if scope != _DEFAULT_SCOPE and field in _DEFAULT_ONLY_SETTINGS:
            raise AIRequestError("Temperature is set on the installation's defaults; "
                                 "every task inherits it.")
        if field == "max_turns" and scope == _DEFAULT_SCOPE and AITask.turn_limit(value) is None:
            raise AIRequestError("The default maximum AI turns must be a positive integer.")
        return self._offered_setting(control, installation, field, value)

    def settings_changes(self, control: Any, installation: str,
                         edits: Mapping[str, Mapping[str, Any]],
                         ) -> dict[str, dict[str, Any]]:
        """What saving ``edits`` must write: each changed scope's STATED values, by column.

        The saved settings are read afresh, so a scope's values are what is saved now
        with only the fields edited changed. Only a scope with an edit that differs
        from them appears, and each with exactly the values stated: an inherited task
        value is written as NULL, never as the default it resolves to. Every edited
        value is validated again before anything is answered, so a refusal precedes
        any write. The holder writes the answer through Control (the default scope
        through ``update_ai_installation_defaults``, a task through
        ``update_ai_installation_task``) and then drops its edits.

        Raises:
            AIRequestError, AISelectionError: as :meth:`offered_setting` does.
        """
        governed = self.saved_settings(control, installation)
        for scope, fields in edits.items():
            if scope not in governed:
                raise AISelectionError(
                    f"This installation's AI settings hold no scope {scope!r}.")
            for field, value in fields.items():
                self.offered_setting(control, installation, scope, field, value)
        stated = self._with_edits(governed, edits)
        return {scope: {_SETTING_SAVED_AS[field]: value for field, value in fields.items()}
                for scope, fields in edits.items() if stated[scope] != governed[scope]}

    def workbench_choices(self, control: Any, installation: str, scope: str = "",
                          profile_key: str = "") -> tuple[dict[str, Any], dict[str, str]]:
        """What a Workbench task is hydrated with on ``scope``, and what it resolved from.

        The first is the choices -- the scope's effective saved settings, plus the
        Workbench's explicit engine ``profile_key`` (#1741), or "" for none; the
        scope's own engine is never made a choice: it resolves at its own level, so
        with no explicit engine the task's saved engine, else the installation's saved
        default, applies. An unsaved engine edit never does (#1760); a save does. The
        second is the saved engines by scope, so a holder that compares both with what
        its held task was made from knows that a save changed it and re-hydrates it.
        The holder owns the task, its lifetime and which scope is selected.
        """
        governed = self.saved_settings(control, installation)
        effective = _effective(governed, scope or _DEFAULT_SCOPE)
        choices = {choice: effective[field] for field, choice in _CHOICE_OF_SETTING.items()
                   if field != "profile_id"}
        choices["profile_key"] = str(profile_key or "")
        engines = {name: str(values.get("profile_id") or "") for name, values in governed.items()}
        return choices, engines

    @staticmethod
    def _with_edits(saved: Mapping[str, Mapping[str, Any]],
                    edits: Mapping[str, Mapping[str, Any]] | None) -> dict[str, dict[str, Any]]:
        """The saved settings with only the explicit ``edits`` applied; neither is changed."""
        stated = deepcopy(dict(saved))
        for scope, fields in (edits or {}).items():
            if scope in stated:
                stated[scope].update(fields)
        return stated

    def _offered_setting(self, control: Any, installation: str, field: str,
                         value: Any) -> Any:
        """One setting's value as the installation's configuration offers it, or a refusal."""
        if field == "max_turns":
            return AITask.turn_limit(value)
        if field == "temperature":
            if value is None or str(value).strip() == "":
                return None
            try:
                return float(value)
            except (TypeError, ValueError) as error:
                raise AIRequestError(f"An AI temperature is a number, not {value!r}.") from error
        chosen = str(value or "").strip()
        if not chosen:
            return ""
        if field == "profile_id" and chosen not in {
                str(row.get("profile_key") or "")
                for row in control.ai_engine_profiles(installation)}:
            raise AISelectionError(f"No AI engine profile is configured as {chosen!r}.")
        if field == "instruction_id" and chosen not in _offered_instructions(
                control.ai_instructions()):
            raise AISelectionError(f"No AI instruction is configured as {chosen!r}.")
        if field == "representation" and chosen not in _ACCESS_MODES:
            raise AISelectionError(f"No data representation is named {chosen!r}.")
        if field == "connection" and chosen not in self._connections:
            raise AISelectionError(f"No connection is offered to AI as {chosen!r}.")
        return chosen

    def execute_task(
        self,
        task: AITask,
        operations: Mapping[str, Operation] | None = None,
        observe: Callable[[AIEvent], None] | None = None,
        *,
        record: Callable[[AIEvent], None] | None = None,
        contextual: Collection[str] = (),
        conversation: AIConversation | None = None,
        retained: str = "",
        evidence: Callable[[AIEvent], None] | None = None,
        runtime: Any = None,
        run_log: Any = None,
    ) -> AIResult:
        """Perform one hydrated unit of work (backlog 1020).

        WITH ``conversation`` Rey's conversation stays the record (#1725, #2077). An
        engine that keeps a session -- the Claude Agent SDK's connected client, resumed
        where its connection settings or tools change -- continues it across requests
        and task changes: a new one (the first request, another engine, a session lost
        to a failure, a conversation reopened) is given the context Rey prepares
        (``AIConversation.prepare``), a held one only what Rey recorded that it has not
        seen. An engine that keeps nothing (Pydantic AI) is given the prepared context
        with every request, and nothing of an earlier run. The current task's saved
        instructions govern each request: on the SDK, whose session keeps a fixed
        task-neutral system prompt, they are carried whole whenever they differ from
        the last carried, and the latest supersede every earlier one; Pydantic AI
        takes them per run. Only the current execution's tools carry a call out.

        WITH ``retained`` an engine session of that name is kept for a stateless
        execution and reset before each one (task selection, #1737): on the SDK, its
        client is kept and cleared; Pydantic AI keeps nothing to reset.

        With ``observe``, the run is streamed and each canonical ``AIEvent`` is
        handed to it as it happens (backlog 1038): started, content as the model
        produces it, each tool call requested and its result, then completed or
        failed. An engine's own events stop here. The observer only relays: its
        first failure is reported once and it is detached for the rest of this
        execution, which continues -- a consumer of the events cannot decide the
        task's outcome.

        ``evidence`` is handed every event the engine gives whether or not the run is
        streamed (#1849): an observer or ``record`` decides streaming, ``evidence``
        never does. Unstreamed, it gets the events the engine produces anyway -- the
        lifecycle, tool calls and results, the engine session, its context and
        compactions -- and no content deltas.

        The task's choices are settled; this runs it once through the execution
        mechanism its engine states (backlog 1136) -- Pydantic AI, or Claude
        tooling on the user's Claude subscription -- and records the outcome
        through the task's own transitions. Opening, closing, the transitions,
        the events and the result are this method's whatever the mechanism; only
        the run itself is the mechanism's private step. The task's governed
        tools are bound here to ``operations`` -- the runtime's
        ``capability_key -> operation`` mapping -- as this execution's
        ``AIToolSet`` (backlog 1023); hydration never supplies them. A granted
        tool whose capability is in ``contextual`` -- the estate's hosted
        capability keys, as the caller classified them -- and that this execution
        does not bind is not offered and does not stop the task; any other unbound
        tool is a configuration error. Synchronous:
        every caller runs on a thread without an event loop, and from inside a
        running loop this refuses rather than starting one of its own.

        Whatever comes back, ``OutputParser`` validates it, and a failure is
        handed back to the model as a correction within this runtime's
        allowance.

        Raises:
            AIRequestError: when the task carries input other than text, or is
                already running -- refused before anything about it changes.
            AIExecutionError: when called inside a running event loop, when the
                session it would continue is held by the execution whose tool call
                runs it (#3142), or a usage limit stops the run.
            AIOutputError: when a structured output never satisfied its contract,
                or the model declined its artifact. An enveloped task whose answer
                stays incompatible after its correction completes instead (#1714):
                its answer is markdown marked UNDELIVERED, for the conversation and
                never its destination.
            AIProviderError: when the engine refused or could not be reached.
            AIConfigurationError: when the engine or the run cannot be set up,
                its execution mechanism is one AI does not run, two of its tools
                share a name, or a tool's capability is bound to nothing and is not
                contextual.
            AICancelled: when :meth:`cancel_task` withdrew the work; the task
                has recorded cancelled (backlog 1039).
        """
        import asyncio
        import uuid
        from datetime import datetime, timezone

        from pydantic_ai import CancellationToken

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise AIExecutionError(
                f"AI task '{task.task_key or '(default)'}' was asked to run inside a "
                "running event loop; execute it from a thread that has none."
            )
        if self._held_by_the_caller(task, conversation, retained):
            # The execution whose tool call this is holds that session, and waits for the
            # call: continuing it here would wait for the caller (#3142).
            raise AIExecutionError(
                f"AI task '{task.task_key or '(default)'}' was asked to continue a session "
                "that the execution making this tool call holds; a tool call runs a task of "
                "its own, on a session of its own or none."
            )
        prompt = self._prompt_of(task)
        # WITH NO STRUCTURED OUTPUT THE MODEL DECLARES WHAT IT PRODUCES (the artifact
        # envelope): asked for here, read back by _parse_task_output, whatever runs it.
        enveloped = not task.output.is_structured()
        envelope = build_envelope_instruction(permitted=task.artifact_types) if enveloped else ""
        prompt += envelope
        schema = (
            task.output.schema if task.output.schema is not None
            else task.output_schema if task.output.kind is AIOutputKind.CONTRACT
            else None
        )

        key = task.task_key or "(default)"
        execution_id = uuid.uuid4().hex
        observers = [sink for sink in (record, observe, evidence) if sink is not None]

        def tell(event: AIEvent) -> None:
            """Notify independent sinks: a broken reader cannot stop durable evidence."""
            if enveloped and event.kind is AIEventKind.CONTENT_DELTA:
                # The text arriving is the envelope, not the answer: the artifact is
                # told once it is complete and validated, never in part.
                return
            for sink in tuple(observers):
                try:
                    sink(event)
                except Exception as exc:  # noqa: BLE001 — canonical execution boundary
                    observers.remove(sink)
                    error = AIExecutionError(f"AI task '{key}': event observer failed", cause=exc)
                    error.__cause__ = exc
                    error.report(f"AI task '{key}' event notification", source=__name__)

        # Fresh for this execution: a cancelled token cancels any later run it
        # is given. Held only while this execution runs, whatever ends it.
        token = CancellationToken()
        with self._running_lock:
            if task.id in self._running:
                raise AIRequestError(f"AI task '{task.id}' is already running.")
            self._running[task.id] = token
            attempts: list[AIAttempt] = []
            self._attempts[task.id] = attempts
        # Registered until this execution leaves, whatever ends it: session setup
        # and lock acquisition included, so nothing failed is left running.
        try:
            session = self._session(task, conversation, retained)
            task.started()
            tell(AIEvent.started(execution_id))
            started = datetime.now(timezone.utc)
            if session is not None:
                # One execution at a time on a session: a request continues the one before.
                session.lock.acquire()
            toolset: AIToolSet | None = None
            try:
                steps = {
                    "pydantic_ai": self._run_pydantic_ai,
                    "claude_agent_sdk": self._run_claude_agent_sdk,
                }
                step = steps.get(task.execution_mechanism)
                if step is None:
                    raise AIConfigurationError(
                        f"AI task '{key}' names execution mechanism "
                        f"'{task.execution_mechanism or '(none)'}', which AI does not run."
                    )
                # What the task's governed connection was composed with, then what
                # this caller binds: the connection selects, the caller may add.
                bound = {
                    **self._connection_operations.get(task.connection, {}),
                    **(operations or {}),
                }
                toolset = AIToolSet(task.tools, bound, contextual, held=session,
                                    cancelled=lambda: token.cancelled, task=task.task_key or "")
                # Streamed only for an observer: without one the run is exactly the
                # unstreamed request it always was.
                try:
                    # What Rey gave the engine's session (#1849), told once the step ends,
                    # answered or not, so it never stands in for the first response.
                    supplied: dict[str, Any] = {"supplied": "none", "reason": "no conversation"}
                    try:
                        seen = None
                        if session is not None and conversation is not None:
                            asked = prompt
                            was_held = session.established
                            prompt, seen, supplied = self._continuing(
                                task, conversation, session, asked, toolset, runtime, run_log)
                            if AI._keeps_session(task):
                                # RETAINED WHILE IT FITS (#2078): the context the engine holds
                                # and the whole next request, against the budget; otherwise the
                                # session is replaced and established again from the context
                                # Rey prepares -- never history resent into a held session.
                                need = AI._held_need(task, session, prompt)
                                reason = session.replacement(session.engine, need)
                                if reason is not None:
                                    self._renew(session)
                                    prompt, seen, supplied = self._continuing(
                                        task, conversation, session, asked, toolset, runtime,
                                        run_log)
                                supplied["session"] = {
                                    "decision": ("renewed" if reason is not None
                                                 else "retained" if was_held else "established"),
                                    "reason": reason, **need}
                        try:
                            # The engine's events always reach the sinks (#1849); only an
                            # observer or record streams the run.
                            output, usage, (tool_calls, tool_results) = step(
                                task, prompt, schema, toolset, token, tell, execution_id,
                                session, streamed=observe is not None or record is not None,
                            )
                        finally:
                            tell(AIEvent.engine_session(execution_id, {
                                "history": supplied,
                                "tools_offered": [tool.name for tool in toolset.tools()],
                                # What Rey submitted, by component (#2043): measured only.
                                "submitted": _measured(lambda: _rey_submission(
                                    task, toolset, prompt, envelope, supplied,
                                    conversing=(task.execution_mechanism == "claude_agent_sdk"
                                                and session is not None
                                                and conversation is not None
                                                and not session.stateless))),
                            }))
                    except BaseException:
                        # A FAILED REQUEST ENDS ITS SESSION ONLY WHERE THE SESSION IS GONE
                        # (#1725): the engine's process or connection lost, or a failure Rey
                        # cannot place. Rey's own refusals -- an output contract never met, a
                        # turn limit, a withdrawal, the engine's error result -- leave the
                        # session as the engine keeps it, with the request in it where it was
                        # delivered.
                        if session is not None:
                            if session.take_breakage():
                                self._release_session(conversation if conversation is not None
                                                      else retained, session)
                            elif conversation is not None and session.take_delivery():
                                self._continued(task, session, seen)
                        raise
                    if session is not None and conversation is not None:
                        self._continued(task, session, seen)
                except AIOutputError as invalid:
                    # THE CONTRACT GOVERNS DELIVERY, NOT WHETHER THE READER IS ANSWERED
                    # (#1714): an enveloped answer still incompatible after its correction
                    # reaches the conversation as markdown saying why, never its destination.
                    if not enveloped or not attempts or not attempts[-1].raw_output:
                        raise
                    output = _undelivered(task, attempts[-1])
                    # What the engine measured is kept (#1754); unknown when it gave none.
                    usage = getattr(invalid, "usage", None) or AIUsage()
                    tool_calls, tool_results = (), ()
                else:
                    # A DECLINED ARTIFACT IS A FAILED TASK, never a completed one: the
                    # model's REJECTED note is its refusal, said as the task's failure.
                    declined = rejection_reason_from_notes(list(output.notes))
                    if declined is not None:
                        self._attempt(task, failed=True, error=f"declined: {declined}",
                                      raw_output=output.raw)
                        refusal = AIOutputError(f"AI task '{key}' declined: {declined}")
                        # The engine measured this answer; its consumption goes with it.
                        refusal.usage = usage
                        raise refusal
                    self._attempt(task, raw_output=output.raw)
            except AICancelled as withdrawn:
                # A withdrawal, not a fault: the task records it as its own outcome
                # and nothing is reported at ERROR. It names this execution (#1748 S2).
                withdrawn.execution_id = execution_id
                withdrawn.account = toolset.account() if toolset else None
                task.cancelled()
                tell(AIEvent.cancelled(execution_id))
                raise
            except AIError as error:
                # The tries go with the failure, so its record keeps what was answered,
                # and so does the execution it ended (#1748 S2).
                error.attempts = tuple(attempts)
                error.execution_id = execution_id
                error.account = toolset.account() if toolset else None
                task.failed(str(error))
                tell(AIEvent.failed(execution_id, str(error)))
                raise
            except Exception as cause:
                error = AIExecutionError(f"AI task '{key}' execution failed.", cause=cause)
                error.attempts = tuple(attempts)
                error.execution_id = execution_id
                # What the engine measured before the unexpected failure (#1748 S2).
                error.usage = getattr(cause, "usage", None)
                error.account = toolset.account() if toolset else None
                task.failed(str(error))
                tell(AIEvent.failed(execution_id, str(error)))
                raise error from cause
            else:
                result = AIResult(
                    output=output,
                    evidence=AIEvidence(metadata={"account": toolset.account()}),
                    execution=AIExecutionInfo(
                        execution_id=execution_id,
                        profile_id=task.profile_key,
                        provider=task.provider,
                        model=task.model_identifier,
                        instruction_id=task.instruction_key,
                        started_at=started.isoformat(),
                        ended_at=datetime.now(timezone.utc).isoformat(),
                        attempts=tuple(attempts),
                        finish_reason=AIFinishReason.COMPLETED,
                    ),
                    usage=usage,
                    # The run's tool exchange, as the engine reported it, whether or
                    # not anyone observed the run: beside the payload, never in it.
                    tool_calls=tool_calls,
                    tool_results=tool_results,
                )
                task.answered(result)
                tell(AIEvent.completed(execution_id, result))
                return result
            finally:
                # Inside another execution's tool call, however this one ended.
                if toolset is not None:
                    toolset.report()
                if session is not None:
                    session.lock.release()
        finally:
            with self._running_lock:
                del self._running[task.id]
                del self._attempts[task.id]

    def execute_recorded(
        self,
        task: AITask,
        operations: Mapping[str, Operation] | None = None,
        evidence: Any = None,
        *,
        source: Mapping[str, Any] | None = None,
        source_record_type: str = "",
        runtime: Any = None,
        observe: Callable[[AIEvent], None] | None = None,
        contextual: Collection[str] = (),
        conversation: AIConversation | None = None,
        retained: str = "",
    ) -> AIResult:
        """Run ``task`` as :meth:`execute_task` does, recording what was sent and what
        came back under the parent its caller supplied (#1305).

        ``conversation`` and ``retained`` are :meth:`execute_task`'s: the engine
        session the execution continues (#1725, #1737).

        The task's ``origin_id`` is the calling application's place -- its run, the
        record a new record is parented to, its nesting and correlation. With one,
        and ``evidence`` (the run log of the process executing, the vehicle only),
        this records before the engine is called the package it is sent -- the
        task's contract beside ``source``, the record the application sent, in the
        structure the finalization stage used to write -- and, when the run ends,
        its result (LLM_INTERPRETATION for the log interpretation, LLM_ANALYSIS_RESULT
        for any other task) or its failure or cancellation (LLM_ANALYSIS_FAILURE).
        Every record is that caller's run's: ``RunLog.append_under``.

        The canonical PhaseTimeline partitions this execution's package preparation,
        model/adapter time and tool-request-to-result waiting. Parallel tool waits
        form one interval, never a sum that double-counts overlap. This is a task
        execution's timing inside its existing result/failure record, not the
        hosting process's RUN_PHASES partition. first_activity_ms is the first
        observable content, artifact or tool request; an unstreamed execution gives
        no content, so it is known there only from a tool request, and it does not
        claim provider first-token time (envelope text is buffered by the existing
        execution boundary). Every timing fact is collected whether or not the
        execution is observed, streamed, has tools or succeeds (#1849).
        The timing's ``engine_session`` states the session the execution ran on: the
        history Rey supplied (whole, update or none, with its size), the tools offered,
        and from the engine whether its session was single, established, continued,
        cleared or resumed, and its identity.
        An engine's compaction of its execution context is a ``compaction`` phase of
        its own (#1849), and the timing's ``engine_context`` keeps what the engine
        stated: its context before and after the request, its limit and compaction
        threshold, and each compaction's start, end, elapsed time and stated sizes.
        Anything not stated is listed unavailable; compaction token consumption
        always is.

        Tool executions also journal canonical lifecycle/call/result events as
        INFO records, incrementally, so failure does not discard the exchange.
        These use the caller's parent when supplied, otherwise the hosting
        application's own RunLog, linked by task_run_id and execution_id.
        They are independent of the live presentation observer.

        WITHOUT AN ORIGIN THE SAME EVIDENCE IS RECORDED (#1344): the package, the
        result or the failure go to the hosting application's own RunLog, as the
        traces do -- never under a parent made up for them -- each carrying the
        task_run_id (and the result its execution_id) that joins it to its task run.
        An origin that is not an execution context is refused before the engine is called,
        and so is a call with no ``evidence`` (#1753): every LLM execution passes
        through the governed execution evidence, so none runs unrecorded. A
        write that fails is reported by the run log and changes nothing here: the
        answer, the events and the raised error are what ``execute_task`` gives.
        ``runtime`` only resolves the paths of the references the task's contract
        declares.

        Raises:
            AIRequestError: When the origin is malformed or incomplete, or no
                ``evidence`` is given; and as ``execute_task`` does.
            AIError, AICancelled: As ``execute_task`` does, after the failure or
                cancellation has been recorded.
        """
        from rey_lib.ai import evidence as recording
        from rey_lib.logs.phase_timeline import PhaseTimeline
        import time

        parent = recording.origin_of(task)
        if evidence is None:
            # No run log, no record: refused before the engine, never run unrecorded.
            raise AIRequestError(
                f"AI task '{task.task_key or '(default)'}' has no run log to record its "
                "execution in; an LLM execution is never run unrecorded.")
        started = time.monotonic()
        phases = PhaseTimeline(started=started, phase="package")
        pending_tools: set[str] = set()
        first_activity_ms: int | None = None
        # The engine's execution context (#1849): its readings before and after the
        # request, and each compaction it reported, timed on this execution's clock.
        context: dict[str, dict[str, Any]] = {}
        compactions: list[dict[str, Any]] = []
        compacting_since: int | None = None
        # The engine session it ran on: Rey's and the engine's facts, merged (#1849).
        session_facts: dict[str, Any] = {}

        def engine_session() -> dict[str, Any]:
            """The session facts told; any not told is named unavailable."""
            return {**session_facts,
                    "unavailable": [name for name in _SESSION_STATED
                                    if name not in session_facts]}

        def engine_context() -> dict[str, Any]:
            """What the engine stated about its execution context. A measurement it
            did not state is named unavailable, never estimated; it never states
            what a compaction itself consumed."""
            before, after = context.get("before") or {}, context.get("after") or {}
            # A compaction the engine began and never reported ending stays visible.
            reported = compactions + ([{"started_ms": compacting_since, "result": "not ended"}]
                                      if compacting_since is not None else [])
            stated = {
                "limit_tokens": after.get("limit_tokens", before.get("limit_tokens")),
                "compaction_threshold_tokens": after.get(
                    "compaction_threshold_tokens", before.get("compaction_threshold_tokens")),
                "compaction_enabled": after.get(
                    "compaction_enabled", before.get("compaction_enabled")),
                "before_tokens": before.get("tokens"),
                "after_tokens": after.get("tokens"),
            }
            reading_failed = {moment: reading["unavailable"]
                              for moment, reading in context.items() if "unavailable" in reading}
            return {**{name: value for name, value in stated.items() if value is not None},
                    "compactions": reported,
                    "unavailable": [name for name, value in stated.items() if value is None]
                    + ["compaction_tokens_consumed"],
                    **({"reading_failed": reading_failed} if reading_failed else {})}

        def timing() -> dict[str, Any]:
            phases.finish()
            return {"phases": phases.phases(), "total_ms": phases.total_ms(),
                    "unattributed_ms": phases.unattributed_ms(),
                    "first_activity_ms": first_activity_ms,
                    "engine_session": engine_session(),
                    "engine_context": engine_context()}

        def trace(event: AIEvent) -> None:
            nonlocal first_activity_ms, compacting_since
            elapsed_ms = int((time.monotonic() - started) * 1000)
            if first_activity_ms is None and event.kind in {
                AIEventKind.CONTENT_DELTA, AIEventKind.STRUCTURED_DELTA,
                AIEventKind.TOOL_CALL_REQUESTED, AIEventKind.ARTIFACT_PRODUCED,
            }:
                first_activity_ms = elapsed_ms
            if event.kind == AIEventKind.CONTEXT_MEASURED:
                context.update(event.metadata)
            elif event.kind == AIEventKind.ENGINE_SESSION:
                session_facts.update(event.metadata)
            elif event.kind == AIEventKind.COMPACTION_STARTED:
                # Compaction is its own phase, never counted as the model's request time.
                compacting_since = elapsed_ms
                phases.enter("compaction")
            elif event.kind == AIEventKind.COMPACTION_ENDED:
                stated = dict(event.metadata)
                compactions.append({
                    **({"started_ms": compacting_since, "ended_ms": elapsed_ms,
                        "elapsed_ms": elapsed_ms - compacting_since}
                       if compacting_since is not None else {"ended_ms": elapsed_ms}),
                    **stated,
                    "unavailable": [name for name in _COMPACTION_STATED if name not in stated]
                    + ["tokens_consumed"],
                })
                if compacting_since is not None:
                    phases.enter("tool_wait" if pending_tools else "model")
                compacting_since = None
            if event.tool_call is not None:
                if not pending_tools:
                    phases.enter("tool_wait")
                pending_tools.add(event.tool_call.id)
            elif event.tool_result is not None:
                pending_tools.discard(event.tool_result.call_id)
                if not pending_tools and phases.active_phase() == "tool_wait":
                    phases.enter("model")
            if not task.tools:
                return
            payload = recording.trace_of(task, event, task_run_id=task.run_id)
            if payload is None:
                return
            payload["elapsed_ms"] = elapsed_ms
            fields = {"record_group": "results", "ai_trace": payload}
            if parent is not None:
                evidence.append_under(parent, "INFO", message="AI execution trace", **fields)
            else:
                # With no caller parent, the hosting application's own RunLog
                # remains the owner; task_run_id links its INFO to the task run.
                evidence.append("INFO", message="AI execution trace", **fields)

        # THE TRACE ALWAYS SEES THE EXECUTION (#1849), whoever observes it and whether
        # or not the task has tools: as ``record`` for a task with tools (which streams
        # it, so its calls are journaled as they happen, as before), as ``evidence``
        # otherwise (which never streams it). The streamed/unstreamed choice is
        # unchanged; an unstreamed run gives no content, so first_activity_ms is known
        # only from what the engine does give.
        tracing = {"record": trace} if task.tools else {"evidence": trace}
        observer = observe

        def record(record_type: str, **fields: Any) -> None:
            # Under the caller's place when it gave one; otherwise the hosting
            # application's own run, as the traces are (#1344).
            if parent is not None:
                evidence.append_under(parent, record_type, record_group="results", **fields)
            else:
                evidence.append(record_type, record_group="results", **fields)

        record(recording.PACKAGE_RECORD,
               **recording.package_of(task, source, source_record_type, runtime,
                                      task_run_id=task.run_id))
        phases.enter("model")
        try:
            result = self.execute_task(task, operations, observe=observer, **tracing,
                                       **({"contextual": contextual} if contextual else {}),
                                       **({"conversation": conversation}
                                          if conversation is not None else {}),
                                       **({"retained": retained} if retained else {}),
                                       runtime=runtime, run_log=evidence)
        except AICancelled as withdrawn:
            record(recording.FAILURE_RECORD,
                   **recording.failure_of(task, "cancelled", str(withdrawn),
                                          task_run_id=task.run_id,
                                          execution_id=getattr(withdrawn, "execution_id", ""),
                                          usage=getattr(withdrawn, "usage", None),
                                          account=getattr(withdrawn, "account", None)),
                   timing=timing())
            raise
        except AIError as error:
            record(recording.FAILURE_RECORD,
                   **recording.failure_of(task, "failed", str(error),
                                          getattr(error, "attempts", ()),
                                          task_run_id=task.run_id,
                                          execution_id=getattr(error, "execution_id", ""),
                                          usage=getattr(error, "usage", None),
                                          account=getattr(error, "account", None)),
                   timing=timing())
            raise
        record_type = (recording.INTERPRETATION_RECORD
                       if task.task_key == recording.INTERPRETATION_TASK
                       else recording.RESULT_RECORD)
        record(record_type, **recording.result_of(task, result, task_run_id=task.run_id), timing=timing())
        return result

    def _run_pydantic_ai(
        self,
        task: AITask,
        prompt: str,
        schema: dict[str, Any] | None,
        toolset: AIToolSet,
        token: Any,
        tell: Callable[[AIEvent], None] | None,
        execution_id: str,
        session: AISession | None = None,
        streamed: bool = True,
    ) -> tuple[AIOutput, AIUsage, tuple[tuple[AIToolCall, ...], tuple[AIToolResult, ...]]]:
        """Run one execution through Pydantic AI: :meth:`execute_task`'s step.

        NOTHING IS CARRIED BETWEEN RUNS (#2077): a stateless engine is given, with each
        request, the conversation context Rey prepared (AIConversation.prepare, through
        ``_continuing``) and no message list of an earlier run -- so history Rey omitted
        is never brought back by the engine. Within the run, its own tool calls, tool
        results and corrections continue as the library runs them. ``session`` is the
        conversation's execution lock and bookkeeping (``execute_task``); nothing of the
        engine's is kept in it. Instructions, tools and output belong to this run's
        agent, as always: the current task's alone.

        Builds the task's model, runs it once and returns the validated output,
        what it used, and its tool exchange -- each function tool call and its
        result, read from the run's own messages, so it is kept whether or not
        the run was streamed. Unstreamed, that same reading is what ``tell`` is
        told of the tools (#2487): each call and result in order, except the
        answer given through an output tool the response's own request offered.
        Every failure leaves as its AIError.

        STRUCTURED OUTPUT IS ONE CONTRACT FOR EVERY ENGINE (#1344): Pydantic AI's
        tool-based output -- the answer is a ``final_result`` tool beside the task's
        own tools -- with a direct text answer also allowed, so the model chooses
        (``tool_choice`` auto) and no engine response format is sent. A response
        format is never asked for: measured on Ollama, a JSON-schema or JSON-object
        format stopped the model calling the task's tools at all. Either answer, the
        tool's or the text, is validated by ``OutputParser`` against the governed
        schema; a rejection goes back to the model as ``ModelRetry`` within the
        validation allowance, and an answer that never satisfies it is refused. The
        engine's profile decides nothing here.

        Raises:
            AICancelled: when ``token`` was cancelled. A synchronous tool call
                already in progress is not interrupted; its owner finishes it
                and the result is discarded.
            AIConfigurationError, AIExecutionError, AIOutputError,
            AIProviderError: as :meth:`execute_task` states them.
        """
        import asyncio
        import pydantic_ai
        from pydantic_ai.capabilities import Hooks
        from pydantic_ai import (
            Agent,
            ModelRetry,
            RunCancelled,
            StructuredDict,
            ToolOutput,
            UsageLimits,
            capture_run_messages,
        )
        from pydantic_ai.exceptions import (
            IncompleteToolCall,
            ModelAPIError,
            ModelHTTPError,
            UnexpectedModelBehavior,
            UsageLimitExceeded,
            UserError,
        )
        from pydantic_ai.messages import (
            ModelResponse,
            RetryPromptPart,
            ToolCallPart,
            ToolReturnPart,
        )

        key = task.task_key or "(default)"

        async def relay(_context: Any, events: Any) -> None:
            """Pydantic AI's events for this run, told as canonical AIEvents."""
            async for event in events:
                translated = self._translated(execution_id, event)
                if translated is not None and tell is not None:
                    tell(translated)

        exchanged: Any = ()
        # Each response the engine gave, kept with the names of the output tools its own
        # request offered (#2487): Pydantic AI's statement of which calls are the answer.
        # One entry per response; one request's names are never applied to another.
        offered: list[tuple[ModelResponse, set[str]]] = []

        def consumed() -> AIUsage:
            """What the responses kept so far measured (#1754, #1748 S2): their token
            counts added field by field -- never the library's cost -- unknown with none."""
            return _accumulated([_pydantic_usage(message.usage) for message in exchanged or ()
                                 if isinstance(message, ModelResponse)])

        def output_limited(messages: Any, cause: BaseException | None = None) -> AIExecutionError:
            """The run stopped at the task's output limit (#2130): a failed execution.

            The incomplete answer is kept as a failed try (``_keep_responses``); it is
            never an answer, and it is not sent back for correction.
            """
            message = (f"AI task '{key}' reached its output limit of "
                       f"{task.output_limit_tokens} tokens; its answer is incomplete.")
            self._keep_responses(task, messages, message)
            limited = AIExecutionError(message, cause=cause)
            # What every response measured, the cut-off one included: the hook sees it
            # before the run's own messages hold it.
            responses = [one for one in exchanged or () if isinstance(one, ModelResponse)]
            responses += [one for one in messages or () if isinstance(one, ModelResponse)
                          and not any(one is kept for kept in responses)]
            limited.usage = _accumulated([_pydantic_usage(one.usage) for one in responses])
            return limited

        def stop_at_limit(_context: Any, *, request_context: Any,
                          response: ModelResponse) -> ModelResponse:
            """Each response as the engine gave it (#2130): one it cut off at the output
            limit ends the run here, before any validation or correction is asked for --
            a text answer and a structured one alike. Each is kept with the output tools
            its own request offered (#2487)."""
            offered.append((response, {tool.name for tool in
                                       request_context.model_request_parameters.output_tools}))
            if response.finish_reason == "length":
                raise output_limited([response])
            return response

        def timed_out(error: BaseException) -> bool:
            """Whether a transport failure was the request's timeout (#2130): Python's
            own TimeoutError in its cause chain, whatever transport library raised it."""
            seen: BaseException | None = error
            while seen is not None:
                if isinstance(seen, TimeoutError):
                    return True
                seen = seen.__cause__ or seen.__context__
            return False

        try:
            model = self._model(task.model_identifier, task.base_url, task.credential_ref,
                                task.model_profile)
            output_type: Any = str
            if task.output.is_structured() and schema is not None:
                # The answer as a tool, or as text: both validated against the schema.
                output_type = [ToolOutput(StructuredDict(schema, name="answer")), str]
            agent = Agent(
                model,
                output_type=output_type,
                instructions=task.system_instructions() or None,
                tools=toolset.pydantic_tools(),
                retries={
                    "output": _MAX_OUTPUT_CORRECTIONS,
                    "tools": _MAX_TOOL_CORRECTIONS,
                },
                # The output limit is final (#2130): a response cut off at it ends the run.
                capabilities=[Hooks(after_model_request=stop_at_limit)],
            )

            @agent.output_validator
            def _satisfies(answer: Any) -> Any:
                """Rey's validation, the model told what was wrong when it fails."""
                try:
                    self._parse_task_output(task, schema, answer)
                except AIOutputError as invalid:
                    raise ModelRetry(str(invalid)) from invalid
                return answer

            settings: dict[str, Any] = {}
            if task.temperature is not None:
                settings["temperature"] = task.temperature
            if task.timeout_seconds is not None:
                settings["timeout"] = task.timeout_seconds
            # The output limit the task states (#2130), enforced by the engine.
            if task.output_limit_tokens is not None:
                settings["max_tokens"] = task.output_limit_tokens
            # Pydantic AI's first-run banner goes to stderr only; it is kept off
            # entirely so no Rey process ever carries it.
            pydantic_ai.BANNER_ENABLED = False
            logger.debug(
                "executing AI task %s on %s (instruction %s, output %s)",
                key, task.model_identifier,
                task.instruction_key or "(none)",
                "tool or text" if isinstance(output_type, list) else "text",
            )
            # The synchronous SDK entry uses the current loop. Own that loop
            # explicitly instead of relying on deprecated implicit creation.
            # The run's messages are kept while it runs, so a run that fails still
            # leaves every response the model gave (_keep_responses).
            with asyncio.Runner() as runtime, capture_run_messages() as exchanged:
                runtime.get_loop()
                run = agent.run_sync(
                    prompt,
                    model_settings=settings or None,
                    usage_limits=UsageLimits(request_limit=task.max_turns),
                    # Streamed only where asked (#1849): ``tell`` alone never streams.
                    event_stream_handler=relay if tell is not None and streamed else None,
                    cancellation_token=token,
                )
            used = _pydantic_usage(run.usage)
            try:
                output = self._parse_task_output(task, schema, run.output)
            except AIOutputError as invalid:
                # What was consumed goes with the refusal (#1754), as the tries do.
                invalid.usage = used
                raise
        except RunCancelled as withdrawn:
            cancelled = AICancelled(f"AI task '{key}' was cancelled.", cause=withdrawn)
            # What was consumed before the withdrawal goes with it (#1748 S2).
            cancelled.usage = consumed()
            raise cancelled from withdrawn
        except UserError as error:
            raise AIConfigurationError(
                f"AI task '{key}' could not be run.", cause=error,
            ) from error
        except UsageLimitExceeded as error:
            limited = AIExecutionError(
                f"AI task '{key}' reached a usage limit.", cause=error,
            )
            limited.usage = consumed()
            raise limited from error
        except IncompleteToolCall as error:
            # A structured answer cut off at the output limit (#2130).
            raise output_limited(exchanged, error) from error
        except UnexpectedModelBehavior as error:
            self._keep_responses(task, exchanged, str(error))
            retry = error.__cause__
            refused = getattr(retry, "__cause__", None)
            if isinstance(retry, ModelRetry) and isinstance(refused, AppError) and not isinstance(refused, AIOutputError):
                exhausted = AIExecutionError(
                    f"AI task '{key}' exhausted its tool-correction allowance: {refused}",
                    cause=error,
                )
                exhausted.usage = consumed()
                raise exhausted from error
            refusal = AIOutputError(
                f"AI task '{key}' produced no output that satisfies its contract.",
                cause=error,
            )
            # The run ended without its own total: the responses it kept carry what
            # each request consumed (#1754).
            refusal.usage = consumed()
            raise refusal from error
        except ModelAPIError as error:
            # What the transport says happened (#2130): an HTTP status the engine
            # answered with, the request's timeout, or the engine not reached.
            if isinstance(error, ModelHTTPError):
                stated = (f"The engine for AI task '{key}' answered with HTTP status "
                          f"{error.status_code}.")
            elif timed_out(error):
                stated = (f"The engine for AI task '{key}' did not answer within its "
                          f"timeout of {task.timeout_seconds} seconds.")
            else:
                stated = f"The engine for AI task '{key}' refused or could not be reached."
            unreached = AIProviderError(stated, cause=error)
            unreached.usage = consumed()
            raise unreached from error
        except Exception as unexpected:
            # Any other failure keeps what the responses so far measured (#1748 S2),
            # unless it already carries its own; it is raised unchanged.
            if getattr(unexpected, "usage", None) is None:
                unexpected.usage = consumed()
            raise
        finally:
            # The run's tool exchange, from its own messages in their order, read once
            # whatever ended the run -- as _translated states it for an observer: a
            # result is failed where the owner refused the call (ToolFailed) or it was
            # sent back for correction (ModelRetry). An output correction answers no
            # tool call. Unstreamed, the same reading is what ``tell`` is told (#2487):
            # each call and result in order, except those addressed to an output tool
            # the request behind that response offered -- the answer, consumed as the
            # task's contract states. A result takes the names of the response whose
            # call it answers; a response with no names kept hides nothing.
            calls: list[AIToolCall] = []
            results: list[AIToolResult] = []
            answer_tools: set[str] = set()
            for message in exchanged:
                if isinstance(message, ModelResponse):
                    answer_tools = next((names for kept, names in offered if kept is message),
                                        set())
                for part in getattr(message, "parts", ()):
                    event: AIEvent | None = None
                    if isinstance(part, ToolCallPart):
                        calls.append(AIToolCall(id=part.tool_call_id, name=part.tool_name,
                                                arguments=part.args_as_dict()))
                        event = AIEvent.tool_requested(execution_id, calls[-1])
                    elif isinstance(part, RetryPromptPart) and part.tool_name:
                        results.append(AIToolResult(call_id=part.tool_call_id, failed=True,
                                                    message=str(part.content)))
                        event = AIEvent.tool_accepted(execution_id, results[-1])
                    elif isinstance(part, ToolReturnPart):
                        failed = getattr(part, "outcome", "") == "failed"
                        results.append(AIToolResult(
                            call_id=part.tool_call_id,
                            value=None if failed else part.content,
                            failed=failed,
                            message=str(part.content) if failed else "",
                        ))
                        event = AIEvent.tool_accepted(execution_id, results[-1])
                    if (event is not None and tell is not None and not streamed
                            and part.tool_name not in answer_tools):
                        tell(event)
            exchange = (tuple(calls), tuple(results))
            if tell is not None:
                # Each model call, answered or not (#2043): measurements only.
                tell(AIEvent.engine_session(execution_id, {
                    "state": "fresh",
                    "engine_retains": "nothing between runs: each run is sent the request "
                                      "with the context Rey prepared; within the run each "
                                      "call is sent the instructions, the tools and the "
                                      "run's own message list",
                    "model_calls": _measured(lambda: _pydantic_calls(list(exchanged or ()))),
                }))
        return output, used, exchange

    def _run_claude_agent_sdk(
        self,
        task: AITask,
        prompt: str,
        schema: dict[str, Any] | None,
        toolset: AIToolSet,
        token: Any,
        tell: Callable[[AIEvent], None] | None,
        execution_id: str,
        session: AISession | None = None,
        streamed: bool = True,
    ) -> tuple[AIOutput, AIUsage, tuple[tuple[AIToolCall, ...], tuple[AIToolResult, ...]]]:
        """Run one execution through Claude tooling: :meth:`execute_task`'s step.

        WITH ``session`` THE CLIENT IS KEPT (#1725, #1737), connected on AI's held loop,
        and continued while this execution's connection is the one it was made with:
        model, system prompt, tools, output schema, effort, turn limit. Any of them
        changed, it reconnects with the SDK's ``resume`` -- the same session, the
        current settings and tools, nothing of the previous connection's. A
        conversation's session has a fixed task-neutral system prompt (the task's
        instructions travel in the request, ``_continuing``); a retained stateless one
        has the task's instructions as today and is cleared before each execution.
        Its tools carry each call out through the current execution's set.

        The Claude Agent SDK drives the Claude CLI, which authenticates with
        the user's Claude subscription (backlog 1136). The CLI is isolated to
        this task: none of Claude Code's own tools (no file read, write, listing
        or shell), none of its settings files or other MCP servers, and
        every tool call not pre-approved refused; only the task's governed tools
        served in-process, its contract as the whole system prompt, and the
        budget's turn limit. Rey supplies
        no credential: the CLI authenticates as it is logged in, and its
        environment is neither inspected nor changed here. The engine's
        temperature and timeout are not settings this mechanism takes.

        ``OutputParser``'s rejection is sent back in the same session as the
        next message, at most the validation allowance's number of times.
        ``token`` is watched while the session runs and its cancellation
        interrupts the CLI. Its tool exchange is every tool block the session
        received, translated as for an observer and kept whether or not there
        is one.

        Raises:
            AICancelled: when ``token`` was cancelled. A synchronous tool call
                already in progress is not interrupted; its owner finishes it
                and the result is discarded.
            AIConfigurationError: when the ``claude`` extra or the CLI is not
                installed here.
            AIExecutionError: when the turn limit stopped the session.
            AIOutputError: when no answer satisfied the contract.
            AIProviderError: when the CLI refused or could not be reached.
        """
        import asyncio

        key = task.task_key or "(default)"
        try:
            from claude_agent_sdk import (
                AssistantMessage,
                ClaudeAgentOptions,
                ClaudeSDKClient,
                CLIConnectionError,
                CLINotFoundError,
                ProcessError,
                ResultMessage,
                ToolResultBlock,
                ToolUseBlock,
                UserMessage,
                create_sdk_mcp_server,
            )
        except ImportError as missing:
            raise AIConfigurationError(
                f"AI task '{key}' runs through Claude tooling, and rey_lib's 'claude' "
                "extra is not installed.", cause=missing,
            ) from missing

        structured = task.output.is_structured() and schema is not None
        conversing = session is not None and not session.stateless
        if session is not None:
            # The calls of a held session are carried out by the current execution.
            session.holds(toolset)
        tools = toolset.sdk_tools(
            current=(lambda: session.toolset) if session is not None else None)
        system_prompt = ("\n\n".join(part for part in (
                             _SESSION_SYSTEM_PROMPT, task.system_wide_instructions()) if part)
                         if conversing else task.system_instructions() or None)
        launcher, cli = _headless_claude(key)
        options = ClaudeAgentOptions(
            # THE CLI GETS AN EXPLICITLY ALLOWED ENVIRONMENT (#1647): the SDK merges
            # the whole parent environment -- Rey's credentials and secrets -- into the
            # CLI's and cannot replace it, so the SDK starts Rey's launcher, which execs
            # the real CLI with only the names it allows. Rey's credentials stay here,
            # where the governed tools run.
            cli_path=launcher,
            env={_HEADLESS_CLI_VARIABLE: cli},
            model=task.model_identifier,
            system_prompt=system_prompt,
            tools=[],
            setting_sources=[],
            mcp_servers=(
                {_CLAUDE_TOOL_SERVER: create_sdk_mcp_server(_CLAUDE_TOOL_SERVER, tools=tools)}
                if tools else {}
            ),
            allowed_tools=[f"mcp__{_CLAUDE_TOOL_SERVER}__{tool.name}" for tool in tools],
            # THE MODEL HAS NO DIRECT ACCESS TO THE ESTATE: no built-in tool (tools=[]),
            # every call not pre-approved refused rather than judged (dontAsk), and no
            # MCP server but the task's own -- none from user or project
            # configuration. Files are reached only through governed tools.
            permission_mode="dontAsk",
            extra_args={"strict-mcp-config": None},
            max_turns=task.max_turns,
            output_format={"type": "json_schema", "schema": schema} if structured else None,
            # Partial messages only where the run is streamed (#1849); every other
            # message the engine gives reaches ``tell`` either way.
            include_partial_messages=tell is not None and streamed,
            # THE PROFILE'S REASONING EFFORT (#1741), as hydration validated it against
            # the installed SDK; a profile stating none passes none, as before.
            **({"effort": task.effort} if task.effort else {}),
        )

        async def withdraw(client: Any) -> None:
            """Interrupt the session once the execution's token is cancelled."""
            while not token.cancelled:
                await asyncio.sleep(0.05)
            await client.interrupt()

        async def converse(client: Any) -> tuple[AIOutput, AIUsage]:
            """Ask, then correct in the same session until the answer is valid."""
            corrections = _MAX_OUTPUT_CORRECTIONS
            # Each query's own usage (#1754): the SDK reports it per query, so the
            # correction queries are added to the first, never re-read as a total.
            # Held beside the run, so a failure the session raises keeps it (#1748 S2).
            queries = measured
            queries.clear()
            used = AIUsage()
            message = prompt
            calls.clear()
            results.clear()
            while True:
                await client.query(message)
                if session is not None:
                    session.mark_delivered()
                outcome: Any = None
                async for item in client.receive_response():
                    if isinstance(item, ResultMessage):
                        outcome = item
                        _measured(lambda: per_query(item))
                        continue
                    _measured(lambda: per_call(item))
                    for event in self._sdk_translated(execution_id, item):
                        # Kept for the result; told only to an observer.
                        if event.tool_call is not None:
                            calls.append(event.tool_call)
                        if event.tool_result is not None:
                            results.append(event.tool_result)
                        if tell is not None:
                            tell(event)
                # A failure takes what the queries before it measured (#1748 S2):
                # the queries reported so far, unknown where none has.
                if token.cancelled:
                    if outcome is not None:
                        # The interrupted query still reported what it consumed.
                        queries.append(_sdk_usage(outcome.usage))
                        used = _accumulated(queries)
                    cancelled = AICancelled(f"AI task '{key}' was cancelled.")
                    cancelled.usage = used
                    raise cancelled
                if outcome is None:
                    unanswered = AIProviderError(
                        f"The engine for AI task '{key}' ended without a result."
                    )
                    unanswered.usage = used
                    raise unanswered
                queries.append(_sdk_usage(outcome.usage))
                used = _accumulated(queries)
                if outcome.session_id:
                    engine_session["session_id"] = outcome.session_id
                if session is not None and outcome.session_id:
                    # The engine's own session identity: what a reconnection resumes.
                    session.identified(outcome.session_id)
                if outcome.is_error:
                    if outcome.subtype == "error_max_turns":
                        limited = AIExecutionError(f"AI task '{key}' reached a usage limit.")
                        limited.usage = used
                        raise limited
                    # The engine's own reason is its result text; it is the diagnosis.
                    reason = f": {outcome.result}" if outcome.result else ""
                    if str(outcome.result or "").lstrip().lower().startswith("not logged in"):
                        # NOT LOGGED IN IS SAID AS SUCH (#3005): the CLI states it as its
                        # result text, under a result subtype that says nothing of it.
                        refused = AIProviderError(
                            _NOT_LOGGED_IN.format(
                                engine=task.profile_key or task.model_identifier, key=key,
                                cli=cli),
                            cause=outcome.result,
                        )
                    else:
                        refused = AIProviderError(
                            f"The engine for AI task '{key}' refused or could not be reached "
                            f"({outcome.subtype}){reason}",
                            cause=outcome.result,
                        )
                    refused.usage = used
                    raise refused
                answer = (
                    outcome.structured_output
                    if structured and outcome.structured_output is not None
                    else outcome.result or ""
                )
                try:
                    return self._parse_task_output(task, schema, answer), used
                except AIOutputError as invalid:
                    if corrections <= 0:
                        refusal = AIOutputError(
                            f"AI task '{key}' produced no output that satisfies its "
                            "contract.", cause=invalid,
                        )
                        # Every query's consumption goes with the refusal (#1754).
                        refusal.usage = used
                        raise refusal from invalid
                    corrections -= 1
                    message = str(invalid)

        async def reading(client: Any) -> dict[str, Any]:
            """The engine's own reading of its execution context, or why it gave none."""
            try:
                stated = await client.get_context_usage()
            # A MEASUREMENT NEVER DECIDES THE OUTCOME (#2352 F5/V08). The SDK raises a plain
            # Exception, not a ClaudeSDKError, when the control request behind this reading
            # times out. Exception is caught here, and only here, by the owner's
            # authorization (2026-12-23): a failed reading is unavailable, and the
            # execution's own outcome stands. BaseException is never caught: a task
            # cancellation is not suppressed.
            except Exception as error:  # noqa: BLE001 -- the authorized measurement boundary
                return {"unavailable": str(error)}
            return {ours: stated.get(theirs) for theirs, ours in _CONTEXT_STATED.items()}

        async def answered(client: Any) -> tuple[AIOutput, AIUsage]:
            """``converse``, with the engine's context read before and after it and told,
            with the engine session's facts, once it ends, answered or not (#1849), so
            neither stands in for the model's first response."""
            if tell is None:
                return await converse(client)
            before = await reading(client)
            try:
                return await converse(client)
            finally:
                # Answered or not (#1849): a failed request keeps both readings. With
                # each model call and query the CLI reported (#2043): measurements only.
                tell(AIEvent.engine_session(execution_id, {
                    **engine_session,
                    "model_calls": [dict(one) for one in model_calls],
                    "queries": list(queries_reported),
                    "engine_retains": "the CLI session keeps everything it has been sent "
                                      "and its own tool traffic; its size is the engine "
                                      "context reading before and after",
                    "payload_unavailable": [
                        "the CLI system prompt and tool definitions (added by the CLI)",
                        "characters each model call was sent", "per-call duration",
                    ],
                }))
                tell(AIEvent.context_measured(
                    execution_id, {"before": before, "after": await reading(client)}))

        calls: list[AIToolCall] = []
        results: list[AIToolResult] = []
        measured: list[AIUsage] = []
        # Each model call and query the CLI reports (#2043): sizes and counts only.
        model_calls: list[dict[str, Any]] = []
        responses: dict[str, dict[str, Any]] = {}
        queries_reported: list[dict[str, Any]] = []

        def per_call(item: Any) -> None:
            """One model call's usage, by its response id, and the tool requests in it and
            the tool results sent back after it -- in characters, never their content."""
            if isinstance(item, AssistantMessage):
                ident = str(item.message_id or item.uuid or len(model_calls))
                call = responses.get(ident)
                if call is None:
                    call = {"call": len(model_calls) + 1, "tool_requests": 0,
                            "tool_request_characters": 0, "tool_results": 0,
                            "tool_result_characters": 0}
                    responses[ident] = call
                    model_calls.append(call)
                reported = dict(item.usage or {})
                for theirs, ours in (("input_tokens", "input_tokens"),
                                     ("cache_read_input_tokens", "cache_read_tokens"),
                                     ("cache_creation_input_tokens", "cache_write_tokens"),
                                     ("output_tokens", "output_tokens")):
                    if theirs in reported:
                        call[ours] = reported[theirs]
                if conversing:
                    # WHAT THE SESSION NOW HOLDS (#2078), as the engine reports it: this
                    # call's whole input -- uncached, read and written cache -- and its
                    # output; the latest call's, tool traffic included.
                    held = [call.get(name) for name in ("input_tokens", "cache_read_tokens",
                                                         "cache_write_tokens", "output_tokens")]
                    if None not in held:
                        session.context_reported(sum(int(one) for one in held))
                for block in item.content or ():
                    if isinstance(block, ToolUseBlock):
                        call["tool_requests"] += 1
                        call["tool_request_characters"] += _characters(block.input)
            elif isinstance(item, UserMessage) and model_calls:
                for block in item.content if isinstance(item.content, list) else ():
                    if isinstance(block, ToolResultBlock):
                        model_calls[-1]["tool_results"] += 1
                        model_calls[-1]["tool_result_characters"] += _characters(block.content)

        def per_query(outcome: Any) -> None:
            """One query's totals as the CLI reported them, with its own durations."""
            reported = dict(outcome.usage or {})
            queries_reported.append({
                "input_tokens": reported.get("input_tokens"),
                "cache_read_tokens": reported.get("cache_read_input_tokens"),
                "cache_write_tokens": reported.get("cache_creation_input_tokens"),
                "output_tokens": reported.get("output_tokens"),
                "num_turns": outcome.num_turns, "duration_ms": outcome.duration_ms,
                "duration_api_ms": outcome.duration_api_ms,
            })
        # The engine session this execution ran on (#1849): how it came to be, and the
        # identity the engine gave it.
        engine_session: dict[str, Any] = {}

        async def run() -> tuple[AIOutput, AIUsage]:
            """One session, the token watched for as long as it is open."""
            # Neither kept nor resumed: the session begins and ends with this execution.
            engine_session["state"] = "single"
            async with ClaudeSDKClient(options=options) as client:
                watcher = asyncio.create_task(withdraw(client))
                try:
                    return await answered(client)
                finally:
                    watcher.cancel()
                    # A tool call under way ends before the execution does (#3142).
                    await toolset.drained()

        # What the held client was connected with, compared as a whole: the governed
        # settings and the tools offered (name, description, schema) as they stand now.
        connection = json.dumps({
            "model": task.model_identifier, "system_prompt": system_prompt,
            "tools": [[tool.name, tool.description, tool.input_schema]
                      for tool in toolset.tools()],
            "output": schema if structured else None, "effort": task.effort,
            "max_turns": task.max_turns, "partial": tell is not None and streamed,
        }, sort_keys=True, default=str)

        async def continued() -> tuple[AIOutput, AIUsage]:
            """The held session's next execution, reconnected where its connection changed."""
            client = session.client
            if client is None or session.connected != connection:
                if client is not None:
                    session.release_client()
                    await client.disconnect()
                resumed = "" if session.stateless else session.session_id
                engine_session.update(
                    state="resumed" if resumed else "established",
                    reason="connection changed" if client is not None else "no held client")
                if resumed:
                    engine_session["resumed_from"] = resumed
                client = ClaudeSDKClient(
                    options=replace(options, resume=resumed) if resumed else options)
                await client.connect()
                session.connect(client, connection)
            elif session.stateless:
                # A stateless session starts each execution from its system prompt.
                engine_session["state"] = "cleared"
                await client.query(_CLEAR)
                async for _item in client.receive_response():
                    pass
            else:
                engine_session["state"] = "continued"
            watcher = asyncio.create_task(withdraw(client))
            try:
                return await answered(client)
            finally:
                watcher.cancel()
                # A tool call under way ends before the execution does (#3142).
                await toolset.drained()

        logger.debug(
            "executing AI task %s on %s through Claude tooling (instruction %s, output %s, "
            "session %s)",
            key, task.model_identifier, task.instruction_key or "(none)",
            "structured" if structured else "text",
            "none" if session is None else "held" if session.client is not None else "new",
        )
        try:
            output, used = (asyncio.run(run()) if session is None
                            else self._held_loop().call(continued))
            return output, used, (tuple(calls), tuple(results))
        except CLINotFoundError as error:
            raise AIConfigurationError(
                f"AI task '{key}' runs through Claude tooling, and the Claude CLI is not "
                "installed here.", cause=error,
            ) from error
        except (CLIConnectionError, ProcessError) as error:
            if session is not None:
                # The CLI's process or its connection is gone: so is the session.
                session.mark_broken()
            # The SDK raises the engine's explicit login result as a ProcessError that
            # carries it (ResultError.result): the same diagnostic (#3005). No login is
            # inferred from an exit code or from stderr.
            said = getattr(error, "result", None)
            if isinstance(said, str) and said.lstrip().lower().startswith("not logged in"):
                unreached = AIProviderError(
                    _NOT_LOGGED_IN.format(
                        engine=task.profile_key or task.model_identifier, key=key, cli=cli),
                    cause=said,
                )
            else:
                unreached = AIProviderError(
                    f"The engine for AI task '{key}' refused or could not be reached.",
                    cause=error,
                )
            # The queries completed before the session failed (#1748 S2).
            unreached.usage = _accumulated(measured)
            raise unreached from error
        except Exception as unexpected:
            if session is not None and not isinstance(unexpected, AIError):
                # A failure Rey cannot place leaves the session in a state it cannot know.
                session.mark_broken()
            # Any other failure keeps what the completed queries measured, unless it
            # already carries its own (#1748 S2); it is raised unchanged.
            if getattr(unexpected, "usage", None) is None:
                unexpected.usage = _accumulated(measured)
            raise

    @staticmethod
    def _sdk_translated(execution_id: str, item: Any) -> list[AIEvent]:
        """One Claude Agent SDK message as canonical AIEvents.

        Text as the model streams it, each tool call the model makes and each
        result it is given, the engine's rate-limit report, and its compaction of
        its execution context (#1849): the start, and the end with what the engine
        stated about it. A complete assistant message's text is not told again: it
        arrived as the stream. Anything else tells an observer nothing it does not
        learn from these.
        """
        from claude_agent_sdk import (  # noqa: PLC0415 -- AI's dependency only
            AssistantMessage,
            RateLimitEvent,
            StreamEvent,
            SystemMessage,
            ToolResultBlock,
            ToolUseBlock,
            UserMessage,
        )

        if isinstance(item, SystemMessage):
            data = item.data or {}
            if item.subtype == "status" and data.get("status") == "compacting":
                return [AIEvent.compaction_started(execution_id)]
            if item.subtype == "status" and data.get("compact_result") not in (None, "success"):
                # A compaction that did not succeed has no boundary; its end is this.
                return [AIEvent.compaction_ended(
                    execution_id, {"result": data.get("compact_result")})]
            if item.subtype == "compact_boundary":
                stated = data.get("compact_metadata") or {}
                return [AIEvent.compaction_ended(execution_id, {
                    "result": "success",
                    **{name: stated[name] for name in _COMPACTION_STATED if name in stated},
                })]
            return []

        if isinstance(item, StreamEvent):
            event = item.event or {}
            delta = event.get("delta") or {}
            if event.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                text = str(delta.get("text") or "")
                return [AIEvent.content(execution_id, text)] if text else []
            return []
        if isinstance(item, RateLimitEvent):
            info = item.rate_limit_info
            return [AIEvent.rate_limited(execution_id, {
                "status": info.status,
                "resets_at": info.resets_at,
                "rate_limit_type": info.rate_limit_type,
            })]
        prefix = f"mcp__{_CLAUDE_TOOL_SERVER}__"
        if isinstance(item, AssistantMessage):
            return [
                AIEvent.tool_requested(execution_id, AIToolCall(
                    id=block.id, name=block.name.removeprefix(prefix),
                    arguments=dict(block.input or {}),
                ))
                for block in item.content if isinstance(block, ToolUseBlock)
            ]
        if isinstance(item, UserMessage) and isinstance(item.content, list):
            return [
                AIEvent.tool_accepted(execution_id, AIToolResult(
                    call_id=block.tool_use_id,
                    value=None if block.is_error else block.content,
                    failed=bool(block.is_error),
                    message=str(block.content) if block.is_error else "",
                ))
                for block in item.content if isinstance(block, ToolResultBlock)
            ]
        return []

    @staticmethod
    def _translated(execution_id: str, event: Any) -> AIEvent | None:
        """One Pydantic AI run event as the canonical AIEvent, or nothing.

        Text the model produces, each function tool call and each result. A
        result is failed when the owner refused the call (``ToolFailed``) or it
        was sent back for correction (``ModelRetry``), with that message.
        Anything else -- part boundaries, the final-result marker -- tells an
        observer nothing it does not learn from these.
        """
        from pydantic_ai.messages import (  # noqa: PLC0415 -- AI's dependency only
            FunctionToolCallEvent,
            FunctionToolResultEvent,
            PartDeltaEvent,
            PartStartEvent,
            RetryPromptPart,
            TextPart,
            TextPartDelta,
        )

        if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
            return AIEvent.content(execution_id, event.part.content) \
                if event.part.content else None
        if isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
            return AIEvent.content(execution_id, event.delta.content_delta) \
                if event.delta.content_delta else None
        if isinstance(event, FunctionToolCallEvent):
            return AIEvent.tool_requested(execution_id, AIToolCall(
                id=event.part.tool_call_id, name=event.part.tool_name,
                arguments=event.part.args_as_dict(),
            ))
        if isinstance(event, FunctionToolResultEvent):
            part = event.part
            if isinstance(part, RetryPromptPart):
                return AIEvent.tool_accepted(execution_id, AIToolResult(
                    call_id=part.tool_call_id, failed=True, message=str(part.content),
                ))
            failed = getattr(part, "outcome", "") == "failed"
            return AIEvent.tool_accepted(execution_id, AIToolResult(
                call_id=part.tool_call_id,
                value=None if failed else part.content,
                failed=failed,
                message=str(part.content) if failed else "",
            ))
        return None

    def _parse_task_output(
        self, task: AITask, schema: dict[str, Any] | None, answer: Any,
    ) -> AIOutput:
        """The task's output, validated by OutputParser in the form it asked for.

        A task with no structured output answers in the artifact envelope: the model
        declares what it produced, and the answer is that artifact -- its content,
        the media type its declared type is, and its notes beside it. An envelope
        that cannot be read is an output failure, so it goes back to the model for
        correction as any other.
        """
        raw = answer if isinstance(answer, str) else json.dumps(answer, default=str)
        try:
            if isinstance(answer, str) and not task.output.is_structured():
                try:
                    declared, content, notes = extract_declared_artifact(answer, task.artifact_types)
                except ArtifactEnvelopeError as invalid:
                    raise AIOutputError(str(invalid), cause=invalid) from invalid
                return AIOutput(text=content, media_type=media_type_for(declared),
                                notes=tuple(notes), raw=raw)
            if isinstance(answer, str):
                parsed = self._parser.parse_output(task.output, schema, answer)
            else:
                parsed = self._parser.parse_output(task.output, schema, "", dict(answer))
        except AIOutputError as refused:
            # Each refused try is kept with what the model said (#1343-envelope):
            # a correction never replaces the evidence of what it corrected.
            self._attempt(task, failed=True, error=str(refused), raw_output=raw)
            raise
        parsed = replace(parsed, raw=raw)
        if task.output.media_type:
            return replace(parsed, media_type=task.output.media_type)
        return parsed

    def _keep_responses(self, task: AITask, exchanged: Any, error: str) -> None:
        """Keep, as failed tries, every model answer a failed run has not yet kept.

        An answer the engine itself refused -- structured output it could not parse
        -- never reached Rey's validation, so only the run's own messages hold it.
        Kept exactly as the model sent it: its text parts, in order.
        """
        from pydantic_ai.messages import ModelResponse, TextPart  # noqa: PLC0415

        with self._running_lock:
            kept = {one.raw_output for one in self._attempts.get(task.id, ())}
        for message in exchanged or ():
            if not isinstance(message, ModelResponse):
                continue
            raw = "".join(part.content for part in message.parts if isinstance(part, TextPart))
            if raw and raw not in kept:
                self._attempt(task, failed=True, error=error, raw_output=raw)
                kept.add(raw)

    def _attempt(self, task: AITask, **attempt: Any) -> None:
        """Keep one try of the task's running execution, numbered in order."""
        with self._running_lock:
            tries = self._attempts.get(task.id)
            if tries is not None:
                tries.append(AIAttempt(number=len(tries) + 1, **attempt))

    @staticmethod
    def _prompt_of(task: AITask) -> str:
        """What is sent: the subject, then the task's context, then its text, as one prompt.

        All of them, because all were given: a prompt about a subject is not a
        prompt instead of one, and the context is what the live object holds. A
        structured part -- the context a launcher supplied -- is sent as its JSON;
        text as it is. Any other kind of input is refused.
        """
        if any(part.kind not in (AIContentKind.TEXT, AIContentKind.STRUCTURED)
               for part in task.input.content):
            raise AIRequestError(
                f"AI task '{task.task_key or '(default)'}' carries input other than "
                "text or structured data, which this execution does not send."
            )
        parts = [
            task.subject,
            *(json.dumps(part.value, indent=2, default=str) for part in task.input.content
              if part.kind is AIContentKind.STRUCTURED),
            *(str(part.value) for part in task.input.content
              if part.kind is AIContentKind.TEXT),
        ]
        prompt = "\n\n".join(part for part in parts if part.strip())
        if not prompt:
            raise AIRequestError(
                f"AI task '{task.task_key or '(default)'}' carries nothing to send."
            )
        return prompt

    # -- the session's tasks (backlog 1037) --------------------------------

    #: What an edit may change besides the choices: which task, and what the
    #: caller sends and addresses. Never the identity, which an edit carries,
    #: and never the output requirement, which is a choice (backlog 1047, D4).
    _TASK_FACTS = (
        "task_key", "input", "subject", "subject_reference", "application_id", "origin_id",
        # The Workbench request a handed-off request came from (#1767).
        "requested_by_task_run_id",
    )

    def hydrate_task(self, control: Any, installation: str, **facts: Any) -> AITask:
        """Compose one unit of work for this session, and hold it, idle.

        ``facts`` are which task (``task_key``), its choices (``AITask.CHOICES``)
        and the caller's runtime facts, as ``AITask.from_governed`` takes them;
        the identity is minted, never given.

        Raises:
            AIRequestError: when a fact is named that a task does not take.
            AIConfigurationError: as ``AITask.from_governed`` does.
        """
        self._refuse_unknown(facts)
        # Saved configuration only: an unsaved AI Settings edit never reaches a task (#1763).
        task = AITask.from_governed(control, installation, **facts)
        self._tasks[task.id] = task
        return task

    def explain(self, control: Any, installation: str, identity: Mapping[str, Any],
                **facts: Any) -> AITask:
        """Explain one identified object (#1925, #2146): the AI's own operation.

        The AI selects its explanation task, makes ``identity`` -- the object's canonical
        identity, as the object declared it -- the task's subject, and prepares what it is
        asked; the task is held, idle, for its execution. ``facts`` are the caller's runtime
        facts and choices, as :meth:`hydrate_task` takes them.

        Raises:
            AIRequestError: When ``identity`` is not one non-empty mapping, or a fact is
                named that a task does not take.
            AIConfigurationError: As ``AITask.from_governed`` does.
        """
        if not isinstance(identity, Mapping) or not identity:
            raise AIRequestError("An explanation names the identity of the object it explains.")
        stated = dict(identity)
        return self.hydrate_task(control, installation, task_key=_EXPLAIN_TASK,
                                 subject_reference=stated,
                                 input=AIInput.of(text(_explain_prompt(stated))), **facts)

    def task(self, task_id: str) -> AITask | None:
        """The task one id addresses in this session, or nothing.

        Nothing is an ordinary answer -- an id from a session that has since
        ended addresses no task -- and is not a failure here.
        """
        return self._tasks.get(str(task_id or ""))

    def cancel_task(self, task_id: str) -> bool:
        """Withdraw the running execution of one task (backlog 1039).

        Signals that execution's token; ``execute_task`` then records the task
        cancelled and raises ``AICancelled``. Callable from any thread. An id
        with nothing running -- idle, finished or unknown -- is an ordinary
        ``False`` and changes nothing; a cancel racing the end of a run leaves
        that run's own outcome. A synchronous tool call already in progress is
        not interrupted: its owner finishes it and the result is discarded.

        Returns:
            Whether a running execution was signalled.
        """
        with self._running_lock:
            token = self._running.get(str(task_id or ""))
        if token is None:
            return False
        logger.debug("cancelling AI task %s", task_id)
        token.cancel()
        return True

    def cancelling(self, task_id: str) -> bool:
        """Whether the running execution of one task has been withdrawn (#1897).

        Reads the token ``cancel_task`` signals, for work the execution is waiting on
        -- a synchronous tool call ``cancel_task`` does not interrupt -- to withdraw
        what it asked of others. False for a task with nothing running.
        """
        with self._running_lock:
            token = self._running.get(str(task_id or ""))
        return token is not None and bool(token.cancelled)

    def rehydrate_task(
        self, control: Any, task_id: str, changes: Mapping[str, Any],
    ) -> AITask:
        """Edit a held task by replacing it: a new idle task under the same id.

        ``changes`` updates the task's stored choices -- an empty value clears
        one back to the governed value -- and may replace its runtime facts.
        Hydration then resolves the whole task again from the governed rows and
        the resulting choices, so a value nobody chose follows configuration.
        The governed configuration itself is never changed.

        Raises:
            AISelectionError: when this session holds no task under ``task_id``.
            AIRequestError: when the task is running, or a change names
                something a task does not take.
            AIConfigurationError: as ``AITask.from_governed`` does.
        """
        current = self.task(task_id)
        if current is None:
            raise AISelectionError(f"This session holds no AI task '{task_id}'.")
        if current.status == AITask.RUNNING:
            raise AIRequestError(
                f"AI task '{current.id}' is running and cannot be edited until it ends."
            )
        self._refuse_unknown(changes)
        choices = {
            **current.choices,
            **{name: value for name, value in changes.items() if name in AITask.CHOICES},
        }
        facts = {name: changes.get(name, getattr(current, name)) for name in self._TASK_FACTS}
        # Saved configuration only: an unsaved AI Settings edit never reaches a task (#1763).
        task = AITask.from_governed(
            control, current.installation, task_id=current.id, **facts, **choices,
        )
        # The replacement is the same task: its Run association carries over (#2361).
        if current.run_id:
            task.record_run(current.run_id)
        self._tasks[task.id] = task
        return task

    def _refuse_unknown(self, given: Mapping[str, Any]) -> None:
        """Refuse a name that is neither a task's choice nor its runtime fact."""
        unknown = sorted(set(given) - set(AITask.CHOICES) - set(self._TASK_FACTS))
        if unknown:
            raise AIRequestError(f"An AI task takes no {', '.join(unknown)}.")

    # -- internals ---------------------------------------------------------

    def _model(
        self, model_identifier: str, base_url: str = "", credential_ref: str = "",
        model_profile: Mapping[str, Any] | None = None,
    ) -> Model:
        """The Pydantic AI model for one engine's configuration.

        Pydantic AI interprets ``<provider>:<model>`` and chooses the model and
        provider it names; this supplies only where the engine is reached and
        the credential, resolved now and handed straight to the provider. No
        provider or model naming is interpreted here. What the engine's profile
        declares about its model (``model_profile``, #2130) is applied over the
        profile Pydantic AI chose, as stated; none is applied where none is stated.

        Raises:
            AIConfigurationError: when Pydantic AI cannot build a model from this
                configuration, or the credential reference cannot be resolved.
        """
        # Imported here, not at module level: Pydantic AI is needed only when a
        # model is built, and every application that composes an AI imports this.
        from pydantic_ai.exceptions import UserError
        from pydantic_ai.models import infer_model
        from pydantic_ai.providers import infer_provider_class

        # A secret field: empty means the engine takes no credential; anything
        # else is a declared secret reference, resolved now and handed straight
        # to the provider. A literal key in governed configuration is refused.
        try:
            api_key = self._credentials.resolve_optional(
                credential_ref, owner=f"AI engine '{model_identifier}' credential",
            )
        except ConfigError as error:
            raise AIConfigurationError(str(error)) from error

        providers: list[Any] = []

        def reached(provider_name: str) -> Any:
            """The provider Pydantic AI named, given only what this engine states."""
            # An argument the engine does not state is left to the provider's own default.
            stated: dict[str, Any] = {}
            if base_url:
                stated["base_url"] = base_url
            if api_key is not None:
                stated["api_key"] = api_key
            providers.append(infer_provider_class(provider_name)(**stated))
            return providers[-1]

        logger.debug("building the model for engine %s", model_identifier)
        try:
            model = infer_model(model_identifier, provider_factory=reached)
            if not model_profile:
                return model
            # The same model, built again with the engine's declared profile settings.
            return type(model)(model.model_name, provider=providers[-1],
                               profile={**dict(model.profile), **dict(model_profile)})
        except (UserError, ValueError, TypeError) as error:
            raise AIConfigurationError(
                f"The engine '{model_identifier}' does not resolve to a model."
            ) from error

    def connection_capabilities(self, task: AITask) -> frozenset[str]:
        """The capability keys this AI binds itself from ``task``'s governed connection.

        Read-only (recipe ai.give_a_task_a_tool step 5): the operations
        :meth:`execute_task` binds from this AI's connection operations for the task's
        connection. A host that binds its own operations for one execution binds only
        the task's other granted capabilities, so it never replaces one this AI binds.
        """
        return frozenset(self._connection_operations.get(task.connection, {}))

    def connections(self) -> tuple[str, ...]:
        """Every connection a task here may be pointed at, in name order.

        What a surface offers a reader to choose from. Names only: which of them
        reads what, and under whose authority, is not this object's to know.
        """
        return tuple(sorted(self._connections))


def _offered_instructions(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, str]]:
    """The governed instructions by key, as a reader sees them, in offer order.

    "None", then "Ad hoc text", then each contract as ``<contract> <version>``
    carrying its body -- the order and the labels the settings survey has
    always shown.

    Raises:
        AIConfigurationError: when a contract carries no body, or two
            instructions would show a reader the same label.
    """
    reserved: list[tuple[str, dict[str, str]]] = []
    contracts: list[tuple[str, dict[str, str]]] = []
    shown: dict[str, str] = {}
    for row in rows:
        key = str(row.get("instruction_key") or "").strip()
        kind = str(row.get("kind") or "none")
        if kind != "contract":
            reserved.append((key, {"kind": kind, "text": "",
                                   "label": "None" if kind == "none" else "Ad hoc text"}))
            continue
        body = row.get("body")
        if not body:
            raise AIConfigurationError(
                f"AI instruction '{key}' is a contract and carries no body, so "
                "nothing could be sent for it."
            )
        label = f"{row.get('contract_key')} {row.get('contract_version')}"
        if label in shown:
            raise AIConfigurationError(
                f"AI instructions '{key}' and '{shown[label]}' both show '{label}', "
                "so a reader could not tell them apart."
            )
        shown[label] = key
        contracts.append((key, {"kind": kind, "text": str(body), "label": label}))
    reserved.sort(key=lambda item: 0 if item[1]["kind"] == "none" else 1)
    return dict(reserved + contracts)


def _access_policy(engine: Mapping[str, Any]) -> dict[str, Any]:
    """Which representations an engine may receive, and the one it takes by default.

    The engine's own declaration is the only authority, and an absent or
    invalid one fails closed.

    Raises:
        AISelectionError: when the declaration is absent or invalid.
    """
    key = str(engine.get("profile_key") or "")
    declared = engine.get("access_allowed") or []
    if not isinstance(declared, (list, tuple)) or not declared:
        raise AISelectionError(f"AI profile '{key}' requires profile_access.allowed.")
    allowed: list[str] = []
    for value in declared:
        mode = str(value or "").strip()
        if mode not in _ACCESS_MODES:
            raise AISelectionError(
                "profile_access.allowed may contain only "
                f"{' or '.join(sorted(_ACCESS_MODES))}."
            )
        if mode not in allowed:
            allowed.append(mode)
    default = str(engine.get("access_default") or "").strip()
    if default not in allowed:
        raise AISelectionError(
            "profile_access.default must be a member of profile_access.allowed."
        )
    return {"allowed": allowed, "default": default}


def _set_setting_action(scope: str, field: str) -> dict[str, Any]:
    """The declared edit of one setting of one scope: its command and where its value goes."""
    return {"role": {"act": "set", "on": "settings", "field": field},
            "command": {"command": "set_setting", "scope": scope, "field": field},
            "inputs": {"value": ["value"]}}


def _stated_scopes(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each scope's stated settings, from control.f_ai_configuration_get rows.

    Every row (ai.ai_installation_vw) carries the installation's stated defaults
    and that task's own stated values, NULL where it inherits (#1296).
    """
    listed = list(rows)
    first = listed[0] if listed else {}

    def stated(row: Mapping[str, Any], prefix: str) -> dict[str, Any]:
        temperature = row.get(f"{prefix}temperature")
        return {"profile_id": str(row.get(f"{prefix}profile_key") or ""),
                "instruction_id": str(row.get(f"{prefix}instruction_key") or ""),
                "temperature": None if temperature is None else float(temperature),
                "max_turns": AITask.turn_limit(row.get(f"{prefix}max_turns")),
                "representation": str(row.get(f"{prefix}representation") or ""),
                "connection": str(row.get(f"{prefix}connection_name") or "")}

    scopes = {_DEFAULT_SCOPE: stated(first, "default_")}
    for row in listed:
        if row.get("task_key"):
            # A task's retired per-task temperature is never read (#1341); its engine
            # is its own (#1741).
            scopes[str(row["task_key"])] = {**stated(row, "task_"), "temperature": None}
    return scopes


def _effective(scopes: Mapping[str, Mapping[str, Any]], scope: str) -> dict[str, Any]:
    """One scope's effective settings: its own values, else the default's."""
    default = dict(scopes.get(_DEFAULT_SCOPE) or {})
    own = dict(scopes.get(scope) or {})
    return {field: (own.get(field) if own.get(field) not in ("", None) else default.get(field))
            for field in _EDITABLE_SETTINGS}
