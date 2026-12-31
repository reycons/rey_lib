"""Syntax-aware Python symbol and reference extraction.

Contract: rey_repository_map_generator.sgc.yaml (INC-002A).

Everything here is derived from the ``ast`` parse tree, never from text
matching. That is what makes comments, docstrings and string literals
structurally incapable of producing a symbol or an edge: the parser does not
hand them to us as executable nodes in the first place.
"""

from __future__ import annotations

from rey_lib.repository_map.records import MODULE_SYMBOL_NAME, SYMBOL_KIND_MODULE

import ast
import io
import tokenize
from collections import deque
from dataclasses import replace
from dataclasses import dataclass
from pathlib import Path

from rey_lib.files.file_utils import read_text_file
from rey_lib.repository_map.records import (
    ARGUMENT_FORM_KEYWORD,
    ARGUMENT_FORM_POSITIONAL,
    ARGUMENT_FORM_VAR_KEYWORD,
    ARGUMENT_FORM_VAR_POSITIONAL,
    is_internal_call_target,
    storable_literal,
    EDGE_KIND_CALL,
    EDGE_KIND_IMPORT,
    EDGE_KIND_INHERITS,
    EDGE_KIND_INTERNAL_CALL,
    EDGE_KIND_PROPERTY_ACCESS,
    EDGE_KIND_RE_EXPORT,
    EDGE_KIND_REGISTRATION,
    RECORD_TYPE_FILE,
    SYMBOL_KIND_CLASS,
    SYMBOL_KIND_EXPORT,
    SYMBOL_KIND_FUNCTION,
    SYMBOL_KIND_METHOD,
    SYMBOL_KIND_RE_EXPORT,
    SYMBOL_KIND_VARIABLE,
    PARAMETER_KIND_KEYWORD_ONLY,
    PARAMETER_KIND_POSITIONAL,
    PARAMETER_KIND_POSITIONAL_ONLY,
    PARAMETER_KIND_VAR_KEYWORD,
    PARAMETER_KIND_VAR_POSITIONAL,
    ACCESS_KIND_METHOD_CALL,
    ACCESS_KIND_SUBSCRIPT,
    ARGUMENT_KIND_EXPRESSION,
    ARGUMENT_KIND_OTHER_LITERAL,
    ARGUMENT_KIND_STRING_LITERAL,
    INDEXED_ACCESS_METHODS,
    TARGET_KIND_ATTRIBUTE,
    TARGET_KIND_NAME,
    TARGET_KIND_SUBSCRIPT,
    DECLARATION_FORM_CLASS_ATTRIBUTE,
    VALUE_KIND_ATTRIBUTE,
    VALUE_KIND_AWAIT,
    VALUE_KIND_CALL,
    VALUE_KIND_CONSTRUCTION,
    VALUE_KIND_COLLECTION_LITERAL,
    VALUE_KIND_COMPREHENSION,
    VALUE_KIND_CONDITIONAL,
    VALUE_KIND_F_STRING,
    VALUE_KIND_LITERAL,
    VALUE_KIND_NAME_CHAIN,
    VALUE_KIND_NONE_LITERAL,
    VALUE_KIND_OPERATION,
    VALUE_KIND_OTHER,
    VALUE_KIND_SUBSCRIPT,
    AccessRecord,
    AssignmentRecord,
    CallArgumentRecord,
    ClassAttributeRecord,
    CommentRecord,
    ParameterRecord,
    RaiseSiteRecord,
    ReturnSiteRecord,
    ReferenceEdge,
    SymbolInventory,
    SymbolRecord,
)
from rey_lib.data.errors import DataStructureError

__all__ = [
    "extract_python_call_arguments",
    "extract_python_class_attributes",
    "extract_python_comments",
    "extract_python_raise_sites",
    "extract_python_return_sites",
    "extract_python_parameters",
    "extract_python_writes_and_accesses",
    "extract_python_references",
    "extract_python_symbols",
]

# Chains rooted at these names describe an object's own internals and never
# cross a file boundary, so neither self.attr nor self.method() is recorded.
# File reachability, which is what the graph answers, cannot turn on them.
_SELF_ROOTS = frozenset({"self", "cls"})


@dataclass(frozen=True)
class _Import:
    """One binding introduced by an import statement.

    Internal to Python extraction: an import is not itself a symbol record, it
    produces an import edge and, when republished, a re-export.

    Attributes:
        module: Module the binding comes from, with leading dots preserved.
        name: Imported member, or None for a whole-module import.
        alias: Local binding name when it differs from ``name``.
        line: 1-indexed line of the import statement.
        column: 0-indexed column of the import statement.
        end_line: Last line of the import statement. A republished import
            becomes a re_export symbol located here, and that symbol needs a
            proven span like any other.
        end_column: Exclusive end column of that statement, completing the
            span to a half-open range.
    """

    module: str
    name: str | None
    alias: str | None
    line: int
    column: int
    end_line: int = 0
    end_column: int = 0

    @property
    def local_name(self) -> str:
        """Return the name this import binds in the importing module."""
        if self.alias is not None:
            return self.alias
        if self.name is not None:
            return self.name
        # 'import a.b' binds the root package name.
        return self.module.lstrip(".").split(".", 1)[0]

    @property
    def target(self) -> str:
        """Return the dotted thing being imported."""
        return self.module if self.name is None else f"{self.module}.{self.name}"


def extract_python_symbols(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> SymbolInventory:
    """Extract a Python file's declarations.

    ``module.body``, and one level further: the methods a top-level class
    declares, plus local callables explicitly returned in literal catalogues.
    Other local declarations and nested classes remain outside the inventory.

    Each declared name yields exactly one symbol record. A name listed in
    ``__all__`` is marked exported rather than duplicated as a second record;
    an exported name bound by an import becomes a re_export; an exported name
    that is neither declared nor imported becomes a bare export, so ``__all__``
    stays fully represented without inventing a declaration site.

    Args:
        path: Python file to read and parse.
        language: Language name recorded on the inventory.
        source_path: Path to record. Defaults to ``path`` in POSIX form.

    Returns:
        The file's top-level symbol inventory.

    Raises:
        ValueError: If the file is not parseable Python.
    """
    tree = _parse(path)
    recorded_path = source_path if source_path is not None else path.as_posix()
    # The source as the parser numbered it, one bytes line per line, so a
    # declared name is located in the byte offsets ast itself reports.
    source_lines = _source_lines(path)
    source_text = read_text_file(path)
    exported_names = _collect_dunder_all(tree)
    imports = _collect_imports(tree)
    imported_names = {record.local_name: record for record in imports}

    symbols: list[SymbolRecord] = []
    declared_names: set[str] = set()

    for node in tree.body:
        # The node's own raw docstring (#1968 A1-S1), read once; the database
        # cannot hold a NUL or a lone surrogate, so those are written as their
        # escape text and every other character is kept.
        node_docstring = (
            ast.get_docstring(node, clean=False)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            else None
        )
        if node_docstring is not None:
            node_docstring = "".join(
                f"\\u{ord(char):04x}" if char == "\x00" or "\ud800" <= char <= "\udfff" else char
                for char in node_docstring
            )
        for name, line, column, kind, end_position in _declarations(node):
            declared_names.add(name)
            name_line, name_column = _name_position(source_lines, line, column, name)
            symbols.append(
                SymbolRecord(
                    source_path=recorded_path,
                    source_line=line,
                    source_column=column,
                    name=name,
                    symbol_kind=kind,
                    exported=name in exported_names,
                    returns_annotation=(
                        ast.unparse(node.returns)
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and node.returns is not None else None
                    ),
                    end_line=end_position[0],
                    end_column=end_position[1],
                    is_generator=(
                        _is_generator(node)
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                        else False
                    ),
                    name_line=name_line,
                    name_column=name_column,
                    docstring=node_docstring,
                    is_async=isinstance(node, ast.AsyncFunctionDef),
                    decorators=_decorators_of(node, source_text),
                    class_keywords=_class_keywords_of(node, source_text),
                )
            )
        if isinstance(node, ast.ClassDef):
            # A method is published when its owner is and the method is part of
            # the class's public surface. Copying the owner's bit would say a
            # private helper is exported because the class it hides in is.
            owner_exported = node.name in exported_names
            for member, line, column, end_position in _methods(node):
                name_line, name_column = _name_position(source_lines, line, column, member)
                # This method's own node, found by its exact position so two
                # methods sharing a name each keep their own docstring.
                member_node = next(
                    one for one in node.body
                    if isinstance(one, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and (one.lineno, one.col_offset) == (line, column)
                )
                docstring = ast.get_docstring(member_node, clean=False)
                if docstring is not None:
                    docstring = "".join(
                        f"\\u{ord(char):04x}" if char == "\x00" or "\ud800" <= char <= "\udfff"
                        else char
                        for char in docstring
                    )
                symbols.append(
                    SymbolRecord(
                        source_path=recorded_path,
                        source_line=line,
                        source_column=column,
                        name=member,
                        symbol_kind=SYMBOL_KIND_METHOD,
                        exported=owner_exported and not member.startswith("_"),
                        owner=node.name,
                        returns_annotation=_member_return(node, member),
                        end_line=end_position[0],
                        end_column=end_position[1],
                        is_generator=_member_is_generator(node, member),
                        name_line=name_line,
                        name_column=name_column,
                        docstring=docstring,
                        is_async=isinstance(member_node, ast.AsyncFunctionDef),
                        decorators=_decorators_of(member_node, source_text),
                    )
                )

    # A conditional module definition declares its name as a direct one does.
    declared_names.update(
        qualified for _node, qualified, _kind in _nested_declarations(tree) if "." not in qualified
    )
    dunder_all_line, dunder_all_column, dunder_all_end = _dunder_all_location(tree)
    for name in sorted(exported_names - declared_names):
        imported = imported_names.get(name)
        # The span is the syntax that establishes the name: the import
        # statement for a republished one, the __all__ assignment for a name
        # published with no declaration site. Both are proved, neither is the
        # declaration of the thing itself -- which is in another module, and is
        # exactly what a re_export says.
        symbols.append(
            SymbolRecord(
                source_path=recorded_path,
                source_line=imported.line if imported else dunder_all_line,
                source_column=imported.column if imported else dunder_all_column,
                name=name,
                symbol_kind=SYMBOL_KIND_RE_EXPORT if imported else SYMBOL_KIND_EXPORT,
                exported=True,
                end_line=(imported.end_line if imported else dunder_all_end[0]),
                end_column=(imported.end_column if imported else dunder_all_end[1]),
            )
        )

    # A callable explicitly returned in a literal catalogue has a source identity
    # even when its factory defines it locally. Do not inventory arbitrary locals.

    for node, qualified, kind in _nested_declarations(tree):
        owner, _, name = qualified.rpartition(".")
        is_class = isinstance(node, ast.ClassDef)
        name_line, name_column = _name_position(source_lines, node.lineno, node.col_offset, name)
        nested_docstring = ast.get_docstring(node, clean=False)
        if nested_docstring is not None:
            nested_docstring = _escaped(nested_docstring)
        symbols.append(SymbolRecord(
            source_path=recorded_path, source_line=node.lineno, source_column=node.col_offset,
            name=name, owner=owner, symbol_kind=kind,
            end_line=node.end_lineno, end_column=node.end_col_offset,
            returns_annotation=None if is_class or not node.returns else ast.unparse(node.returns),
            is_generator=not is_class and _is_generator(node),
            name_line=name_line, name_column=name_column,
            docstring=nested_docstring,
            is_async=isinstance(node, ast.AsyncFunctionDef),
            decorators=_decorators_of(node, source_text),
            class_keywords=_class_keywords_of(node, source_text) if is_class else ()))

    module = _module_behaviour(tree)
    if module is not None:
        symbols.append(SymbolRecord(
            source_path=recorded_path, source_line=1, source_column=0,
            name=MODULE_SYMBOL_NAME, symbol_kind=SYMBOL_KIND_MODULE, exported=False,
            end_line=module.end_lineno, end_column=module.end_col_offset))
    symbols.sort(key=lambda symbol: (symbol.source_line, symbol.source_column, symbol.name))
    module_docstring = ast.get_docstring(tree, clean=False)
    if module_docstring is not None:
        module_docstring = _escaped(module_docstring)
    return SymbolInventory(
        path=recorded_path, language=language, symbols=tuple(symbols),
        module_docstring=module_docstring,
    )


def _escaped(text: str) -> str:
    """Return text with a NUL or lone surrogate written as its ``\\uXXXX`` escape.

    The database cannot hold either; every other character is kept.

    Args:
        text: Raw text as written in source.

    Returns:
        The text, storable.
    """
    return "".join(
        f"\\u{ord(char):04x}" if char == "\x00" or "\ud800" <= char <= "\udfff" else char
        for char in text
    )


def _decorators_of(node: ast.AST, source_text: str) -> tuple[str, ...]:
    """Return a declaration's decorators as written, outermost first.

    Args:
        node: Any node; only a function or class carries decorators.
        source_text: The source the node was parsed from.

    Returns:
        Each decorator's expression text, without its ``@``.
    """
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return ()
    return tuple(
        ast.get_source_segment(source_text, one) or ast.unparse(one)
        for one in node.decorator_list
    )


def _class_keywords_of(node: ast.AST, source_text: str) -> tuple[str, ...]:
    """Return a class's keyword arguments as written, such as ``metaclass=M``.

    Args:
        node: Any node; only a class carries keywords.
        source_text: The source the node was parsed from.

    Returns:
        ``name=expression`` per keyword, ``**expression`` for an unpacking.
    """
    if not isinstance(node, ast.ClassDef):
        return ()
    found = []
    for keyword in node.keywords:
        value = ast.get_source_segment(source_text, keyword.value) or ast.unparse(keyword.value)
        found.append(f"{keyword.arg}={value}" if keyword.arg is not None else f"**{value}")
    return tuple(found)


def extract_python_references(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[ReferenceEdge]:
    """Extract executable references from a Python file.

    Calls come from ``ast.Call`` nodes alone (REQ-034), so a function name
    written in prose, a docstring or a string literal produces nothing
    (REQ-032, REQ-033).

    Args:
        path: Python file to read and parse.
        language: Language name. Accepted for registry symmetry; unused.
        source_path: Path to record on each edge. Defaults to POSIX ``path``.

    Returns:
        Edges sorted by line, column, kind and target.

    Raises:
        ValueError: If the file is not parseable Python.
    """
    del language  # Recorded on the inventory, not on individual edges.
    tree = _parse(path)
    recorded_path = source_path if source_path is not None else path.as_posix()
    # Edges are attributed to the file that contains them. Resolving the
    # enclosing symbol, and the target, is graph work in INC-004.
    from_id = f"{RECORD_TYPE_FILE}:{recorded_path}"
    exported_names = _collect_dunder_all(tree)

    # A member call such as mod.fn() is one call edge, not a call plus a
    # property access, so the callee expression is excluded from attribute
    # reporting below.
    callee_nodes = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    # An augmented assignment both reads and writes its target. The context ast
    # gives that target is Store alone, so the role stays store and the read is
    # stated beside it as is_augmented_write (#3049).
    augmented_targets = {
        id(node.target) for node in ast.walk(tree)
        if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Attribute)
    }
    # self./cls. references that name the method's own first parameter.
    resolvable_internal = _resolvable_internal_attributes(tree)

    callable_names = {node.name for node in ast.walk(tree)
                      if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    imported_names = {record.local_name for record in _collect_imports(tree)}
    returned_dicts = {id(node.value) for node in ast.walk(tree)
                      if isinstance(node, ast.Return) and isinstance(node.value, ast.Dict)}
    edges: list[ReferenceEdge] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            target, kind = _classify_call(node)
            # The call is located where it starts, and ends where its callee's
            # name ends -- not after its arguments.
            edges.append(
                _edge(recorded_path, node, from_id, target, kind, "ast.Call", end=node.func)
            )
        elif isinstance(node, ast.Dict):
            # Literal catalogue entries are registration evidence, not calls.
            # Preserve the referenced token for the existing semantic resolver.
            # Unpacking/dynamic keys can overwrite entries, so claim no binding.
            if not all(isinstance(key, ast.Constant) and isinstance(key.value, str)
                       for key in node.keys) or len({key.value for key in node.keys}) != len(node.keys):
                continue
            for key, value in zip(node.keys, node.values):
                if id(node) not in returned_dicts:
                    continue
                if isinstance(value, ast.Call) and key.value != "approved_implementations":
                    continue  # Data produced by a call is not a callable registration.
                target = value.func if isinstance(value, ast.Call) else value
                reference = _dotted_name(target)
                if key.value != "approved_implementations" and (
                        reference is None or reference.partition(".")[0] not in callable_names | imported_names):
                    continue
                if reference is not None:
                    edges.append(_edge(recorded_path, target, from_id, reference,
                                       EDGE_KIND_REGISTRATION, "ast.Dict.key:" + key.value))
        elif isinstance(node, ast.ClassDef):
            # One edge per base, located at the base itself -- which sits on
            # the class's own line, before any method begins, so attribution
            # names the subclass without any rule of its own.
            for base in node.bases:
                edges.append(
                    _edge(
                        recorded_path,
                        base,
                        from_id,
                        _base_name(base),
                        EDGE_KIND_INHERITS,
                        "ast.ClassDef",
                        # Generic[T] names Generic: its end, not the brackets'.
                        end=base.value if isinstance(base, ast.Subscript) else base,
                    )
                )
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias, record in zip(node.names, _import_records(node), strict=True):
                end_line, end_column = _imported_name_end(alias)
                edges.append(
                    ReferenceEdge(
                        source_path=recorded_path,
                        source_line=record.line,
                        source_column=record.column,
                        from_id=from_id,
                        to=record.target,
                        edge_kind=EDGE_KIND_IMPORT,
                        evidence=f"ast.{type(node).__name__}",
                        end_line=end_line,
                        end_column=end_column,
                    )
                )
                if record.local_name in exported_names:
                    edges.append(
                        ReferenceEdge(
                            source_path=recorded_path,
                            source_line=record.line,
                            source_column=record.column,
                            from_id=from_id,
                            to=record.target,
                            edge_kind=EDGE_KIND_RE_EXPORT,
                            evidence="__all__",
                            end_line=end_line,
                            end_column=end_column,
                        )
                    )
        elif isinstance(node, ast.Attribute) and id(node) not in callee_nodes:
            target = _dotted_name(node)
            if target is not None and (
                not _is_internal(target) or id(node) in resolvable_internal
            ):
                edges.append(
                    _edge(
                        recorded_path,
                        node,
                        from_id,
                        target,
                        EDGE_KIND_PROPERTY_ACCESS,
                        "ast.Attribute",
                        access_role=_access_role(node),
                        is_augmented_write=id(node) in augmented_targets,
                    )
                )

    edges.sort(key=lambda edge: (edge.source_line, edge.source_column, edge.edge_kind, edge.to))
    return edges


def _edge(
    recorded_path: str,
    node: ast.AST,
    from_id: str,
    target: str,
    edge_kind: str,
    evidence: str,
    end: ast.AST | None = None,
    access_role: str | None = None,
    is_augmented_write: bool | None = None,
) -> ReferenceEdge:
    """Build one reference edge from a located syntax node.

    Args:
        recorded_path: Path to record on the edge.
        node: The syntax node proving the reference.
        from_id: record_id of the fact making the reference.
        target: Referenced name as written.
        edge_kind: One of the ``EDGE_KIND_*`` constants.
        evidence: The syntax node kind proving the reference.
        end: The node the referenced name ends with, when it is not ``node``
            itself -- a call's callee.
        access_role: How an attribute is used where it is written, or None.
        is_augmented_write: Whether the attribute is an augmented-assignment
            target, or None where the edge is not an attribute reference.

    Returns:
        The edge.
    """
    end_line, end_column = _reference_end(end if end is not None else node)
    return ReferenceEdge(
        source_path=recorded_path,
        source_line=getattr(node, "lineno", 0),
        source_column=getattr(node, "col_offset", 0),
        from_id=from_id,
        to=target,
        edge_kind=edge_kind,
        evidence=evidence,
        end_line=end_line,
        end_column=end_column,
        access_role=access_role,
        is_augmented_write=is_augmented_write,
    )


def _resolvable_internal_attributes(tree: ast.Module) -> set[int]:
    """Return the ids of ``self.``/``cls.`` attributes that name a method's own receiver.

    An attribute whose root is ``self`` or ``cls`` is a reference to the
    receiver only where that name is the first parameter of the enclosing
    instance or class method. A plain function, a staticmethod, or a nested
    function that rebinds the name is not, and its attributes stay unrecorded.

    Args:
        tree: The parsed module.

    Returns:
        The ``id`` of every attribute node resolvable to a receiver.
    """
    found: set[int] = set()

    def parameter_names(function: ast.AST) -> set[str]:
        arguments = function.args
        every = arguments.posonlyargs + arguments.args + arguments.kwonlyargs
        every += [one for one in (arguments.vararg, arguments.kwarg) if one is not None]
        return {one.arg for one in every}

    def visit(node: ast.AST, receiver: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            inner = receiver
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if isinstance(node, ast.ClassDef):
                    positional = child.args.posonlyargs + child.args.args
                    first = positional[0].arg if positional else None
                    static = any(
                        isinstance(one, ast.Name) and one.id == "staticmethod"
                        for one in child.decorator_list
                    )
                    inner = first if first in _SELF_ROOTS and not static else None
                elif receiver in parameter_names(child):
                    inner = None
            elif isinstance(child, ast.Lambda) and receiver in parameter_names(child):
                inner = None
            elif isinstance(child, ast.ClassDef):
                inner = None
            if (
                isinstance(child, ast.Attribute)
                and receiver is not None
                and (_dotted_name(child) or "").split(".", 1)[0] == receiver
            ):
                found.add(id(child))
            visit(child, inner)

    visit(tree, None)
    return found


def _access_role(node: ast.Attribute) -> str:
    """Return how an attribute is used where it is written.

    Syntax only: the context the parser attaches. An augmented target is a
    store like any other; that it also reads is ``is_augmented_write``.

    Args:
        node: The attribute expression.

    Returns:
        ``load``, ``store`` or ``delete``.
    """
    if isinstance(node.ctx, ast.Store):
        return "store"
    if isinstance(node.ctx, ast.Del):
        return "delete"
    return "load"


def _reference_end(node: ast.AST) -> tuple[int | None, int | None]:
    """Return where a node ends, as Rey's canonical reference position.

    The canonical position is a zero-based line and a UTF-8 byte offset
    (backlog 871). ``ast`` numbers lines from one and already measures
    ``end_col_offset`` in UTF-8 bytes, so only the line moves.

    Args:
        node: Any parsed node.

    Returns:
        Zero-based end line and exclusive byte end column, or None for both
        where the parse recorded no end.
    """
    end_line = getattr(node, "end_lineno", None)
    end_column = getattr(node, "end_col_offset", None)
    if end_line is None or end_column is None:
        return None, None
    return end_line - 1, end_column


def _imported_name_end(alias: ast.alias) -> tuple[int | None, int | None]:
    """Return where the imported name of one import binding ends.

    An alias without ``as`` spans exactly its name. With ``as`` it spans
    ``name as other``, so the name ends its own UTF-8 length past the alias's
    start; a dotted name written with inner whitespace would end later, match
    no evidence, and keep the resolver's own answer.

    Args:
        alias: One binding of an ``import`` or ``from ... import`` statement.

    Returns:
        Zero-based end line and exclusive byte end column, or None for both
        where the parse recorded no position.
    """
    if alias.asname is None:
        return _reference_end(alias)
    line = getattr(alias, "lineno", None)
    column = getattr(alias, "col_offset", None)
    if line is None or column is None:
        return None, None
    return line - 1, column + len(alias.name.encode("utf-8"))


def _methods(node: ast.ClassDef) -> list[tuple[str, int, int, tuple[int, int]]]:
    """Return the methods one class declares, in source order.

    Its own body only. A class nested inside this one is not walked: its
    methods are two levels of ownership away, and a qualified name carrying one
    owner could not address them without saying something false.

    Args:
        node: A top-level class definition.

    Returns:
        Tuples of method name, line, column and end position.
    """
    return [
        (member.name, member.lineno, member.col_offset, _end_position(member))
        for member in node.body
        if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _member_return(owner: ast.ClassDef, member: str) -> str | None:
    """Return one method's declared return annotation, or None.

    Args:
        owner: The declaring class.
        member: The method name.

    Returns:
        The annotation as written, or None where none is declared.
    """
    for node in owner.body:
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == member and node.returns is not None):
            return ast.unparse(node.returns)
    return None


def _member_is_generator(owner: ast.ClassDef, member: str) -> bool:
    """Return whether one method's own body yields.

    Args:
        owner: The declaring class.
        member: The method name.

    Returns:
        True when the method contains ``yield`` or ``yield from`` outside any
        nested declaration.
    """
    for node in owner.body:
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == member):
            return _is_generator(node)
    return False


def _end_position(node: ast.AST) -> tuple[int, int]:
    """Return the position a node ends at.

    Both values are optional on the AST, so a node without them answers zeros
    rather than a computed guess: a span that was not proved is absent, and a
    reader can tell the difference.

    The column is **exclusive** -- ``end_col_offset`` is one past the last
    character, so ``(end_line, end_column)`` is the open end of a half-open
    span. That is what lets a position on a boundary belong to exactly one
    declaration when two share a line.

    Args:
        node: Any parsed node.

    Returns:
        Last line and exclusive end column, or zeros when the parse recorded
        neither.
    """
    return (
        int(getattr(node, "end_lineno", 0) or 0),
        int(getattr(node, "end_col_offset", 0) or 0),
    )


def _declarations(node: ast.stmt) -> list[tuple[str, int, int, str, tuple[int, int]]]:
    """Return the top-level declarations one module-body statement makes.

    Args:
        node: A statement from ``module.body``.

    Returns:
        Tuples of name, line, column, symbol kind and end position. Empty for
        statements that declare nothing. Assignment targets carry their own
        position, so two names bound on one line stay distinguishable.

        The span of a binding is the statement's, not the target's: a name
        bound by a multi-line assignment ends where the assignment ends, and
        the target itself occupies only its own name.
    """
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return [
            (
                node.name, node.lineno, node.col_offset,
                SYMBOL_KIND_FUNCTION, _end_position(node),
            )
        ]
    if isinstance(node, ast.ClassDef):
        return [
            (
                node.name, node.lineno, node.col_offset,
                SYMBOL_KIND_CLASS, _end_position(node),
            )
        ]
    if isinstance(node, ast.Assign):
        return [
            (
                target.id, target.lineno, target.col_offset,
                SYMBOL_KIND_VARIABLE, _end_position(node),
            )
            for target in node.targets
            if isinstance(target, ast.Name) and target.id != "__all__"
        ]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [
            (
                node.target.id,
                node.target.lineno,
                node.target.col_offset,
                SYMBOL_KIND_VARIABLE,
                _end_position(node),
            )
        ]
    return []


#: Which fact wins where several start at one column of one line.
_ASSOCIATION_ORDER = {"symbol": 0, "class_attribute": 1, "parameter": 2, "assignment": 3}


def extract_python_comments(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[CommentRecord]:
    """Return every comment a Python file contains, as written (#3046).

    Comments come from the tokenizer, so a ``#`` inside a string is never one.
    Nothing is dropped for having no neighbour: association with an indexed
    fact is optional and recorded only where it is positional and exact. An
    own-line block whose last line is directly above a fact's first line (its
    first decorator included, no blank line between) associates every comment
    of the block; a trailing comment associates with the first fact written on
    its line. Anything else is stored unassociated. Columns are UTF-8 byte
    offsets, as every other position here.

    Args:
        path: Python file to read and parse.
        language: Language name. Accepted for registry symmetry; unused.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The comments in source order.

    Raises:
        ValueError: If the file is not parseable Python.
    """
    tree = _parse(path)
    recorded_path = source_path if source_path is not None else path.as_posix()
    text = read_text_file(path)
    first_lines = {
        (node.lineno, node.col_offset): min([node.lineno] + [one.lineno for one in node.decorator_list])
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    # (first line, anchor line, column, kind, line, column, name) per fact.
    facts: list[tuple[int, int, int, str, int, int, str]] = []
    indexed = extract_python_symbols(path, language, recorded_path).symbols
    for symbol in indexed:
        first = first_lines.get((symbol.source_line, symbol.source_column), symbol.source_line)
        facts.append((first, symbol.source_line, symbol.source_column, "symbol",
                      symbol.source_line, symbol.source_column, symbol.name))
    facts.extend(_comment_member_facts(
        tree, {(symbol.source_line, symbol.source_column) for symbol in indexed}))
    assignments, _accesses = extract_python_writes_and_accesses(path, language, recorded_path)
    for one in assignments:
        facts.append((one.source_line, one.source_line, one.source_column, "assignment",
                      one.source_line, one.source_column,
                      one.target_chain or one.attribute_name or ""))
    by_first: dict[int, list] = {}
    by_anchor: dict[int, list] = {}
    for fact in facts:
        by_first.setdefault(fact[0], []).append(fact)
        by_anchor.setdefault(fact[1], []).append(fact)

    raw = _comment_tokens(text)
    comments: list[CommentRecord] = []
    for index, (line, column, end_line, end_column, own_line, comment_text) in enumerate(raw):
        if own_line:
            block_end = end_line
            for later in raw[index + 1:]:
                if later[4] and later[0] == block_end + 1:
                    block_end = later[2]
                else:
                    break
            candidates = by_first.get(block_end + 1, [])
        else:
            candidates = by_anchor.get(line, [])
        chosen = min(candidates, key=lambda f: (f[2], _ASSOCIATION_ORDER[f[3]]), default=None)
        comments.append(CommentRecord(
            source_path=recorded_path,
            start_line=line, start_column=column, end_line=end_line, end_column=end_column,
            text=_escaped(comment_text),
            comment_form="own_line" if own_line else "trailing",
            associated_kind=chosen[3] if chosen else None,
            associated_line=chosen[4] if chosen else None,
            associated_column=chosen[5] if chosen else None,
            associated_name=chosen[6] if chosen else None,
        ))
    return comments


def _comment_tokens(text: str) -> list[tuple[int, int, int, int, bool, str]]:
    """Return each comment token: position in UTF-8 bytes, form and text.

    Args:
        text: The source as the parser read it.

    Returns:
        Start line, start byte, end line, end byte, whether only whitespace
        precedes it on its line, and its text -- in source order.

    Raises:
        DataStructureError: Where the tokenizer cannot read the source.
    """
    found = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type != tokenize.COMMENT:
                continue
            line_text = token.line
            start_byte = len(line_text[:token.start[1]].encode("utf-8"))
            found.append((
                token.start[0], start_byte,
                token.end[0], len(line_text[:token.end[1]].encode("utf-8")),
                line_text[:token.start[1]].strip() == "", token.string,
            ))
    except (tokenize.TokenError, IndentationError, SyntaxError) as exc:
        raise DataStructureError(f"Could not tokenize Python source: {exc}") from exc
    return found


def _comment_member_facts(
    tree: ast.Module,
    indexed_owners: set[tuple[int, int]],
) -> list[tuple[int, int, int, str, int, int, str]]:
    """Return the class attributes and parameters comments may associate with.

    Both are addressed by their owner's position and their own name, as their
    records are. The line and column used to find them are their own. A
    parameter is a candidate only where its function is an indexed symbol: a
    comment never names a fact the index does not hold.

    Args:
        tree: The parsed module.
        indexed_owners: The (line, column) of every indexed symbol.

    Returns:
        Facts as (first line, anchor line, column, kind, owner line, owner
        column, name).
    """
    facts = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node in tree.body:
            for statement in node.body:
                names = []
                if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
                    names = [statement.target.id]
                elif isinstance(statement, ast.Assign):
                    names = [t.id for t in statement.targets if isinstance(t, ast.Name)]
                for name in names:
                    facts.append((statement.lineno, statement.lineno, statement.col_offset,
                                  "class_attribute", node.lineno, node.col_offset, name))
        elif (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
              and (node.lineno, node.col_offset) in indexed_owners):
            arguments = node.args
            every = (arguments.posonlyargs + arguments.args + arguments.kwonlyargs
                     + [a for a in (arguments.vararg, arguments.kwarg) if a is not None])
            for argument in every:
                facts.append((argument.lineno, argument.lineno, argument.col_offset,
                              "parameter", node.lineno, node.col_offset, argument.arg))
    return facts


def extract_python_parameters(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[ParameterRecord]:
    """Extract every parameter declared by a top-level function or method.

    Uses the same declaration identities as the symbol inventory, including
    locally defined callables explicitly returned in literal catalogues.

    Declaration order is preserved across all five forms, which is what
    ``ordinal`` means. Python writes them positional-only, positional,
    ``*args``, keyword-only, ``**kwargs``, and that is the order a caller sees.

    Args:
        path: Python file to read and parse.
        language: Language name. Accepted for registry symmetry; unused.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The parameters, in declaration order within each declaration.

    Raises:
        ValueError: If the file is not parseable Python.
    """
    tree = _parse(path)
    recorded_path = source_path if source_path is not None else path.as_posix()

    parameters: list[ParameterRecord] = []
    for node, qualified_name in _recorded_bodies(tree):
        parameters.extend(_parameters_of(recorded_path, node, qualified_name))
    return parameters


def extract_python_class_attributes(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[ClassAttributeRecord]:
    """Extract every name bound directly in a top-level class body.

    The same boundary the symbol inventory keeps. It records top-level classes
    and one level of methods, so a nested class is not an addressable identity
    and an attribute owned by one would name an owner the index does not hold.
    Nested class bodies are therefore not walked.

    **The immediate body only.** A binding under ``if`` / ``try`` / ``with``,
    ``if TYPE_CHECKING:`` included, is conditional, and "declares" would not be
    proven. Tuple targets are refused for the same reason: ``a, b = 1, 2`` does
    not prove which name receives which value, so ``has_default`` would be a
    claim about unpacking rather than about syntax.

    ``__slots__`` is an ordinary row. It is a class-body assignment, and
    deciding it is not really an attribute would be interpretation.

    Args:
        path: Python file to read and parse.
        language: Language name. Accepted for registry symmetry; unused.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The attributes, in declaration order within each class body.

    Raises:
        ValueError: If the file is not parseable Python.
    """
    tree = _parse(path)
    recorded_path = source_path if source_path is not None else path.as_posix()

    attributes: list[ClassAttributeRecord] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            attributes.extend(_class_attributes_of(recorded_path, node))
    attributes.extend(
        replace(attribute, owner_qualified_name=qualified)
        for node, qualified, kind in _nested_declarations(tree) if kind == SYMBOL_KIND_CLASS
        for attribute in _class_attributes_of(recorded_path, node)
    )
    return attributes


def _class_attributes_of(
    recorded_path: str,
    node: ast.ClassDef,
) -> list[ClassAttributeRecord]:
    """Return one class body's bound names, in the order they are written.

    Args:
        recorded_path: Path to record.
        node: The class whose immediate body is read.

    Returns:
        The attribute records. Statements that bind nothing, and targets the
        parser does not resolve to a single name, produce none.
    """
    attributes: list[ClassAttributeRecord] = []
    for statement in node.body:
        if isinstance(statement, ast.AnnAssign):
            if not isinstance(statement.target, ast.Name):
                continue
            attributes.append(
                _class_attribute(
                    recorded_path, node, statement.target.id, len(attributes),
                    is_annotated=True,
                    has_default=statement.value is not None,
                    annotation=ast.unparse(statement.annotation),
                    default_expression=(
                        ast.unparse(statement.value) if statement.value is not None else None
                    ),
                )
            )
        elif isinstance(statement, ast.Assign):
            # Chained bare names each bind, so each is a row: a = b = 1 binds
            # both. A tuple or attribute target binds something this concept
            # does not cover and is passed over.
            for target in statement.targets:
                if not isinstance(target, ast.Name):
                    continue
                attributes.append(
                    _class_attribute(
                        recorded_path, node, target.id, len(attributes),
                        is_annotated=False,
                        has_default=True,
                        annotation=None,
                        default_expression=ast.unparse(statement.value),
                    )
                )
    return attributes


def _class_attribute(
    recorded_path: str,
    node: ast.ClassDef,
    name: str,
    ordinal: int,
    *,
    is_annotated: bool,
    has_default: bool,
    annotation: str | None,
    default_expression: str | None = None,
) -> ClassAttributeRecord:
    """Return one class attribute record, owned by the class that binds it.

    Args:
        recorded_path: Path to record.
        node: The owning class.
        name: The attribute as written.
        ordinal: Its position among the recorded attributes of this body.
        is_annotated: Whether a type was written.
        has_default: Whether a value expression was written.
        annotation: The declared type as written, or None.

    Returns:
        The record.
    """
    return ClassAttributeRecord(
        source_path=recorded_path,
        owner_qualified_name=node.name,
        owner_line=node.lineno,
        owner_column=node.col_offset,
        name=name,
        ordinal=ordinal,
        declaration_form=DECLARATION_FORM_CLASS_ATTRIBUTE,
        is_annotated=is_annotated,
        has_default=has_default,
        # Python has no syntactic optional marker on a class attribute.
        is_optional=False,
        annotation=annotation,
        # Python has no field modifiers. ClassVar and Final are annotation
        # text and stay in `annotation` rather than being decomposed here.
        modifiers=(),
        default_expression=default_expression,
    )


def _parameters_of(
    recorded_path: str,
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    qualified_name: str,
) -> list[ParameterRecord]:
    """Return one declaration's parameters, in the order they are written.

    Args:
        recorded_path: Path to record.
        node: The function or method.
        qualified_name: How the owning declaration is addressed.

    Returns:
        The parameter records.
    """
    arguments = node.args
    # Defaults are right-aligned against positional parameters: the last N
    # positional forms carry them. Keyword-only defaults are positional in
    # their own list, with None where a parameter has none.
    positional = arguments.posonlyargs + arguments.args
    defaulted_from = len(positional) - len(arguments.defaults)
    keyword_defaults = {
        argument.arg: default
        for argument, default in zip(arguments.kwonlyargs, arguments.kw_defaults)
    }

    # Each parameter with the default expression node it declares, or None
    # (#1968 A1-S1); has_default is whether one is written.
    written: list[tuple[ast.arg, str, ast.expr | None]] = []
    for index, argument in enumerate(arguments.posonlyargs):
        written.append((argument, PARAMETER_KIND_POSITIONAL_ONLY,
                        arguments.defaults[index - defaulted_from]
                        if index >= defaulted_from else None))
    for index, argument in enumerate(arguments.args, start=len(arguments.posonlyargs)):
        written.append((argument, PARAMETER_KIND_POSITIONAL,
                        arguments.defaults[index - defaulted_from]
                        if index >= defaulted_from else None))
    if arguments.vararg is not None:
        written.append((arguments.vararg, PARAMETER_KIND_VAR_POSITIONAL, None))
    for argument in arguments.kwonlyargs:
        written.append((argument, PARAMETER_KIND_KEYWORD_ONLY,
                        keyword_defaults.get(argument.arg)))
    if arguments.kwarg is not None:
        written.append((arguments.kwarg, PARAMETER_KIND_VAR_KEYWORD, None))

    return [
        ParameterRecord(
            source_path=recorded_path,
            owner_qualified_name=qualified_name,
            owner_line=node.lineno,
            owner_column=node.col_offset,
            name=argument.arg,
            ordinal=ordinal,
            parameter_kind=kind,
            has_default=default is not None,
            # Python has no syntactic optional marker; a default is the only
            # way a parameter may be omitted, and that is has_default's fact.
            is_optional=False,
            annotation=(ast.unparse(argument.annotation)
                        if argument.annotation is not None else None),
            default_expression=ast.unparse(default) if default is not None else None,
        )
        for ordinal, (argument, kind, default) in enumerate(written)
    ]


def extract_python_writes_and_accesses(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> tuple[list[AssignmentRecord], list[AccessRecord]]:
    """Extract the writes and indexed access forms inside recorded declarations.

    Uses the inventory's declaration boundary, including locally defined
    callables explicitly returned in literal catalogues.

    Both are produced from one walk because both are found in the same bodies,
    and walking twice would parse the same tree for the same facts.

    Args:
        path: Python file to read and parse.
        language: Language name. Accepted for registry symmetry; unused.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The writes and the accesses, in source order.

    Raises:
        ValueError: If the file is not parseable Python.
    """
    tree = _parse(path)
    recorded_path = source_path if source_path is not None else path.as_posix()

    writes: list[AssignmentRecord] = []
    accesses: list[AccessRecord] = []
    for owner, qualified_name in _statement_owners(tree):
        for node in _own_nodes(owner):
            writes.extend(_writes_of(recorded_path, node, owner, qualified_name))
            access = _access_of(recorded_path, node, owner, qualified_name)
            if access is not None:
                accesses.append(access)
    return writes, accesses


#: Declarations that own their own insides. A node inside one of these belongs
#: to it, not to whatever encloses it, so a traversal that is looking for one
#: declaration's facts stops here.
_NESTED_DECLARATIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _statement_owners(tree: ast.Module) -> list[tuple[ast.AST, str]]:
    """The recorded callables, and each class nested in a class or callable, with their names."""
    return [*_recorded_bodies(tree),
            *((node, qualified_name)
              for node, qualified_name, _ in _nested_declarations(tree)
              if isinstance(node, ast.ClassDef) and "." in qualified_name)]


def _own_nodes(owner: ast.AST) -> list[ast.AST]:
    """Return the nodes belonging to one declaration, stopping at nested ones.

    ``ast.walk`` descends into nested functions and lambdas, which makes a
    closure's statements look like the enclosing declaration's::

        def outer():
            def inner():
                d["x"] = 1      # ast.walk(outer) yields this

    Owner means *the indexed declaration containing this occurrence*, and that
    is false positional ownership. Since a closure is not itself an addressable
    symbol, the truthful answer is to leave its facts out rather than file them
    under a declaration that does not contain them -- an acknowledged gap over
    a false fact.

    The nested declaration node itself is returned, because ``def inner():`` is
    genuinely a statement of the enclosing body; only its insides are pruned.

    Breadth-first like ``ast.walk``, so record order is unchanged for
    everything that was already correctly owned.

    Args:
        owner: The declaration whose own nodes are wanted.

    Returns:
        The owner and every descendant not inside a nested declaration.
    """
    nodes: list[ast.AST] = []
    todo = deque([owner])
    while todo:
        node = todo.popleft()
        nodes.append(node)
        if node is not owner and isinstance(node, _NESTED_DECLARATIONS):
            continue
        if isinstance(node, ast.ClassDef):
            # A nested class keeps its body; the enclosing declaration still
            # evaluates its decorators, bases and keywords.
            todo.extend(node.body if node is owner else
                        (*node.decorator_list, *node.bases, *node.keywords))
            continue
        todo.extend(ast.iter_child_nodes(node))
    return nodes


def extract_python_return_sites(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[ReturnSiteRecord]:
    """Extract every return written inside a recorded declaration.

    The inventory's boundary, and the ownership boundary beneath it: a return
    inside a nested function belongs to that function. Attributing it outward
    would say the enclosing declaration returns something it does not.

    Args:
        path: Python file to read and parse.
        language: Language name. Accepted for registry symmetry; unused.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The return sites, in source order within each declaration.

    Raises:
        ValueError: If the file is not parseable Python.
    """
    tree = _parse(path)
    recorded_path = source_path if source_path is not None else path.as_posix()

    sites: list[ReturnSiteRecord] = []
    for owner, qualified_name in _recorded_bodies(tree):
        own = [node for node in _own_nodes(owner) if isinstance(node, ast.Return)]
        own.sort(key=lambda node: (node.lineno, node.col_offset))
        for ordinal, node in enumerate(own):
            kind, chain = _returned_facts(node.value)
            sites.append(
                ReturnSiteRecord(
                    source_path=recorded_path,
                    owner_qualified_name=qualified_name,
                    owner_line=owner.lineno,
                    owner_column=owner.col_offset,
                    source_line=node.lineno,
                    source_column=node.col_offset,
                    ordinal=ordinal,
                    has_value=node.value is not None,
                    value_kind=kind,
                    value_chain=chain,
                )
            )
    return sites


def _call_argument_facts(value: ast.expr) -> tuple[str, str | None, str]:
    """Return an argument expression's kind, literal value and text.

    Args:
        value: The argument expression, with any star prefix already removed.

    Returns:
        One of the ``ARGUMENT_KIND_*`` constants, the string literal's own
        value where it is one and None otherwise, and the expression as
        written.
    """
    expression = ast.unparse(value)
    if isinstance(value, ast.Constant):
        if isinstance(value.value, str):
            # The value, not the rendering. ast.unparse gives back
            # "'start_batch'" with its quotes, which compares equal to no
            # binding name anyone is looking for.
            return ARGUMENT_KIND_STRING_LITERAL, storable_literal(value.value), expression
        return ARGUMENT_KIND_OTHER_LITERAL, None, expression
    return ARGUMENT_KIND_EXPRESSION, None, expression


def extract_python_call_arguments(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[CallArgumentRecord]:
    """Extract every argument written at every call in one file.

    Emitted from the same classification that writes the call's edge, so an
    argument's ``callee`` and ``edge_kind`` are the edge's own by
    construction. Every Python call carries an edge, so no argument here can
    fail to find one.

    Ordinal runs over positional arguments THEN keyword ones, as the AST holds
    them -- one sequence across all four forms. Source order can differ:
    ``f(k=1, *a)`` is legal and puts ``*a`` in ``args`` after ``k=1`` in
    source. AST order is used because it is the order the parser proves,
    rather than one this would have to reconstruct from positions.

    Args:
        path: Python file to read and parse.
        language: Language name. Accepted for registry symmetry; unused.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The arguments, ordered within each call.

    Raises:
        ValueError: If the file is not parseable Python.
    """
    tree = _parse(path)
    recorded_path = source_path if source_path is not None else path.as_posix()

    arguments: list[CallArgumentRecord] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target, edge_kind = _classify_call(node)
        written: list[tuple[str, str | None, ast.expr]] = []
        for argument in node.args:
            if isinstance(argument, ast.Starred):
                written.append((ARGUMENT_FORM_VAR_POSITIONAL, None, argument.value))
            else:
                written.append((ARGUMENT_FORM_POSITIONAL, None, argument))
        for keyword in node.keywords:
            # arg is None for **mapping. The name is absent rather than
            # empty, and the form is what tells the two apart -- keyword name
            # is deliberately not part of identity.
            if keyword.arg is None:
                written.append((ARGUMENT_FORM_VAR_KEYWORD, None, keyword.value))
            else:
                written.append((ARGUMENT_FORM_KEYWORD, keyword.arg, keyword.value))

        for ordinal, (form, name, value) in enumerate(written):
            kind, literal, expression = _call_argument_facts(value)
            arguments.append(
                CallArgumentRecord(
                    source_path=recorded_path,
                    source_line=node.lineno,
                    source_column=node.col_offset,
                    callee=target,
                    edge_kind=edge_kind,
                    ordinal=ordinal,
                    argument_form=form,
                    keyword=name,
                    argument_kind=kind,
                    literal_argument=literal,
                    expression=expression,
                )
            )
    return arguments


def extract_python_raise_sites(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[RaiseSiteRecord]:
    """Extract every raise written inside a recorded declaration.

    The ownership boundary again: a raise inside a nested function belongs to
    that function, not to whatever encloses it.

    Args:
        path: Python file to read and parse.
        language: Language name. Accepted for registry symmetry; unused.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The raise sites, in source order within each declaration.

    Raises:
        ValueError: If the file is not parseable Python.
    """
    tree = _parse(path)
    recorded_path = source_path if source_path is not None else path.as_posix()

    sites: list[RaiseSiteRecord] = []
    for owner, qualified_name in _statement_owners(tree):
        own = [node for node in _own_nodes(owner) if isinstance(node, ast.Raise)]
        own.sort(key=lambda node: (node.lineno, node.col_offset))
        for ordinal, node in enumerate(own):
            kind, chain = _returned_facts(node.exc)
            sites.append(
                RaiseSiteRecord(
                    source_path=recorded_path,
                    owner_qualified_name=qualified_name,
                    owner_line=owner.lineno,
                    owner_column=owner.col_offset,
                    source_line=node.lineno,
                    source_column=node.col_offset,
                    ordinal=ordinal,
                    # Syntax only. Python's re-raise semantics for this form
                    # are a reader's conclusion, not this column's claim.
                    is_bare=node.exc is None,
                    value_kind=kind,
                    value_chain=chain,
                    callee_chain=_called_name(node.exc),
                    has_cause=node.cause is not None,
                )
            )
    return sites


def _called_name(value: ast.expr | None) -> str | None:
    """Return the proven dotted name a call invokes, or None.

    The identity of a raised thing usually lives here: ``raise mod.Error("x")``
    proves ``mod.Error``. An impure chain -- ``raise factory().Error("x")`` --
    proves nothing, and absence is recorded rather than source text.

    Args:
        value: The raised expression, or None for a bare ``raise``.

    Returns:
        The callee's dotted name, or None where the expression is not a call
        or the chain is not proved.
    """
    if not isinstance(value, ast.Call):
        return None
    return _dotted_name(value.func)


def _returned_facts(value: ast.expr | None) -> tuple[str | None, str | None]:
    """Return the shape of a returned expression, and its chain where proved.

    Shape, never value. A call is recorded as a call; what it evaluates to is
    not a parser-proven fact, and no expression text is stored.

    ``attribute`` is distinct from ``name_chain``: when the chain helper
    refuses an expression the parser has not proved a name chain, only an
    attribute access whose receiver is something else.

    Args:
        value: The returned expression, or None for a bare ``return``.

    Returns:
        The value kind and the proven dotted chain, each None where absent.
    """
    if value is None:
        return None, None
    if isinstance(value, ast.Constant):
        kind = (VALUE_KIND_NONE_LITERAL if value.value is None
                else VALUE_KIND_LITERAL)
        return kind, None
    if isinstance(value, ast.JoinedStr):
        return VALUE_KIND_F_STRING, None
    if isinstance(value, ast.Name):
        return VALUE_KIND_NAME_CHAIN, value.id
    if isinstance(value, ast.Attribute):
        chain = _dotted_name(value)
        if chain is None:
            return VALUE_KIND_ATTRIBUTE, None
        return VALUE_KIND_NAME_CHAIN, chain
    if isinstance(value, ast.Subscript):
        return VALUE_KIND_SUBSCRIPT, None
    if isinstance(value, ast.Call):
        return VALUE_KIND_CALL, None
    if isinstance(value, ast.Await):
        return VALUE_KIND_AWAIT, None
    if isinstance(value, (ast.Tuple, ast.List, ast.Dict, ast.Set)):
        return VALUE_KIND_COLLECTION_LITERAL, None
    if isinstance(value, (ast.ListComp, ast.DictComp, ast.SetComp,
                          ast.GeneratorExp)):
        return VALUE_KIND_COMPREHENSION, None
    if isinstance(value, ast.IfExp):
        return VALUE_KIND_CONDITIONAL, None
    if isinstance(value, (ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Compare)):
        return VALUE_KIND_OPERATION, None
    return VALUE_KIND_OTHER, None


def _is_generator(owner: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return whether a declaration's own body yields.

    The same ownership boundary: a ``yield`` inside a nested function makes
    *that* function a generator, never its enclosing declaration.

    Args:
        owner: The declaration to judge.

    Returns:
        True when the declaration's own body contains ``yield`` or
        ``yield from``.
    """
    return any(
        isinstance(node, (ast.Yield, ast.YieldFrom))
        for node in _own_nodes(owner)
    )




def _top_level_bodies(
    tree: ast.Module,
) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, str]]:
    """Return the top-level functions and the methods of top-level classes."""
    bodies: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, str]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bodies.append((node, node.name))
        elif isinstance(node, ast.ClassDef):
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    bodies.append((member, f"{node.name}.{member.name}"))
    return bodies




def _nested_declarations(tree: ast.Module) -> list[tuple[ast.stmt, str, str]]:
    """Return every def and class the top-level inventory does not already emit.

    Each is ``(node, qualified_name, symbol_kind)``, named after every function
    and class enclosing it. Definitions sharing a name in one scope keep that
    name and differ by position; none is left out.
    """
    declarations = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    # Module statements and the methods of module classes are emitted already.
    emitted = {id(node) for node in tree.body}
    emitted.update(
        id(member) for node in tree.body if isinstance(node, ast.ClassDef)
        for member in node.body if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
    )
    found: list[tuple[ast.stmt, str, str]] = []
    pending: list[tuple[ast.AST, str, bool]] = [(tree, "", False)]
    for node, prefix, in_class in pending:  # grows as the tree is walked
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, declarations):
                pending.append((child, prefix, in_class))
                continue
            name = f"{prefix}.{child.name}" if prefix else child.name
            is_class = isinstance(child, ast.ClassDef)
            if id(child) not in emitted:
                kind = (SYMBOL_KIND_CLASS if is_class
                        else SYMBOL_KIND_METHOD if in_class else SYMBOL_KIND_FUNCTION)
                found.append((child, name, kind))
            pending.append((child, name, is_class))
    return found


def _is_constant(node: ast.expr | None) -> bool:
    """Whether a value is written out in literals, evaluating nothing else."""
    if node is None or isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_constant(element) for element in node.elts)
    if isinstance(node, ast.Dict):
        return all(key is not None and _is_constant(key) for key in node.keys) and all(
            _is_constant(value) for value in node.values)
    if isinstance(node, ast.UnaryOp):
        return _is_constant(node.operand)
    if isinstance(node, ast.BinOp):
        return _is_constant(node.left) and _is_constant(node.right)
    return False


def _is_executable(node: ast.stmt) -> bool:
    """Whether a module statement is behaviour, not a declaration or constant."""
    if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef,
                         ast.ClassDef, ast.Pass)):
        return False
    if type(node).__name__ == "TypeAlias":
        return False
    if isinstance(node, ast.Expr):
        return not isinstance(node.value, ast.Constant)
    if isinstance(node, ast.Assign):
        return not (all(isinstance(target, (ast.Name, ast.Tuple)) for target in node.targets)
                    and _is_constant(node.value))
    if isinstance(node, ast.AnnAssign):
        return not (isinstance(node.target, ast.Name) and _is_constant(node.value))
    return True


def _module_behaviour(tree: ast.Module) -> ast.Module | None:
    """Return the file's module-level behaviour as one body, or None (#3308)."""
    body = [node for node in tree.body if _is_executable(node)]
    if not body:
        return None
    module = ast.Module(body=body, type_ignores=[])
    module.lineno, module.col_offset = 1, 0
    module.end_lineno = tree.body[-1].end_lineno
    module.end_col_offset = tree.body[-1].end_col_offset
    return module


def _recorded_bodies(tree: ast.Module) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, str]]:
    """Return the declarations whose insides are recorded, with their names."""
    return _top_level_bodies(tree) + [
        (node, qualified) for node, qualified, kind in _nested_declarations(tree)
        if kind != SYMBOL_KIND_CLASS
    ]


def _target_facts(target: ast.expr) -> tuple[str, str | None, str | None, str | None] | None:
    """Return what a write target proves, or None when it is not a target shape.

    Nothing here stores the expression. ``target_chain`` is the proven dotted
    chain and is None the moment the expression stops being one, which is what
    keeps ``factory().state`` out of the index as text.

    Args:
        target: The assignment target node.

    Returns:
        Kind, dotted chain, final attribute and literal key -- each None where
        the parser does not prove it.
    """
    if isinstance(target, ast.Name):
        return TARGET_KIND_NAME, target.id, None, None
    if isinstance(target, ast.Attribute):
        return (TARGET_KIND_ATTRIBUTE, _dotted_name(target), target.attr, None)
    if isinstance(target, ast.Subscript):
        key = (target.slice.value
               if isinstance(target.slice, ast.Constant)
               and isinstance(target.slice.value, str) else None)
        base = target.value
        return (
            TARGET_KIND_SUBSCRIPT,
            _dotted_name(base),
            base.attr if isinstance(base, ast.Attribute) else None,
            key,
        )
    return None


def _writes_of(
    recorded_path: str,
    node: ast.AST,
    owner: ast.FunctionDef | ast.AsyncFunctionDef,
    qualified_name: str,
) -> list[AssignmentRecord]:
    """Return the writes one statement performs.

    Args:
        recorded_path: Path to record.
        node: Any node inside a recorded declaration.
        owner: The declaration containing it.
        qualified_name: How that declaration is addressed.

    Returns:
        One record per written target.
    """
    if isinstance(node, ast.Assign):
        targets, augmented = node.targets, False
    elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
        targets, augmented = [node.target], isinstance(node, ast.AugAssign)
    else:
        return []

    records: list[AssignmentRecord] = []
    for target in targets:
        facts = _target_facts(target)
        if facts is None:
            continue
        kind, chain, attribute, key = facts
        records.append(AssignmentRecord(
            source_path=recorded_path,
            owner_qualified_name=qualified_name,
            owner_line=owner.lineno,
            owner_column=owner.col_offset,
            source_line=target.lineno,
            source_column=target.col_offset,
            target_kind=kind,
            target_chain=chain,
            attribute_name=attribute,
            key=key,
            is_augmented=augmented,
        ))
    return records


def _argument_facts(argument: ast.expr | None) -> tuple[bool, str | None, str | None]:
    """Return what a selecting argument proves.

    Three states the parser distinguishes and one nullable literal would not:
    a string literal, some other literal, and an expression. Absence is a
    fourth.

    Args:
        argument: The argument node, or None when none is written.

    Returns:
        Whether one is present, its kind, and the string literal where it is
        one.
    """
    if argument is None:
        return False, None, None
    if isinstance(argument, ast.Constant):
        if isinstance(argument.value, str):
            return True, ARGUMENT_KIND_STRING_LITERAL, argument.value
        return True, ARGUMENT_KIND_OTHER_LITERAL, None
    return True, ARGUMENT_KIND_EXPRESSION, None


def _access_of(
    recorded_path: str,
    node: ast.AST,
    owner: ast.FunctionDef | ast.AsyncFunctionDef,
    qualified_name: str,
) -> AccessRecord | None:
    """Return the access form one node is, or None.

    A subscript in load position, or a call to one of the indexed method names.
    The call record says a call was written with this argument -- never that it
    read anything.

    Args:
        recorded_path: Path to record.
        node: Any node inside a recorded declaration.
        owner: The declaration containing it.
        qualified_name: How that declaration is addressed.

    Returns:
        The access, or None when the node is neither form.
    """
    common = {
        "source_path": recorded_path,
        "owner_qualified_name": qualified_name,
        "owner_line": owner.lineno,
        "owner_column": owner.col_offset,
        "source_line": getattr(node, "lineno", 0),
        "source_column": getattr(node, "col_offset", 0),
    }
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
        present, kind, literal = _argument_facts(node.slice)
        base = node.value
        return AccessRecord(
            **common,
            access_kind=ACCESS_KIND_SUBSCRIPT,
            object_chain=_dotted_name(base),
            attribute_name=base.attr if isinstance(base, ast.Attribute) else None,
            # A subscript always writes a key expression; only its identity
            # can be unknown.
            argument_present=True,
            argument_kind=kind,
            literal_argument=literal,
        )
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in INDEXED_ACCESS_METHODS):
        present, kind, literal = _argument_facts(node.args[0] if node.args else None)
        receiver = node.func.value
        return AccessRecord(
            **common,
            access_kind=ACCESS_KIND_METHOD_CALL,
            object_chain=_dotted_name(receiver),
            attribute_name=(receiver.attr
                            if isinstance(receiver, ast.Attribute) else None),
            method_name=node.func.attr,
            argument_present=present,
            argument_kind=kind,
            literal_argument=literal,
        )
    return None


def _source_lines(path: Path) -> list[bytes]:
    """Return a file's lines as UTF-8 bytes, split where ``ast`` splits them.

    ``ast`` ends a line at CR LF, CR or LF and nowhere else; ``str.splitlines``
    would also split at form feeds and separators ast treats as ordinary
    characters, and shift every later line.

    Args:
        path: Python file to read.

    Returns:
        One bytes object per source line.
    """
    text = read_text_file(path).replace("\r\n", "\n").replace("\r", "\n")
    return [line.encode("utf-8") for line in text.split("\n")]


def _name_position(
    source_lines: list[bytes], line: int, column: int, name: str
) -> tuple[int | None, int | None]:
    """Return where a declared name is written, as Rey's canonical position.

    ``ast`` locates a ``def`` or ``class`` at its keyword and a bound variable
    at the name itself, and gives the name of neither a position of its own.
    The grammar fixes it: the name is the identifier after ``async``,
    ``def`` or ``class`` on the declaration's own line. It is accepted only
    where the bytes there spell the name and the identifier ends with it.

    Args:
        source_lines: The file's lines as UTF-8 bytes.
        line: The declaration's 1-indexed line, as ast reports it.
        column: Its UTF-8 byte column, as ast reports it.
        name: The declared name.

    Returns:
        Zero-based line and UTF-8 byte column where the name begins, or None
        for both where it is not exactly there -- a name continued onto the
        next line, for instance.
    """
    if not 1 <= line <= len(source_lines):
        return None, None
    text = source_lines[line - 1]
    at = column
    # At most two keywords (async def) precede the name.
    for _ in range(3):
        while text[at:at + 1] in (b" ", b"\t"):
            at += 1
        word = _identifier_at(text, at)
        if word == name.encode("utf-8"):
            return line - 1, at
        if word not in _DECLARATION_KEYWORDS:
            return None, None
        at += len(word)
    return None, None


#: The keywords that may stand between a declaration's start and its name.
_DECLARATION_KEYWORDS = (b"async", b"def", b"class")


def _identifier_at(text: bytes, at: int) -> bytes:
    """Return the whole identifier beginning at a byte offset, or empty.

    Args:
        text: One source line as UTF-8 bytes.
        at: Byte offset the identifier begins at.

    Returns:
        The identifier's bytes. Any non-ASCII byte belongs to one, since
        Python identifiers may be non-ASCII and UTF-8 never encodes an ASCII
        delimiter inside a multi-byte character.
    """
    end = at
    while end < len(text) and (text[end] >= 0x80 or chr(text[end]).isalnum() or text[end] == 0x5F):
        end += 1
    return text[at:end]


def _parse(path: Path) -> ast.Module:
    """Parse a Python file into a module tree.

    Args:
        path: File to read and parse.

    Returns:
        The parsed module.

    Raises:
        ValueError: If the file cannot be parsed, naming the offending file.
    """
    text = read_text_file(path)
    try:
        return ast.parse(text, filename=str(path))
    except SyntaxError as exc:
        raise DataStructureError(f"Could not parse Python file {path}: {exc}") from exc


def _dunder_all_node(tree: ast.Module) -> ast.Assign | None:
    """Return the module-level ``__all__`` assignment, if any.

    Args:
        tree: Parsed module.

    Returns:
        The assignment node, or None.
    """
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets
        ):
            return node
    return None


def _dunder_all_location(tree: ast.Module) -> tuple[int, int, tuple[int, int]]:
    """Return the position and extent of the ``__all__`` assignment.

    Args:
        tree: Parsed module.

    Returns:
        Line, column and end position, defaulting to the start of file when
        ``__all__`` is absent. Only names published without a declaration site
        use this, and the extent is the assignment's own: it is the syntax that
        establishes such a name, so it is the syntax the name spans.
    """
    node = _dunder_all_node(tree)
    if node is None:
        return 1, 0, (1, 0)
    return node.lineno, node.col_offset, _end_position(node)


def _collect_dunder_all(tree: ast.Module) -> frozenset[str]:
    """Return the names listed in a module-level ``__all__``.

    Args:
        tree: Parsed module.

    Returns:
        Exported names, empty when the module declares no ``__all__`` or
        declares one that is not a literal list or tuple of strings.
    """
    node = _dunder_all_node(tree)
    if node is None or not isinstance(node.value, (ast.List, ast.Tuple)):
        return frozenset()
    return frozenset(
        element.value
        for element in node.value.elts
        if isinstance(element, ast.Constant) and isinstance(element.value, str)
    )


def _collect_imports(tree: ast.Module) -> list[_Import]:
    """Return every binding introduced by module-level imports.

    Args:
        tree: Parsed module.

    Returns:
        The import bindings, in source order.
    """
    records: list[_Import] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            records.extend(_import_records(node))
    return records


def _import_records(node: ast.Import | ast.ImportFrom) -> list[_Import]:
    """Return one record per binding introduced by an import statement.

    Args:
        node: An ``import`` or ``from ... import`` statement.

    Returns:
        The bindings the statement introduces.
    """
    if isinstance(node, ast.Import):
        return [
            _Import(
                module=alias.name,
                name=None,
                alias=alias.asname,
                line=node.lineno,
                column=node.col_offset,
                end_line=_end_position(node)[0],
                end_column=_end_position(node)[1],
            )
            for alias in node.names
        ]
    # A relative import records its dots so 'from . import x' stays distinct
    # from an absolute import of the same trailing name.
    module = "." * node.level + (node.module or "")
    return [
        _Import(
            module=module,
            name=alias.name,
            alias=alias.asname,
            line=node.lineno,
            column=node.col_offset,
            end_line=_end_position(node)[0],
            end_column=_end_position(node)[1],
        )
        for alias in node.names
    ]


def _is_internal(target: str) -> bool:
    """Return True when a reference target is rooted at self or cls.

    Args:
        target: Dotted reference target.

    Returns:
        True when the reference stays inside the owning object.
    """
    return target.split(".", 1)[0] in _SELF_ROOTS


def _base_name(base: ast.expr) -> str:
    """Return the name a base-class expression declares, as written.

    A subscripted base is the class it subscripts: ``Generic[T]`` derives
    from ``Generic``, and recording the subscript would give a target that
    matches no declared class. The TypeScript extractor strips ``<T>`` for
    the same reason.

    Args:
        base: One entry from a ClassDef's bases.

    Returns:
        The base as written, without any type parameters.
    """
    if isinstance(base, ast.Subscript):
        base = base.value
    return _dotted_name(base) or ast.unparse(base)


def _classify_call(node: ast.Call) -> tuple[str, str]:
    """Return what a call targets and the edge kind it is recorded as.

    The single place that decides both, because two readers need the same
    answer: the edge branch writes the edge, and the call-argument extractor
    stamps each argument with the kind of the edge it belongs to. Deriving
    that kind twice is how the two would come to disagree.

    It answers for EVERY call. A self/cls call NAMING ONE SEGMENT is
    recorded as internal_call, which keeps it out of the dependency
    population without losing the fact that the call was written. A call
    THROUGH a field -- self._adapter.execute_sql() -- reaches another object
    and is an ordinary call, because it is an ordinary dependency.

    Args:
        node: The call node.

    Returns:
        The target as written, and one of the ``EDGE_KIND_*`` constants.
    """
    target = _dotted_name(node.func) or ast.unparse(node.func)
    kind = (
        EDGE_KIND_INTERNAL_CALL
        if is_internal_call_target(target, _SELF_ROOTS)
        else EDGE_KIND_CALL
    )
    return target, kind


def _dotted_name(node: ast.AST) -> str | None:
    """Return the dotted name for a pure Name/Attribute chain.

    Args:
        node: Expression node to describe.

    Returns:
        The dotted name, or None when the expression is not a plain chain (a
        subscript or call result, for example).
    """
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return ".".join(reversed(parts))
