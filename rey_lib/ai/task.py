"""One unit of work for AI: its governed facts, its input, and its own outcome.

``AITask`` is the canonical unit of work (backlog 1021, ai.redesign). It carries
everything one execution needs -- which engine, which contract and instruction,
which settings, what is sent and what comes back -- so that AI receives a task
whose choices are already settled and performs it.

Two kinds of state, deliberately held by one object:

    the facts       governed configuration, input and caller context. Fixed at
                    construction: hydration (backlog 1022) decides them, and a
                    different choice -- another engine, another instruction --
                    is a different task, built again, never an edit to this one.
    the lifecycle   status, answer, error and run id. This task's own, changed
                    only by its transitions: started, answered, failed,
                    cancelled, and naming the run that is executing it.

Immutable facts do not mean an immutable lifecycle. Every field is read-only to
callers; the transitions below are the only code that writes the lifecycle, so
AI executes a task and invokes its transitions, and owns none of its state.

It resolves no configuration and executes no AI. Explicit Save delegates text writing to primitive_file_io.
"""

from __future__ import annotations

import json
import uuid
import re
from pathlib import Path

import yaml
from copy import deepcopy
from dataclasses import InitVar, dataclass, field
from types import MappingProxyType
from typing import Any, ClassVar, Mapping, Sequence, get_args

from rey_lib.ai.content import AIContentKind, AIInput
from rey_lib.ai.errors import AIConfigurationError
from rey_lib.ai.experience.recall import Recall, recall
from rey_lib.ai.instructions import AIInstructionKind
from rey_lib.ai.requests import AIOutputKind, AIOutputSpec
from rey_lib.ai.tools import AITool
from rey_lib.content import Content
from rey_lib.files import primitive_file_io
from rey_lib.errors.error_utils import AppError
from rey_lib.formatting import markdown_to_html
from rey_lib.logs.app_logger import AppLogger
from rey_lib.viewers.language import classify_text_language

logger = AppLogger(__name__)

__all__ = ["AITask", "declared_artifact_types"]


def declared_artifact_types(kind: AIInstructionKind, body: str) -> tuple[str, ...]:
    """The artifact type a task's contract declares it produces (#1931); () where none.

    The contract body's ``contract.artifact_type`` -- one of the canonical artifact
    types (``rey_lib.artifacts.envelope.ARTIFACT_MEDIA_TYPES``), as analysis contracts
    state theirs. Independent of any subject that may receive the result. A body that
    is not a structured contract, or names no known type, declares nothing.
    """
    from rey_lib.artifacts.envelope import ARTIFACT_MEDIA_TYPES  # noqa: PLC0415

    if kind is not AIInstructionKind.CONTRACT or not body.strip():
        return ()
    try:
        parsed = yaml.safe_load(body)
    except yaml.YAMLError:
        return ()
    declared = ((parsed or {}).get("contract") or {}) if isinstance(parsed, dict) else {}
    artifact_type = str(declared.get("artifact_type") or "").strip().lower() \
        if isinstance(declared, dict) else ""
    return (artifact_type,) if artifact_type in ARTIFACT_MEDIA_TYPES else ()


@dataclass(frozen=True, eq=False, kw_only=True)
class AITask:
    """One unit of work, as hydration settled it.

    Attributes:
        id: What addresses this unit of work. Minted here.
        task_key, installation, label: Which governed task this is, and where.
        composed_first: Whether this task is composed before it runs. An
            interaction fact of the task, carried and not interpreted here.
        profile_key: Which governed engine was chosen, for evidence.
        effort: The reasoning effort the engine's profile states in its options
            (#1741), for an engine run through the Claude Agent SDK; empty when
            the profile states none, so the engine's own default applies.
        model_identifier: The engine as its execution mechanism names it --
            ``<provider>:<model>`` for Pydantic AI, the Claude model for the
            Claude Agent SDK. Required: a task reaches one engine.
        execution_mechanism: How that engine is run, as its governed row
            states it: ``pydantic_ai`` or ``claude_agent_sdk`` (backlog 1136).
        engine_key, provider, model: The catalogue identity of that engine, as its
            governed row states it when this task was hydrated (#2497, #2498): the
            engine's key, its provider, and its model's catalogue name -- which is
            not ``model_identifier`` for a Pydantic AI engine. What this task ran,
            kept with it, so what is recorded is never the profile as it stands
            later. Empty where the row states none.
        base_url: Where that engine is reached; empty is the provider default.
        credential_ref: A reference to the engine's credential, never the value.
        timeout_seconds: How long one call may take; ``None`` is the default.
        access_allowed, access_default: Which representations the engine may
            receive, as its governed row states them.
        context_window_tokens, output_reserve_tokens, compaction_threshold_tokens,
            characters_per_token: The engine's capacity as its governed profile
            states it (#1847 C3): the verified window it serves, the tokens Rey
            keeps for the answer, where the engine compacts its own session, and
            the token estimate factor. ``None`` where the profile leaves one
            unset -- never read as unlimited.
        instruction_key, instruction_kind: The instruction this task follows.
        contract_key, contract_version, contract_body: The contract that
            instruction binds, and its text.
        output_schema: The shape the contract requires, when it states one.
        max_turns: Maximum model requests/turns for this execution, tool turns
            included. Hydrated from persisted settings; None leaves the engine
            uncapped for a directly constructed task that states no budget.
        temperature, representation, connection: The settings that apply,
            already resolved from the group default and the task's override.
        input: What is sent.
        output: The output this unit of work requires.
        subject: What is being asked about, already resolved by the caller.
        subject_reference: The governed reference to this unit of work's
            subject, as its opening named it (#1141, S4 identity): one mapping
            whose vocabulary is the subject host's. Carried and preserved, never
            interpreted here; empty for a free-form task.
        origin_id: Where the caller began. Opaque: carried, never interpreted.
        requested_by_task_run_id: The request run of the Workbench request that
            handed this task's request to its application (#1767): carried,
            never interpreted; empty for a request made here.
        tools: The governed tools this task offers (backlog 1023) -- facts
            only. What carries each out is bound by the runtime at execution,
            never by hydration.
        choices: The overrides the caller hydrated this task with, as given
            and unresolved (backlog 1037): what a rehydration keeps, so a
            governed value nobody chose is never carried forward as though it
            had been.
        offers: What each of this task's choices may be (#1141 S2), from the
            governed rows its hydration read and checked its choices against:
            the enabled engines, the instructions, and the representations its
            engine may receive. Read once, with everything else.
        status, answer, error, refusal, run_id: The lifecycle. Read-only to callers
            and changed only by this task's transitions. ``refusal`` is what the
            AI refused this task's request with (``refused``, #2363): the task is
            failed, as a refused run is (#1341), and ``refusal`` says it was the AI's
            refusal rather than an ordinary failure. Every other transition clears
            it, so no refusal outlives the execution it ended.
    """

    IDLE: ClassVar[str] = "idle"
    RUNNING: ClassVar[str] = "running"
    COMPLETED: ClassVar[str] = "completed"
    FAILED: ClassVar[str] = "failed"
    CANCELLED: ClassVar[str] = "cancelled"

    #: The overrides a caller may choose, by their hydration argument names.
    #: ``output`` is one (backlog 1047, D4): stated, it is kept across edits;
    #: unstated, hydration derives it again at every rehydration.
    CHOICES: ClassVar[tuple[str, ...]] = (
        "profile_key", "instruction_key", "temperature", "representation", "connection", "max_turns",
        "output",
    )

    id: str = field(default_factory=lambda: uuid.uuid4().hex)

    task_key: str = ""
    installation: str = ""
    label: str = ""
    composed_first: bool = False

    profile_key: str = ""
    effort: str = ""
    model_identifier: str
    execution_mechanism: str = "pydantic_ai"
    engine_key: str = ""
    provider: str = ""
    model: str = ""
    base_url: str = ""
    credential_ref: str = ""
    #: What the engine's profile declares about its Pydantic AI model (#2130): applied
    #: as stated when the model is built; empty for every engine that states none.
    model_profile: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    timeout_seconds: float | None = None
    access_allowed: tuple[str, ...] = ()
    access_default: str = ""
    context_window_tokens: int | None = None
    output_reserve_tokens: int | None = None
    compaction_threshold_tokens: int | None = None
    characters_per_token: float | None = None

    instruction_key: str = ""
    instruction_kind: AIInstructionKind = AIInstructionKind.NONE
    contract_key: str = ""
    contract_version: str = ""
    contract_body: str = ""
    #: The shape the contract requires, held as its JSON text (V11) so that no reader
    #: can change what the task will execute; :attr:`output_schema` decodes it afresh.
    output_schema_json: str | None = field(default=None, init=False)
    #: The shared instructions that apply to this task (#1337), in the order its
    #: installation states (ai.ai_installation_vw.instructions): each record its
    #: instruction_key, contract_key, contract_version and body. They come before
    #: the task's own contract (``system_instructions``) and never replace it.
    instructions: tuple[Mapping[str, str], ...] = ()
    #: The verified experience this task is given (#1344 bounded recall): what was
    #: retrieved for its application and subject, what was supplied within its governed
    #: limits, and the block exactly as sent -- after the contract, supplemental
    #: evidence and never instruction. None when recall did not apply: no application
    #: or subject named, or a limit of 0.
    experiences: Recall | None = None

    temperature: float | None = None
    max_turns: int | None = None
    representation: str = ""
    connection: str = ""
    #: The condensation sizes this task's row states (#2088): original tokens per
    #: conversation segment, and tokens of one condensation. Set on the condensation
    #: task only; None on every other task, and never a default.
    condensation_segment_tokens: int | None = None
    condensation_output_tokens: int | None = None

    input: AIInput = field(default_factory=AIInput)
    output: AIOutputSpec = field(default_factory=AIOutputSpec)
    #: The artifact types the answer's destination permits (the artifact envelope):
    #: what its model may declare. Empty permits every type rey_lib defines. It
    #: constrains the answer's form only; the task's contract stays its own.
    artifact_types: tuple[str, ...] = ()

    subject: str = ""
    subject_reference: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({}))
    #: The asking application's id, where its opening named one (#1344): with the
    #: subject reference, what this task's experience is recalled for.
    application_id: int | None = None
    origin_id: str = ""
    requested_by_task_run_id: str = ""

    tools: tuple[AITool, ...] = ()

    choices: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    offers: Mapping[str, tuple[Mapping[str, str], ...]] = field(
        default_factory=lambda: MappingProxyType({}))

    status: str = field(default=IDLE, init=False)
    answer: Any = field(default=None, init=False)
    saved_answer_path: str = field(default="", init=False)
    error: str = field(default="", init=False)
    refusal: str = field(default="", init=False)
    run_id: str = field(default="", init=False)

    def _decoded_output_schema(self) -> dict[str, Any] | None:
        """The shape the contract requires, when it states one: a copy decoded from the held
        JSON text on every read, so changing it changes nothing the task will execute."""
        if self.output_schema_json is None:
            return None
        return json.loads(self.output_schema_json)

    #: Read as a property, and still accepted by the constructor as it always was: the
    #: keyword is an init-only name whose default is this read-only property, which
    #: ``__post_init__`` recognises as "not given" and otherwise stores as JSON text.
    output_schema: InitVar[dict[str, Any] | None] = property(_decoded_output_schema)

    def __post_init__(self, output_schema: Any) -> None:
        """Take the output schema keyword as stored text, then refuse a task with no engine."""
        if not isinstance(output_schema, property):
            object.__setattr__(
                self, "output_schema_json",
                None if output_schema is None
                else json.dumps(output_schema, separators=(",", ":"), ensure_ascii=False))
        if not str(self.model_identifier or "").strip():
            raise AIConfigurationError(
                f"AI task '{self.task_key or '(default)'}' names no engine."
            )

        object.__setattr__(self, "max_turns", self.turn_limit(self.max_turns))

    @property
    def output_limit_tokens(self) -> int | None:
        """The output this task may generate, enforced by its engine (#2130).

        Only a limit the task's governed configuration states explicitly: the
        condensation size its row sets (``condensation_output_tokens``, #2088). None
        for every other task, which runs as before. ``output_reserve_tokens`` is the
        engine's context budgeting allowance, not an execution limit, and is never
        used as one.
        """
        return self.condensation_output_tokens

    def system_instructions(self) -> str:
        """What the model is told before the prompt (#1337).

        The system-wide instructions, then the task's own (``task_instructions``):
        governance is added to the contract, never put in its place. The one place
        this is composed -- every engine is governed by exactly this.
        """
        parts = (self.system_wide_instructions(), self.task_instructions())
        return "\n\n".join(part for part in parts if part.strip())

    def system_wide_instructions(self) -> str:
        """The shared instructions that apply to every task of the installation (#1725).

        Those its installation does not narrow to tasks, in their order: what an engine
        session holding several tasks keeps as its own system prompt.
        """
        return "\n\n".join(str(one.get("body") or "") for one in self.instructions
                           if not one.get("narrowed", True) and str(one.get("body") or "").strip())

    def task_instructions(self) -> str:
        """This task's own instructions (#1725): what changes with the task.

        The shared instructions narrowed to it, in their order, then its contract, then,
        last, the verified experience block where one was supplied (#1344):
        supplemental evidence after governance, never before it.
        """
        parts = (*(str(one.get("body") or "") for one in self.instructions
                   if one.get("narrowed", True)),
                 self.contract_body,
                 self.experiences.block if self.experiences is not None else "")
        return "\n\n".join(part for part in parts if part.strip())

    @staticmethod
    def turn_limit(value: Any) -> int | None:
        """A positive integer execution budget; blank is an inherited setting."""
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        if isinstance(value, bool) or not str(value).strip().isdecimal() or int(value) < 1:
            raise AIConfigurationError("Maximum AI turns must be a positive integer.")
        return int(value)

    # -- hydration (backlog 1022) -------------------------------------------

    @classmethod
    def from_governed(
        cls,
        control: Any,
        installation: str,
        task_key: str = "",
        *,
        profile_key: str = "",
        instruction_key: str = "",
        temperature: float | None = None,
        max_turns: int | None = None,
        representation: str = "",
        connection: str = "",
        input: AIInput | None = None,  # noqa: A002 -- the fact's own name
        output: AIOutputSpec | None = None,
        subject: str = "",
        subject_reference: Mapping[str, Any] | None = None,
        application_id: int | None = None,
        origin_id: str = "",
        requested_by_task_run_id: str = "",
        task_id: str = "",
    ) -> "AITask":
        """One unit of work, hydrated from this installation's governed rows.

        As a Workflow or an HTTP operation is established: the runtime's Control
        reads the rows, and :meth:`hydrate` builds the task from them. Takes the
        Control rather than a context, because nothing in this subsystem holds a
        context. Reads once; a changed configuration is a new hydration.

        The subject's experience is read with them (#1344 bounded recall) only where
        the caller named its application and subject and the task's governed limits
        both permit recall: a limit of 0 retrieves nothing.

        Raises:
            AIConfigurationError: as :meth:`hydrate` does.
        """
        logger.debug("hydrating AI task %s for installation %s",
                     task_key or "(default)", installation)
        configuration = control.ai_configuration(installation)
        recalled = (application_id is not None and bool(subject_reference)
                    and all(cls._experience_limits(configuration, str(task_key or "").strip())))
        return cls.hydrate(
            configuration,
            control.ai_engine_profiles(installation),
            control.ai_instructions(),
            experiences=(control.ai_experiences(control.installation_id, int(application_id),
                                                dict(subject_reference))
                         if recalled else None),
            application_id=application_id,
            installation=installation, task_key=task_key,
            profile_key=profile_key, instruction_key=instruction_key,
            temperature=temperature, max_turns=max_turns, representation=representation,
            connection=connection, input=input, output=output,
            subject=subject, subject_reference=subject_reference,
            origin_id=origin_id, requested_by_task_run_id=requested_by_task_run_id,
            task_id=task_id,
        )

    @classmethod
    def hydrate(
        cls,
        configuration: Sequence[Mapping[str, Any]],
        engines: Sequence[Mapping[str, Any]],
        instructions: Sequence[Mapping[str, Any]],
        *,
        experiences: Sequence[Mapping[str, Any]] | None = None,
        application_id: int | None = None,
        installation: str,
        task_key: str = "",
        profile_key: str = "",
        instruction_key: str = "",
        temperature: float | None = None,
        max_turns: int | None = None,
        representation: str = "",
        connection: str = "",
        input: AIInput | None = None,  # noqa: A002 -- the fact's own name
        output: AIOutputSpec | None = None,
        subject: str = "",
        subject_reference: Mapping[str, Any] | None = None,
        origin_id: str = "",
        requested_by_task_run_id: str = "",
        task_id: str = "",
    ) -> "AITask":
        """The unit of work the governed rows state, with the caller's choices.

        ``task_id`` is not a choice: it is the runtime identity a rehydration
        carries, so the replacement task stands where the one it replaces stood
        (backlog 1037). Empty mints a new identity. The overrides actually given
        -- a non-empty text, a temperature that is not ``None`` -- are recorded
        as the task's ``choices``; an empty one is no choice.

        Without a caller output choice, a governed contract schema requires
        structured output. Without a schema, the task's declared media type or
        the existing instruction-kind text/Markdown default applies. A shape is
        never inferred from contract prose.

        ``configuration`` is the installation's control.f_ai_configuration_get
        rows (ai.ai_installation_vw): one row per task, its inheritance already
        resolved, and the installation's stated defaults -- the default scope --
        on every row. ``engines`` are the installation's available engines and
        ``instructions`` the estate's instruction rows. ``experiences`` are the
        subject's experience rows (``Control.ai_experiences``), or None where none
        were read: recall bounds them by the task's resolved ``experience_lesson_limit``
        and ``experience_token_limit`` (#1344), and a limit of 0 supplies nothing.

        Precedence, for every choice: the caller's override, then the task's
        row, then the installation's defaults. The engine follows it (#1741): the
        explicit choice, then the task's configured engine (``task_profile_key``),
        then the installation's default engine. The temperature is the
        installation's alone (#1341): the caller's choice, else the installation's
        default; a task row's retired per-task temperature is never read. An
        override is an input here and never an edit afterwards: a different
        choice is a different hydration. A task key no row configures takes the
        default scope, as it always has. The engine levels below the explicit
        choice are the saved configuration only (#1760): an unsaved AI Settings
        engine edit never takes part in resolution.

        An engine run through the Claude Agent SDK takes the reasoning effort its
        profile's ``options`` state (#1741): only ``effort``, one of the values
        the installed SDK declares. Empty ``options`` state none.

        Raises:
            AIConfigurationError: when the task is disabled, or names an engine
                or instruction that is not configured or not usable.
        """
        key = str(task_key or "").strip()
        # THE DEFAULT SCOPE, off the first row: every row of ai.ai_installation_vw
        # carries the installation's stated defaults, under the names a task row
        # resolves its own values to.
        first = configuration[0] if configuration else {}
        group: dict[str, Any] = {
            "label": first.get("installation_label"),
            "profile_key": first.get("default_profile_key"),
            "instruction_key": first.get("default_instruction_key"),
            "temperature": first.get("default_temperature"),
            "max_turns": first.get("default_max_turns"),
            "representation": first.get("default_representation"),
            "connection_name": first.get("default_connection_name"),
            "composed_first": first.get("default_composed_first"),
        } if first else {}
        row = next(
            (one for one in configuration if str(one.get("task_key")) == key),
            None,
        ) if key else None
        if row is not None and row.get("is_enabled") is False:
            raise AIConfigurationError(f"AI task '{key}' is disabled.")
        scope = row if row is not None else group

        def chosen(override: Any, column: str) -> str:
            """The override, else the task's row, else the installation's."""
            return str(
                override or (row or {}).get(column) or group.get(column) or ""
            ).strip()

        # THE ENGINE (#1741): the explicit choice, then the task's configured
        # engine, then the installation's default -- both as saved (#1760); an
        # unsaved AI Settings edit is pending configuration and never resolves.
        configured = (row or {}).get("task_profile_key")
        default_engine = group.get("profile_key")
        engine = cls._engine(
            engines, str(profile_key or configured or default_engine or "").strip(), key,
        )
        effort = cls._effort(engine, key)
        instruction = cls._instruction(
            instructions, chosen(instruction_key, "instruction_key"), key,
        )
        stated = temperature if temperature is not None else group.get("temperature")
        timeout = engine.get("timeout_seconds")
        kind = AIInstructionKind(str(instruction.get("kind") or "none"))
        # WHAT THE TASK PRODUCES: a structured value where its contract states a
        # schema; otherwise an artifact whose type the model declares (the artifact
        # envelope) -- no task column decides it.
        schema = instruction.get("output_schema")
        if schema is not None:
            if kind is not AIInstructionKind.CONTRACT or not isinstance(schema, dict):
                raise AIConfigurationError(
                    f"AI instruction '{instruction.get('instruction_key')}' states "
                    "an output schema without a contract or JSON Schema object."
                )
            from jsonschema import Draft7Validator, SchemaError

            try:
                Draft7Validator.check_schema(schema)
            except SchemaError as exc:
                raise AIConfigurationError(
                    f"AI instruction '{instruction.get('instruction_key')}' states "
                    f"an invalid output schema: {exc.message}"
                ) from exc
            schema = deepcopy(schema)
        required = output if output is not None else (
            AIOutputSpec(kind=AIOutputKind.CONTRACT, media_type="application/json") if schema is not None
            else AIOutputSpec.text() if kind is AIInstructionKind.CONTRACT
            else AIOutputSpec.markdown()
        )
        # THE SHARED INSTRUCTIONS (#1337): the task's own row only, as tools are --
        # the installation states which apply, in order; each body is the
        # instruction row this hydration already read, never another lookup.
        shared = tuple(
            MappingProxyType({
                "instruction_key": str(one.get("instruction_key") or ""),
                "contract_key": str(one.get("contract_key") or ""),
                "contract_version": str(one.get("contract_version") or ""),
                # Whether the installation narrows it to tasks (#1725); unstated is narrowed,
                # so an instruction is never made system-wide by its absence.
                "narrowed": bool(one.get("narrowed", True)),
                "body": cls._shared_body(
                    instructions, str(one.get("instruction_key") or ""), key),
            })
            for one in ((row or {}).get("instructions") or ())
        )
        limits = cls._experience_limits(configuration, key)
        identity = {"id": str(task_id)} if str(task_id or "").strip() else {}
        # What the caller stated, before anything was derived: a derived value
        # recorded here would come back as a choice nobody made.
        given = {
            "profile_key": profile_key, "instruction_key": instruction_key,
            "temperature": temperature, "representation": representation,
            "connection": connection, "output": output, "max_turns": max_turns,
        }
        return cls(
            **identity,
            task_key=key,
            installation=str(installation or ""),
            label=str(scope.get("task_label") or scope.get("label") or ""),
            # The row's own column, never inherited: ai.ai_vw coalesces nothing
            # for it, so a silent scope is false.
            composed_first=bool(scope.get("composed_first") or False),
            profile_key=str(engine.get("profile_key") or ""),
            effort=effort,
            model_identifier=str(engine.get("model_identifier") or ""),
            # The column's own default where a row predates it, so a hydrated
            # engine runs exactly as its row states.
            execution_mechanism=str(engine.get("execution_mechanism") or "pydantic_ai"),
            # The engine's catalogue identity, as the row states it (#2497, #2498).
            engine_key=str(engine.get("engine_key") or ""),
            provider=str(engine.get("provider") or ""),
            model=str(engine.get("model") or ""),
            base_url=str(engine.get("base_url") or ""),
            credential_ref=str(engine.get("credential_ref") or ""),
            model_profile=cls._model_profile(engine, key),
            timeout_seconds=None if timeout is None else float(timeout),
            access_allowed=tuple(str(one) for one in (engine.get("access_allowed") or ())),
            access_default=str(engine.get("access_default") or ""),
            # THE ENGINE'S CAPACITY (#1847 C3), as its profile states it; an unset
            # value stays None -- no fallback is supplied here.
            context_window_tokens=(None if engine.get("context_window_tokens") is None
                                   else int(engine["context_window_tokens"])),
            output_reserve_tokens=(None if engine.get("output_reserve_tokens") is None
                                   else int(engine["output_reserve_tokens"])),
            compaction_threshold_tokens=(None if engine.get("compaction_threshold_tokens") is None
                                         else int(engine["compaction_threshold_tokens"])),
            characters_per_token=(None if engine.get("characters_per_token") is None
                                  else float(engine["characters_per_token"])),
            instruction_key=str(instruction.get("instruction_key") or ""),
            instruction_kind=kind,
            contract_key=str(instruction.get("contract_key") or ""),
            contract_version=str(instruction.get("contract_version") or ""),
            contract_body=str(instruction.get("body") or ""),
            output_schema=schema,
            instructions=shared,
            # THE VERIFIED EXPERIENCE (#1344): within the task's governed limits, or
            # none where none was read or a limit is 0.
            experiences=(recall(experiences, *limits)
                         if experiences is not None and all(limits) else None),
            temperature=None if stated is None else float(stated),
            max_turns=next((value for value in (max_turns, (row or {}).get("max_turns"),
                                               group.get("max_turns")) if value is not None), None),
            representation=chosen(representation, "representation"),
            connection=chosen(connection, "connection_name"),
            # The task's own condensation sizes (#2088): its row's, never inherited.
            condensation_segment_tokens=(
                None if (row or {}).get("condensation_segment_tokens") is None
                else int(row["condensation_segment_tokens"])),
            condensation_output_tokens=(
                None if (row or {}).get("condensation_output_tokens") is None
                else int(row["condensation_output_tokens"])),
            input=input if input is not None else AIInput(),
            output=required,
            # What the task produces is its contract's to declare, and its alone
            # (#1931): no caller states or overrides it.
            artifact_types=declared_artifact_types(kind, str(instruction.get("body") or "")),
            subject=subject,
            # Copied as given and held read-only; its meaning is the host's.
            subject_reference=MappingProxyType(dict(subject_reference or {})),
            application_id=None if application_id is None else int(application_id),
            origin_id=origin_id,
            requested_by_task_run_id=str(requested_by_task_run_id or ""),
            # The task's own row only: tools are offered per task, and the
            # group row and an unconfigured task offer none.
            tools=tuple(
                AITool(
                    name=str(one.get("tool_key") or ""),
                    description=str(one.get("description") or ""),
                    input_schema=dict(one.get("input_schema") or {}),
                    replay_safe=bool(one.get("replay_safe")),
                    capability_key=str(one.get("capability_key") or ""),
                    result_row_limit=(
                        None if one.get("result_row_limit") is None
                        else int(one["result_row_limit"])
                    ),
                )
                for one in ((row or {}).get("tools") or ())
            ),
            choices=MappingProxyType({
                name: value for name, value in given.items()
                if value is not None and not (isinstance(value, str) and not value.strip())
            }),
            # WHAT EACH CHOICE MAY BE, from the rows this hydration checked its
            # choices against -- in their own order, nothing read again.
            offers=MappingProxyType({
                "profile_key": tuple(
                    MappingProxyType({"value": str(one.get("profile_key") or ""),
                                      "label": str(one.get("model_identifier") or "")})
                    for one in engines if one.get("is_enabled") is not False
                ),
                "instruction_key": tuple(
                    MappingProxyType({"value": str(one.get("instruction_key") or ""),
                                      "label": str(one.get("instruction_key") or "")})
                    for one in instructions
                ),
                "representation": tuple(
                    MappingProxyType({"value": str(one), "label": str(one)})
                    for one in (engine.get("access_allowed") or ())
                ),
            }),
        )

    @staticmethod
    def _engine(
        engines: Sequence[Mapping[str, Any]], profile_key: str, task_key: str,
    ) -> Mapping[str, Any]:
        """The configured, enabled engine this task chose."""
        where = f"AI task '{task_key or '(default)'}'"
        if not profile_key:
            raise AIConfigurationError(f"{where} chooses no engine.")
        engine = next(
            (one for one in engines if str(one.get("profile_key")) == profile_key), None,
        )
        if engine is None:
            raise AIConfigurationError(
                f"{where} chooses engine '{profile_key}', which is not configured."
            )
        if engine.get("is_enabled") is False:
            raise AIConfigurationError(
                f"{where} chooses engine '{profile_key}', which is disabled."
            )
        return engine

    @staticmethod
    def _effort(engine: Mapping[str, Any], task_key: str) -> str:
        """The reasoning effort the chosen engine's profile states (#1741), or "".

        Read for an engine run through the Claude Agent SDK only: its profile's
        ``options`` may state ``effort`` and nothing else, one of the values the
        installed SDK declares (``claude_agent_sdk.types.EffortLevel``). Another
        execution mechanism's options are not read here, as before.

        Raises:
            AIConfigurationError: when the options are not a mapping, state another
                option, or an effort the installed SDK does not declare.
        """
        if str(engine.get("execution_mechanism") or "") != "claude_agent_sdk":
            return ""
        # Absent or NULL options state none; any other value must be a mapping -- a
        # false-valued non-mapping ([], "", 0, false) is refused, never read as empty.
        options = engine.get("options")
        if options is None:
            options = {}
        where = (f"AI task '{task_key or '(default)'}' engine "
                 f"'{engine.get('profile_key') or ''}'")
        if not isinstance(options, Mapping):
            raise AIConfigurationError(f"{where} states options that are not a mapping.")
        other = sorted(str(name) for name in options if name != "effort")
        if other:
            raise AIConfigurationError(
                f"{where} states options it does not take: {', '.join(other)}; "
                "only effort is supported.")
        if "effort" not in options:
            return ""
        try:
            from claude_agent_sdk.types import EffortLevel  # noqa: PLC0415 -- the SDK's own
        except ImportError as missing:
            raise AIConfigurationError(
                f"{where} states an effort, and the Claude Agent SDK is not installed here.",
                cause=missing,
            ) from missing
        declared = get_args(EffortLevel)
        effort = options["effort"]
        if not isinstance(effort, str) or effort not in declared:
            raise AIConfigurationError(
                f"{where} states effort {effort!r}; the installed SDK declares "
                f"{', '.join(declared)}.")
        return effort

    @staticmethod
    def _model_profile(engine: Mapping[str, Any], task_key: str) -> Mapping[str, Any]:
        """What the chosen engine's profile declares about how its model is reached (#2130).

        Read for an engine run through Pydantic AI only: its profile's ``options`` may
        state ``model_profile`` -- settings of the Pydantic AI model profile, as the
        engine's configuration declares them (for one, how the engine takes its output
        limit). Applied as stated, never interpreted. An engine that states none is
        built as before; another execution mechanism's options are not read here.

        Raises:
            AIConfigurationError: when the options are not a mapping, or the stated
                model profile is not a mapping of names to values.
        """
        if str(engine.get("execution_mechanism") or "pydantic_ai") != "pydantic_ai":
            return MappingProxyType({})
        options = engine.get("options")
        if options is None:
            options = {}
        where = (f"AI task '{task_key or '(default)'}' engine "
                 f"'{engine.get('profile_key') or ''}'")
        if not isinstance(options, Mapping):
            raise AIConfigurationError(f"{where} states options that are not a mapping.")
        stated = options.get("model_profile")
        if stated is None:
            return MappingProxyType({})
        if not isinstance(stated, Mapping) or not all(isinstance(name, str) for name in stated):
            raise AIConfigurationError(
                f"{where} states a model_profile that is not a mapping of names to values.")
        return MappingProxyType(dict(stated))

    @staticmethod
    def _instruction(
        instructions: Sequence[Mapping[str, Any]], instruction_key: str, task_key: str,
    ) -> Mapping[str, Any]:
        """The instruction this task chose, or none when it chose none."""
        if not instruction_key:
            return {}
        where = f"AI task '{task_key or '(default)'}'"
        instruction = next(
            (one for one in instructions
             if str(one.get("instruction_key")) == instruction_key), None,
        )
        if instruction is None:
            raise AIConfigurationError(
                f"{where} chooses instruction '{instruction_key}', which is not configured."
            )
        if str(instruction.get("kind")) == AIInstructionKind.CONTRACT.value \
                and not instruction.get("body"):
            raise AIConfigurationError(
                f"{where} chooses instruction '{instruction_key}', a contract that "
                "carries no body, so nothing could be sent for it."
            )
        return instruction

    @staticmethod
    def _experience_limits(
        configuration: Sequence[Mapping[str, Any]], task_key: str,
    ) -> tuple[int, int]:
        """The task's governed recall limits (#1344): lessons, then tokens.

        The task's row resolves its own over the installation's (ai.ai_installation_vw);
        a task key no row configures takes the installation's defaults, as every other
        setting does. A limit the configuration does not state is 0: no recall.
        """
        row = next((one for one in configuration
                    if task_key and str(one.get("task_key")) == task_key), None)
        first = configuration[0] if configuration else {}
        stated = ((row.get("experience_lesson_limit"), row.get("experience_token_limit"))
                  if row is not None else
                  (first.get("default_experience_lesson_limit"),
                   first.get("default_experience_token_limit")))
        lessons, tokens = (0 if value is None else int(value) for value in stated)
        return lessons, tokens

    @classmethod
    def _shared_body(
        cls, instructions: Sequence[Mapping[str, Any]], instruction_key: str, task_key: str,
    ) -> str:
        """A shared instruction's body (#1337); one that names nothing to send is refused."""
        instruction = cls._instruction(instructions, instruction_key, task_key)
        body = str(instruction.get("body") or "")
        if not body.strip():
            raise AIConfigurationError(
                f"AI task '{task_key or '(default)'}' is given the shared instruction "
                f"'{instruction_key}', which carries no body, so nothing could be sent for it."
            )
        return body

    # -- what it shows ------------------------------------------------------

    def projection(self) -> dict[str, Any]:
        """This task as plain data, for whatever displays it (backlog 1047, D1).

        Its identity, which governed task it is, the caller's choices and what
        was asked, its lifecycle, and its answer as AI stated it -- text or
        value with the media type -- and, for a text answer, that text as the
        canonical ``Content`` (#1323): in the language its declared media type
        names, with the HTML the shared renderer prepares for Markdown, as Rey's
        own (the #1220 path). Beside it the run's tool calls and their results.
        Engine credentials and the contract body stay out: they are execution
        facts, not display.

        With them, what each of its choices may be (``offers``). How it is
        presented is not the task's: Projection.for_subject resolves that (#1215).
        """
        answer = self.answer
        return {
            "id": self.id,
            "task_key": self.task_key,
            "label": self.label,
            "composed_first": self.composed_first,
            "profile_key": self.profile_key,
            "instruction_key": self.instruction_key,
            # The shared instructions that applied (#1337): which, and which
            # version -- never their bodies, as the contract body stays out.
            "instructions": [
                {"instruction_key": one.get("instruction_key"),
                 "contract_key": one.get("contract_key"),
                 "contract_version": one.get("contract_version")}
                for one in self.instructions
            ],
            "temperature": self.temperature,
            "max_turns": self.max_turns,
            "representation": self.representation,
            "connection": self.connection,
            # A chosen output is shown by what it means -- its media type --
            # never as the requirement object itself.
            "choices": {
                name: (value.media_type if name == "output" else value)
                for name, value in self.choices.items()
            },
            "offers": {
                name: [dict(one) for one in options] for name, options in self.offers.items()
            },
            "prompt": "\n\n".join(
                str(part.value) for part in self.input.content
                if part.kind is AIContentKind.TEXT
            ),
            "media_type": self.output.media_type,
            "subject": self.subject,
            "subject_reference": dict(self.subject_reference),
            "origin_id": self.origin_id,
            "status": self.status,
            "error": self.error,
            "run_id": self.run_id,
            "answer": None if answer is None else {
                "text": answer.text, "value": answer.value, "media_type": answer.media_type,
                # What the model said about its artifact, beside it and never in it.
                "notes": list(getattr(getattr(answer, "output", None), "notes", ()) or ()),
                **({"content": self._answer_content(answer)}
                   if isinstance(answer.text, str) else {}),
                # The run's tool exchange beside the payload (AIResult), as plain data:
                # each call as the model made it, each result as it came back.
                "tool_calls": [
                    {"id": call.id, "name": call.name, "arguments": dict(call.arguments)}
                    for call in getattr(answer, "tool_calls", ())
                ],
                "tool_results": [
                    {"call_id": result.call_id, "value": result.value,
                     "failed": result.failed, "message": result.message}
                    for result in getattr(answer, "tool_results", ())
                ],
                # Rey's own record of what ran (#3219), from the result's evidence:
                # nothing the model writes reaches it.
                "execution_record": getattr(
                    getattr(answer, "evidence", None), "metadata", {}).get("account"),
            },
        }

    def _answer_content(self, answer: Any) -> dict[str, Any]:
        """A text answer as the canonical Content (#1220, #1323).

        Its language is the one its declared media type names, never inferred from
        the text; Markdown carries the HTML the shared renderer prepares, as Rey's own.
        """
        language = classify_text_language(mime_type=str(answer.media_type or "text/plain"))
        html = markdown_to_html(answer.text) if language == "markdown" else ""
        return Content(name=self.label or self.task_key or "answer", text=answer.text,
                       language=language, html=html, html_trusted=bool(html)).projection()["content"]

    def slide_presentation(self) -> dict[str, Any] | None:
        """The completed, explicitly declared Marp answer, without creating a File."""
        answer = self.answer
        if self.status != self.COMPLETED or getattr(answer, "media_type", "") != "text/markdown":
            return None
        source = str(getattr(answer, "text", "") or "")
        front = re.match(r"^\ufeff?---[ \t]*\r?\n([\s\S]*?)\r?\n---(?:[ \t]*\r?\n|[ \t]*$)", source)
        if front is None:
            return None
        # Only a valid, unambiguous explicit YAML declaration establishes a deck.
        try:
            node = yaml.compose(front.group(1))
            if not isinstance(node, yaml.MappingNode):
                return None
            if not all(isinstance(key, yaml.ScalarNode) for key, _ in node.value):
                return None
            keys = [key.value for key, _ in node.value]
            if len(keys) != len(set(keys)):
                return None
            marker = next((value for key, value in node.value if key.value == "marp"), None)
            if not isinstance(marker, yaml.ScalarNode) or marker.value.lower() != "true":
                return None
            document = yaml.safe_load(front.group(1))
        except yaml.YAMLError:
            return None
        if not isinstance(document, dict) or document.get("marp") is not True:
            return None
        return {
            **Content(name=self.label or self.task_key or "Presentation", text=source, language="markdown").projection(),
            "actions": ([] if self.saved_answer_path else [{
                "role": {"act": "save", "on": "content"},
                "command": {"command": "save_answer"},
            }]),
            "saved_path": self.saved_answer_path,
            "run_id": self.run_id,
        }

    def save_answer(self, path: Path) -> Path:
        """Save this answer only on request; the host authorizes the destination."""
        if self.slide_presentation() is None:
            raise AppError("This task has no completed slide answer to save.")
        if self.saved_answer_path:
            return Path(self.saved_answer_path)
        try:
            saved = primitive_file_io.write_text(path, self.answer.text)
        except OSError as cause:
            raise AppError("The presentation could not be saved.") from cause
        self._become(saved_answer_path=str(saved))
        return saved

    def definition(self) -> dict[str, Any]:
        """What this unit of work is and where it stands (#1199 S6).

        Its domain read, independent of how it is displayed: its identity and
        where it belongs, the settings that apply and the caller's choices, what
        was asked and the output it requires, the subject facts as the caller gave
        them, its lifecycle and its answer as AI stated it. No interaction fact
        (``composed_first``) and no engine or execution machinery -- model,
        mechanism, endpoint, credential, timeout, access policy, contract, output
        schema, tools. Read as the task holds it: the facts are fixed, and the
        lifecycle is whatever its transitions last wrote.
        """
        answer = self.answer
        return {
            "id": self.id,
            "task_key": self.task_key,
            "label": self.label,
            "installation": self.installation,
            "profile_key": self.profile_key,
            "instruction_key": self.instruction_key,
            "temperature": self.temperature,
            "max_turns": self.max_turns,
            "representation": self.representation,
            "connection": self.connection,
            # A chosen output is stated by what it means -- its media type.
            "choices": {
                name: (value.media_type if name == "output" else value)
                for name, value in self.choices.items()
            },
            "prompt": "\n\n".join(
                str(part.value) for part in self.input.content
                if part.kind is AIContentKind.TEXT
            ),
            "media_type": self.output.media_type,
            "subject": self.subject,
            "subject_reference": dict(self.subject_reference),
            "origin_id": self.origin_id,
            "status": self.status,
            "error": self.error,
            "run_id": self.run_id,
            "answer": None if answer is None else {
                "text": answer.text, "value": answer.value, "media_type": answer.media_type,
            },
        }

    # -- the lifecycle -----------------------------------------------------

    def started(self, run_id: str = "") -> None:
        """Running, with the previous outcome cleared and the run association kept.

        The outcome goes with the run that produced it: keeping it would let a
        reader see the last answer beside a running state as though the new one
        had already arrived. The run executing this task is not an outcome: the
        run named for it (``record_run``) stays its run.

        Args:
            run_id: How the execution now under way is addressed, where it is named
                here; none keeps the run already named.
        """
        if run_id:
            self._become(run_id=str(run_id))
        self._become(status=self.RUNNING, answer=None, saved_answer_path="", error="",
                     refusal="")

    def record_run(self, run_id: str) -> None:
        """Name the run executing this task, and change nothing else.

        Not ``started``, which also clears the outcome: a run can finish before
        whoever launched it has recorded its name, and resetting here would
        erase an answer that had already arrived.
        """
        self._become(run_id=str(run_id or ""))

    def answered(self, answer: Any) -> None:
        """Completed, carrying what came back."""
        self._become(status=self.COMPLETED, answer=answer, saved_answer_path="", error="",
                     refusal="")

    def failed(self, message: str) -> None:
        """Failed, carrying why. Not a refusal."""
        self._become(status=self.FAILED, answer=None, error=str(message), refusal="")

    def refused(self, message: str) -> None:
        """Failed because the AI refused the request, carrying what it said (#2363).

        A refused run is a failed one (#1341): the status is FAILED and ``error``
        carries the message, as ``failed`` would. ``refusal`` carries it too, so the
        refusal is this task's own outcome -- what the exchange records as the AI's
        answer -- and never a value its host keeps beside it.
        """
        self._become(status=self.FAILED, answer=None, error=str(message),
                     refusal=str(message))

    def cancelled(self) -> None:
        """Cancelled. Not a failure, and not an answer."""
        self._become(status=self.CANCELLED, answer=None, error="", refusal="")

    def _become(self, **lifecycle: Any) -> None:
        """Write the lifecycle -- the only place it is written.

        The dataclass is frozen so that no caller can assign any field; the
        lifecycle is this object's own, so its transitions write it here. A
        governed fact is never written, even from inside.
        """
        facts = set(lifecycle) - {"status", "answer", "saved_answer_path", "error", "refusal",
                                  "run_id"}
        if facts:
            raise AttributeError(f"AITask facts are fixed: {', '.join(sorted(facts))}")
        for name, value in lifecycle.items():
            object.__setattr__(self, name, value)

