"""What a PostgreSQL routine body references, and what could not be established.

The database index stores a graph an agent traverses instead of reopening
stored-procedure bodies. PostgreSQL supplies none of it for a string-bodied
routine -- it records dependencies from externally visible properties and does
not inspect string literal bodies -- so this reads the body and says what it
found.

**The contract is honesty, not coverage.** Every reference either becomes an
observation or becomes a recorded gap:

    reference established        -> a read / write / call, as written
    construct seen, not static   -> a gap, and status partial
    body cannot be analyzed      -> status unparsed, no observations
    no analyzer for the language -> status unsupported

> **Every parser failure for an in-contract fragment must alter the object's
> evidence or status. No parser failure may be observationally invisible.**

That invariant is here because it is easy to break and invisible once broken.
The benchmark harness that chose this parser broke it on its first attempt: a
``RETURN app.f_one() + 1`` is stored as an *expression* rather than a statement,
``parse_sql`` raised, and an ``except: continue`` made the call disappear while
the routine still looked completely analyzed.

**Binding is not this module's business.** It reports names as they were
written. Whether ``customer`` is ``app.customer`` depends on ``search_path``,
which the index does not resolve, and deciding it here would let a name that is
merely unique in one snapshot impersonate PostgreSQL's own resolution.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "RoutineAnalysis", "analyse_routine", "analyse_view", "ANALYZABLE_LANGUAGES",
    "SQL_FRAGMENT", "TEXT_FRAGMENT",
    "Derivation", "DerivationInput", "derivation_place", "expression_head",
    "CreatedTable", "ALL_COLUMNS", "READ_OPERATIONS", "WRITE_OPERATIONS", "CREATE_OPERATIONS",
]

#: Languages this module can read. A routine in any other language is
#: ``unsupported`` -- an honest statement that no analyzer applies, never a
#: silent empty result.
ANALYZABLE_LANGUAGES = frozenset({"sql", "plpgsql"})

#: What a fragment this module reads is written in, in the shared viewers' language
#: vocabulary (``rey_lib.viewers.language.APPROVED_TEXT_LANGUAGES``, #1577) -- the
#: fragment's own, never its routine's. SQL: what libpg_query read as SQL -- a
#: statement, a condition or value PL/pgSQL evaluates as a SQL expression, an
#: exception handler's conditions, a transform's expression, a variable's default.
SQL_FRAGMENT = "sql"
#: Text no parser read as SQL: a RAISE message, or the keyword that stands for a
#: statement with no text of its own (RETURN, EXIT).
TEXT_FRAGMENT = "text"

#: How libpg_query marks a PL/pgSQL fragment. A fragment handed to the wrong
#: parser fails, and failing quietly is how a reference disappears -- so the
#: mode is read rather than guessed.
#:
#: 0 is an ordinary statement. 2 is an expression: ``RETURN a + 1`` is not
#: parseable as SQL alone and must be wrapped. 3, 4 and 5 are assignments with
#: one, two or three targets, whose text is ``target := expression`` -- the
#: reference lives in the right-hand side.
_STATEMENT_MODE = 0
_EXPRESSION_MODE = 2
_ASSIGNMENT_MODES = frozenset({3, 4, 5})


@dataclass
class Statement:
    """One statement of a routine body, in its place in the control flow (#1469).

    ``path`` is its position within THIS version of the routine -- the body's own
    statements ``1``, ``2`` ...; a branch's under its statement (``2.then.1``,
    ``2.elsif.1`` with its statements ``2.elsif.1.1``, ``2.else.1``, ``3.loop.1``,
    ``4.when.1``, ``exception.1``) -- never an identity across source changes.
    ``ordinal`` is its place in the statement order as written; ``operation``
    its type (``if``, ``raise``, ``select``, ``insert``, ``call``, ``execute`` ...);
    ``expression`` its condition or SQL text; ``line`` its line in the routine's
    definition, ``None`` where the parser states none; ``language`` what that text
    is written in (``SQL_FRAGMENT``, ``TEXT_FRAGMENT``, #1577) -- the fragment's
    own, never its routine's. What it reads, writes and calls is named as written,
    and binding is the caller's, as for the routine.
    """

    path: str
    ordinal: int
    operation: str
    expression: str
    line: int | None
    language: str
    reads: set[str] = field(default_factory=set)
    writes: set[str] = field(default_factory=set)
    calls: set[str] = field(default_factory=set)
    #: Why what it references could not be established: dynamic SQL, or a
    #: fragment that does not parse. Recorded, never skipped.
    gaps: list[str] = field(default_factory=list)
    #: The tables it creates, named as :class:`CreatedTable` names them.
    creates: set[str] = field(default_factory=set)
    #: (relation as written, operation): every operation it performs on what it
    #: reads and writes -- ``READ_OPERATIONS``, ``WRITE_OPERATIONS``.
    operations: set[tuple[str, str]] = field(default_factory=set)
    #: The variables and parameters it assigns, by name (#1469).
    assigns: set[str] = field(default_factory=set)
    #: The variables and parameters it uses, by name, each with the ordinals of
    #: the statements whose assignment can reach this use in the routine's order
    #: and control flow; 0 is the initial value (the default, or the caller's
    #: argument). Never every assignment: only those that can reach it.
    uses: dict[str, set[int]] = field(default_factory=dict)


#: The one member of a created table whose columns its CREATE statement does not
#: state -- a ``SELECT *``, a ``LIKE`` (#1469).
ALL_COLUMNS = "all_columns"


@dataclass(frozen=True)
class Variable:
    """A variable a PL/pgSQL routine declares (#1469): a member of its routine.

    ``ordinal`` is its place in the declaration order; ``data_type`` its declared
    type as the parser states it (``record`` for a record); ``line`` its line in
    the definition; ``default`` its default value as written, empty for none.
    """

    name: str
    ordinal: int
    data_type: str
    line: int | None
    default: str


@dataclass(frozen=True)
class CreatedTable:
    """A table a routine creates (#1469): a workflow from the objects its query
    reads to this destination.

    ``name`` is where the server puts it: ``schema.table`` as written, a TEMP
    table in ``pg_temp``. ``columns`` are the CREATE statement's, in order:
    its column list, else its query's output names, ``ALL_COLUMNS`` where the
    statement does not state them.
    """

    name: str
    columns: tuple[str, ...]


@dataclass
class RoutineAnalysis:
    """What one routine body was found to reference, and how completely.

    ``status`` answers *did analysis finish*, never *is the graph complete*.
    A routine may be analyzed perfectly and still name something this module
    declines to bind; that is the caller's concern and is recorded per
    reference, not here.
    """

    status: str
    reads: set[str] = field(default_factory=set)
    writes: set[str] = field(default_factory=set)
    calls: set[str] = field(default_factory=set)
    #: Why completeness could not be asserted. Non-empty exactly when the
    #: status is ``partial``.
    gaps: list[str] = field(default_factory=list)
    #: Columns In -> Transform -> Columns Out, one per transform, as the
    #: statements name them (#1425). Binding them to indexed members is the
    #: caller's, as binding relations is.
    derivations: list["Derivation"] = field(default_factory=list)
    #: Why a column derivation could not be established. Kept apart from
    #: ``gaps``, which -- with ``status`` -- answer for the READ/WRITE/CALL
    #: analysis exactly as before; the caller publishes both.
    derivation_gaps: list[str] = field(default_factory=list)
    #: The PL/pgSQL variables the body declares, parameters included. A name
    #: that binds to no column may be one of these, which says why it does not.
    variables: frozenset[str] = frozenset()
    #: Columns read only to ORDER the result. They shape no value and no row, so
    #: they are not a transform; they are kept because the catalog counts them
    #: among a view's input columns, and the two are compared.
    ordering: list["DerivationInput"] = field(default_factory=list)
    #: What the body does, statement by statement, in its control flow (#1469).
    statements: list[Statement] = field(default_factory=list)
    #: The tables the body creates, in the order first written (#1469).
    created: list[CreatedTable] = field(default_factory=list)
    #: (relation as written, operation): every operation the body performs (#1469).
    operations: set[tuple[str, str]] = field(default_factory=set)
    #: The variables the body declares, in declaration order (#1469).
    declared: list[Variable] = field(default_factory=list)


def analyse_routine(definition: str, language: str,
                    outputs_of: Callable[[str], dict[int, str]] | None = None,
                    columns_of: Callable[[str], list[str] | None] | None = None,
                    ) -> RoutineAnalysis:
    """Read one routine definition.

    Takes the **whole** ``CREATE FUNCTION``/``CREATE PROCEDURE`` statement, as
    ``pg_get_functiondef`` returns it, rather than the body alone. The
    signature is not decoration: PL/pgSQL is parsed against its declared return
    type, so a body lifted out and re-wrapped in a synthetic ``RETURNS void``
    makes an ordinary ``RETURN expr`` unparseable -- a routine that reads
    perfectly well would be reported ``unparsed``.

    Args:
        definition: The complete routine definition from the provider.
        language: The routine's language, lowercased by the caller.
        outputs_of: For a procedure as a CALL names it, the positions of the
            arguments it gives back and their modes (``OUT``, ``INOUT``) -- the
            variables a CALL assigns (#1469). ``None``: no CALL assigns.
        columns_of: For a relation as the body names it, its columns in order, as
            the caller's index holds them; None where it holds none -- what a
            ``*`` expands against (#1481). ``None``: no star expands.

    Returns:
        What it references, and how far analysis got. **This never raises for a
        body it cannot read** -- an unreadable body is a result, not an error,
        because one routine's syntax must not end an indexing run. A failure of
        the surrounding infrastructure is a different thing and does propagate.
    """
    if language not in ANALYZABLE_LANGUAGES:
        return RoutineAnalysis(status="unsupported")

    try:
        from pglast import parse_plpgsql, parse_sql
    except ImportError:
        # The analyzer is not installed. Saying so is not the same as saying
        # the routine has no references.
        return RoutineAnalysis(status="unsupported")

    found = _Found(columns_of=columns_of)
    if language == "sql":
        body = _sql_body(definition, parse_sql)
        if body is None:
            return RoutineAnalysis(status="unparsed")
        try:
            _collect(parse_sql(body), found)
        except Exception:
            return RoutineAnalysis(status="unparsed")
        _derive_sql_body(body, found)
        found.statements = _sql_statements(definition, body, parse_sql)
        return found.as_analysis()

    tree = None
    for attempt in _definition_readings(definition):
        try:
            tree = parse_plpgsql(attempt)
            break
        except Exception:
            continue
    if tree is None:
        return RoutineAnalysis(status="unparsed")

    if "PLpgSQL_stmt_dynexecute" in json.dumps(tree):
        # A statement built at run time. Its target cannot be established
        # statically, and everything else found in this body still stands.
        found.gaps.append("dynamic EXECUTE: target not statically determinable")

    for fragment, mode in _fragments(tree):
        for attempt in _readings(fragment, mode):
            try:
                _collect(parse_sql(attempt), found)
                break
            except Exception:
                continue
        else:
            # Recorded, never skipped. This is the invariant.
            found.gaps.append(f"unparseable fragment: {fragment[:120]}")

    reader = _StatementReader(definition)
    found.statements = reader.read(tree)
    found.declared = _ValueFlow(reader, outputs_of).run(tree)
    _derive_plpgsql(tree, found, reader.of_node)
    return found.as_analysis()


def expression_head(expression: str) -> str:
    """What a transform's expression applies, as a short name (#1426's map labels).

    The expression is the one this analyser deparsed (``Derivation.expression``):
    a function call answers its function's name, a column reference the column
    it reads as written, a cast what it casts, COALESCE / CASE their keyword. Anything else
    -- or text that does not parse -- answers an empty string: the caller shows
    the transform's role alone, and the full expression stays where it is.
    """
    from pglast import ast as A
    from pglast import parse_sql
    from pglast.parser import ParseError

    try:
        tree = parse_sql(f"SELECT {expression}")
    except ParseError:
        return ""
    node = tree[0].stmt.targetList[0].val
    while isinstance(node, A.TypeCast):
        node = node.arg
    if isinstance(node, A.FuncCall):
        return str(node.funcname[-1].sval)
    if isinstance(node, A.ColumnRef) and all(isinstance(one, A.String) for one in node.fields):
        return ".".join(str(one.sval) for one in node.fields)
    if isinstance(node, A.CoalesceExpr):
        return "COALESCE"
    if isinstance(node, A.CaseExpr):
        return "CASE"
    return ""


def carries_forward(expression: str) -> bool:
    """Whether a value transform only carries a column forward (#1426): its
    expression, as this analyser deparsed it, is a bare column reference -- no
    function, cast, operator or literal. False for anything else, and for text
    that does not parse.
    """
    from pglast import ast as A
    from pglast import parse_sql
    from pglast.parser import ParseError

    if not expression.strip():
        return False
    try:
        tree = parse_sql(f"SELECT {expression}")
    except ParseError:
        return False
    node = tree[0].stmt.targetList[0].val
    return isinstance(node, A.ColumnRef) and all(isinstance(one, A.String)
                                                 for one in node.fields)


def derivation_place(key: str, role: str) -> tuple[str, str]:
    """Where a transform sits and what it produces, as its key states them (#1426).

    The key is ``<statement>.<query path>.<role>.<ordinal>.<name>`` (``Derivation``,
    built by ``_Deriver._transform``). Answers the innermost named query on the
    path -- a CTE's name, a FROM subquery's alias -- or "" for the statement's
    own query; and the name it produces. Both "" when the key is not in that form.
    """
    match = re.match(rf"^\d+\.(.*)\.{re.escape(role)}\.\d+\.(.*)$", key)
    if match is None:
        return "", ""
    path, name = match.groups()
    named = [segment.split(":", 1)[1] for segment in path.split(".")
             if segment.startswith(("cte:", "sub:"))]
    return (named[-1] if named else ""), name


def _sql_body(definition: str, parse_sql: Any) -> str | None:
    """The body of a SQL-language routine, taken from its own definition.

    ``None`` where the definition does not parse or carries no body, which the
    caller turns into ``unparsed`` rather than into an empty result.
    """
    from pglast import ast as A

    try:
        tree = parse_sql(definition)
    except Exception:
        return None
    for node in _walk(tree):
        if isinstance(node, A.CreateFunctionStmt):
            for option in node.options or ():
                if option.defname == "as" and option.arg:
                    return option.arg[0].sval
    return None


@dataclass
class _Found:
    reads: set[str] = field(default_factory=set)
    writes: set[str] = field(default_factory=set)
    calls: set[str] = field(default_factory=set)
    ctes: set[str] = field(default_factory=set)
    gaps: list[str] = field(default_factory=list)
    derivations: list["Derivation"] = field(default_factory=list)
    derivation_gaps: list[str] = field(default_factory=list)
    variables: frozenset[str] = frozenset()
    ordering: list["DerivationInput"] = field(default_factory=list)
    statements: list[Statement] = field(default_factory=list)
    #: name -> columns, for each table created, in the order first written.
    created: dict[str, tuple[str, ...]] = field(default_factory=dict)
    operations: set[tuple[str, str]] = field(default_factory=set)
    declared: list[Variable] = field(default_factory=list)
    #: A relation, as written, to its columns in order -- the caller's index;
    #: None where it holds none (#1481). What a star expands against.
    columns_of: Callable[[str], list[str] | None] | None = None

    def as_analysis(self) -> RoutineAnalysis:
        """Settle reads against CTEs, and state the status."""
        # A CTE is a name inside the query rather than an object. A relation a
        # statement acts on is not collected as read merely because it is named
        # (_collect), so a relation both read and written is read: its select or
        # lock is kept beside its write (#1469).
        reads = self.reads - self.ctes
        return RoutineAnalysis(
            status="partial" if self.gaps else "complete",
            reads=reads,
            writes=set(self.writes),
            calls=set(self.calls),
            gaps=list(self.gaps),
            derivations=list(self.derivations),
            derivation_gaps=list(self.derivation_gaps),
            variables=self.variables,
            ordering=list(self.ordering),
            statements=list(self.statements),
            created=[CreatedTable(name, columns) for name, columns in self.created.items()],
            operations=_without_ctes(self.operations, self.ctes),
            declared=list(self.declared),
        )


#: A routine returning a set of a composite from a schema libpg_query cannot
#: look up. Anchored on RETURNS, and only ever applied to the signature.
_QUALIFIED_SETOF_RETURN = re.compile(
    r"\bRETURNS\s+SETOF\s+[A-Za-z_][\w$]*\s*\.\s*[A-Za-z_][\w$]*",
    re.IGNORECASE,
)

#: Where the signature stops and the body starts. pg_get_functiondef emits the
#: body dollar-quoted; the single-quoted form is accepted because a definition
#: may arrive from somewhere else.
_BODY_DELIMITER = re.compile(r"\bAS\s+(\$[\w$]*\$|')", re.IGNORECASE)


def _definition_readings(definition: str) -> tuple[str, ...]:
    """The ways this whole definition might be parsed, best first.

    The definition as written is always tried first, so nothing that parses
    today takes a different route.

    THE SECOND READING EXISTS FOR ONE LIBPG_QUERY LIMIT. ``parse_plpgsql``
    resolves the routine's RETURN TYPE, and the library -- parsing outside a
    running server -- refuses any schema but ``pg_catalog`` and ``public``:

        Not implemented (LookupExplicitNamespace only supports pg_catalog
        and public)

    So ``RETURNS SETOF control.file_manifest`` cannot be read, while the body
    beneath it is perfectly ordinary. The return type is not something this
    module reports on -- it collects what a body READS, WRITES and CALLS -- so
    substituting a type the parser can resolve removes an obstacle without
    touching the answer. Only the RETURNS clause is rewritten; the body is
    never altered.

    ``SETOF record`` and not ``record``: plpgsql validates the body against the
    declared return, and a body using ``RETURN QUERY`` is rejected outright by
    a non-SETOF signature. Set-ness has to survive the substitution.

    Routines in ``LANGUAGE sql`` never hit this -- ``parse_sql`` does not
    resolve the return type -- which is why nine sibling routines returning the
    same composite parse today and the one converted to plpgsql does not.
    """
    # THE SIGNATURE ONLY. Split at the body delimiter and substitute in the head,
    # so a routine whose body happens to contain this text -- a literal that
    # builds DDL, say -- cannot have that literal rewritten. A first-match
    # substitution over the whole definition would reach it.
    body = _BODY_DELIMITER.search(definition)
    head, tail = ((definition[:body.start()], definition[body.start():])
                  if body else (definition, ""))
    if not _QUALIFIED_SETOF_RETURN.search(head):
        return (definition,)
    return (
        definition,
        _QUALIFIED_SETOF_RETURN.sub("RETURNS SETOF record", head, count=1) + tail,
    )


def _readings(fragment: str, mode: int | None) -> tuple[str, ...]:
    """The ways this fragment might be parsed, best first.

    An assignment's reference is in its right-hand side: ``v := f(x)`` calls
    ``f``, and the target is a variable rather than a database object. Handing
    the whole assignment to a statement parser fails, which is why 26 of this
    estate's 65 routines were first reported ``partial`` -- honestly, but
    needlessly.

    The bare fragment is always tried last, so a mode this function does not
    know still gets a chance before it is recorded as a gap.
    """
    if mode in _ASSIGNMENT_MODES:
        _, separator, right = fragment.partition(":=")
        if separator and right.strip():
            return (f"SELECT {right.strip()}", fragment)
    if mode == _EXPRESSION_MODE:
        return (f"SELECT {fragment}", fragment)
    return (fragment,)


def _fragments(tree: Any, out: list[tuple[str, int]] | None = None) -> list[tuple[str, int]]:
    """Every SQL fragment in a PL/pgSQL tree, with its parse mode.

    The mode matters: libpg_query marks expressions distinctly, and handing one
    to a statement parser fails. Losing that distinction is how a call
    disappears.
    """
    out = out if out is not None else []
    if isinstance(tree, dict):
        for key, value in tree.items():
            if key == "PLpgSQL_expr" and isinstance(value, dict) and "query" in value:
                out.append((value["query"], value.get("parseMode")))
            else:
                _fragments(value, out)
    elif isinstance(tree, list):
        for item in tree:
            _fragments(item, out)
    return out


def _collect(tree: Any, found: _Found) -> None:
    """Read one parsed statement into reads, writes, calls, CTE names, the tables
    it creates and the operation it performs on each relation it names (#1469).

    Every operation is kept, wherever it is written: a data-modifying WITH
    states its own INSERT / UPDATE / DELETE, an ON CONFLICT DO UPDATE both its
    insert and its update, a locking SELECT both its select and its lock.
    """
    from pglast import ast as A

    # The relations a statement acts on -- creates, writes, locks -- are not
    # also read merely because the statement names them.
    acted: list[Any] = []
    for node in _walk(tree):
        created = _created(node)
        if created is not None:
            relation, columns = created
            acted.append(relation)
            found.created.setdefault(_created_name(relation), columns)
            # Creating a table is an operation on it (#1477).
            found.operations.add((_created_name(relation), "create"))
        if isinstance(node, A.CommonTableExpr):
            found.ctes.add(node.ctename)
        elif isinstance(node, (A.InsertStmt, A.UpdateStmt, A.DeleteStmt, A.MergeStmt)):
            if node.relation is not None:
                acted.append(node.relation)
                _operate(found, _qualified(node.relation), _write_operations(node))
        elif isinstance(node, A.TruncateStmt):
            acted.extend(node.relations or ())
            for relation in node.relations or ():
                _operate(found, _qualified(relation), ("truncate",))
        elif isinstance(node, A.DropStmt) and node.removeType in _dropped_relations():
            for written in node.objects or ():
                _operate(found, ".".join(part.sval for part in written), ("drop",))
        elif isinstance(node, A.LockStmt):
            acted.extend(node.relations or ())
            for relation in node.relations or ():
                _operate(found, _qualified(relation), ("lock",))
        elif isinstance(node, A.RangeVar):
            if not any(node is one for one in acted):
                _operate(found, _qualified(node), ("select",))
        if isinstance(node, A.SelectStmt) and node.lockingClause:
            # FOR UPDATE OF a: `a` names what is locked, not a relation read.
            acted.extend(relation for clause in node.lockingClause
                         for relation in clause.lockedRels or ())
            for name in _locked(node):
                _operate(found, name, ("lock",))
        elif isinstance(node, A.CallStmt):
            if node.funccall is not None:
                found.calls.add(_dotted(node.funccall.funcname))
        elif isinstance(node, A.FuncCall):
            found.calls.add(_dotted(node.funcname))


# -- a routine's statements, in their control flow (#1469) ----------------------

#: How the PL/pgSQL parser names a statement node.
_STATEMENT_NODE = "PLpgSQL_stmt_"
#: Statement types whose parser name is not the language's own word for them.
#: Every other type is named as the parser names it (``if``, ``raise``,
#: ``assign`` ...), and an SQL statement by what it is (``select``, ``insert`` ...).
_OPERATION_NAMES = {
    "fori": "for", "fors": "for_query", "forc": "for_cursor", "foreach_a": "foreach",
    "dynfors": "for_execute", "dynexecute": "execute", "getdiag": "get_diagnostics",
    "return_next": "return_next", "return_query": "return_query",
}
#: Statement types that run SQL of their own: named by that SQL's type.
_SQL_RUNNING = frozenset({"execsql"})
#: Statement types whose SQL is built at run time.
_DYNAMIC = frozenset({"dynexecute", "dynfors"})
#: Where a statement holds statements of its own, and the path label each place
#: takes. A block's own body is numbered directly under it.
_NESTED = {"then_body": "then", "else_body": "else", "else_stmts": "else", "body": "loop"}
#: Branches that test a condition of their own: (list key, node, label, condition key).
_BRANCHES = (
    ("elsif_list", "PLpgSQL_if_elsif", "elsif", "cond"),
    ("case_when_list", "PLpgSQL_case_when", "when", "expr"),
)
#: The gap a statement whose SQL is built at run time records.
_DYNAMIC_GAP = "dynamic EXECUTE: target not statically determinable"


def _operation_of_sql(statement: Any) -> str:
    """An SQL statement's type, as its parse node names it: ``SelectStmt`` is
    ``select``, ``CreateTableAsStmt`` ``create_table_as``."""
    name = type(statement).__name__
    name = name[:-len("Stmt")] if name.endswith("Stmt") else name
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _sql_statements(definition: str, body: str, parse_sql: Any) -> list[Statement]:
    """A SQL-language routine's statements, in order: no control flow (#1469)."""
    import pglast

    try:
        parsed = parse_sql(body)
    except pglast.Error:
        return []
    start = definition.find(body)
    statements: list[Statement] = []
    for ordinal, raw in enumerate(parsed, start=1):
        location = raw.stmt_location or 0
        text = body[location:location + raw.stmt_len] if raw.stmt_len else body[location:]
        lead = len(text) - len(text.lstrip())
        found = _Found()
        _collect(raw.stmt, found)
        statements.append(Statement(
            path=str(ordinal), ordinal=ordinal, operation=_operation_of_sql(raw.stmt),
            expression=text.strip().rstrip(";").strip(),
            line=(definition[:start + location + lead].count("\n") + 1) if start >= 0 else None,
            # A SQL-language routine's statement, as libpg_query read it.
            language=SQL_FRAGMENT,
            reads=found.reads - found.ctes, writes=set(found.writes),
            calls=set(found.calls), creates=set(found.created),
            operations=_without_ctes(found.operations, found.ctes)))
    return statements


class _StatementReader:
    """A PL/pgSQL routine's statements, in their control flow (#1469).

    Read from the tree :func:`analyse_routine` already parsed: each statement
    with its path, its order as written, its type, its text, its line in the
    definition, and what its own SQL reads, writes and calls -- by the same
    readings the routine's own references are collected with.
    """

    def __init__(self, definition: str) -> None:
        # The parser numbers a body's lines from the line its opening quote is on.
        opening = _BODY_DELIMITER.search(definition)
        self._first_line = definition[:opening.end()].count("\n") + 1 if opening else None
        self._statements: list[Statement] = []
        #: The statement each tree node was read as: a statement, an ELSIF / WHEN
        #: branch, an exception handler.
        self.of_node: dict[int, Statement] = {}

    def line(self, lineno: Any) -> int | None:
        """A parser line number as the definition's own line."""
        return (self._first_line + int(lineno) - 1
                if lineno and int(lineno) > 0 and self._first_line is not None else None)

    @staticmethod
    def body(tree: Any) -> list[dict[str, Any]]:
        """The block the author wrote, of each function in the tree."""
        return [_StatementReader._written(
                    ((function.get("PLpgSQL_function") or {}).get("action") or {})
                    .get(f"{_STATEMENT_NODE}block") or {})
                for function in (tree if isinstance(tree, list) else [tree])]

    def read(self, tree: Any) -> list[Statement]:
        """Every statement of the routine's body, in the order written."""
        for function in tree if isinstance(tree, list) else [tree]:
            block = (function.get("PLpgSQL_function") or {}).get("action") or {}
            outer = self._written(block.get(f"{_STATEMENT_NODE}block") or {})
            # The routine's own block is its body: its statements are numbered
            # from 1, and its handlers under ``exception``.
            self._sequence(outer.get("body"), "")
            self._handlers(outer, "")
        return self._statements

    @staticmethod
    def _written(outer: dict[str, Any]) -> dict[str, Any]:
        """The block the author wrote. A body with exception handlers is wrapped by
        the parser in a block of its own -- no line, holding the written block and
        an added RETURN -- which is not part of what the routine says."""
        if outer.get("lineno"):
            return outer
        written = [node for item in outer.get("body") or ()
                   for key, node in item.items()
                   if key == f"{_STATEMENT_NODE}block" and node.get("lineno")]
        return written[0] if len(written) == 1 else outer

    def _sequence(self, items: Any, prefix: str) -> None:
        """A list of statements, numbered under ``prefix``."""
        number = 0
        for item in items or ():
            key, node = next(iter(item.items()))
            # A statement the parser added (a procedure's closing RETURN) was not
            # written, so it has no line and is not stated.
            if not key.startswith(_STATEMENT_NODE) or not node.get("lineno"):
                continue
            number += 1
            self._statement(key[len(_STATEMENT_NODE):], node, f"{prefix}{number}")

    def _statement(self, kind: str, node: dict[str, Any], path: str) -> None:
        """One statement, then the statements it holds."""
        statement = self._add(path, self._operation(kind, node), node, node.get("lineno"))
        self.of_node[id(node)] = statement
        if kind in _DYNAMIC:
            statement.gaps.append(_DYNAMIC_GAP)
        if kind == "block":
            self._sequence(node.get("body"), f"{path}.")
            self._handlers(node, f"{path}.")
            return
        # In the order written: THEN, the ELSIF / WHEN branches, ELSE, a loop's body.
        self._sequence(node.get("then_body"), f"{path}.then.")
        self._branches(node, path)
        for key, label in _NESTED.items():
            if key != "then_body":
                self._sequence(node.get(key), f"{path}.{label}.")

    def _branches(self, node: dict[str, Any], path: str) -> None:
        """An IF's ELSIF branches and a CASE's WHEN branches, each its own
        condition and statements."""
        for key, branch_node, label, condition in _BRANCHES:
            for number, item in enumerate(node.get(key) or (), start=1):
                branch = item.get(branch_node) or {}
                place = f"{path}.{label}.{number}"
                self.of_node[id(branch)] = self._add(
                    place, label, {condition: branch.get(condition)}, branch.get("lineno"))
                self._sequence(branch.get("stmts"), f"{place}.")

    def _handlers(self, block: dict[str, Any], prefix: str) -> None:
        """A block's exception handlers, each its conditions and statements."""
        handlers = ((block.get("exceptions") or {}).get("PLpgSQL_exception_block") or {})
        for number, item in enumerate(handlers.get("exc_list") or (), start=1):
            handler = item.get("PLpgSQL_exception") or {}
            names = [one.get("PLpgSQL_condition", {}).get("condname", "")
                     for one in handler.get("conditions") or ()]
            place = f"{prefix}exception.{number}"
            self.of_node[id(handler)] = self._add(
                place, "exception", {}, handler.get("lineno"),
                text=f"WHEN {' OR '.join(name for name in names if name)}")
            self._sequence(handler.get("action"), f"{place}.")

    def _add(self, path: str, operation: str, node: dict[str, Any], lineno: Any,
             text: str = "") -> Statement:
        """State one statement, its own text and what its own SQL references."""
        fragments = _fragments(_own(node))
        message = node.get("message") if isinstance(node.get("message"), str) else ""
        sql = text or ", ".join(fragment.strip() for fragment, _ in fragments)
        statement = Statement(
            path=path, ordinal=len(self._statements) + 1, operation=operation,
            expression=(text or message or sql or operation.upper().replace("_", " ")),
            line=(self._first_line + int(lineno) - 1
                  if lineno and self._first_line is not None else None),
            # Its text's own language (#1577): a handler's conditions and the SQL
            # fragments libpg_query reads are SQL; a RAISE message, or the keyword
            # standing for a statement with no text, is text.
            language=SQL_FRAGMENT if (text or (sql and not message)) else TEXT_FRAGMENT)
        found = _Found()
        for fragment, mode in fragments:
            if not self._read(fragment, mode, found):
                statement.gaps.append(f"unparseable fragment: {fragment[:120]}")
        statement.reads = found.reads - found.ctes
        statement.writes, statement.calls = set(found.writes), set(found.calls)
        statement.creates = set(found.created)
        statement.operations = _without_ctes(found.operations, found.ctes)
        self._statements.append(statement)
        return statement

    @staticmethod
    def _read(fragment: str, mode: Any, found: _Found) -> bool:
        """One fragment's references, by the routine's own readings; False when none parses."""
        import pglast

        for attempt in _readings(fragment, mode):
            try:
                _collect(pglast.parse_sql(attempt), found)
                return True
            except pglast.Error:
                continue
        return False

    @staticmethod
    def _operation(kind: str, node: dict[str, Any]) -> str:
        """A statement's type: what its SQL is, or the language's word for it."""
        import pglast

        if kind == "exit" and not node.get("is_exit"):
            return "continue"
        if kind in _SQL_RUNNING:
            query = ((node.get("sqlstmt") or {}).get("PLpgSQL_expr") or {}).get("query", "")
            try:
                parsed = pglast.parse_sql(query)
            except pglast.Error:
                return "sql"
            return _operation_of_sql(parsed[0].stmt) if parsed else "sql"
        return _OPERATION_NAMES.get(kind, kind)


#: Variables PL/pgSQL declares itself -- FOUND, and a handler block's SQLSTATE and
#: SQLERRM -- not the author's: no member, no tracing.
_DECLARED_BY_PLPGSQL = frozenset({"found", "sqlstate", "sqlerrm"})
#: A RAISE at this level or above is an error: it ends its path.
_ERROR_LEVEL = 21
#: Loops, and whether each evaluates its own expressions on every pass (WHILE's
#: condition) rather than once before the first (a FOR's bounds, query, array).
_LOOPS = {"loop": False, "while": True, "fori": False, "fors": False, "forc": False,
          "dynfors": False, "foreach_a": False}
#: A value set: the assignments (statement ordinals) a variable's value may come from.
_Values = frozenset[int]
#: What each variable may hold at one point, by datum; ``None`` where no path arrives.
_State = dict[int, _Values] | None


@dataclass
class _Exit:
    """Where EXIT and CONTINUE take the values they leave with: a loop or block."""

    label: str
    loop: bool
    breaks: list[_State] = field(default_factory=list)
    continues: list[_State] = field(default_factory=list)


def _join(*states: _State) -> _State:
    """What a variable may hold where paths meet: every value any path brings."""
    arriving = [state for state in states if state is not None]
    if not arriving:
        return None
    joined: dict[int, set[int]] = {}
    for state in arriving:
        for datum, values in state.items():
            joined.setdefault(datum, set()).update(values)
    return {datum: frozenset(values) for datum, values in joined.items()}


class _ValueFlow:
    """Which assignments can reach each use of a variable (#1469).

    Read from the same tree, over the statements :class:`_StatementReader` read,
    in the routine's own order and control flow: an assignment replaces what a
    variable holds; branches join what their paths bring; a loop repeats until
    nothing new arrives; RETURN, an error, EXIT and CONTINUE end their path and
    take what it holds where they go; an exception handler may see anything its
    block held. Each statement then states the variables it assigns and, for each
    variable it uses, only the assignments that can reach that use -- 0 the
    initial value. A variable is identified by its name in the scope it is
    used in; a name a nested block declares again is not traced, and says so.
    """

    def __init__(self, reader: _StatementReader,
                 outputs_of: Callable[[str], dict[int, str]] | None) -> None:
        self._reader = reader
        self._outputs_of = outputs_of
        self._datums: list[dict[str, Any]] = []
        self._names: dict[int, str] = {}
        #: Datums with a member: parameters, and variables declared once by name.
        self._traced: set[int] = set()
        self._parameters: dict[str, int] = {}
        #: Block line -> the datums it declares; (name, line) -> an integer FOR's own.
        self._declared_in: dict[int, list[int]] = {}
        self._loop_variable: dict[tuple[str, int], int] = {}
        self._scopes: list[dict[str, int]] = []
        self._exits: list[_Exit] = []
        #: Per enclosing block with handlers, every state reached inside it.
        self._witnessed: list[list[_State]] = []

    def run(self, tree: Any) -> list[Variable]:
        """State every statement's assignments and reaching uses; answer the variables."""
        declared: list[Variable] = []
        for function, body in zip(tree if isinstance(tree, list) else [tree],
                                  _StatementReader.body(tree)):
            self._datums = (function.get("PLpgSQL_function") or {}).get("datums") or []
            declared += self._classify(body)
            self._scopes = [dict(self._parameters)]
            start: _State = {index: frozenset({0}) for index in self._names}
            self._block(body, start)
        return declared

    # -- what the routine declares ----------------------------------------------

    def _classify(self, body: dict[str, Any]) -> list[Variable]:
        """Parameters, declared variables and where each is in scope."""
        blocks = sorted({int(node["lineno"])
                         for node in [body, *_nodes(body, f"{_STATEMENT_NODE}block")]
                         if node.get("lineno")})
        loops = {(str(((node.get("var") or {}).get("PLpgSQL_var") or {}).get("refname", "")),
                  int(((node.get("var") or {}).get("PLpgSQL_var") or {}).get("lineno") or 0))
                 for node in _nodes(body, f"{_STATEMENT_NODE}fori")}
        declared: list[Variable] = []
        seen: set[str] = set()
        for index, datum in enumerate(self._datums):
            kind, value = next(iter(datum.items()))
            if kind not in ("PLpgSQL_var", "PLpgSQL_rec"):
                continue
            name, line = str(value.get("refname", "")), int(value.get("lineno") or 0)
            if name in _DECLARED_BY_PLPGSQL:
                continue
            self._names[index] = name
            if line <= 0:
                # A parameter -- not a positional alias.
                if not name.startswith("$"):
                    self._parameters[name] = index
                    self._traced.add(index)
                    seen.add(name)
                continue
            if (name, line) in loops:
                self._loop_variable[(name, line)] = index
            else:
                block = next((one for one in blocks if one >= line), None)
                self._declared_in.setdefault(block or 0, []).append(index)
            if name in seen:
                continue
            seen.add(name)
            self._traced.add(index)
            declared.append(Variable(
                name=name, ordinal=len(declared) + 1,
                data_type=("record" if kind == "PLpgSQL_rec" else str(
                    ((value.get("datatype") or {}).get("PLpgSQL_type") or {}).get("typname", ""))),
                line=self._reader.line(line),
                default=str(((value.get("default_val") or {}).get("PLpgSQL_expr") or {})
                            .get("query", ""))))
        return declared

    # -- control flow -------------------------------------------------------------

    def _block(self, node: dict[str, Any], state: _State) -> _State:
        """A block: its variables start again on entry; handlers see all it held."""
        own = {self._names[index]: index
               for index in self._declared_in.get(int(node.get("lineno") or 0), ())}
        self._scopes.append(own)
        state = self._set(state, own.values(), 0)
        handlers = ((node.get("exceptions") or {}).get("PLpgSQL_exception_block") or {})
        exit_to = _Exit(label=str(node.get("label") or ""), loop=False)
        self._exits.append(exit_to)
        if handlers:
            self._witnessed.append([state])
        out = self._sequence(node.get("body"), state)
        if handlers:
            entry = _join(*self._witnessed.pop(), out)
            outs = [out]
            for item in handlers.get("exc_list") or ():
                handler = item.get("PLpgSQL_exception") or {}
                outs.append(self._sequence(handler.get("action"), entry))
            out = _join(*outs)
        self._exits.pop()
        self._scopes.pop()
        return _join(out, *exit_to.breaks)

    def _sequence(self, items: Any, state: _State) -> _State:
        """Statements in the order written."""
        for item in items or ():
            key, node = next(iter(item.items()))
            if not key.startswith(_STATEMENT_NODE) or not node.get("lineno"):
                continue
            state = self._statement(key[len(_STATEMENT_NODE):], node, state)
            for witnessed in self._witnessed:
                witnessed.append(state)
        return state

    def _statement(self, kind: str, node: dict[str, Any], state: _State) -> _State:
        """One statement: what it uses, then what it assigns; where its path goes."""
        if state is None:
            return None
        statement = self._reader.of_node.get(id(node))
        if kind == "block":
            return self._block(node, state)
        if kind in _LOOPS:
            return self._loop(kind, statement, node, state)
        if kind in ("if", "case"):
            return self._branch(kind, statement, node, state)
        assigned, out_only = self._assigned(kind, node)
        self._use(statement, node, state, out_only)
        if kind == "exit":
            exit_to = self._exit_to(str(node.get("label") or ""), bool(node.get("is_exit")))
            if exit_to is not None:
                (exit_to.breaks if node.get("is_exit") else exit_to.continues).append(state)
            return state if node.get("cond") else None
        if kind == "return" or (kind == "raise"
                                and int(node.get("elog_level") or _ERROR_LEVEL) >= _ERROR_LEVEL):
            return None
        return self._assign(statement, state, assigned)

    def _branch(self, kind: str, statement: Statement | None, node: dict[str, Any],
                state: _State) -> _State:
        """IF / CASE: each branch from the same point; where they meet, every value."""
        self._use(statement, node, state)
        outs = [self._sequence(node.get("then_body"), state)] if kind == "if" else []
        for key, branch_node, _label, condition in _BRANCHES:
            for item in node.get(key) or ():
                branch = item.get(branch_node) or {}
                self._use(self._reader.of_node.get(id(branch)),
                          {condition: branch.get(condition)}, state)
                outs.append(self._sequence(branch.get("stmts"), state))
        if kind == "if":
            outs.append(self._sequence(node.get("else_body"), state)
                        if node.get("else_body") else state)
        elif node.get("have_else") or node.get("else_stmts"):
            outs.append(self._sequence(node.get("else_stmts"), state))
        # A CASE with no ELSE that matches nothing raises: there is no path past it.
        return _join(*outs)

    def _loop(self, kind: str, statement: Statement | None, node: dict[str, Any],
              state: _State) -> _State:
        """A loop: its body repeats until nothing new arrives at its head."""
        assigned = self._loop_assigns(kind, node)
        if not _LOOPS[kind]:
            self._use(statement, node, state)
        exit_to = _Exit(label=str(node.get("label") or ""), loop=True)
        self._exits.append(exit_to)
        if kind == "fori":
            self._scopes.append({self._names[one]: one for one in assigned})
        head = state
        while True:
            if _LOOPS[kind]:
                self._use(statement, node, head)
            out = self._sequence(node.get("body"), self._assign(statement, head, assigned))
            following = _join(head, out, *exit_to.continues)
            if following == head:
                break
            head = following
        if kind == "fori":
            self._scopes.pop()
        self._exits.pop()
        # A plain LOOP is left only by EXIT; the others also when their test fails.
        return _join(*exit_to.breaks) if kind == "loop" else _join(head, *exit_to.breaks)

    def _exit_to(self, label: str, is_exit: bool) -> _Exit | None:
        """The loop or block an EXIT / CONTINUE leaves for."""
        for exit_to in reversed(self._exits):
            if (label and exit_to.label == label) or (not label and exit_to.loop):
                return exit_to
        return None

    # -- assignments and uses -------------------------------------------------------

    def _assigned(self, kind: str, node: dict[str, Any]) -> tuple[list[int], set[str]]:
        """The datums a statement assigns, and the arguments a CALL only gives back."""
        if kind == "assign":
            # The parse library omits a zero: datum 0, the first parameter, has no varno.
            return [int(node.get("varno", 0))], set()
        if kind == "getdiag":
            return [int((item.get("PLpgSQL_diag_item") or {}).get("target"))
                    for item in node.get("diag_items") or ()
                    if (item.get("PLpgSQL_diag_item") or {}).get("target") is not None], set()
        if kind == "call":
            return self._call_outputs(node)
        if node.get("target"):
            return self._targets(node.get("target")), set()
        return [], set()

    def _loop_assigns(self, kind: str, node: dict[str, Any]) -> list[int]:
        """The variable a FOR / FOREACH sets on every pass."""
        if kind == "foreach_a":
            return [int(node["varno"])] if node.get("varno") is not None else []
        if kind == "fori":
            var = (node.get("var") or {}).get("PLpgSQL_var") or {}
            found = self._loop_variable.get((str(var.get("refname", "")),
                                             int(var.get("lineno") or 0)))
            return [found] if found is not None else []
        return self._targets(node.get("var"))

    def _targets(self, target: Any) -> list[int]:
        """The datums an INTO / loop target names: a row's fields, or one record."""
        if not isinstance(target, dict) or not target:
            return []
        kind, value = next(iter(target.items()))
        if kind == "PLpgSQL_row":
            # The parse library omits a zero: datum 0, the first parameter, has no varno.
            return [int(one.get("varno", 0)) for one in value.get("fields") or ()]
        return [int(value["dno"])] if value.get("dno") is not None else []

    def _call_outputs(self, node: dict[str, Any]) -> tuple[list[int], set[str]]:
        """The variables a CALL's OUT / INOUT arguments assign, as the procedure states."""
        from pglast import ast as A
        import pglast

        query = ((node.get("expr") or {}).get("PLpgSQL_expr") or {}).get("query", "")
        try:
            parsed = pglast.parse_sql(query)
        except pglast.Error:
            return [], set()
        call = parsed[0].stmt if parsed else None
        if not isinstance(call, A.CallStmt) or call.funccall is None or self._outputs_of is None:
            return [], set()
        modes = self._outputs_of(_dotted(call.funccall.funcname))
        assigned: list[int] = []
        out_only: set[str] = set()
        for position, argument in enumerate(call.funccall.args or (), start=1):
            if position not in modes or not isinstance(argument, A.ColumnRef):
                continue
            name = _column_head(argument)
            datum = self._resolve(name) if name else None
            if datum is not None:
                assigned.append(datum)
                if modes[position] == "OUT":
                    out_only.add(name)
        return assigned, out_only

    def _use(self, statement: Statement | None, node: dict[str, Any], state: _State,
             ignored: set[str] | None = None) -> None:
        """The variables a statement's own expressions read, each with what reaches it."""
        if statement is None or state is None:
            return
        for name in _variable_names(_own(node)) - (ignored or set()):
            datum = self._resolve(name)
            if datum is None:
                continue
            if datum not in self._traced:
                self._untraced(statement, name)
                continue
            statement.uses.setdefault(name, set()).update(state.get(datum, frozenset({0})))

    def _assign(self, statement: Statement | None, state: _State,
                datums: list[int]) -> _State:
        """What a statement assigns replaces what each variable held."""
        if state is None or not datums or statement is None:
            return state
        for datum in datums:
            if datum in self._traced:
                statement.assigns.add(self._names[datum])
            elif datum in self._names:
                self._untraced(statement, self._names[datum])
        return {**state, **{datum: frozenset({statement.ordinal}) for datum in datums}}

    @staticmethod
    def _set(state: _State, datums: Any, value: int) -> _State:
        if state is None:
            return None
        return {**state, **{datum: frozenset({value}) for datum in datums}}

    @staticmethod
    def _untraced(statement: Statement, name: str) -> None:
        gap = f"variable {name}: declared again in a nested block, not traced"
        if gap not in statement.gaps:
            statement.gaps.append(gap)

    def _resolve(self, name: str) -> int | None:
        """The datum a name is in the innermost scope that declares it."""
        for scope in reversed(self._scopes):
            if name in scope:
                return scope[name]
        return None


def _nodes(tree: Any, key: str) -> list[dict[str, Any]]:
    """Every node of one kind in a PL/pgSQL tree."""
    found: list[dict[str, Any]] = []
    if isinstance(tree, dict):
        for name, value in tree.items():
            if name == key and isinstance(value, dict):
                found.append(value)
            found += _nodes(value, key)
    elif isinstance(tree, list):
        for item in tree:
            found += _nodes(item, key)
    return found


def _variable_names(own: dict[str, Any]) -> set[str]:
    """The names a statement's own expressions read that could be variables: a
    bare name, or the record a ``record.field`` reads."""
    import pglast
    from pglast import ast as A

    names: set[str] = set()
    for fragment, mode in _fragments(own):
        for attempt in _readings(fragment, mode):
            try:
                parsed = pglast.parse_sql(attempt)
            except pglast.Error:
                continue
            names.update(head for node in _walk(parsed) if isinstance(node, A.ColumnRef)
                         for head in [_column_head(node)] if head)
            break
    return names


def _column_head(node: Any) -> str:
    """The first name of a column reference: a variable, a record, or a relation."""
    from pglast import ast as A

    fields = node.fields or ()
    return str(fields[0].sval) if fields and isinstance(fields[0], A.String) else ""


def _own(node: dict[str, Any]) -> dict[str, Any]:
    """A statement's own parts: everything but the statements it holds."""
    held = set(_NESTED) | {key for key, *_ in _BRANCHES} | {"exceptions"}
    return {key: value for key, value in node.items() if key not in held}


def _walk(node: Any, seen: list[Any] | None = None) -> list[Any]:
    """Every node in a pglast tree."""
    from pglast import ast as A

    seen = seen if seen is not None else []
    if isinstance(node, A.Node):
        seen.append(node)
        for name in node.__slots__:
            _walk(getattr(node, name, None), seen)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _walk(item, seen)
    return seen


def _qualified(relation: Any) -> str:
    """A relation as written -- qualified only where the author qualified it."""
    if relation.schemaname:
        return f"{relation.schemaname}.{relation.relname}"
    return relation.relname


def _dotted(funcname: Any) -> str:
    return ".".join(part.sval for part in funcname)


#: What a statement does to a relation it reads, and to one it writes (#1469).
READ_OPERATIONS = ("select", "lock")
WRITE_OPERATIONS = ("insert", "update", "delete", "truncate", "merge", "drop")
#: What a statement does to the table it creates: the derivation_output to it (#1477).
CREATE_OPERATIONS = ("create",)


def _without_ctes(operations: set[tuple[str, str]], ctes: set[str]) -> set[tuple[str, str]]:
    """Operations on objects: a CTE is a name inside the query, not an object."""
    return {(name, operation) for name, operation in operations if name not in ctes}


def _operate(found: _Found, name: str, operations: tuple[str, ...]) -> None:
    """Record operations on a relation, and the relation as read or written."""
    for operation in operations:
        (found.writes if operation in WRITE_OPERATIONS else found.reads).add(name)
        found.operations.add((name, operation))


def _write_operations(node: Any) -> tuple[str, ...]:
    """What a data-modifying statement does to its target: an INSERT whose
    conflict updates both inserts and updates."""
    from pglast import ast as A
    from pglast.enums import OnConflictAction

    if isinstance(node, A.InsertStmt):
        conflict = node.onConflictClause
        updates = conflict is not None and conflict.action == OnConflictAction.ONCONFLICT_UPDATE
        return ("insert", "update") if updates else ("insert",)
    if isinstance(node, A.UpdateStmt):
        return ("update",)
    if isinstance(node, A.DeleteStmt):
        return ("delete",)
    return ("merge",)


def _dropped_relations() -> tuple[Any, ...]:
    """The object types whose DROP drops a relation the index holds."""
    from pglast.enums import ObjectType

    return (ObjectType.OBJECT_TABLE, ObjectType.OBJECT_VIEW, ObjectType.OBJECT_MATVIEW,
            ObjectType.OBJECT_FOREIGN_TABLE, ObjectType.OBJECT_SEQUENCE)


def _locked(select: Any) -> set[str]:
    """The relations a locking SELECT locks: those its locking clause names, or
    every relation in its own FROM when it names none."""
    from pglast import ast as A

    in_from: dict[str, str] = {}

    def bring(item: Any) -> None:
        if isinstance(item, A.RangeVar):
            in_from[_alias(item)] = _qualified(item)
        elif isinstance(item, A.JoinExpr):
            bring(item.larg)
            bring(item.rarg)

    for item in select.fromClause or ():
        bring(item)
    locked: set[str] = set()
    for clause in select.lockingClause:
        if not clause.lockedRels:
            locked.update(in_from.values())
        for relation in clause.lockedRels or ():
            if relation.relname in in_from:
                locked.add(in_from[relation.relname])
    return locked


def _created(node: Any) -> tuple[Any, tuple[str, ...]] | None:
    """The table a statement creates and its columns (#1469), or ``None``.

    A query that creates its destination names the columns by its column list,
    else by the query's output names; a plain table definition by its column
    definitions. Columns the statement does not state -- a star, a ``LIKE`` --
    are ``ALL_COLUMNS``.
    """
    from pglast import ast as A

    if isinstance(node, A.CreateTableAsStmt) and node.into is not None:
        return node.into.rel, _into_columns(node.into, node.query)
    if isinstance(node, A.SelectStmt) and node.intoClause is not None:
        return node.intoClause.rel, _into_columns(node.intoClause, node)
    if isinstance(node, A.CreateStmt) and node.relation is not None:
        columns = [one.colname if isinstance(one, A.ColumnDef) else ALL_COLUMNS
                   for one in node.tableElts or ()
                   if isinstance(one, (A.ColumnDef, A.TableLikeClause))]
        return node.relation, tuple(dict.fromkeys(columns))
    return None


def _into_columns(into: Any, query: Any) -> tuple[str, ...]:
    """A created table's columns: its column list, else the query's output names."""
    from pglast import ast as A
    from pglast.enums import SetOperation

    if into.colNames:
        return tuple(one.sval for one in into.colNames)
    # A set operation's columns are named by its first branch.
    while isinstance(query, A.SelectStmt) and query.op not in (None, SetOperation.SETOP_NONE):
        query = query.larg
    targets = query.targetList if isinstance(query, A.SelectStmt) else None
    if not targets:
        return (ALL_COLUMNS,)
    names = [_output_name(None, position, one)
             for position, one in enumerate(targets, start=1)]
    return tuple(dict.fromkeys(ALL_COLUMNS if name == "*" else name for name in names))


def _created_name(relation: Any) -> str:
    """Where the server puts a created table: a temporary one in ``pg_temp``."""
    if relation.relpersistence == "t":
        return f"pg_temp.{relation.relname}"
    return _qualified(relation)


# -- column derivations (#1425) ------------------------------------------------
#
# Columns In -> Transform -> Columns Out, read from the same pglast trees the
# reference analysis walks. A transform is one expression with the columns it
# reads and where its result goes, or one row-shaping predicate (a join, a
# filter, a grouping) with the columns it reads. Names are reported as the
# statement writes them -- an alias resolved to the relation it stands for, an
# unqualified column given every relation it could come from -- and binding them
# to indexed members is the caller's, exactly as binding relation names is.
#
# The honesty contract holds at column level: what cannot be established is a
# gap, never a missing transform.

#: The roles a transform plays: what it does to values, or to rows.
VALUE, JOIN, FILTER, GROUP = "value", "join", "filter", "group"

#: Where a value transform's result goes.
#:   self         -- the analyzed object's own column at ``output_position`` (a view)
#:   relation     -- a column of ``output_relation`` (INSERT, UPDATE)
#:   return       -- the routine's output column at ``output_position``
#:   intermediate -- read only by other transforms (a CTE, a subquery)
#:   variable     -- the variable or record ``output_column`` (a SELECT INTO, #1469)
SELF, RELATION, RETURN, INTERMEDIATE = "self", "relation", "return", "intermediate"
VARIABLE = "variable"


@dataclass(frozen=True)
class DerivationInput:
    """One value a transform reads, as the statement names it.

    ``candidates`` are where the name could come from, innermost query level
    first: ``("relation", "schema.name", level)``, ``("transforms", "k1|k2",
    level)`` for a CTE or subquery column (several keys where a set operation
    has several branches), or ``("unknown", alias, level)`` for a FROM item
    whose columns cannot be known. One candidate is a qualified reference;
    several are an unqualified one, settled by the binder against the catalog.
    ``position`` is set instead for a positional parameter (``$1``).
    """

    name: str
    observed: str
    candidates: tuple[tuple[str, str, int], ...] = ()
    position: int = 0
    #: An unqualified JOIN ... USING column: one value read from every side.
    merged: bool = False


@dataclass
class Derivation:
    """One transform: its expression, what it reads, and where its result goes.

    ``key`` is stable while the definition is unchanged:
    ``<statement>.<query path>.<role>.<ordinal>.<name>``.
    """

    key: str
    role: str
    statement_ordinal: int
    ordinal: int
    expression: str
    inputs: list[DerivationInput] = field(default_factory=list)
    output_kind: str = ""
    output_relation: str = ""
    output_column: str = ""
    output_position: int = 0
    #: The row-shaping transforms (join, filter, group) of the same query level.
    conditions: list[str] = field(default_factory=list)
    #: Function names the expression calls, as written.
    calls: set[str] = field(default_factory=set)
    #: The ordinal of the routine statement it belongs to (#1469); 0 where none
    #: is stated (a view, a SQL-language routine).
    routine_statement: int = 0


def analyse_view(definition: str,
                 columns_of: Callable[[str], list[str] | None] | None = None,
                 ) -> RoutineAnalysis:
    """Read one view's definition (``pg_get_viewdef``) into its derivations.

    ``columns_of`` gives a relation's columns, as :func:`analyse_routine`'s does:
    what a ``*`` expands against (#1481).

    A view is a query without procedural flow; its output columns are the
    view's own columns, by position. Its relation references come from the
    catalog, so ``reads`` stays empty here.

    Returns:
        ``complete`` with derivations, ``partial`` with the gaps that stopped a
        column being established, or ``unparsed`` where the text does not parse.
        Never raises for a definition it cannot read.
    """
    try:
        from pglast import parse_sql
        from pglast.parser import ParseError
    except ImportError:
        return RoutineAnalysis(status="unsupported")
    try:
        statements = parse_sql(definition)
    except ParseError:
        return RoutineAnalysis(status="unparsed")
    found = _Found(columns_of=columns_of)
    for ordinal, raw in enumerate(statements, start=1):
        _Deriver(ordinal, found).statement(raw.stmt, SELF)
    return found.as_analysis()


def _derive_sql_body(body: str, found: _Found) -> None:
    """A SQL-language routine's derivations: its last SELECT is what it returns."""
    from pglast import ast as A, parse_sql
    from pglast.parser import ParseError

    try:
        statements = parse_sql(body)
    except ParseError:
        # The reference pass parsed this same body; reaching here means the two
        # disagree, which must be said rather than shown as no derivations.
        found.derivation_gaps.append("derivation: body did not parse")
        return
    last = len(statements)
    for ordinal, raw in enumerate(statements, start=1):
        is_return = (ordinal == last and isinstance(raw.stmt, A.SelectStmt)
                     and raw.stmt.intoClause is None)
        _Deriver(ordinal, found).statement(raw.stmt, RETURN if is_return else "")


def _derive_plpgsql(tree: Any, found: _Found,
                    of_node: dict[int, Statement] | None = None) -> None:
    """A PL/pgSQL body's derivations: its SQL statements and RETURN QUERY.

    Only statements whose results land in columns or variables are derived:
    INSERT and UPDATE into relations, a created table's query into that table
    (#1469), RETURN QUERY into the routine's output columns, a SELECT INTO into
    its variables (#1469) -- a record taking every column as one member. Each
    derivation knows the routine statement it belongs to (``of_node``), so a
    variable it reads is bound to the assignments that reach that statement.
    """
    from pglast import ast as A
    from pglast import parse_sql
    from pglast.parser import ParseError

    found.variables = frozenset(_declared_variables(tree))
    for ordinal, (query, context, node) in enumerate(_statement_fragments(tree), start=1):
        try:
            statements = parse_sql(query)
        except ParseError:
            # Already recorded as an unparseable fragment by the reference pass.
            continue
        statement = (of_node or {}).get(id(node))
        deriver = _Deriver(ordinal, found, statement.ordinal if statement else 0)
        into = _into_variables(node.get("target")) if context == "execsql" else None
        for raw in statements:
            if into is not None and isinstance(raw.stmt, A.SelectStmt):
                names, record = into
                deriver.statement(raw.stmt, VARIABLE, into=(names, record))
            else:
                deriver.statement(raw.stmt, RETURN if context == "return_query" else "")


def _into_variables(target: Any) -> tuple[list[str], str] | None:
    """What a SELECT INTO fills: its variables by position, or one record."""
    if not isinstance(target, dict) or not target:
        return None
    kind, value = next(iter(target.items()))
    if kind == "PLpgSQL_row":
        return [str(one.get("name", "")) for one in value.get("fields") or ()], ""
    return [], str(value.get("refname", ""))


def _declared_variables(tree: Any) -> list[str]:
    """Every variable a PL/pgSQL function declares, its parameters included."""
    names: list[str] = []
    for function in tree if isinstance(tree, list) else [tree]:
        for datum in (function.get("PLpgSQL_function") or {}).get("datums") or ():
            for value in datum.values():
                if isinstance(value, dict) and value.get("refname"):
                    names.append(str(value["refname"]))
    return names


def _statement_fragments(tree: Any, out: list[tuple[str, str, Any]] | None = None,
                         ) -> list[tuple[str, str, Any]]:
    """Each SQL statement in a PL/pgSQL tree, with what holds it and its node.

    ``execsql`` for a statement run in place, ``return_query`` for RETURN QUERY.
    Expressions and assignments are not statements and are not derived.
    """
    out = out if out is not None else []
    if isinstance(tree, dict):
        for key, value in tree.items():
            held = {"PLpgSQL_stmt_execsql": ("sqlstmt", "execsql"),
                    "PLpgSQL_stmt_return_query": ("query", "return_query")}.get(key)
            if held and isinstance(value, dict):
                expr = (value.get(held[0]) or {}).get("PLpgSQL_expr") or {}
                if expr.get("query"):
                    out.append((expr["query"], held[1], value))
            _statement_fragments(value, out)
    elif isinstance(tree, list):
        for item in tree:
            _statement_fragments(item, out)
    return out


@dataclass
class _Scope:
    """One query level's FROM items: what each alias stands for."""

    relations: dict[str, str] = field(default_factory=dict)
    derived: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    unknown: set[str] = field(default_factory=set)
    ctes: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    #: alias -> "function as written#column aliases": a function in FROM, whose
    #: columns are its output parameters where the index holds it.
    functions: dict[str, str] = field(default_factory=dict)
    #: Columns a JOIN ... USING merged: unqualified, each names every side.
    merged: set[str] = field(default_factory=set)
    #: Its FROM items' aliases in the order written: what a bare * expands (#1481).
    order: list[str] = field(default_factory=list)
    parent: "_Scope | None" = None
    level: int = 0

    def child(self) -> "_Scope":
        return _Scope(parent=self, level=self.level + 1)

    def cte(self, name: str) -> dict[str, list[str]] | None:
        scope: _Scope | None = self
        while scope is not None:
            if name in scope.ctes:
                return scope.ctes[name]
            scope = scope.parent
        return None


class _Deriver:
    """Derives one statement's transforms into ``found``."""

    def __init__(self, statement_ordinal: int, found: _Found,
                 routine_statement: int = 0) -> None:
        self._ordinal = statement_ordinal
        self._found = found
        self._routine_statement = routine_statement
        # Subqueries are numbered in the order the statement is read, so a
        # transform's key is the same on every run over the same definition.
        self._subqueries = 0

    def _next_subquery(self) -> int:
        self._subqueries += 1
        return self._subqueries

    # -- statements -----------------------------------------------------------

    def statement(self, stmt: Any, sink: str,
                  into: tuple[list[str], str] | None = None) -> None:
        """Derive one statement. ``sink`` says where a top-level SELECT's results go;
        ``into`` the variables by position, or the one record, a SELECT INTO fills."""
        from pglast import ast as A

        if sink == VARIABLE and isinstance(stmt, A.SelectStmt) and into is not None:
            names, record = into
            self._select(stmt, "q", VARIABLE, _Scope(), record, columns=names or None)
        elif isinstance(stmt, A.CreateTableAsStmt) and isinstance(stmt.query, A.SelectStmt):
            # A created table is a destination its query's results land in (#1469).
            self._select(stmt.query, "q", RELATION, _Scope(), _created_name(stmt.into.rel),
                         columns=[one.sval for one in stmt.into.colNames or ()])
        elif isinstance(stmt, A.SelectStmt) and stmt.intoClause is not None:
            self._select(stmt, "q", RELATION, _Scope(), _created_name(stmt.intoClause.rel),
                         columns=[one.sval for one in stmt.intoClause.colNames or ()])
        elif isinstance(stmt, A.SelectStmt):
            if sink:
                self._select(stmt, "q", sink, _Scope(), "")
        elif isinstance(stmt, A.InsertStmt):
            self._insert(stmt)
        elif isinstance(stmt, A.UpdateStmt):
            self._update(stmt)
        elif type(stmt).__name__ == "MergeStmt":
            self._gap("MERGE: column derivations not analysed")

    def _insert(self, stmt: Any) -> None:
        target = _qualified(stmt.relation)
        columns = [one.name for one in stmt.cols or ()]
        scope = _Scope()
        produced: list[tuple[str, list[str]]] = []
        if stmt.selectStmt is not None:
            produced = self._select(stmt.selectStmt, "q", RELATION, scope, target,
                                    columns=columns)
        conflict = stmt.onConflictClause
        if conflict is not None and conflict.targetList:
            # ON CONFLICT DO UPDATE: EXCLUDED is the row the INSERT proposed.
            by_name = {name: keys for name, keys in produced if name}
            alias = stmt.relation.alias.aliasname if stmt.relation.alias else stmt.relation.relname
            upsert = _Scope(relations={alias: target},
                            derived={"excluded": by_name})
            conditions = self._predicate(conflict.whereClause, FILTER, "u", 1, upsert)
            for position, one in enumerate(conflict.targetList, start=1):
                self._value(one.val, "u", position, one.name, upsert,
                            conditions, RELATION, target, one.name)

    def _update(self, stmt: Any) -> None:
        from pglast import ast as A

        target = _qualified(stmt.relation)
        scope = _Scope()
        alias = stmt.relation.alias.aliasname if stmt.relation.alias else stmt.relation.relname
        scope.relations[alias] = target
        conditions: list[str] = []
        for item in stmt.fromClause or ():
            conditions += self._from(item, "q", scope)
        conditions += self._predicate(stmt.whereClause, FILTER, "q", 1, scope)
        for position, one in enumerate(stmt.targetList or (), start=1):
            if isinstance(one.val, A.MultiAssignRef):
                self._gap(f"UPDATE ... SET ({one.name}, ...) = (...): not analysed")
                continue
            self._value(one.val, "q", position, one.name, scope, conditions,
                        RELATION, target, one.name)

    # -- queries --------------------------------------------------------------

    def _select(self, stmt: Any, path: str, sink: str, parent: _Scope, target: str,
                columns: list[str] | None = None) -> list[tuple[str, list[str]]]:
        """Derive one SELECT; answer its output columns as (name, keys) by position."""
        from pglast import ast as A
        from pglast.enums import SetOperation

        if stmt.op not in (None, SetOperation.SETOP_NONE):
            left = self._select(stmt.larg, path + ".l", sink, parent, target, columns)
            right = self._select(stmt.rarg, path + ".r", sink, parent, target, columns)
            return [(name, keys + other) for (name, keys), (_n, other) in zip(left, right)]
        # Every query is its own level: its FROM items are visible to the queries
        # nested in it and never to the query that contains it.
        scope = parent.child()
        recursive = bool(stmt.withClause and stmt.withClause.recursive)
        for cte in (stmt.withClause.ctes if stmt.withClause else ()):
            names = [one.sval for one in cte.aliascolnames or ()]
            cte_path = f"{path}.cte:{cte.ctename}"
            query = cte.ctequery
            if not isinstance(query, A.SelectStmt):
                # A data-modifying WITH (INSERT / UPDATE / DELETE ... RETURNING):
                # its own operation is recorded (#1469); its columns are not derived.
                self._gap(f"WITH {cte.ctename} ({type(query).__name__}): "
                          "column derivations not analysed")
                scope.ctes[cte.ctename] = {}
                continue
            if recursive and query.op not in (None, SetOperation.SETOP_NONE):
                # WITH RECURSIVE: the anchor states the columns; the recursive
                # term reads the CTE itself, so it is named before that term.
                anchor = self._select(query.larg, cte_path + ".l", INTERMEDIATE, scope, "")
                scope.ctes[cte.ctename] = _named(anchor, names)
                step = self._select(query.rarg, cte_path + ".r", INTERMEDIATE, scope, "")
                produced = [(name, keys + more)
                            for (name, keys), (_n, more) in zip(anchor, step)]
            else:
                produced = self._select(query, cte_path, INTERMEDIATE, scope, "")
            scope.ctes[cte.ctename] = _named(produced, names)
        conditions: list[str] = []
        for item in stmt.fromClause or ():
            conditions += self._from(item, path, scope)
        conditions += self._predicate(stmt.whereClause, FILTER, path, 1, scope)
        conditions += self._group(stmt, path, scope)
        conditions += self._predicate(stmt.havingClause, FILTER, path, 2, scope)
        for one in stmt.sortClause or ():
            self._found.ordering += self._parts(one, path, scope)[0]
        produced: list[tuple[str, list[str]]] = []
        if stmt.valuesLists:
            for row, values in enumerate(stmt.valuesLists, start=1):
                for position, value in enumerate(values, start=1):
                    name = _output_name(columns, position, None)
                    key = self._value(value, f"{path}.row{row}", position, name, scope,
                                      conditions, sink, target, name)
                    if row == 1:
                        produced.append((name, [key]))
                    else:
                        produced[position - 1][1].append(key)
            return produced
        position = 0
        for one in stmt.targetList or ():
            star = _star_alias(one)
            if star is not None:
                # * or alias.* (#1481): each column of what it names, in its order,
                # derived as that column written out -- where the index holds them.
                expanded = self._star_columns(star, scope)
                if expanded is None:
                    position += 1
                    self._gap(f"SELECT * at {path}: columns not established")
                    produced.append(("", []))
                    continue
                for alias, column in expanded:
                    position += 1
                    name = _output_name(columns, position, None) or column
                    written = A.ColumnRef(fields=(A.String(sval=alias), A.String(sval=column)))
                    key = self._value(written, path, position, name, scope, conditions,
                                      sink, target, name)
                    produced.append((name, [key]))
                continue
            position += 1
            name = _output_name(columns, position, one)
            key = self._value(one.val, path, position, name, scope, conditions,
                              sink, target, name)
            produced.append((name, [key]))
        return produced

    def _star_columns(self, star: str, scope: _Scope) -> list[tuple[str, str]] | None:
        """What * (``star`` empty) or alias.* stands for: (alias, column) for each
        column of each FROM item it names, in order (#1481) -- a relation's as the
        index holds it, a CTE's or subquery's as its query produced them. None
        where any of them is not known: the star stays a gap."""
        aliases = [star] if star else list(scope.order)
        expanded: list[tuple[str, str]] = []
        for alias in aliases:
            if alias in scope.relations and self._found.columns_of is not None:
                known = self._found.columns_of(scope.relations[alias])
            elif alias in scope.derived:
                known = [name for name in scope.derived[alias] if name]
            else:
                known = None
            if not known:
                return None
            expanded += [(alias, column) for column in known]
        return expanded or None

    def _from(self, item: Any, path: str, scope: _Scope) -> list[str]:
        """Bring one FROM item into scope; answer the join transforms it makes."""
        from pglast import ast as A

        if isinstance(item, A.RangeVar):
            alias = item.alias.aliasname if item.alias else item.relname
            scope.order.append(alias)
            columns = None if item.schemaname else scope.cte(item.relname)
            if columns is not None:
                scope.derived[alias] = columns
            else:
                scope.relations[alias] = _qualified(item)
            return []
        if isinstance(item, A.JoinExpr):
            made = self._from(item.larg, path, scope) + self._from(item.rarg, path, scope)
            joins = sum(1 for one in self._found.derivations if one.role == JOIN) + 1
            if item.quals is not None:
                made += self._predicate(item.quals, JOIN, path, joins, scope)
            elif item.usingClause:
                # Each name is a column of BOTH sides, so each side is named.
                names = [one.sval for one in item.usingClause]
                scope.merged.update(names)
                sides = [_alias(item.larg), _alias(item.rarg)]
                made.append(self._transform(
                    JOIN, path, joins, "join",
                    "USING (" + ", ".join(names) + ")",
                    [self._in(side, name, scope) for name in names for side in sides]))
            return made
        if isinstance(item, A.RangeSubselect):
            alias = item.alias.aliasname if item.alias else f"sub{self._next_subquery()}"
            scope.order.append(alias)
            produced = self._select(item.subquery, f"{path}.sub:{alias}",
                                    INTERMEDIATE, scope, "")
            renamed = [one.sval for one in (item.alias.colnames if item.alias else ()) or ()]
            scope.derived[alias] = _named(produced, renamed)
            return []
        alias = item.alias.aliasname if getattr(item, "alias", None) else type(item).__name__
        scope.order.append(alias)
        called = _single_function(item)
        if called:
            # A set-returning function: its columns are its output parameters,
            # renamed by the alias's column list where it gives one.
            renamed = [one.sval for one in (item.alias.colnames if item.alias else ()) or ()]
            scope.functions[alias if item.alias else called.rpartition(".")[2]] = \
                called + "#" + ",".join(renamed)
            return []
        # A row source whose columns the index does not state.
        scope.unknown.add(alias)
        return []

    def _group(self, stmt: Any, path: str, scope: _Scope) -> list[str]:
        if not stmt.groupClause:
            return []
        inputs, texts, calls = [], [], set()
        for one in stmt.groupClause:
            found = self._parts(one, path, scope)
            inputs += found[0]
            calls |= found[1]
            texts.append(_deparse(one, self))
        return [self._transform(GROUP, path, 1, "group", "GROUP BY " + ", ".join(texts),
                                inputs, calls=calls)]

    def _predicate(self, node: Any, role: str, path: str, ordinal: int,
                   scope: _Scope) -> list[str]:
        if node is None:
            return []
        inputs, calls = self._parts(node, path, scope)
        return [self._transform(role, path, ordinal, role, _deparse(node, self),
                                inputs, calls=calls)]

    def _value(self, node: Any, path: str, position: int, name: str, scope: _Scope,
               conditions: list[str], sink: str, target: str, column: str) -> str:
        inputs, calls = self._parts(node, path, scope)
        return self._transform(
            VALUE, path, position, name or f"column{position}", _deparse(node, self),
            inputs, conditions=conditions, calls=calls, output_kind=sink,
            output_relation=target if sink == RELATION else "",
            # A SELECT INTO a record fills the record; into variables, each its own.
            output_column=(column if sink == RELATION
                           else (target or column) if sink == VARIABLE else ""),
            output_position=position if sink in (SELF, RETURN, RELATION, VARIABLE) else 0)

    def _transform(self, role: str, path: str, ordinal: int, name: str, expression: str,
                   inputs: list[DerivationInput], *, conditions: list[str] | None = None,
                   calls: set[str] | None = None, output_kind: str = "",
                   output_relation: str = "", output_column: str = "",
                   output_position: int = 0) -> str:
        key = f"{self._ordinal}.{path}.{role}.{ordinal}.{name}"
        self._found.derivations.append(Derivation(
            key=key, role=role, statement_ordinal=self._ordinal, ordinal=ordinal,
            expression=expression, inputs=inputs, output_kind=output_kind,
            output_relation=output_relation, output_column=output_column,
            output_position=output_position, conditions=list(conditions or ()),
            calls=set(calls or ()), routine_statement=self._routine_statement))
        return key

    # -- expressions ----------------------------------------------------------

    def _parts(self, node: Any, path: str, scope: _Scope,
               ) -> tuple[list[DerivationInput], set[str]]:
        """The inputs and function calls of one expression.

        A subquery inside it is derived as intermediate transforms of its own,
        and the expression reads their results.
        """
        from pglast import ast as A

        inputs: list[DerivationInput] = []
        calls: set[str] = set()
        for one in _expression_nodes(node):
            if isinstance(one, A.ColumnRef):
                found = self._column(one, scope)
                if found is not None:
                    inputs.append(found)
            elif isinstance(one, A.ParamRef):
                inputs.append(DerivationInput(name=f"${one.number}",
                                              observed=f"${one.number}",
                                              position=int(one.number)))
            elif isinstance(one, A.FuncCall):
                calls.add(_dotted(one.funcname))
            elif isinstance(one, A.SubLink) and one.subselect is not None:
                produced = self._select(one.subselect,
                                        f"{path}.sublink{self._next_subquery()}",
                                        INTERMEDIATE, scope, "")
                keys = [key for _name, found_keys in produced[:1] for key in found_keys]
                if keys:
                    inputs.append(DerivationInput(
                        name="(subquery)", observed="(subquery)",
                        candidates=(("transforms", "|".join(keys), scope.level),)))
        return inputs, calls

    def _column(self, ref: Any, scope: _Scope) -> DerivationInput | None:
        from pglast import ast as A

        fields = [one.sval if isinstance(one, A.String) else "*" for one in ref.fields]
        observed = ".".join(fields)
        if "*" in fields:
            self._gap(f"{observed}: columns not established")
            return None
        name = fields[-1]
        if len(fields) == 1:
            row = self._whole_row(name, scope)
            return row if row is not None else self._unqualified(name, scope)
        qualifier = ".".join(fields[:-1])
        level: _Scope | None = scope
        while level is not None:
            if qualifier in level.derived:
                keys = level.derived[qualifier].get(name) or []
                return DerivationInput(name, observed, (
                    ("transforms", "|".join(keys), level.level),) if keys else ())
            if qualifier in level.relations:
                return DerivationInput(name, observed, (
                    ("relation", level.relations[qualifier], level.level),))
            if qualifier in level.functions:
                return DerivationInput(name, observed, (
                    ("function", level.functions[qualifier], level.level),))
            if qualifier in level.unknown:
                return DerivationInput(name, observed, (
                    ("unknown", qualifier, level.level),))
            level = level.parent
        # A qualifier naming nothing in FROM: a record variable's field, or the
        # relation written in full. The binder says which, or that it cannot.
        return DerivationInput(name, observed, (("relation", qualifier, scope.level),))

    def _whole_row(self, name: str, scope: _Scope) -> DerivationInput | None:
        """A FROM item's alias used as a value -- its whole row -- or None.

        ``to_jsonb(t)`` reads every column of ``t``: the input is the row, which
        the binder states as each of its columns.
        """
        level: _Scope | None = scope
        while level is not None:
            if name in level.relations:
                return DerivationInput("*", name, (("row", level.relations[name], level.level),))
            if name in level.derived:
                keys = [key for found in level.derived[name].values() for key in found]
                return DerivationInput("*", name, (
                    ("transforms", "|".join(keys), level.level),) if keys else ())
            level = level.parent
        return None

    def _in(self, alias: str, name: str, scope: _Scope) -> DerivationInput:
        """``name`` as a column of the FROM item ``alias``."""
        from pglast import ast as A

        return self._column(A.ColumnRef(fields=(A.String(sval=alias), A.String(sval=name))),
                            scope)

    def _unqualified(self, name: str, scope: _Scope) -> DerivationInput:
        candidates: list[tuple[str, str, int]] = []
        merged = False
        level: _Scope | None = scope
        while level is not None:
            merged = merged or (not candidates and name in level.merged)
            for relation in level.relations.values():
                candidates.append(("relation", relation, level.level))
            for columns in level.derived.values():
                if name in columns:
                    candidates.append(("transforms", "|".join(columns[name]), level.level))
            for function in level.functions.values():
                candidates.append(("function", function, level.level))
            for alias in level.unknown:
                candidates.append(("unknown", alias, level.level))
            level = level.parent
        return DerivationInput(name, name, tuple(candidates), merged=merged)

    def _gap(self, reason: str) -> None:
        self._found.derivation_gaps.append(f"derivation: {reason}")


def _expression_nodes(node: Any) -> list[Any]:
    """The nodes of one expression, without descending into its subqueries."""
    from pglast import ast as A

    seen: list[Any] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, A.Node):
            seen.append(current)
            if isinstance(current, A.SubLink):
                # Its test expression belongs here; its query is its own scope.
                stack.append(current.testexpr)
                continue
            for name in current.__slots__:
                stack.append(getattr(current, name, None))
        elif isinstance(current, (list, tuple)):
            stack.extend(current)
    return seen


def _named(produced: list[tuple[str, list[str]]], names: list[str],
           ) -> dict[str, list[str]]:
    """A query's output columns by name, renamed by an alias column list."""
    return {
        (names[at] if at < len(names) else name): keys
        for at, (name, keys) in enumerate(produced) if (names[at] if at < len(names) else name)
    }


def _single_function(item: Any) -> str:
    """The function a FROM item calls, as written, where it calls exactly one."""
    from pglast import ast as A

    if not isinstance(item, A.RangeFunction) or len(item.functions or ()) != 1:
        return ""
    call = item.functions[0][0] if isinstance(item.functions[0], (list, tuple)) \
        else item.functions[0]
    return _dotted(call.funcname) if isinstance(call, A.FuncCall) else ""


def _alias(item: Any) -> str:
    """The name a FROM item is known by in its query."""
    alias = getattr(item, "alias", None)
    if alias is not None:
        return alias.aliasname
    return getattr(item, "relname", "") or ""


def _star_alias(target: Any) -> str | None:
    """A select-list star (#1481): '' for a bare *, the alias of alias.*; None for
    any other output."""
    from pglast import ast as A

    value = getattr(target, "val", None)
    if not isinstance(value, A.ColumnRef) or not value.fields \
            or not isinstance(value.fields[-1], A.A_Star):
        return None
    head = value.fields[0]
    return str(head.sval) if len(value.fields) > 1 and isinstance(head, A.String) else ""


def _output_name(columns: list[str] | None, position: int, target: Any) -> str:
    """The column a result lands in: the INSERT's column list, else the target's name."""
    from pglast import ast as A

    if columns:
        return columns[position - 1] if position <= len(columns) else ""
    if target is None:
        return ""
    if target.name:
        return target.name
    if isinstance(target.val, A.ColumnRef):
        last = target.val.fields[-1]
        return last.sval if isinstance(last, A.String) else "*"
    return "?column?"


def _deparse(node: Any, deriver: _Deriver) -> str:
    """An expression as SQL text, or the reason it could not be written back."""
    from pglast.stream import RawStream

    try:
        return RawStream()(node)
    except (NotImplementedError, ValueError) as exc:
        deriver._gap(f"expression not deparseable ({type(exc).__name__})")  # noqa: SLF001
        return f"({type(node).__name__})"
