"""The tool protocol, and the line it draws.

    AI owns the tool invocation protocol.
    The application owns what a tool does.

So a declaration says what a tool is called, what it takes and what it is for; a
call says the model asked for it; a result says what came back. Nothing here
executes anything, and no business behaviour lives in this subsystem.

The old provider base advertised ``supports_tools`` and its response envelope
carried no tool call, so the capability was declared and unimplemented. That gap
is why this is first-class here rather than added later.
"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Collection, Mapping, Sequence

import anyio

from rey_lib.ai.errors import AIConfigurationError, AIToolError
from rey_lib.errors.error_utils import AppError
from rey_lib.logs.app_logger import AppLogger

logger = AppLogger(__name__)

# Set on a thread while it carries a tool call out: what a task asked to run there is told from
# one run by the application (#3142).
_CARRYING = threading.local()

__all__ = ["AITool", "AIToolCall", "AIToolResult", "AIToolSet"]

#: The operation a runtime binds to a capability_key: it receives the validated
#: arguments and the tool being called -- whose governed facts, such as
#: ``result_row_limit``, state how it may operate -- and answers by calling the
#: canonical owner. Never implemented here.
Operation = Callable[[dict[str, Any], "AITool"], Any]


@dataclass(frozen=True)
class AITool:
    """One AI-callable capability (backlog 1023).

    A governed declaration: what the model is told, the arguments it takes,
    whether the same arguments may run more than once in one execution
    (``replay_safe``), and ``capability_key`` -- the binding identity a runtime
    maps to the operation that reaches the canonical owner. It translates a call
    and owns no domain behaviour. ``result_row_limit`` is how many rows one
    answer may hold, for a tool that returns rows (backlog 741).
    """

    name: str
    description: str = ""
    input_schema: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    replay_safe: bool = False
    capability_key: str = ""
    result_row_limit: int | None = None

    def validated(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """The arguments, checked against this tool's schema.

        Pydantic AI does not validate arguments for a schema-declared tool, so
        the tool does: a call the schema refuses never reaches its owner.

        Raises:
            AIToolError: naming the first place the arguments break the schema.
        """
        import jsonschema  # noqa: PLC0415 -- used only where a call is validated

        given = dict(arguments)
        errors = sorted(
            jsonschema.Draft7Validator(self.input_schema or {}).iter_errors(given),
            key=lambda error: list(error.path),
        )
        if errors:
            where = "/".join(str(part) for part in errors[0].path) or "(root)"
            raise AIToolError(
                f"Tool '{self.name}' was called with arguments that break its "
                f"schema at {where}: {errors[0].message}"
            )
        return given

    def replay_key(self, arguments: Mapping[str, Any]) -> str:
        """This tool and these arguments, normalized: one call's identity."""
        return json.dumps(
            {"tool": self.name, "arguments": dict(arguments)}, sort_keys=True, default=str,
        )

    def call(self, arguments: Mapping[str, Any], operation: Operation) -> Any:
        """Validate, then hand the call to the operation that reaches the owner."""
        validated = self.validated(arguments)
        logger.debug("AI tool %s calling capability %s", self.name, self.capability_key)
        return operation(validated, self)


@dataclass(frozen=True)
class AIToolCall:
    """The model asked for a tool, with these arguments."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AIToolResult:
    """What the application's tool answered.

    ``failed`` is stated rather than inferred from an empty value: a tool that
    legitimately returns nothing is not a failure, and the two must not look
    alike to the execution that continues from here.
    """

    call_id: str
    value: Any = None
    failed: bool = False
    message: str = ""


class AIToolSet:
    """The tools offered to one execution, bound to what carries them out.

    Built at execution from a task's governed tool facts and the runtime's
    ``capability_key -> operation`` mapping: the database supplies the facts and
    never the behaviour. One per execution, so the replay record is that
    execution's and nothing persists.

    A task's granted tools are the most it may use, not what this execution
    offers. A granted tool whose capability is ``contextual`` -- one a live
    object hosts, as the estate's hosted capability keys classify it -- and that
    this execution does not bind (a File's tools where no File is the subject) is
    not offered to the model and does not stop the task. Any other unbound tool
    -- no capability, an unknown one, or a binding the runtime should have made
    -- is a configuration error, as it always was. An omitted tool is not offered
    and cannot be invoked; every authorization and consent check stays with the
    operation that binds it.

    It owns the set and coordinates every call: a tool's arguments are validated
    by the tool, a non-replay-safe call is not run twice in a row -- a duplicate
    receives the result of the call it duplicates -- and the set hands each
    execution mechanism its tools: Pydantic AI, and the Claude Agent SDK.

    REPLAY PROTECTION PREVENTS UNINTENDED DUPLICATE EXECUTION; IT IS NOT A CACHE.
    A duplicate is a non-replay-safe call identical (tool and normalized
    arguments) to the last non-replay-safe call this execution ran. Running any
    other non-replay-safe call ends that window: A, A runs A once; A, B, A runs
    all three; a read, a write, the same read runs the read again and answers
    what is current. A replay-safe call is never suppressed and never ends the
    window. ``replay_safe`` says only whether the same arguments may run twice;
    this set does not infer from it whether a call changes state, and ends the
    window on any different non-replay-safe call precisely because it cannot
    know -- so protection never returns a result older than an intervening call.

    Raises:
        AIConfigurationError: on construction, when two tools share a name or a
            tool's capability_key is bound to nothing in this runtime and is not
            a contextual capability.
    """

    def __init__(self, tools: Sequence[AITool], operations: Mapping[str, Operation],
                 contextual: Collection[str] = (), *, held: Any = None,
                 cancelled: Callable[[], bool] | None = None) -> None:
        self._tools: dict[str, AITool] = {}
        self._operations: dict[str, Operation] = {}
        names: set[str] = set()
        for tool in tools:
            if tool.name in names:
                raise AIConfigurationError(f"Two AI tools are offered as '{tool.name}'.")
            names.add(tool.name)
            operation = operations.get(tool.capability_key) if tool.capability_key else None
            if operation is None:
                if tool.capability_key and tool.capability_key in contextual:
                    # A valid contextual capability this execution's context lacks.
                    logger.debug("AI tool %s not offered: %s is not available here",
                                 tool.name, tool.capability_key)
                    continue
                raise AIConfigurationError(
                    f"AI tool '{tool.name}' names capability "
                    f"'{tool.capability_key or '(none)'}', which this runtime does not bind."
                )
            self._tools[tool.name] = tool
            self._operations[tool.name] = operation
        # The last non-replay-safe call this execution ran, and its result: the
        # only call a duplicate can be of.
        self._carried: dict[str, Any] = {}
        # The session this execution holds, and the sessions the executions calling it hold:
        # a nested execution may not continue any of them (#3142). Inherited from the thread
        # that builds this set -- the one carrying a tool call out, when it is nested.
        self._chain = AIToolSet.holding() + ((held,) if held is not None else ())
        # Whether this execution was withdrawn (AI.cancel_task): a served call that has not
        # begun is then not carried out, whatever the SDK does with its handler (#3142).
        self._cancelled = cancelled if cancelled is not None else (lambda: False)
        # Calls served to the Claude Agent SDK take their turn on the event loop, one at a
        # time, so a queued call holds no thread; the engine's end waits for every one
        # admitted -- running or queued -- to finish (#3142).
        self._turn: asyncio.Lock | None = None
        self._admitted = 0
        self._ended = False
        self._idle = threading.Condition()
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []

    @staticmethod
    def holding() -> tuple[Any, ...]:
        """The engine sessions the executions that carry the calling thread's call hold (#3142)."""
        return getattr(_CARRYING, "held", ())

    def _called(self, name: str, arguments: Mapping[str, Any]) -> Any:
        """:meth:`invoke`, on a thread that knows which sessions its callers hold."""
        before = AIToolSet.holding()
        _CARRYING.held = self._chain
        try:
            return self.invoke(name, arguments)
        finally:
            _CARRYING.held = before

    def _withdrawn(self) -> None:
        """Refuse a call that reaches its turn after its execution was cancelled.

        Raises:
            AIToolError: when :meth:`AI.cancel_task` withdrew the execution.
        """
        if self._cancelled():
            logger.debug("a served AI tool call was not run: its execution was cancelled")
            raise AIToolError("The execution was cancelled; the call was not run.")

    def _carried_out(self, name: str, arguments: Mapping[str, Any],
                     withdrawn: threading.Event) -> Any:
        """:meth:`_called`, unless the call or its execution was cancelled before the thread
        began. A call already begun is never interrupted."""
        if withdrawn.is_set():
            logger.debug("a served AI tool call was not run: its handler was cancelled")
            raise AIToolError("The call was cancelled; it was not run.")
        self._withdrawn()
        return self._called(name, arguments)

    def _admit(self) -> None:
        """Record a call about to be served to the SDK, before anything is awaited.

        Raises:
            AIToolError: when the execution that offered the tool has ended.
        """
        with self._idle:
            if self._ended:
                logger.debug("a served AI tool call was not run: its execution had ended")
                raise AIToolError(
                    "The execution that offered this tool has ended; the call was not run.")
            self._admitted += 1

    def _release(self) -> None:
        """Release one admitted call; when it was the last, wake whoever awaits the end."""
        with self._idle:
            self._admitted -= 1
            self._idle.notify_all()
            ended: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []
            if self._admitted == 0:
                ended, self._waiters = self._waiters, []
        for loop, waiting in ended:
            try:
                loop.call_soon_threadsafe(AIToolSet._resolved, waiting)
            except RuntimeError:
                # That loop is closed: nothing awaits there any longer.
                logger.debug("a settlement waiter's loop was closed")

    @staticmethod
    def _resolved(waiting: "asyncio.Future[None]") -> None:
        """Resolve a settlement wait, on its own loop."""
        if not waiting.done():
            waiting.set_result(None)

    def settled(self) -> None:
        """End the admission of calls served to the SDK, and return once all admitted finished.

        Blocks the calling thread: for a synchronous caller, never an event loop's own.
        """
        with self._idle:
            self._ended = True
            self._idle.wait_for(lambda: self._admitted == 0)

    @staticmethod
    async def _unshaken(waiting: "asyncio.Future[Any]",
                        on_cancel: Callable[[], None] | None = None) -> Any:
        """Await ``waiting`` to its end however often this task is cancelled; then raise the cancel.

        The cancel is the caller's to see, but not before the work it would have abandoned
        has ended. ``on_cancel`` is told of each cancel at once, so work not yet begun can
        be withdrawn while work under way is left to finish.
        """
        interrupted: asyncio.CancelledError | None = None
        with anyio.CancelScope(shield=True):
            while not waiting.done():
                try:
                    # Not the future's own outcome: that is read once the wait is over.
                    await asyncio.wait((waiting,))
                except asyncio.CancelledError as cancelled:
                    interrupted = cancelled
                    if on_cancel is not None:
                        on_cancel()
        if interrupted is not None:
            if not waiting.cancelled():
                # Its outcome is the cancel's to supersede, not an error nobody read.
                waiting.exception()
            raise interrupted
        return waiting.result()

    async def drained(self) -> None:
        """:meth:`settled` for an event loop: a wait on the loop, with no thread of its own.

        A call under way finishes before the execution that offered it ends, however
        often the waiting task is cancelled; the cancel is then raised.
        """
        loop = asyncio.get_running_loop()
        idle: asyncio.Future[None] = loop.create_future()
        with self._idle:
            self._ended = True
            if self._admitted:
                self._waiters.append((loop, idle))
            else:
                idle.set_result(None)
        await AIToolSet._unshaken(idle)

    async def _served(self, name: str, arguments: Mapping[str, Any]) -> Any:
        """Carry out one call served to the SDK, alone: no other served call runs with it.

        Admitted first, then it waits for its turn on the loop -- holding no thread -- and is
        refused when its execution was cancelled by then. Once begun it is carried out on a
        thread of its own, with no running loop, and awaited to its end whatever happens to
        the task serving it. Its admission is released exactly once.

        Raises:
            AIToolError: when the execution that offered the tool ended or was cancelled.
        """
        self._admit()
        try:
            if self._turn is None:
                self._turn = asyncio.Lock()
            async with self._turn:
                self._withdrawn()
                withdrawn = threading.Event()
                return await AIToolSet._unshaken(
                    asyncio.ensure_future(
                        asyncio.to_thread(self._carried_out, name, arguments, withdrawn)),
                    withdrawn.set)
        finally:
            self._release()

    def tools(self) -> tuple[AITool, ...]:
        """The tools offered, in the order configuration gave them."""
        return tuple(self._tools.values())

    def invoke(self, name: str, arguments: Mapping[str, Any]) -> Any:
        """Carry out one call, honouring the tool's replay safety.

        A non-replay-safe call identical to the last one this execution ran is
        not run again: it receives that call's result. Any other non-replay-safe
        call ends that window and runs; if it succeeds it becomes the last one, and
        if it fails nothing is kept, so repeating it runs it again.

        Raises:
            AIToolError: when no such tool is offered, or its arguments break
                its schema.
        """
        tool = self._tools.get(name)
        if tool is None:
            raise AIToolError(f"No AI tool is offered as '{name}'.")
        validated = tool.validated(arguments)
        key = tool.replay_key(validated)
        if not tool.replay_safe:
            if key in self._carried:
                logger.debug("AI tool %s not run again: a duplicate of the last call", name)
                return self._carried[key]
            # A different call ends the window even if it fails: it may have acted.
            self._carried.clear()
        value = tool.call(validated, self._operations[name])
        if not tool.replay_safe:
            self._carried[key] = value
        return value

    def pydantic_tools(self) -> list[Any]:
        """The tools as Pydantic AI carries them.

        A schema the tool validates itself, ``sequential`` for a tool that is
        not replay-safe so concurrency cannot defeat its once-only guarantee,
        and Rey's outcomes in Pydantic AI's terms: arguments that break the
        schema and refusals by the canonical owner ask the model to correct its
        request (``ModelRetry``). Both consume the existing tool-correction
        allowance: a failed request cannot consume the whole execution budget
        by being repeated without correction.
        """
        from pydantic_ai import ModelRetry, Tool  # noqa: PLC0415 -- AI's dependency only

        def carried(name: str) -> Callable[..., Any]:
            async def run(**arguments: Any) -> Any:
                try:
                    # On a thread of its own: a nested execution -- a tool whose operation
                    # runs another AI task -- is refused inside a synchronous tool (#3142).
                    return await asyncio.to_thread(self._called, name, arguments)
                except AIToolError as invalid:
                    raise ModelRetry(str(invalid)) from invalid
                except AppError as refused:
                    raise ModelRetry(
                        f"Tool {name!r} was refused: {refused} "
                        "Do not repeat this unchanged request. Correct its inputs, use "
                        "another granted tool, or explain the evidence gap."
                    ) from refused
            return run

        return [
            Tool.from_schema(
                carried(tool.name),
                name=tool.name,
                description=tool.description,
                json_schema=tool.input_schema or {"type": "object", "properties": {}},
                sequential=not tool.replay_safe,
            )
            for tool in self._tools.values()
        ]

    def sdk_tools(self, current: Callable[[], "AIToolSet"] | None = None) -> list[Any]:
        """The tools as the Claude Agent SDK serves them in-process (backlog 1136).

        Each call is carried out here through :meth:`invoke`, on a thread of its own
        with no running event loop, so an operation may run a nested AI execution
        (#3142). Calls run one at a time, each waiting its turn on the loop, so a tool that
        is not replay-safe keeps its once-only guarantee and a queued call holds no thread;
        :meth:`drained` (:meth:`settled` for a synchronous caller) returns when none is under
        way or queued, and a call whose execution was cancelled is not carried out. Rey's
        outcomes in the SDK's terms: the value as
        text -- JSON when it is not already text -- or an error result whose
        message the model reads, whether its arguments broke the schema
        (``AIToolError``) or the canonical owner refused it.

        ``current`` names the set that carries each call out, where it is not this
        one (#1725): an engine session held across executions serves the tools it
        was connected with, and each call is invoked through the CURRENT execution's
        set -- its bindings, its replay window -- which refuses any tool it does not
        offer. Without it, this set carries its own calls, as before.
        """
        from claude_agent_sdk import tool as sdk_tool  # noqa: PLC0415 -- AI's dependency only

        def carried(name: str) -> Callable[[dict[str, Any]], Any]:
            async def run(arguments: dict[str, Any]) -> dict[str, Any]:
                try:
                    carrier = current() if current is not None else self
                    # Admitted, queued on the loop and carried out by the set that serves it;
                    # a cancel withdraws a call not begun and waits for one that has.
                    value = await carrier._served(name, arguments)
                except AppError as refused:
                    return {"content": [{"type": "text", "text": str(refused)}], "is_error": True}
                text = value if isinstance(value, str) else json.dumps(value, default=str)
                return {"content": [{"type": "text", "text": text}]}
            return run

        return [
            sdk_tool(
                tool.name,
                tool.description,
                tool.input_schema or {"type": "object", "properties": {}},
            )(carried(tool.name))
            for tool in self._tools.values()
        ]
