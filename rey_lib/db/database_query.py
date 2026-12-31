"""Running a caller's SQL, and the shape of what comes back (backlogs 730, 731, 757).

``DatabaseQuery`` owns its SQL text, reading state and governed saved-query
identity, alongside the execution mechanics used by internal callers. The
caller supplies the text and decides what an answer means. DBAdapter is the
primitive beneath it.

Four ways to run, one per need. ``rows`` binds the caller's parameters
unchanged, runs in dataset mode and hands back plain dictionaries. ``run``
executes the text exactly as supplied -- possibly a batch, a definition or a
call -- for every result it produces; ``page`` reads it a page at a time.
``read`` runs one read and keeps its columns whether or not any row came back,
bounded or not, on every provider that reads. Those four never read,
classify, bound or rewrite the text, and a failure or a declination reaches the
caller as raised. The live query's ``execute`` alone asks the provider to divide
its text into statements before running it, so a script runs statement by
statement (#1418). Parameters are valid only where they can be bound: ``run``,
``page`` and ``read`` refuse them rather than drop them.

``StatementResult`` and ``PageResult`` are the one shape of those answers. The
providers build them; every caller reads them from here. Their values are the
providers' own: making one JSON-safe is ``rey_lib.files.json.json_value``'s,
invoked by whichever boundary sends it on.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
import sys

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import InitVar, dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar, Optional

from rey_lib.errors.error_utils import AppError, DatabaseError, UnsupportedDatabaseCapabilityError
from rey_lib.content import Content

if TYPE_CHECKING:
    from rey_lib.db.connection import Connection

__all__ = ["DatabaseQuery", "PageResult", "StatementResult"]

#: The most rows one result of a run holds when the query is executed without paging,
#: and the most rows a script retains per result for display (#1418). A retained-result
#: limit only: the driver may hold more while the statement executes.
RESULT_ROW_LIMIT = 1_000

#: The live properties a reader may change through ``DatabaseQuery.update``.
_LIVE_PROPERTIES = frozenset({
    "statement", "connection", "pageable", "rows_per_page", "current_page", "order_by",
    "filters", "current_result", "selection",
    "description", "plan", "saved_query_collection_id", "backlog_ids", "sql_dialect", "applied",
    # The name the next Save gives it (#1868): working state, as the metadata above is.
    "name",
    # The query's own visibility (#2004): private or shared.
    "visibility",
    # Its collection by path (#1982): the save uses it, or creates what is missing.
    "saved_query_collection_path",
})

#: The Saved Query settings a change may propose before the first Save (#1868).
_SAVED_SETTINGS = frozenset({"name", "description", "plan", "saved_query_collection_id",
                             "backlog_ids", "visibility", "saved_query_collection_path"})

#: The visibilities a saved query may hold (#2004), each with the label a reader
#: chooses it by; the stored value is the query's own.
_VISIBILITIES = {"private": "Private", "shared": "Shared"}

#: The changes that make a script's retained results stale: they are released.
_REPLACING = frozenset({"statement", "connection", "selection"})

#: The properties Edit opens to change (#1982), in the order they are declared:
#: every property p_saved_query_save takes from the reader. Applied and backlog
#: links are not edited here.
_EDITABLE = ("name", "statement", "sql_dialect", "description", "plan",
             "saved_query_collection_path", "visibility")


@dataclass(frozen=True)
class PageResult:
    """One bounded page of a result, and the size of the whole result.

    A success type only. There is no "could not page" state to read here:
    a provider that cannot page says so by raising, because an empty page with
    a zero total would publish "this query has no rows" as though it were the
    answer.

    Shaped on the page models this estate already uses -- ``FileHierarchyPage``
    in ``rey_lib.logs.file_hierarchy`` carries the same offset/limit/total/
    next_offset -- so a reader who knows one knows this.

    Attributes:
        columns: The column names, in the order they were returned.
        rows: This page's rows, each a column-to-value mapping. At most
            ``limit`` of them.
        total_row_count: How many rows the whole query returns, **not** how many
            are on this page -- or **None where the provider does not count**.

            None means *unknown*, and never zero. A provider counts only where
            counting is an operation it can afford: over a table it is cheap,
            and over a file it is a full parse of that file, which is not a
            price to pay on every page. A reader of this field must say
            "unknown" rather than draw "no rows" over rows that plainly exist.
        offset: Where this page starts in the whole result.
        limit: The most rows this page may hold.
        next_offset: Where the following page starts, or None when this page
            reaches the end.

            **This is the continuation signal, not a convenience.** Where
            ``total_row_count`` is None, nothing else says whether another page
            exists -- there is no total to do arithmetic against -- so this must
            survive every crossing between here and whatever draws the page.
    """

    columns: list[str]
    rows: list[dict[str, Any]]
    total_row_count: int | None
    offset: int
    limit: int
    next_offset: int | None = None
    #: A neutral kind per column, where the provider stated one -- e.g.
    #: ``"document"`` for a structured value. Absent means not stated. The
    #: vocabulary is the providers'; this type assigns no meaning to any kind.
    column_kinds: dict[str, str] = field(default_factory=dict)
    #: The most rows the provider will return per page FOR THIS RESULT, or None
    #: where it sets no ceiling. Why it set one is the provider's; ``limit``
    #: already reports the limit actually applied.
    max_page_size: int | None = None


@dataclass(frozen=True)
class StatementResult:
    """One result a database handed back, normalized across providers.

    A result, not a statement: what a driver exposes and what a person typed are
    not the same count. A statement that returns nothing still produces one of
    these -- it ran, and saying so is the answer.

    Attributes:
        columns: The column names, in the order they were returned. Empty for a
            statement that returned no rows at all, which is ordinary for DDL
            and for a call.
        rows: The rows, each a column-to-value mapping, bounded by the caller's
            limit.
        row_count: How many rows the statement affected, or **None where the
            backend gave no meaningful count**. DBAPI reports -1 for "unknown"
            and means different things by it for queries and for DML, so that
            is normalized here rather than escaping as a number that looks real.
    """

    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int | None = None
    #: A neutral kind per column, where the provider stated one. See
    #: ``PageResult.column_kinds``.
    column_kinds: dict[str, str] = field(default_factory=dict)
    #: True on the last result collected when the execution exposed more results
    #: than a provider collects from one execution (#1664). The execution itself
    #: completed; only the results after this one were not collected.
    collection_truncated: bool = False


@dataclass
class DatabaseQuery:
    """A caller's SQL, run in one of the four ways a caller needs -- and, held
    live by the application hosting a reader's query, the query itself.

    ``rows`` binds ``params`` by name, never interpolated, and passes them
    through as the caller gave them. ``run``, ``page`` and ``read`` execute the
    text exactly as supplied, which binds nothing: they refuse a query carrying
    parameters rather than run it without them.

    THE LIVE QUERY. Bound to a shared ``connection`` -- a reference the host
    supplies; this object never creates, duplicates or closes it -- the query
    owns its reading state (``pageable``, ``rows_per_page``, ``current_page``,
    ``order_by``, ``filters``), changes it through ``update``, shows it through
    ``projection`` and acts on it through ``execute``. Paging and running stay
    the provider's, beneath ``page`` and ``run``.
    """

    #: The SQL text -- or, for a statement a provider's builder produced (#1687),
    #: that statement as it was built, executed without being rewritten.
    statement: Any
    _current_execution: ClassVar[ContextVar[Any]] = ContextVar("sql_execution", default=None)
    #: Values bound by name (``:name``); or, for text a builder wrote with
    #: positional markers, its positional values in order (#1687).
    params: Mapping[str, Any] | Sequence[Any] = field(default_factory=dict)
    #: The shared Connection this query runs on: a reference, never owned here.
    connection: Optional["Connection"] = field(default=None, compare=False, repr=False)
    #: Whether ``execute`` reads one page of the result, or runs the query.
    pageable: bool = True
    #: How many rows one page holds (#1418: 200 by default).
    rows_per_page: int = 200
    #: Which page ``execute`` reads, from 0.
    current_page: int = 0
    #: Which of a script's retained results ``current_page`` pages, from 0 (#1418).
    current_result: int = 0
    #: The part of the statement the reader highlighted, executed in its place when
    #: given (#1419). The statement -- and what is saved -- stays the whole text.
    selection: str = ""
    #: The ordering a page applies, as column/direction mappings.
    order_by: list[dict[str, Any]] = field(default_factory=list)
    #: The filters a page applies, as column/operator/value mappings. A filter
    #: may also carry ``path``, a list of keys naming a value nested inside the
    #: column (#1143) -- logical only; the provider renders it.
    filters: list[dict[str, Any]] = field(default_factory=list)
    # Repository metadata belongs to this SQL, not its editor or execution connection.
    saved_query_id: Optional[int] = field(default=None, kw_only=True, compare=False, repr=False)
    description: Optional[str] = field(default=None, kw_only=True, compare=False, repr=False)
    plan: Optional[str] = field(default=None, kw_only=True, compare=False, repr=False)
    saved_query_collection_id: Optional[int] = field(default=None, kw_only=True, compare=False, repr=False)
    backlog_ids: Optional[list[int]] = field(default=None, kw_only=True, compare=False, repr=False)
    sql_dialect: Optional[str] = field(default=None, kw_only=True, compare=False, repr=False)
    applied: Optional[bool] = field(default=None, kw_only=True, compare=False, repr=False)
    #: Who may read this saved query (#2004): private or shared. None until stated or
    #: stored; a Save without one keeps the stored value, and a new query is private.
    visibility: Optional[str] = field(default=None, kw_only=True, compare=False, repr=False)
    #: Its collection by path, /owner/collection[/child...] (#1982): what Settings shows and
    #: edits; Save stores the query there, creating the collections that do not exist.
    saved_query_collection_path: Optional[str] = field(default=None, kw_only=True,
                                                       compare=False, repr=False)
    _applied_edited: bool = field(default=False, init=False, compare=False, repr=False)
    # One act at a time: an update, or an execution and the answer it gives.
    _acting: threading.RLock = field(
        default_factory=threading.RLock, init=False, repr=False, compare=False,
    )
    _execution_lock: Any = field(default_factory=threading.RLock, init=False, repr=False, compare=False)
    _execution_id: str = field(default="", init=False, repr=False, compare=False)
    _execution_state: str = field(default="idle", init=False, repr=False, compare=False)
    _execution_child: Any = field(default=None, init=False, repr=False, compare=False)
    _cancel_requested: bool = field(default=False, init=False, repr=False, compare=False)
    _cancelled: bool = field(default=False, init=False, repr=False, compare=False)
    _native_cancel: Any = field(default=None, init=False, repr=False, compare=False)
    _projection_snapshot: Any = field(default=None, init=False, repr=False, compare=False)
    _execution_parent: Any = field(default=None, init=False, repr=False, compare=False)
    _execution_observer: Any = field(default=None, init=False, repr=False, compare=False)
    _cancellation_supported: bool = field(default=False, init=False, repr=False, compare=False)
    _cancel_event: Any = field(default_factory=threading.Event, init=False, repr=False, compare=False)
    # What this query is as a subject (#1931), settled the first time it is asked and
    # then held for its lifetime -- a later save does not change it.
    _subject_reference: Optional[dict[str, Any]] = field(
        default=None, init=False, repr=False, compare=False)

    def subject_reference(self) -> dict[str, Any]:
        """This query as a subject of its own (#1931): its identity, held for its lifetime.

        A saved query is its governed id (``saved_query_id``), so reopening it names
        the same subject. A query saved nowhere has no governed identity, so it is
        given a temporary instance identifier -- never its connection, its text or a
        transport address -- and it is held as long as the query is.
        """
        with self._acting:
            if self._subject_reference is None:
                self._subject_reference = (
                    {"kind": "saved_query", "saved_query_id": int(self.saved_query_id)}
                    if self.saved_query_id else {"kind": "query", "instance": uuid.uuid4().hex})
            return dict(self._subject_reference)

    def _bind_wait(self, wake: Any) -> None:
        """A queued acquisition is interruptible without cancelling another SQL operation."""
        with self._execution_lock:
            self._check_cancelled()
            self._native_cancel = wake

    def _execution_changed(self) -> None:
        if self._execution_parent is not None:
            self._execution_parent._execution_changed()
        elif self._execution_observer is not None:
            try:
                self._execution_observer()
            except (AppError, OSError, TypeError, ValueError) as exc:
                failure = AppError("SQL execution observer failed.")
                failure.__cause__ = exc
                failure.report("SQL execution notification", source=__name__)

    @classmethod
    def _current(cls) -> Any:
        """The SQL operation executing in this call chain, never a global registry."""
        return cls._current_execution.get()

    def _execution_projection(self) -> dict[str, Any]:
        """Execution facts remain readable while SQL holds the mutation lock."""
        with self._execution_lock:
            child = self._execution_child
            return {"id": self._execution_id, "state": self._execution_state,
                    "cancellable": self._execution_state == "running"
                    and (self._cancellation_supported
                         or (child is not None and child._execution_projection()["cancellable"])),
                    **({"child": child._execution_projection()} if child is not None else {})}

    def cancel(self, execution_id: str) -> dict[str, Any]:
        """Request cancellation of this execution alone; never target its successor."""
        child = None
        child_id = ""
        with self._execution_lock:
            if execution_id != self._execution_id or self._execution_state not in (
                    "running", "cancellation_requested"):
                return {"requested": False, "execution": self._execution_projection()}
            if not self._cancel_requested:
                self._cancel_requested = True
                self._cancel_event.set()
                self._execution_state = "cancellation_requested"
                child = self._execution_child
                if child is not None:
                    child_id = child._execution_id
                elif self._native_cancel is not None:
                    # Cleanup cannot unbind/release this resource until the native
                    # request returns. A late packet cannot follow pool reuse.
                    self._native_cancel()
        if child is not None:
            child.cancel(child_id)
        self._execution_changed()
        return {"requested": True, "execution": self._execution_projection()}

    def _check_cancelled(self) -> None:
        """Stop before native dispatch or the next statement of a composite."""
        with self._execution_lock:
            if self._cancel_requested:
                self._cancelled = True
                raise DatabaseError("SQL execution cancelled.", cancelled=True)

    def _bind_native(self, conn: Any, driver: Any) -> None:
        """Bind the resource actually acquired by the provider, including a borrow."""
        with self._execution_lock:
            self._check_cancelled()
            adapter = _adapter(None)
            if adapter.supports_provider_capability(conn, "cancel_execution"):
                self._native_cancel = lambda: adapter.cancel_execution(conn, driver)
            else:
                self._native_cancel = None

    def _release_native(self) -> None:
        """Unbind before returning the executing resource to its owner/pool."""
        with self._execution_lock:
            self._native_cancel = None

    @contextmanager
    def _execution(self):
        """Retain the parent/active-child relationship on existing SQL objects."""
        parent = self._current()
        if parent is self:
            yield self
            return
        if parent is not None:
            with parent._execution_lock:
                parent._check_cancelled()
        with self._execution_lock:
            if self._execution_state in ("running", "cancellation_requested"):
                raise DatabaseError("This SQL object is already executing.")
            self._execution_id = uuid.uuid4().hex
            self._execution_state = "running"
            self._cancel_requested = self._cancelled = False
            self._cancel_event.clear()
            self._cancellation_supported = False
        if parent is not None:
            with parent._execution_lock:
                parent._check_cancelled()
                parent._execution_child = self
        self._execution_parent = parent
        mark = self._current_execution.set(self)
        succeeded = False
        try:
            self._execution_changed()
            self._check_cancelled()
            yield self
            succeeded = True
        except DatabaseError as exc:
            with self._execution_lock:
                self._cancelled = self._cancelled or exc.cancelled
                self._execution_state = "cancelled" if self._cancelled else "failed"
            if parent is not None and self._cancelled:
                with parent._execution_lock:
                    parent._cancelled = True
            raise
        finally:
            self._release_native()
            self._current_execution.reset(mark)
            with self._execution_lock:
                if self._execution_state in ("running", "cancellation_requested"):
                    self._execution_state = ("cancelled" if self._cancelled else
                                             "completed" if succeeded else "failed")
            if parent is not None:
                with parent._execution_lock:
                    parent._execution_child = None
            self._execution_changed()
            self._execution_parent = None
            if parent is None:
                self._execution_observer = None
    _opened_statement: str = field(default="", init=False, repr=False, compare=False)
    _result: Optional[dict[str, Any]] = field(default=None, init=False, repr=False, compare=False)
    # A script's results, executed once and retained (at most RESULT_ROW_LIMIT rows each)
    # so a later page is read from here and no statement runs again (#1418). Released
    # when the statement or connection is replaced; None when nothing is retained.
    # The one object this query's statements run through. A transaction stays with
    # the object that began it, so it lasts as long as the open query (#3217).
    _runner: Optional["DatabaseQuery"] = field(
        default=None, init=False, repr=False, compare=False)
    _script: Optional[list[dict[str, Any]]] = field(default=None, init=False, repr=False,
                                                    compare=False)
    _save_control: Any = field(default=None, init=False, repr=False, compare=False)
    _save_signed_in: bool = field(default=False, init=False, repr=False, compare=False)
    _save_name: str = field(default="Adhoc query", init=False, repr=False, compare=False)
    # Saved Query settings proposed before the first Save (#1868): shown for review.
    _proposed: bool = field(default=False, init=False, repr=False, compare=False)
    _saved_state: Optional[tuple[Any, ...]] = field(default=None, init=False, repr=False, compare=False)
    _save_error: Optional[str] = field(default=None, init=False, repr=False, compare=False)
    _saved_definition: dict[str, Any] = field(default_factory=dict, init=False, repr=False,
                                             compare=False)
    # Whether Edit is on for a saved query (#1982); an ad hoc query is always editable.
    _editing: bool = field(default=False, init=False, repr=False, compare=False)
    # The collections this query may be saved into, each with its path (#1982): read when
    # Edit is turned on and after a collection is created; None where none were read.
    _collections: Optional[list[dict[str, Any]]] = field(default=None, init=False, repr=False,
                                                         compare=False)
    #: The name a query not yet saved holds from the start -- a file's query is
    #: named after its file -- and its first Save stores (#1982). Not an edit.
    saved_name: InitVar[Optional[str]] = field(default=None, kw_only=True)

    def __post_init__(self, saved_name: Optional[str]) -> None:
        self._opened_statement = self.text()
        if saved_name is not None:
            if not isinstance(saved_name, str) or not saved_name.strip():
                raise DatabaseError("A saved SQL name must be non-blank text.")
            self._save_name = saved_name.strip()

    @classmethod
    def from_saved(cls, control: Any, saved_query_id: int) -> "DatabaseQuery":
        """Hydrate a visible saved definition, without executing or saving it.

        The identity is the row's own ID, as ManifestSource.create takes a
        governed file ID. The host retains the returned object, not another
        copy of its SQL or settings. Execution connection is deliberately unset.
        """
        if isinstance(saved_query_id, bool) or not isinstance(saved_query_id, int) or saved_query_id <= 0:
            raise DatabaseError("A saved query requires a positive saved_query_id.")
        saved = control.get_saved_query(saved_query_id)
        if saved is None:
            raise DatabaseError("The saved query is unavailable in this installation or to this login.")
        if (saved.get("saved_query_id") != saved_query_id
                or not isinstance(saved.get("sql_statement"), str)
                or not saved["sql_statement"].strip()
                or not isinstance(saved.get("sql_dialect"), str)
                or not saved["sql_dialect"].strip()):
            raise DatabaseError("The saved-query read did not return the requested definition.")
        if saved.get("applied") is not None and type(saved["applied"]) is not bool:
            raise DatabaseError("The saved-query read returned invalid applied metadata.")
        query = cls(saved["sql_statement"])
        query._save_control = control
        query.saved_query_id = saved_query_id
        query._save_name = saved["name"]
        query.description = saved.get("description")
        query.plan = saved.get("plan")
        query.saved_query_collection_id = saved.get("saved_query_collection_id")
        query.backlog_ids = sorted(set(saved.get("backlog_ids") or []))
        query.sql_dialect = saved["sql_dialect"]
        query.applied = saved.get("applied")
        query.visibility = saved.get("visibility")
        query.saved_query_collection_path = saved.get("collection_path")
        query._saved_state = (query.statement, query.sql_dialect,
                              query.description, query.plan, query.saved_query_collection_id,
                              tuple(query.backlog_ids), query.applied, query._save_name,
                              query.visibility, query.saved_query_collection_path)
        query._saved_definition = dict(saved)
        query._save_signed_in = "installation_id" in saved and saved["installation_id"] is None
        return query

    # -- the live query -------------------------------------------------------

    def act(self) -> Any:
        """The lock one act is taken under: an update, or an execution."""
        return self._acting

    def text(self) -> str:
        """The statement with its parameters written in, as a reader sees it.

        Each ``:name`` the parameters name is replaced by the SQL literal that
        stands for its value, so no value's characters compose SQL. Text that
        names no parameter is returned as written.
        """
        written = self.statement if isinstance(self.statement, str) else str(self.statement)
        if not isinstance(self.params, Mapping) or not self.params:
            # Positional values have no names to write in; a built statement's
            # values stay bound (#1687).
            return written
        # One pass: a written literal is never scanned again, and the longest
        # supplied name is tried first so no name consumes a longer one (#1657).
        literals: dict[str, str] = {}
        for name, value in self.params.items():
            literals.setdefault(str(name), _sql_literal(value))
        names = "|".join(re.escape(name) for name in sorted(literals, key=len, reverse=True))
        return re.sub(
            r"(?<![:\w]):(" + names + r")\b", lambda match: literals[match.group(1)], written,
        )

    def update(self, **changes: Any) -> None:
        """Change the query's live properties, and only those.

        Replacing the statement replaces the text as written, so its parameters
        go with it. Nothing else changes implicitly: a new statement does not
        move the page, and neither does a new ``connection`` -- the shared
        Connection its host supplies, still a reference this query never
        creates or closes. A caller that means the page to move says so.

        Editing changes working state only. Persistence is the explicit
        :meth:`save` operation; opening, editing and connection changes do not save.

        A change naming the statement or the connection releases a script's
        retained results (#1418): the next ``execute`` runs the text again.

        Raises:
            DatabaseError: If a change names anything but a live property.
        """
        unknown = sorted(set(changes) - _LIVE_PROPERTIES)
        if unknown:
            raise DatabaseError(f"DatabaseQuery has no live property {unknown}.")
        for key in ("description", "plan", "sql_dialect"):
            if key in changes and changes[key] is not None and not isinstance(changes[key], str):
                raise DatabaseError(f"Saved SQL {key} must be text.")
        if "name" in changes and (not isinstance(changes["name"], str)
                                  or not changes["name"].strip()):
            raise DatabaseError("A saved SQL name must be non-blank text.")
        if "saved_query_collection_id" in changes:
            identity = changes["saved_query_collection_id"]
            if identity is not None and (type(identity) is not int or identity <= 0):
                raise DatabaseError("A saved SQL collection requires a positive identity.")
        if "backlog_ids" in changes and changes["backlog_ids"] is not None:
            identities = changes["backlog_ids"]
            if (not isinstance(identities, list)
                    or any(type(identity) is not int or identity <= 0 for identity in identities)):
                raise DatabaseError("Saved SQL backlog relationships require positive identities.")
            changes["backlog_ids"] = sorted(set(identities))
        if "applied" in changes and changes["applied"] is not None and type(changes["applied"]) is not bool:
            raise DatabaseError("Saved SQL applied must be boolean or unknown.")
        if "visibility" in changes and changes["visibility"] not in _VISIBILITIES:
            raise DatabaseError("Saved SQL visibility must be private or shared.")
        if "saved_query_collection_path" in changes and not isinstance(
                changes["saved_query_collection_path"], str):
            # Typed a character at a time; the save procedure judges the finished path.
            raise DatabaseError("A saved SQL collection path must be text.")
        with self._acting:
            revised = any(key in changes and changes[key] != getattr(self, key)
                          for key in ("statement", "sql_dialect"))
            if revised and "applied" not in changes:
                changes["applied"] = (self._saved_state[6] if self._saved_state is not None
                    and changes.get("statement", self.statement) == self._saved_state[0]
                    and changes.get("sql_dialect", self.sql_dialect) == self._saved_state[1]
                    else False)
                self._applied_edited = False
            elif "applied" in changes:
                self._applied_edited = changes["applied"] is not None
            if _SAVED_SETTINGS & set(changes):
                # Proposed settings are shown before the first Save, never saved by it.
                self._proposed = True
            if "name" in changes:
                self._save_name = changes.pop("name").strip()
            for name, value in changes.items():
                setattr(self, name, value)
            if "statement" in changes:
                self.params = {}
                # A highlight belongs to the text it was made in (#1419).
                if "selection" not in changes:
                    self.selection = ""
            if _REPLACING & set(changes):
                self._script = None

    def save(self, control: Any, name: Optional[str] = None, *, signed_in: bool = False) -> Optional[int]:
        """Retain this Workbench query through Control's mapped save procedure.

        Calling Save is explicit. Later edits remain working state until
        Save is called again on the same row. Empty drafts cannot replace stored SQL.

        Global SQL uses the canonical user's persistence connection through Control,
        never this query's execution connection. A new explicitly designated global
        save can request that same existing signed-in path with ``signed_in``.
        """
        with self._acting:
            if control is not None:
                self._save_control = control
            if signed_in:
                self._save_signed_in = True
            if name is not None:
                self._save_name = name
            if not self.statement.strip():
                self._save_error = None
                return self.saved_query_id
            # Once stored, dialect is query metadata, independent of whichever
            # execution connection the reader selects next.
            dialect = (self.sql_dialect if self.sql_dialect is not None
                       else self._saved_state[1] if self._saved_state is not None
                       else str(getattr(self.connection, "provider", None) or "sql"))
            state = (self.statement, dialect, self.description, self.plan,
                     self.saved_query_collection_id, tuple(self.backlog_ids or []), self.applied,
                     self._save_name, self.visibility, self.saved_query_collection_path)
            if state == self._saved_state:
                self._applied_edited = False
                self._save_error = None
                return self.saved_query_id
            try:
                # Save states the query's complete saved state (#1982): every
                # property it holds goes to the governed operation together.
                metadata = {key: getattr(self, key) for key in (
                    "description", "plan", "saved_query_collection_id", "backlog_ids", "applied",
                    "visibility", "saved_query_collection_path",
                ) if getattr(self, key) is not None}
                # The path names a destination only when it was changed (#1982); an
                # unchanged one keeps the query in the collection it is in.
                if self._saved_state is not None and self.saved_query_collection_path == self._saved_state[9]:
                    metadata.pop("saved_query_collection_path", None)
                saved = control.save_query(self.saved_query_id, self._save_name,
                                           self.statement, dialect, **metadata,
                                           **({"signed_in": True} if self._save_signed_in or (
                                               "installation_id" in self._saved_definition
                                               and self._saved_definition["installation_id"] is None
                                           ) else {}))
            except AppError as refusal:
                said = str(refusal)
                if "SQLSTATE 42501" in said:
                    self._save_error = (
                        "You are not allowed to save this query: your database account "
                        "does not have permission (SQLSTATE 42501). Your text is kept.")
                    raise DatabaseError(self._save_error) from None
                self._save_error = said
                raise
            self.saved_query_id = int(saved["saved_query_id"])
            self._saved_definition.update(saved)
            self._save_name = saved["name"]
            self.statement = saved["sql_statement"]
            self.sql_dialect = saved["sql_dialect"]
            self.applied = saved.get("applied")
            self._applied_edited = False
            self.description = saved.get("description")
            self.plan = saved.get("plan")
            self.saved_query_collection_id = saved.get("saved_query_collection_id")
            self.backlog_ids = sorted(set(saved.get("backlog_ids") or []))
            self.visibility = saved.get("visibility")
            self.saved_query_collection_path = saved.get("collection_path")
            self._saved_state = (self.statement, self.sql_dialect,
                                 self.description, self.plan, self.saved_query_collection_id,
                                 tuple(self.backlog_ids), self.applied, self._save_name,
                                 self.visibility, self.saved_query_collection_path)
            self._save_error = None
            return self.saved_query_id

    def set_editing(self, enabled: bool) -> None:
        """Turn Edit on or off for a saved query; unsaved edits are kept either way.

        Nothing is written: only :meth:`save` persists. An ad hoc query has no
        Edit to turn, because it is always editable.

        Raises:
            DatabaseError: If ``enabled`` is not a boolean, or the query is not saved.
        """
        with self._acting:
            if type(enabled) is not bool:
                raise DatabaseError("Query editing requires a boolean.")
            if self.saved_query_id is None:
                raise DatabaseError("An ad hoc query is always editable.")
            self._editing = enabled
            if enabled:
                self._read_collections()

    def _read_collections(self) -> None:
        """Read the collections this query may be saved into, where its Control maps the read."""
        control = self._save_control
        binds = getattr(control, "binds", None)
        if control is None or not callable(binds) or not binds("list_query_collections"):
            self._collections = None
            return
        self._collections = [
            {"saved_query_collection_id": int(row["saved_query_collection_id"]),
             "installation_id": row.get("installation_id"), "path": str(row["path"])}
            for row in control.saved_query_collections()]

    def _collection_options(self) -> list[str]:
        """The existing collection paths offered beside the Collection path (#1982)."""
        return [row["path"] for row in self._collections or []]

    def edit(self, **changes: Any) -> None:
        """Change the query's editable properties in this live object only.

        A saved query is changed only while Edit is on; an ad hoc query always.
        The change is working state until :meth:`save`; reading state (page,
        filters, connection) stays :meth:`update`'s.

        Raises:
            DatabaseError: If Edit is off, or a change names a property Edit does not open.
        """
        with self._acting:
            unknown = sorted(set(changes) - set(_EDITABLE))
            if unknown:
                raise DatabaseError(f"DatabaseQuery does not edit {unknown}.")
            if not self._editable():
                raise DatabaseError("Turn on Edit before changing this saved query.")
            self.update(**changes)

    def _editable(self) -> bool:
        """Whether the editable properties may change now: Edit on, or an ad hoc query."""
        return self.saved_query_id is None or self._editing

    def _editing_projection(self, modified: bool) -> dict[str, Any]:
        """Declare Edit, each field's edit while editable, and Save while there is one.

        The shape File.editing_projection gives a document: a toggle, one edit per
        field with the path of its input in the command, and Save only when the
        working state differs from what is stored.
        """
        editable = self._editable()
        actions: list[dict[str, Any]] = []
        if self.saved_query_id is not None:
            actions.append({"role": {"act": "toggle", "on": "query_edit"},
                            "command": {"command": "set_query_editing",
                                        "enabled": not self._editing}})
        if editable:
            actions.extend({"role": {"act": "edit", "on": "query_edit", "field": key},
                            "command": {"command": "edit_query", "changes": {}},
                            "inputs": {key: ["changes", key]}} for key in _EDITABLE)
        if modified and self.statement.strip():
            actions.append({"role": {"act": "save", "on": "query_edit"},
                            "command": {"command": "save_query"}})
        return {"enabled": editable, "actions": actions}

    def projection(self) -> dict[str, Any]:
        """What this query shows: its text and its reading state. Runs nothing."""
        if self._execution_state in ("running", "cancellation_requested") and self._projection_snapshot:
            return {**self._projection_snapshot, "execution": self._execution_projection()}
        with self._acting:
            modified = self.text() != self._opened_statement
            if self._save_control is not None:
                modified = (bool(self.statement.strip()) if self._saved_state is None
                            else (self.statement, self.sql_dialect,
                                  self.description, self.plan, self.saved_query_collection_id,
                                  tuple(self.backlog_ids or []), self.applied,
                                  self._save_name, self.visibility,
                                  self.saved_query_collection_path) != self._saved_state)
            modified = modified or self._save_error is not None
            # Proposed settings on a query never saved are unsaved work (#1868).
            modified = modified or (self._proposed and self.saved_query_id is None)
            settings_shown = self._save_control is not None or self._proposed
            return {
                **({"execution": self._execution_projection()} if self._execution_id else {}),
                "statement": self.text(),
                "pageable": self.pageable,
                "rows_per_page": self.rows_per_page,
                "current_page": self.current_page,
                "current_result": self.current_result,
                "order_by": list(self.order_by),
                "filters": list(self.filters),
                "connection": self.connection.name if self.connection is not None else None,
                "navigation": {"modified": modified, "can_close": not modified,
                               **({"label": self._save_name} if self.saved_query_id is not None else {})},
                # Edit, the field edits and Save, as the document pattern declares them (#1982).
                "query_edit": self._editing_projection(modified),
                **({"saved_query_id": self.saved_query_id, "save_error": self._save_error}
                   if self._save_control is not None else {}),
                **({"settings": {
                    "name": self._save_name,
                    # The live dialect, so an edit shows before Save (#1982).
                    "sql_dialect": (self.sql_dialect if self.sql_dialect is not None
                                    else str(getattr(self.connection, "provider", None) or "sql")),
                    **{key: self._saved_definition.get(key) for key in (
                        "collection_name", "owner_login",
                    )},
                    # The query's own visibility, live so an edit shows before Save,
                    # and the choices it may take (#2004).
                    "visibility": self.visibility,
                    "visibility_options": [{"value": value, "label": label}
                                           for value, label in _VISIBILITIES.items()],
                    "description": self.description, "plan": self.plan, "applied": self.applied,
                    "backlog_ids": self.backlog_ids,
                    "saved_query_collection_id": self.saved_query_collection_id,
                    # Its collection by path, live, the same read-only and in Edit (#1982),
                    # and the existing paths offered beside it once read.
                    "saved_query_collection_path": self.saved_query_collection_path,
                    **({"collection_options": self._collection_options()}
                       if self._collections is not None else {}),
                }} if settings_shown else {}),
                **({"result": self._result} if self._result is not None else {}),
            }

    def lint(self, ctx: Any) -> dict[str, Any]:
        """This query's current statement, formatted and checked by the artifact engine.

        DELEGATES, owns no rule: the installation's configured artifact engine
        (``rey_lib.artifacts``, SQLFluff) formats the statement, and the findings are
        what it could NOT resolve -- positioned against the formatted text, which is
        therefore the document they belong to (#1252; the Console's deleted
        ``lint_sql_text``, now an operation of the live query).

        The formatted SQL becomes this object's statement through its own update.
        Consumers display the ordinary projection; diagnostics describe that text.
        A statement changed while the engine worked is never replaced by an old
        answer. Nothing in ``execute`` formats or lints.

        Args:
            ctx: The runtime context, whose artifact configuration the engine reads.

        Returns:
            ``{"formattedSql", "diagnostics"}`` -- or only ``{"diagnostics": []}`` for
            an empty statement.

        Raises:
            ArtifactProcessingError: When the engine refuses; left to the caller's
                failure boundary.
        """
        # Imported here: the artifact engine is a consumer of this layer's text,
        # not a dependency of the query.
        from rey_lib.artifacts import artifact_config_from_ctx, lint_artifact, process_artifact

        with self._acting:
            sql = self.text()
        if not sql.strip():
            return {"diagnostics": []}
        config = artifact_config_from_ctx(ctx)
        formatted_sql = process_artifact(sql, "sql", config)
        findings = lint_artifact(formatted_sql, "sql", config)
        with self._acting:
            if self.text() != sql:
                raise DatabaseError("The SQL changed while linting; lint the current SQL again.")
            params = self.params
            self.update(statement=formatted_sql)
            self.params = params
        return {
            "formattedSql": formatted_sql,
            "diagnostics": [
                {
                    "message": str(item.get("message") or "SQL lint finding"),
                    "severity": str(item.get("severity") or "warning"),
                    "startLine": int(item.get("start_line") or 1),
                    "startColumn": int(item.get("start_column") or 1),
                    "endLine": int(item.get("end_line") or item.get("start_line") or 1),
                    "endColumn": int(
                        item.get("end_column") or (int(item.get("start_column") or 1) + 1)
                    ),
                    "code": str(item.get("code") or ""),
                    "source": str(item.get("source") or "sql-lint"),
                }
                for item in findings
            ],
        }

    def execute(self, *, routine: Any = None, arguments: Any = None,
                changed: Any = None) -> dict[str, Any]:
        """Execute this query as its own state says, on its connection.

        The mode is decided before any SQL runs (#1418). Where the provider
        divides the text into statements and there is more than one, it is a
        script: each statement executes once, in order, stopping at the first
        that fails; each result retains at most ``RESULT_ROW_LIMIT`` rows and is
        answered ``rows_per_page`` at a time. While retained, a further
        ``execute`` answers page ``current_page`` of result ``current_result``
        from what is held, and nothing runs again.

        Otherwise ``pageable`` reads page ``current_page`` of ``rows_per_page``
        rows. A provider that cannot page this text -- one that is not a query,
        such as a DO block, a call, a definition or a write -- declines before
        anything has run, and the text is then run once, unpaged, as when the
        query is not pageable: the answer says ``pageable`` False. Only that
        declination is answered so; a refusal, a failure or a cancellation
        reaches the caller. ``DatabaseQuery.page`` itself still raises the
        declination to its caller. Otherwise the query is run, each result
        holding at most ``RESULT_ROW_LIMIT`` rows.

        Raises:
            DatabaseError: If the query is bound to no connection, has no
                statement, or execution fails.
            UnsupportedDatabaseCapabilityError: If the provider cannot execute
                the text unpaged either; nothing has run.
        """
        self._projection_snapshot = self.projection()
        self._execution_observer = changed
        with self._execution(), self._acting:
            started = time.monotonic()
            self._result = None
            try:
                if routine is None:
                    self._result = self._execute_result()
                else:
                    if self.connection is None:
                        raise DatabaseError("DatabaseQuery is bound to no connection.")
                    answered = routine.call(self.connection.handle(), dict(arguments or {}))
                    rows = [dict(row) for row in answered] if isinstance(answered, (list, tuple)) else []
                    self._result = {"pageable": False, "results": [{
                        "columns": [{"name": name} for name in (rows[0] if rows else {})],
                        "rows": rows, "row_count": len(rows), "at_row_limit": False,
                    }], "row_limit": len(rows)}
            except AppError as failure:
                diagnostic = (failure.display_message if isinstance(failure, DatabaseError)
                              else str(failure))
                self._result = {
                    "pageable": False, "results": [{
                        "columns": [], "rows": [], "row_count": None,
                        "at_row_limit": False, "error": diagnostic,
                        "tab": {"status": "error"},
                    }],
                    "output": Content("Output", diagnostic, "text").projection()["content"],
                    "statistics": [Content("Execution", (
                        f"Execution failed.\nElapsed time: {(time.monotonic() - started) * 1000:.3f} ms"
                    ), "text").projection()["content"]],
                }
                raise
            self._result.update(self._execution_content((time.monotonic() - started) * 1000))
            return self._result

    def _execute_result(self) -> dict[str, Any]:
        """The existing run/page operation, while this query's act is held."""
        if self._script is not None:
            return self._script_page()
        if self.connection is None:
            raise DatabaseError("DatabaseQuery is bound to no connection.")
        # The highlighted part where there is one; the statement is left whole (#1419).
        written = self.selection if self.selection.strip() else self.text()
        if not written.strip():
            raise DatabaseError("DatabaseQuery has no statement to execute.")
        handle = self.connection.handle()
        # Recognised before execution, by the provider's own parser; None where the
        # provider divides nothing, and the text stays one unit as before (#1418).
        statements = _adapter(None).split_statements(handle, written)
        if statements is not None and len(statements) > 1:
            # A later page exists only in what a run retained; asked for one with
            # nothing retained, nothing runs again to make it (#1418).
            if int(self.current_page) or int(self.current_result):
                raise DatabaseError("This script's results are no longer held; run it "
                                    "again to see them. Nothing was executed.")
            return self._run_script(handle, statements)
        self._runner = self._runner or DatabaseQuery(written)
        as_written = self._runner
        as_written.statement = written
        page = None
        if self.pageable:
            try:
                page = as_written.page(
                    handle,
                    offset=int(self.current_page) * int(self.rows_per_page),
                    limit=int(self.rows_per_page),
                    order_by=list(self.order_by) or None,
                    filters=list(self.filters) or None,
                )
            except UnsupportedDatabaseCapabilityError:
                # A provider declines a text it cannot read as a subquery -- a
                # DO block, a call, a definition, a write -- before anything has
                # run (#1685), so the text has not executed. It is then run
                # once, unpaged, below: the same connection, role and
                # transaction handling as any run. Only this declination: a
                # permission refusal, a failure and a cancellation propagate.
                page = None
        if page is not None:
            return {
                "pageable": True,
                "columns": _columns(page.columns, page.column_kinds),
                "rows": list(page.rows),
                "total_row_count": page.total_row_count,
                "offset": page.offset,
                "limit": page.limit,
                "next_offset": page.next_offset,
                **({"max_page_size": page.max_page_size}
                   if page.max_page_size is not None else {}),
            }
        results = as_written.run(handle, limit=RESULT_ROW_LIMIT)
        return {
            "pageable": False,
            "results": [
                {
                    "columns": _columns(result.columns, result.column_kinds),
                    "rows": list(result.rows),
                    "row_count": result.row_count,
                    "at_row_limit": len(result.rows) >= RESULT_ROW_LIMIT,
                    # Stated only where it happened (#1664): later results not collected.
                    **({"collection_truncated": True} if result.collection_truncated else {}),
                }
                for result in results
            ],
            "row_limit": RESULT_ROW_LIMIT,
        }

    def _run_script(self, handle: Any, statements: list[str]) -> dict[str, Any]:
        """Execute each statement once, in order, and retain its results (#1418).

        Each statement runs through ``run`` -- the existing path, whose cursor is
        closed when it returns -- keeping at most ``RESULT_ROW_LIMIT`` rows of each
        result. The first statement that fails stops the script: the results
        before it are kept, and the failure is retained as its own entry naming
        the statement. Nothing is executed again to answer a later page.
        """
        retained: list[dict[str, Any]] = []
        # One runner for the whole script: a transaction a statement leaves open
        # stays with its DatabaseQuery and is rolled back when that ends (#3217).
        self._runner = self._runner or DatabaseQuery(statements[0])
        runner = self._runner
        for at, statement in enumerate(statements, 1):
            runner.statement = statement
            try:
                results = runner.run(handle, limit=RESULT_ROW_LIMIT)
            except DatabaseError as failure:
                retained.append({"error": (f"Statement {at} of {len(statements)} failed: "
                                           f"{failure.display_message}")})
                break
            retained.extend({
                "columns": _columns(result.columns, result.column_kinds),
                "rows": list(result.rows),
                "row_count": result.row_count,
                "at_row_limit": len(result.rows) >= RESULT_ROW_LIMIT,
                "page": 0,
            } for result in results)
        self._script = retained
        self.current_result = 0
        self.current_page = 0
        return self._script_page()

    def _script_page(self) -> dict[str, Any]:
        """Answer every retained result at its own page; runs nothing (#1418).

        ``current_page`` moves the page of result ``current_result`` only. The
        retained rows are shown in their own order: ordering and filtering need
        the database, so a request for either is refused, and each result's
        columns say they offer neither.

        Raises:
            DatabaseError: If ordering or filtering is asked of retained results.
        """
        script = self._script
        assert script is not None
        if self.order_by or self.filters:
            raise DatabaseError("A script's results are shown as retained; sorting and "
                                "filtering need the database and are not available.")
        size = max(1, int(self.rows_per_page))
        if 0 <= int(self.current_result) < len(script):
            script[int(self.current_result)]["page"] = max(0, int(self.current_page))
        results = []
        for held in script:
            if "error" in held:
                results.append({"columns": [], "rows": [], "row_count": None,
                                "at_row_limit": False, "error": held["error"],
                                "tab": {"status": "error"}})
                continue
            offset = held["page"] * size
            retained = len(held["rows"])
            results.append({
                "columns": [{**column, "sortable": False, "filter": False}
                            for column in held["columns"]],
                "rows": held["rows"][offset:offset + size],
                "row_count": held["row_count"],
                "at_row_limit": held["at_row_limit"],
                **({"paging": {
                    "offset": offset, "limit": size, "total_row_count": retained,
                    "next_offset": offset + size if offset + size < retained else None,
                }} if held["columns"] else {}),
            })
        return {"pageable": False, "results": results, "row_limit": RESULT_ROW_LIMIT,
                "current_result": int(self.current_result)}

    def _execution_content(self, elapsed_ms: float) -> dict[str, Any]:
        """Describe only facts this execution established, using canonical Content."""
        result = self._result
        assert result is not None
        summaries = []
        statistics = []
        results = [result] if result["pageable"] else result["results"]
        for at, one in enumerate(results, 1):
            if "error" in one:
                summaries.append(one["error"])
                statistics.append(Content(f"Result {at}", one["error"], "text")
                                  .projection()["content"])
                continue
            # A script's result counts the rows it retained, not the page in hand.
            returned = one["paging"]["total_row_count"] if "paging" in one else len(one["rows"])
            facts = [f"Execution time (all results): {elapsed_ms:.3f} ms",
                     f"Rows returned: {returned}"]
            summary = f"Result {at}: {returned} rows returned."
            if result["pageable"]:
                total = one["total_row_count"]
                facts.extend([f"Total rows: {total if total is not None else 'not reported'}",
                              f"Page offset: {one['offset']}", f"Page size: {one['limit']}"])
            else:
                count = one["row_count"]
                facts.append(f"Rows affected: {count if count is not None else 'not reported'}")
                if not one["columns"]:
                    summary = (f"Result {at}: {count} rows affected." if count is not None
                               else f"Result {at}: completed; affected row count not reported.")
                if one["at_row_limit"]:
                    facts.append(f"Row limit reached: {RESULT_ROW_LIMIT}; more rows unknown")
                    summary += f" Row limit reached ({RESULT_ROW_LIMIT}); more rows unknown."
                if one.get("collection_truncated"):
                    facts.append("Results after this one were executed but not collected")
                    summary += " Results after this one were executed but not collected."
            summaries.append(summary)
            statistics.append(Content(f"Result {at}", "\n".join(facts), "text").projection()["content"])
        return {
            "output": Content("Output", "\n".join(summaries) or "Execution completed.",
                              "text").projection()["content"],
            "statistics": statistics,
        }

    # -- the four ways to run -------------------------------------------------

    def rows(self, conn: Any, adapter: Any = None) -> tuple[dict[str, Any], ...]:
        """Run the statement on ``conn`` and return its rows, in the order returned.

        Each row is a plain dictionary of column to value; no rows -- including
        a driver answering nothing at all -- is an empty tuple. Executed through
        ``run`` (#1683): ``params`` bound by name, every row of the first result.
        """
        results = self.run(conn, limit=None, adapter=adapter)
        return tuple(dict(row) for row in results[0].rows) if results else ()

    def run(
        self,
        conn: Any,
        *,
        limit: int | None = None,
        result_mode: str = "dataset_result",
        commit: bool = False,
        offset: int | None = None,
        order_by: list[dict[str, Any]] | None = None,
        filters: list[dict[str, Any]] | None = None,
        read_only: bool = False,
        inserted_key: bool = False,
        batch_size: int | None = None,
        adapter: Any = None,
        run_log: Any = None,
        log_fields: Optional[Mapping[str, Any]] = None,
    ) -> tuple[Any, ...]:
        """Run the text as written: the canonical SQL execution entry point (#656).

        ``params`` (the query's own) are bound by name -- ``:name`` in the text,
        never interpolated; a query without parameters runs exactly as written.

        ``result_mode`` says whether and how results are collected:
        ``dataset_result`` (the default) returns every result the text produced,
        in order, at most ``limit`` rows from each, or every row where ``limit``
        is None -- a statement that returns no rows is still a result;
        ``scalar_result`` returns one result holding the first row's single
        value, refused when there is no row or more than one value;
        ``no_return`` executes the text, collects nothing and returns an empty
        tuple. Neither of the last two takes a ``limit``.

        ``commit`` says whether the execution owns its transaction (#1665). True:
        the provider runs the text in a transaction of the execution's own,
        commits it when the text succeeds and rolls back that transaction's work
        when it fails; a connection already holding a caller transaction is
        refused before anything runs, and that transaction is left untouched.
        Work the text itself explicitly commits before a later failure stays
        committed -- the guarantee covers the execution-owned transaction, not
        the text's own transaction control. False, the default, leaves the
        transaction with the caller exactly as before.

        ``offset`` pages the result (#1685): with it, the provider's paging reads
        one page of at most ``limit`` rows -- ``order_by`` and ``filters`` applied,
        ``read_only`` requiring provider-enforced read-only execution -- and the
        answer is a one-element tuple holding the ``PageResult``, with the size of
        the whole. A provider declines a statement it cannot page before it has
        run. Paging takes a limit, binds no parameters and commits nothing;
        ``order_by``, ``filters`` and ``read_only`` page, so they need an offset.

        A statement a provider's builder produced runs as it was built (#1687):
        a SQLAlchemy Core statement carrying its own bound values, or text with
        positional markers and its values in ``params``. ``inserted_key`` asks
        for the inserted row's key as the one row of the result: a statement
        that returns it answers it as that row; where the driver reports it
        instead, the provider reads it there.

        ``batch_size`` executes a statement once per batch of parameter rows
        (#1688): ``params`` is the list of rows, run ``batch_size`` at a time by
        the provider's own native batch execution, with ``no_return``.

        Raises:
            DatabaseError: If the result mode or its limit is not one this
                answers, or execution fails.
            UnsupportedDatabaseCapabilityError: If the provider does not execute
                with the requested parameters, result mode or commit; nothing
                has run.
        """
        if result_mode not in ("dataset_result", "scalar_result", "no_return"):
            raise DatabaseError(f"DatabaseQuery.run does not answer result_mode {result_mode!r}.")
        if result_mode != "dataset_result" and limit is not None:
            raise DatabaseError(
                f"DatabaseQuery.run collects no rows up to a limit for {result_mode}, "
                "so it takes no limit."
            )
        if not isinstance(commit, bool):
            raise DatabaseError("DatabaseQuery.run requires commit to be a boolean.")
        if batch_size is not None and (
            not isinstance(batch_size, int) or batch_size < 1 or result_mode != "no_return"
            or isinstance(self.params, Mapping) or offset is not None or inserted_key
        ):
            raise DatabaseError("DatabaseQuery.run executes a batch of parameter rows, "
                                "a positive batch_size at a time, with no_return.")
        if inserted_key and (result_mode != "dataset_result" or offset is not None):
            raise DatabaseError("DatabaseQuery.run answers an inserted key as a "
                                "dataset_result, unpaged.")
        if offset is None:
            if order_by or filters or read_only:
                raise DatabaseError("DatabaseQuery.run orders, filters and reads only "
                                    "pages read-only; give an offset to page.")
        else:
            self._unbound("run")
            if result_mode != "dataset_result" or limit is None or commit:
                raise DatabaseError("DatabaseQuery.run pages a dataset_result up to a "
                                    "limit and commits nothing.")
        with self._execution():
            self._check_cancelled()
            executor = _adapter(adapter)
            probe = getattr(executor, "supports_provider_capability", None)
            if callable(probe):
                self._cancellation_supported = probe(conn, "cancel_execution")
                self._execution_changed()
            started = time.monotonic() if run_log is not None else 0.0
            succeeded = False
            try:
                results = tuple(executor.execute_statements(
                    conn, self.statement, params=_parameters(self.params), limit=limit,
                    result_mode=result_mode, commit=commit, offset=offset, order_by=order_by,
                    filters=filters, read_only=read_only, inserted_key=inserted_key,
                    batch_size=batch_size,
                ))
                succeeded = True
                return results
            finally:
                if run_log is not None:
                    from rey_lib.logs import log_sql_execution

                    failure = None if succeeded else sys.exception()
                    log_sql_execution(run_log, **dict(log_fields or {}),
                        execution_id=self._execution_id,
                        status=("cancelled" if getattr(failure, "cancelled", False) else
                                "failed" if failure is not None else "success"),
                        duration_ms=int((time.monotonic() - started) * 1000),
                        error_message=(str(failure) if isinstance(failure, AppError) else
                                       type(failure).__name__ if failure is not None else ""))

    def page(
        self,
        conn: Any,
        *,
        offset: int,
        limit: int,
        order_by: list[dict[str, Any]] | None = None,
        filters: list[dict[str, Any]] | None = None,
        adapter: Any = None,
        read_only: bool = False,
        run_log: Any = None,
        log_fields: Optional[Mapping[str, Any]] = None,
    ) -> PageResult:
        """One page of the text's result, and the size of the whole.

        ``read_only`` requires provider-enforced read-only execution. Unsupported
        providers refuse; this call never retries through an eager/write path.

        Executed through ``run`` (#1685).

        Raises:
            UnsupportedDatabaseCapabilityError: If the provider cannot page this
                text, raised before it has run. What that means is the caller's.
            DatabaseError: If the query carries parameters, or execution fails.
        """
        self._unbound("page")
        return self.run(conn, limit=limit, offset=offset, order_by=order_by,
                        filters=filters, read_only=read_only, adapter=adapter,
                        **({"run_log": run_log, "log_fields": log_fields} if run_log is not None else {}))[0]

    def read(
        self, conn: Any, *, limit: int | None = None, adapter: Any = None,
    ) -> StatementResult:
        """Run one read and return its columns and its rows, in the order returned.

        What ``rows`` cannot answer (backlog 757): the COLUMNS are kept even
        when no row comes back, because a result states them whether or not it
        has any; and the read can be BOUNDED, so learning a result's shape
        costs one row and a sample costs its size.

        ``limit=None`` is every row -- a different act from a large number,
        which would silently truncate the day the result outgrew it.
        ``limit=n`` stops after ``n``. Every provider that reads answers it.

        Executed through ``run`` (#1684): the first result's columns and rows.

        Returns:
            The one result, as the canonical ``StatementResult``. ``row_count``
            is None: a read affects nothing, so there is no count to report.

        Raises:
            DatabaseError: If the query carries parameters, or execution fails.
        """
        self._unbound("read")
        results = self.run(conn, limit=limit, adapter=adapter)
        first = results[0] if results else StatementResult(columns=[], rows=[])
        return StatementResult(columns=list(first.columns), rows=list(first.rows))

    def _unbound(self, mode: str) -> None:
        """Refuse parameters a mode cannot bind, rather than run without them."""
        if self.params:
            raise DatabaseError(
                f"DatabaseQuery.{mode} executes the text as written and binds no "
                f"parameters; this query carries {sorted(self.params)}."
            )


def _parameters(params: Any) -> Any:
    """The query's parameters in the form they were given: by name, or positional (#1687)."""
    if params is None:
        return {}
    return dict(params) if isinstance(params, Mapping) else list(params)


def _adapter(adapter: Any) -> Any:
    """The adapter handed in, or the shared primitive beneath."""
    if adapter is None:
        from rey_lib.db.db_adapter import DBAdapter  # noqa: PLC0415 -- imports widely

        adapter = DBAdapter()
    return adapter


def _columns(names: list[str], kinds: Mapping[str, str]) -> list[dict[str, Any]]:
    """A result's columns, each by name with the kind its provider stated."""
    return [{"name": name, **({"kind": kinds[name]} if name in kinds else {})}
            for name in names]


def _sql_literal(value: Optional[Any]) -> str:
    """Any value as the SQL literal that stands for it.

    A number as itself, absence as NULL, a boolean as TRUE/FALSE, and
    everything else as quoted text with its quotes doubled. A value that looks
    like SQL is text like any other -- rendered, never spliced, so it can close
    no literal and open no statement of its own.
    """
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"
