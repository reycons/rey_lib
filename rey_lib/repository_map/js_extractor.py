"""Syntax-aware JavaScript, TypeScript and TSX symbol and reference extraction.

Contract: rey_repository_map_generator.sgc.yaml (INC-002B).

Facts are derived from a Tree-sitter parse tree, never from text matching. A
comment is a ``comment`` node and a string is a ``string`` node, so call-like
text inside either can never present itself as a ``call_expression`` — the same
structural guarantee the Python extractor gets from ``ast``.

Only direct children of ``program`` are treated as top-level declarations, so
nested and local declarations are excluded by construction rather than by a
filter that could be forgotten.

Targets stay unresolved here. Turning a written name into the file that
defines it is graph work in INC-004.
"""

from __future__ import annotations

from rey_lib.repository_map.records import MODULE_SYMBOL_NAME, SYMBOL_KIND_MODULE

from collections import Counter

from pathlib import Path
from typing import Any, Callable

import tree_sitter_javascript
import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

from rey_lib.files.file_utils import read_bytes_file
from rey_lib.repository_map.records import (
    EDGE_KIND_CALL,
    EDGE_KIND_GLOBAL_REFERENCE,
    EDGE_KIND_IMPORT,
    EDGE_KIND_IMPLEMENTS,
    EDGE_KIND_INHERITS,
    EDGE_KIND_INTERNAL_CALL,
    EDGE_KIND_PROPERTY_ACCESS,
    EDGE_KIND_RE_EXPORT,
    RECORD_TYPE_FILE,
    SYMBOL_KIND_CLASS,
    SYMBOL_KIND_ENUM,
    SYMBOL_KIND_FUNCTION,
    SYMBOL_KIND_GLOBAL_PUBLICATION,
    SYMBOL_KIND_INTERFACE,
    SYMBOL_KIND_METHOD,
    SYMBOL_KIND_RE_EXPORT,
    SYMBOL_KIND_TYPE_ALIAS,
    SYMBOL_KIND_VARIABLE,
    PARAMETER_KIND_POSITIONAL,
    PARAMETER_KIND_VAR_POSITIONAL,
    ACCESS_KIND_METHOD_CALL,
    ACCESS_KIND_SUBSCRIPT,
    ARGUMENT_FORM_POSITIONAL,
    ARGUMENT_FORM_VAR_POSITIONAL,
    is_internal_call_target,
    rendered_expression,
    storable_literal,
    ARGUMENT_KIND_EXPRESSION,
    ARGUMENT_KIND_OTHER_LITERAL,
    ARGUMENT_KIND_STRING_LITERAL,
    INDEXED_ACCESS_METHODS,
    TARGET_KIND_ATTRIBUTE,
    TARGET_KIND_NAME,
    TARGET_KIND_SUBSCRIPT,
    DECLARATION_FORM_FIELD_DEFINITION,
    VALUE_KIND_ATTRIBUTE,
    VALUE_KIND_AWAIT,
    VALUE_KIND_CALL,
    VALUE_KIND_CONSTRUCTION,
    VALUE_KIND_COLLECTION_LITERAL,
    VALUE_KIND_CONDITIONAL,
    VALUE_KIND_LITERAL,
    VALUE_KIND_NAME_CHAIN,
    VALUE_KIND_NONE_LITERAL,
    VALUE_KIND_OPERATION,
    VALUE_KIND_OTHER,
    VALUE_KIND_SUBSCRIPT,
    VALUE_KIND_F_STRING,
    AccessRecord,
    CallArgumentRecord,
    AssignmentRecord,
    ClassAttributeRecord,
    CommentRecord,
    ParameterRecord,
    RaiseSiteRecord,
    ReturnSiteRecord,
    ReferenceEdge,
    SymbolInventory,
    SymbolRecord,
)
from rey_lib.errors.error_utils import ConfigError

__all__ = [
    "extract_js_call_arguments",
    "extract_js_class_attributes",
    "extract_js_raise_sites",
    "extract_js_return_sites",
    "extract_js_parameters",
    "extract_js_writes_and_accesses",
    "extract_js_references",
    "extract_js_symbols",
    "JS_GLOBAL_ROOT",
    "js_dotted_name",
    "js_is_global_rooted",
    "js_text",
    "parse_js_root",
    "supported_js_languages",
    "walk_js_nodes",
]

# Language name to the grammar it is parsed with. TSX is a distinct grammar
# rather than TypeScript with a flag, so it is registered separately.
_GRAMMARS: dict[str, Callable[[], Any]] = {
    "JavaScript": tree_sitter_javascript.language,
    "TypeScript": tree_sitter_typescript.language_typescript,
    "TSX": tree_sitter_typescript.language_tsx,
}

# Parsers are built once per language: grammar construction is the expensive
# part, and a Parser holds no per-file state between parses.
_PARSERS: dict[str, Parser] = {}

# Chains rooted at these names stay inside the owning object and never cross a
# file boundary, so they are not recorded. The JavaScript counterpart of the
# Python extractor's self/cls rule.
_SELF_ROOTS = frozenset({"this", "super"})

# The global object whose publications and consumers are tracked. Public
# because every JavaScript fact producer must agree on what "global" means; a
# second definition elsewhere is how two producers come to disagree.
JS_GLOBAL_ROOT = "window"

# Node types that declare a top-level name, mapped to their symbol kind.
# Adding a declaration form is an entry here, not a new branch.
_DECLARATION_KINDS: dict[str, str] = {
    "function_declaration": SYMBOL_KIND_FUNCTION,
    "generator_function_declaration": SYMBOL_KIND_FUNCTION,
    "function_signature": SYMBOL_KIND_FUNCTION,
    "class_declaration": SYMBOL_KIND_CLASS,
    # An abstract class is still a class.
    "abstract_class_declaration": SYMBOL_KIND_CLASS,
    # TypeScript type-shaped declarations each carry their own kind rather
    # than being squeezed into class or variable.
    "interface_declaration": SYMBOL_KIND_INTERFACE,
    "enum_declaration": SYMBOL_KIND_ENUM,
    "type_alias_declaration": SYMBOL_KIND_TYPE_ALIAS,
}

# Heritage clause type to the relation it declares. Data, not a branch:
# extends and implements are different relations and carry different kinds.
_HERITAGE_KINDS: dict[str, str] = {
    "extends_clause": EDGE_KIND_INHERITS,
    "implements_clause": EDGE_KIND_IMPLEMENTS,
}

# The declaration forms that own methods.
_CLASS_DECLARATIONS = frozenset({"class_declaration", "abstract_class_declaration"})

# Class-body members that declare a method. An abstract signature declares one
# as surely as a body does; what a subclass must implement is addressable.
_METHOD_MEMBERS = frozenset({"method_definition", "abstract_method_signature"})

# Node types holding one or more variable_declarator children.
_VARIABLE_STATEMENTS = frozenset({"lexical_declaration", "variable_declaration"})

# Class-body members that bind a named attribute. An index_signature is not
# one: [key: string]: unknown declares no name, so there is nothing to record
# it under. Interface and type members are absent on purpose -- an interface
# property is not a class attribute, and this surface is class-scoped.
_FIELD_MEMBERS = frozenset({"public_field_definition"})

# Modifier keywords a field definition may carry, as the grammar spells them.
# All are unnamed children except accessibility_modifier, which is named and
# holds public/private/protected. Recorded as written: `declare` and `abstract`
# say a field allocates nothing, and that is the reader's inference to draw,
# not a column's claim.
_FIELD_MODIFIERS = frozenset({
    "static", "readonly", "abstract", "declare", "accessor",
    "accessibility_modifier",
})


def supported_js_languages() -> list[str]:
    """Return the language names this extractor handles, sorted."""
    return sorted(_GRAMMARS)


def extract_js_symbols(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> SymbolInventory:
    """Extract a JS, TS or TSX file's declarations.

    Top-level declarations, and one level further: the methods a top-level
    class declares. Nothing inside a function body is recorded, and neither is
    a class nested inside a class -- the same boundary the Python extractor
    keeps.

    Each declared name yields exactly one symbol record. A name published by an
    export is flagged ``exported`` rather than duplicated as a second record,
    matching the Python extractor.

    Args:
        path: Source file to read and parse.
        language: One of the names in ``supported_js_languages()``.
        source_path: Path to record. Defaults to ``path`` in POSIX form.

    Returns:
        The file's top-level symbol inventory.

    Raises:
        ValueError: If the language has no grammar registered.
    """
    root = _parse(path, language)
    recorded_path = source_path if source_path is not None else path.as_posix()
    exported_names = _exported_names(root)

    symbols: list[SymbolRecord] = []
    for statement, inline_exported in _top_level_statements(root):
        for name, node, declaration, kind in _declarations(statement):
            symbols.append(
                _symbol(
                    recorded_path,
                    node,
                    declaration,
                    name,
                    kind,
                    exported=inline_exported or name in exported_names,
                )
            )

    for statement, inline_exported in _top_level_statements(root):
        owner_node = statement.child_by_field_name("name")
        if statement.type not in _CLASS_DECLARATIONS or owner_node is None:
            continue
        owner = _text(owner_node)
        owner_exported = inline_exported or owner in exported_names
        for name, node, declaration, public in _methods(statement):
            symbols.append(
                _symbol(
                    recorded_path,
                    node,
                    declaration,
                    name,
                    SYMBOL_KIND_METHOD,
                    # Published only when the owner is and the member is part
                    # of its public surface: a private helper on an exported
                    # class is not itself exported.
                    exported=owner_exported and public,
                    owner=owner,
                )
            )

    for name, node, declaration in _re_export_names(root):
        symbols.append(
            _symbol(
                recorded_path,
                node,
                declaration,
                name,
                SYMBOL_KIND_RE_EXPORT,
                exported=True,
            )
        )

    # A window publication is a global publication, not an ES export, so
    # 'exported' stays false unless the same name is also exported.
    for name, node, declaration in _global_publications(root):
        symbols.append(
            _symbol(
                recorded_path,
                node,
                declaration,
                name,
                SYMBOL_KIND_GLOBAL_PUBLICATION,
                exported=name in exported_names,
            )
        )

    for name, node, declaration, kind, qualified in _js_nested_declarations(root):
        symbols.append(_symbol(
            recorded_path, node, declaration, name, kind,
            exported=False, owner=qualified.rpartition(".")[0],
        ))

    if _js_module_statements(root):
        symbols.append(SymbolRecord(
            source_path=recorded_path, source_line=1, source_column=0,
            name=MODULE_SYMBOL_NAME, symbol_kind=SYMBOL_KIND_MODULE, exported=False,
            end_line=root.end_point[0] + 1, end_column=root.end_point[1]))
    symbols.sort(key=lambda symbol: (symbol.source_line, symbol.source_column, symbol.name))
    return SymbolInventory(path=recorded_path, language=language, symbols=tuple(symbols))


def extract_js_references(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[ReferenceEdge]:
    """Extract executable references from a JS, TS or TSX file.

    A member call is one call edge, not a call plus a property access. A
    reference rooted at the global object is one global_reference, so window
    usage stays identifiable as a single class of fact rather than being split
    across kinds.

    Args:
        path: Source file to read and parse.
        language: One of the names in ``supported_js_languages()``.
        source_path: Path to record on each edge. Defaults to POSIX ``path``.

    Returns:
        Edges sorted by line, column, kind and target.

    Raises:
        ValueError: If the language has no grammar registered.
    """
    root = _parse(path, language)
    recorded_path = source_path if source_path is not None else path.as_posix()
    from_id = f"{RECORD_TYPE_FILE}:{recorded_path}"

    nodes = list(_walk(root))
    # Node identity is node.id, never id(node): py-tree-sitter hands back a
    # fresh wrapper object on every access, so Python identity is meaningless
    # here and silently matches nothing.
    #
    # The callee expression of a call is reported once, as the call.
    callee_ids = {
        callee.id
        for node in nodes
        if node.type in {"call_expression", "new_expression"}
        and (callee := _callee(node)) is not None
    }
    # The left-hand side of a window publication is a declaration, not a use.
    # The locating node is what must be excluded here -- the assignment beside
    # it is the declaration's extent, and excluding that would swallow the
    # references written on its right.
    publication_ids = {node.id for _, node, _declaration in _global_publications(root)}

    edges: list[ReferenceEdge] = []
    for node in nodes:
        if node.type in {"import_statement", "export_statement"}:
            edges.extend(_module_edges(recorded_path, from_id, node))
        elif node.type in {"call_expression", "new_expression"}:
            classified = _classify_call(node)
            if classified is None:
                continue
            target, kind = classified
            # The call ends where its callee's name ends -- not after its
            # arguments.
            callee = _callee(node)
            edges.append(
                _edge(recorded_path, node, from_id, target, kind, node.type, end=callee)
            )
        elif node.type in _CLASS_DECLARATIONS:
            edges.extend(_heritage_edges(recorded_path, from_id, node))
        elif node.type == "member_expression" and node.id not in callee_ids:
            if node.id in publication_ids:
                continue
            target = _dotted_name(node)
            if target is None or _is_internal(target):
                continue
            # Only the outermost chain is reported; a.b.c is one fact, not
            # also its a.b prefix.
            if node.parent is not None and node.parent.type == "member_expression":
                continue
            kind = (
                EDGE_KIND_GLOBAL_REFERENCE
                if js_is_global_rooted(target)
                else EDGE_KIND_PROPERTY_ACCESS
            )
            edges.append(_edge(recorded_path, node, from_id, target, kind, node.type))

    edges.sort(
        key=lambda edge: (edge.source_line, edge.source_column, edge.edge_kind, edge.to)
    )
    return edges


def parse_js_root(path: Path, language: str) -> Node:
    """Parse a JS, TS or TSX file and return its root node.

    Shared with the registration, entry-point and globals scanners so every
    detector reads the same tree from the same grammars.

    Args:
        path: File to read and parse.
        language: One of the names in ``supported_js_languages()``.

    Returns:
        The parse tree's root node.

    Raises:
        ValueError: If the language has no grammar registered.
    """
    return _parse(path, language)


def walk_js_nodes(root: Node) -> list[Node]:
    """Return every named node in a tree, in source order.

    Args:
        root: Root node to walk.

    Returns:
        The named nodes.
    """
    return _walk(root)


def js_dotted_name(node: Node) -> str | None:
    """Return the dotted name for a pure identifier/member chain.

    Args:
        node: Expression node to describe.

    Returns:
        The dotted name, or None when the expression is not a plain chain.
    """
    return _dotted_name(node)


def js_text(node: Node) -> str:
    """Return a node's source text.

    Args:
        node: Node to read.

    Returns:
        The decoded source text.
    """
    return _text(node)


def _parse(path: Path, language: str) -> Node:
    """Parse a source file and return its root node.

    Args:
        path: File to read and parse.
        language: Language name selecting the grammar.

    Returns:
        The parse tree's root node.

    Raises:
        ValueError: If the language has no grammar registered.
    """
    parser = _PARSERS.get(language)
    if parser is None:
        grammar = _GRAMMARS.get(language)
        if grammar is None:
            raise ConfigError(
                f"No Tree-sitter grammar registered for language '{language}'. "
                f"Registered languages: {', '.join(supported_js_languages())}."
            )
        parser = Parser(Language(grammar()))
        _PARSERS[language] = parser
    return parser.parse(read_bytes_file(path)).root_node


def _walk(root: Node) -> list[Node]:
    """Return every named node in the tree, in source order.

    Args:
        root: Root node to walk.

    Returns:
        The named nodes. Anonymous tokens are skipped: they carry punctuation,
        never a reference.
    """
    nodes: list[Node] = []
    stack = [root]
    while stack:
        node = stack.pop()
        nodes.append(node)
        stack.extend(reversed(node.named_children))
    return nodes


def _text(node: Node) -> str:
    """Return a node's source text.

    Args:
        node: Node to read.

    Returns:
        The decoded source text, empty when the node has none.
    """
    return node.text.decode("utf-8", errors="replace") if node.text is not None else ""


def extract_js_parameters(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[ParameterRecord]:
    """Extract every parameter declared by a top-level function or method.

    The same boundary the symbol inventory keeps.

    Two independent facts, which this grammar makes easy to confuse. A default
    is written ``b = 2`` and tree-sitter still reports the node as a
    ``required_parameter``, so a default is detected by the presence of a value
    child, never by the node type. Optionality is written ``b?: T`` and appears
    as an ``optional_parameter``. Neither implies the other.

    Args:
        path: Source file to read and parse.
        language: One of the names in ``supported_js_languages()``.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The parameters, in declaration order within each declaration.
    """
    root = _parse(path, language)
    recorded_path = source_path if source_path is not None else path.as_posix()

    parameters: list[ParameterRecord] = []
    for statement, _exported in _top_level_statements(root):
        name_node = statement.child_by_field_name("name")
        if name_node is None:
            continue
        if statement.type in _CLASS_DECLARATIONS:
            body = statement.child_by_field_name("body")
            for member in (body.named_children if body is not None else ()):
                if member.type not in _METHOD_MEMBERS:
                    continue
                member_name = member.child_by_field_name("name")
                if member_name is None:
                    continue
                parameters.extend(_js_parameters_of(
                    recorded_path, member, member_name,
                    f"{_text(name_node)}.{_text(member_name)}",
                ))
            continue
        parameters.extend(_js_parameters_of(
            recorded_path, statement, name_node, _text(name_node)
        ))
    for _name, node, declaration, kind, qualified in _js_nested_declarations(root):
        if kind != SYMBOL_KIND_CLASS:
            parameters.extend(_js_parameters_of(recorded_path, declaration, node, qualified))
    return parameters


def extract_js_class_attributes(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[ClassAttributeRecord]:
    """Extract every named attribute bound in a top-level class body.

    Class-scoped on purpose. An interface's ``property_signature`` is adjacent
    syntax the grammar exposes cheaply, and an interface property is not a
    class attribute; it gets its own fact when it has its own reason to exist.
    An ``index_signature`` declares no name and is not recordable at all.

    Modifiers are kept as written rather than normalized into booleans. A
    ``declare`` or ``abstract`` field allocates nothing, but the parser proves
    only the keyword -- so the keyword is what is stored, and what it implies
    is the reader's to decide.

    Args:
        path: Source file to read and parse.
        language: One of the names in ``supported_js_languages()``.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The attributes, in declaration order within each class body.
    """
    root = _parse(path, language)
    recorded_path = source_path if source_path is not None else path.as_posix()

    attributes: list[ClassAttributeRecord] = []
    for statement, _exported in _top_level_statements(root):
        if statement.type not in _CLASS_DECLARATIONS:
            continue
        name_node = statement.child_by_field_name("name")
        body = statement.child_by_field_name("body")
        if name_node is None or body is None:
            continue
        owner_line, owner_column = _js_owner_position(statement)
        for member in body.named_children:
            if member.type not in _FIELD_MEMBERS:
                continue
            attribute = _js_class_attribute(
                recorded_path, member, _text(name_node),
                owner_line, owner_column, len(attributes),
            )
            if attribute is not None:
                attributes.append(attribute)
    for _name, _node, declaration, kind, qualified in _js_nested_declarations(root):
        body = declaration.child_by_field_name("body")
        if kind != SYMBOL_KIND_CLASS or body is None:
            continue
        owner_line, owner_column = _js_owner_position(declaration)
        for member in body.named_children:
            if member.type not in _FIELD_MEMBERS:
                continue
            attribute = _js_class_attribute(
                recorded_path, member, qualified, owner_line, owner_column, len(attributes),
            )
            if attribute is not None:
                attributes.append(attribute)
    return attributes


def _js_class_attribute(
    recorded_path: str,
    member: Node,
    owner: str,
    owner_line: int,
    owner_column: int,
    ordinal: int,
) -> ClassAttributeRecord | None:
    """Return one field definition as a record, or None when it has no name.

    Args:
        recorded_path: Path to record.
        member: The ``public_field_definition`` node.
        owner: The owning class's name.
        owner_line: The owning class's recorded line, and
        owner_column: its recorded column.
        ordinal: Position among the recorded attributes of this body.

    Returns:
        The record, or None.
    """
    name_node = member.child_by_field_name("name")
    if name_node is None:
        return None

    # A private name arrives as private_property_identifier with the '#' inside
    # the token, so storing the name verbatim is all ECMAScript-private needs.
    # TypeScript's `private` is a different thing and travels as a modifier.
    modifiers = tuple(
        _text(child) for child in member.children
        if child.type in _FIELD_MODIFIERS
    )
    annotation_node = next(
        (child for child in member.children if child.type == "type_annotation"),
        None,
    )
    annotation = (
        _text(annotation_node).lstrip(":").strip()
        if annotation_node is not None else None
    )
    return ClassAttributeRecord(
        source_path=recorded_path,
        owner_qualified_name=owner,
        owner_line=owner_line,
        owner_column=owner_column,
        name=_text(name_node),
        ordinal=ordinal,
        declaration_form=DECLARATION_FORM_FIELD_DEFINITION,
        is_annotated=annotation_node is not None,
        # A default is written `b = 2` and the node stays a field definition,
        # so presence of a value child is the fact -- never the node type.
        has_default=member.child_by_field_name("value") is not None,
        is_optional=any(child.type == "?" for child in member.children),
        annotation=annotation,
        modifiers=modifiers,
        default_expression=(
            _text(member.child_by_field_name("value"))
            if member.child_by_field_name("value") is not None else None
        ),
    )


def _js_parameters_of(
    recorded_path: str,
    declaration: Node,
    locating: Node,
    qualified_name: str,
) -> list[ParameterRecord]:
    """Return one declaration's parameters, in written order.

    Args:
        recorded_path: Path to record.
        declaration: The function, method or signature node.
        locating: The node the owning symbol is located at, so the owner
            reference matches the symbol record exactly.
        qualified_name: How the owning declaration is addressed.

    Returns:
        The parameter records.
    """
    formal = declaration.child_by_field_name("parameters")
    # 'x => x' carries its one parameter in a field of its own.
    bare = declaration.child_by_field_name("parameter")
    if formal is None and bare is None:
        return []
    line, column = locating.start_point

    records: list[ParameterRecord] = []
    for ordinal, node in enumerate(
        [bare] if formal is None
        else [child for child in formal.named_children if child.type != "comment"]
    ):
        name_node = node.child_by_field_name("pattern") or _js_first_identifier(node)
        if name_node is None:
            continue
        rest = node.type == "rest_pattern" or name_node.type == "rest_pattern"
        annotation = node.child_by_field_name("type")
        records.append(ParameterRecord(
            source_path=recorded_path,
            owner_qualified_name=qualified_name,
            owner_line=line + 1,
            owner_column=column,
            name=_text(_js_first_identifier(name_node) or name_node),
            ordinal=ordinal,
            parameter_kind=(PARAMETER_KIND_VAR_POSITIONAL if rest
                            else PARAMETER_KIND_POSITIONAL),
            # A value child, not the node type: 'b = 2' is a required_parameter
            # that carries one.
            has_default=node.child_by_field_name("value") is not None,
            default_expression=(
                _text(node.child_by_field_name("value"))
                if node.child_by_field_name("value") is not None else None
            ),
            # The syntactic '?', written or not. Not an inference about what a
            # caller may omit.
            is_optional=node.type == "optional_parameter",
            annotation=(_text(annotation).lstrip(": ").strip()
                        if annotation is not None else None),
        ))
    return records


def _js_return_annotation(declaration: Node) -> str | None:
    """Return a declaration's written return type, or None.

    Args:
        declaration: The node the symbol spans.

    Returns:
        The annotation without its leading colon, or None where none is
        written.
    """
    annotation = declaration.child_by_field_name("return_type")
    if annotation is None:
        return None
    return _text(annotation).lstrip(": ").strip() or None


def _js_first_identifier(node: Node) -> Node | None:
    """Return the first identifier at or beneath a node, or None."""
    if node.type in {"identifier", "shorthand_property_identifier_pattern"}:
        return node
    for child in node.named_children:
        found = _js_first_identifier(child)
        if found is not None:
            return found
    return None


def extract_js_writes_and_accesses(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> tuple[list[AssignmentRecord], list[AccessRecord]]:
    """Extract the writes and indexed access forms inside recorded declarations.

    The same boundary and the same vocabulary the Python extractor uses. A
    ``variable_declarator`` with a value is a write; a declaration without one
    binds nothing and is not.

    A subscript in a write position is reached through its assignment and is
    not also recorded as an access -- the split between the two records is by
    direction, and recording it twice would be two facts for one syntax.

    Args:
        path: Source file to read and parse.
        language: One of the names in ``supported_js_languages()``.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The writes and the accesses, in source order.
    """
    root = _parse(path, language)
    recorded_path = source_path if source_path is not None else path.as_posix()

    writes: list[AssignmentRecord] = []
    accesses: list[AccessRecord] = []
    for owner, qualified_name in _js_statement_owners(root):
        own = _own_nodes(owner)
        written_subscripts: set[int] = set()
        for node in own:
            record = _js_write_of(recorded_path, node, owner, qualified_name)
            if record is not None:
                writes.append(record)
                target = (node.child_by_field_name("left")
                          or node.child_by_field_name("name"))
                if target is not None and target.type == "subscript_expression":
                    written_subscripts.add(target.id)
        for node in own:
            if node.id in written_subscripts:
                continue
            access = _js_access_of(recorded_path, node, owner, qualified_name)
            if access is not None:
                accesses.append(access)
    return writes, accesses


#: Declarations that own their own insides. A node inside one of these belongs
#: to it, not to whatever encloses it, so a traversal looking for one
#: declaration's facts stops here. The Python extractor keeps the same rule.
_NESTED_DECLARATIONS = frozenset({
    "function_declaration", "function_expression", "arrow_function",
    "generator_function_declaration", "generator_function", "method_definition",
})


_OWNED_CLASS_TYPES = ("class_declaration", "abstract_class_declaration")


def _class_nodes(node: Node, owns_body: bool) -> list[Node]:
    """What a class declaration gives to its own walk, or to the enclosing one.

    The class owns its static blocks and field initializers. The enclosing
    declaration evaluates the heritage, the decorators and computed member names.
    """
    body = node.child_by_field_name("body")
    if owns_body:
        held = [
            c if c.type == "class_static_block" else c.child_by_field_name("value")
            for c in body.named_children
            if c.type in ("class_static_block", "public_field_definition", "field_definition")
        ]
        return [c for c in held if c is not None]
    names = [
        member.child_by_field_name("name") or member.child_by_field_name("property")
        for member in body.named_children
    ]
    return [c for c in node.named_children if c != body] + [
        name for name in names
        if name is not None and name.type == "computed_property_name"
    ]


def _js_statement_owners(root: Node) -> list[tuple[Node, str]]:
    """The recorded callables, and each class nested in one, with their names."""
    owners: list[tuple[Node, str]] = []
    pending = list(_js_recorded_bodies(root))
    # A nested class's name is the one its symbol carries, anonymous scopes included.
    classes = {
        declaration.id: qualified
        for _name, _node, declaration, kind, qualified in _js_nested_declarations(root)
        if kind == SYMBOL_KIND_CLASS
    }
    while pending:
        owner, qualified_name = pending.pop(0)
        owners.append((owner, qualified_name))
        pending.extend(
            (node, classes[node.id])
            for node in _own_nodes(owner)
            if node.id in classes and node != owner
        )
    return owners


def _own_nodes(owner: Node) -> list[Node]:
    """Return the nodes belonging to one declaration, stopping at nested ones.

    ``_walk`` descends into nested functions and arrows, which makes a
    closure's statements look like the enclosing declaration's::

        function outer() {
            const inner = () => { d["x"] = 1; };   // _walk(outer) yields this
        }

    Owner means *the indexed declaration containing this occurrence*, and that
    is false positional ownership. A closure is not an addressable symbol, so
    its facts are left out rather than filed under a declaration that does not
    contain them.

    The nested declaration node itself is returned; only its insides are
    pruned. Source order, like ``_walk``, so record order is unchanged for
    everything already correctly owned.

    Args:
        owner: The declaration whose own nodes are wanted.

    Returns:
        The owner and every named descendant not inside a nested declaration.
    """
    nodes: list[Node] = []
    stack = [owner]
    while stack:
        node = stack.pop()
        nodes.append(node)
        if node is not owner and node.type in _NESTED_DECLARATIONS:
            continue
        if node.type in _OWNED_CLASS_TYPES or (
            node.type == "class" and _js_binding(node) is not None
        ):
            stack.extend(reversed(_class_nodes(node, node is owner)))
            continue
        stack.extend(reversed(node.named_children))
    return nodes


def extract_js_call_arguments(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[CallArgumentRecord]:
    """Extract every argument written at every recorded call in one file.

    Emitted from the same classification that writes the call's edge, so an
    argument's ``callee`` and ``edge_kind`` are the edge's own by
    construction, and a call recorded as no edge produces no arguments.

    JavaScript has no keyword-argument grammar -- named arguments are written
    as an object literal, which is one positional argument and is recorded as
    one. So only ``positional`` and ``var_positional`` occur here; their
    absence for the other two forms is the grammar, not a gap.

    Args:
        path: Source file to read and parse.
        language: One of the names in ``supported_js_languages()``.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The arguments, ordered within each call.

    Raises:
        ValueError: If the language has no grammar registered.
    """
    root = _parse(path, language)
    recorded_path = source_path if source_path is not None else path.as_posix()

    arguments: list[CallArgumentRecord] = []
    for node in _walk(root):
        if node.type not in {"call_expression", "new_expression"}:
            continue
        classified = _classify_call(node)
        if classified is None:
            continue
        target, edge_kind = classified
        container = node.child_by_field_name("arguments")
        if container is None:
            continue
        line, column = node.start_point
        ordinal = 0
        for written in container.named_children:
            if written.type == "comment":
                continue
            spread = written.type == "spread_element"
            # The value beneath the spread, so the expression reads the same
            # as it would written without one -- the form carries the dots.
            value = written.named_children[0] if spread and written.named_children \
                else written
            kind, literal, expression = _js_call_argument_facts(value)
            arguments.append(
                CallArgumentRecord(
                    source_path=recorded_path,
                    source_line=line + 1,
                    source_column=column,
                    callee=target,
                    edge_kind=edge_kind,
                    ordinal=ordinal,
                    argument_form=(
                        ARGUMENT_FORM_VAR_POSITIONAL if spread
                        else ARGUMENT_FORM_POSITIONAL
                    ),
                    keyword=None,
                    argument_kind=kind,
                    literal_argument=literal,
                    expression=expression,
                )
            )
            ordinal += 1
    return arguments


def extract_js_return_sites(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[ReturnSiteRecord]:
    """Extract every return written inside a recorded declaration.

    The ownership boundary again: a return inside a nested function or arrow
    belongs to that one. A concise-body arrow (``() => x``) is not reached,
    because an arrow bound to a const is not a declaration this inventory
    records -- the same gap that leaves it without parameters.

    Args:
        path: Source file to read and parse.
        language: One of the names in ``supported_js_languages()``.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The return sites, in source order within each declaration.
    """
    root = _parse(path, language)
    recorded_path = source_path if source_path is not None else path.as_posix()

    sites: list[ReturnSiteRecord] = []
    for owner, qualified_name in _js_statement_owners(root):
        owner_line, owner_column = _js_owner_position(owner)
        own = [node for node in _own_nodes(owner)
               if node.type == "return_statement"]
        own.sort(key=lambda node: node.start_point)
        for ordinal, node in enumerate(own):
            value = node.named_children[0] if node.named_children else None
            kind, chain = _js_returned_facts(value)
            line, column = node.start_point
            sites.append(
                ReturnSiteRecord(
                    source_path=recorded_path,
                    owner_qualified_name=qualified_name,
                    owner_line=owner_line,
                    owner_column=owner_column,
                    source_line=line + 1,
                    source_column=column,
                    ordinal=ordinal,
                    has_value=value is not None,
                    value_kind=kind,
                    value_chain=chain,
                )
            )
    return sites


#: Returned expression node types whose shape the vocabulary names directly.
_RETURNED_KINDS = {
    "null": VALUE_KIND_NONE_LITERAL,
    "string": VALUE_KIND_LITERAL,
    "number": VALUE_KIND_LITERAL,
    "true": VALUE_KIND_LITERAL,
    "false": VALUE_KIND_LITERAL,
    "regex": VALUE_KIND_LITERAL,
    "template_string": VALUE_KIND_F_STRING,
    "call_expression": VALUE_KIND_CALL,
    "await_expression": VALUE_KIND_AWAIT,
    "subscript_expression": VALUE_KIND_SUBSCRIPT,
    "new_expression": VALUE_KIND_CONSTRUCTION,
    "array": VALUE_KIND_COLLECTION_LITERAL,
    "object": VALUE_KIND_COLLECTION_LITERAL,
    "ternary_expression": VALUE_KIND_CONDITIONAL,
    "binary_expression": VALUE_KIND_OPERATION,
    "unary_expression": VALUE_KIND_OPERATION,
}


def extract_js_raise_sites(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[RaiseSiteRecord]:
    """Extract every throw written inside a recorded declaration.

    ``is_bare`` is always False here: TypeScript has no bare ``throw``, and the
    column exists because Python does rather than being invented for symmetry.
    ``has_cause`` is likewise always False -- a cause passed to an Error
    constructor is an argument, not the syntax the column names.

    Args:
        path: Source file to read and parse.
        language: One of the names in ``supported_js_languages()``.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The throw sites, in source order within each declaration.
    """
    root = _parse(path, language)
    recorded_path = source_path if source_path is not None else path.as_posix()

    sites: list[RaiseSiteRecord] = []
    for owner, qualified_name in _js_statement_owners(root):
        owner_line, owner_column = _js_owner_position(owner)
        own = [node for node in _own_nodes(owner)
               if node.type == "throw_statement"]
        own.sort(key=lambda node: node.start_point)
        for ordinal, node in enumerate(own):
            value = node.named_children[0] if node.named_children else None
            kind, chain = _js_returned_facts(value)
            line, column = node.start_point
            sites.append(
                RaiseSiteRecord(
                    source_path=recorded_path,
                    owner_qualified_name=qualified_name,
                    owner_line=owner_line,
                    owner_column=owner_column,
                    source_line=line + 1,
                    source_column=column,
                    ordinal=ordinal,
                    is_bare=False,
                    value_kind=kind,
                    value_chain=chain,
                    callee_chain=_js_called_name(value),
                    has_cause=False,
                )
            )
    return sites


def _js_called_name(value: Node | None) -> str | None:
    """Return the proven dotted name a call or ``new`` invokes, or None.

    ``throw new Error("x")`` proves ``Error``; ``throw factory().Error(..)``
    proves nothing, and absence is recorded rather than source text.

    Args:
        value: The thrown expression, or None.

    Returns:
        The callee or constructor's dotted name, or None.
    """
    if value is None or value.type not in ("call_expression", "new_expression"):
        return None
    callee = value.child_by_field_name("constructor" if value.type == "new_expression"
                                       else "function")
    if callee is None:
        return None
    if callee.type == "identifier":
        return _text(callee)
    return js_dotted_name(callee)


def _js_returned_facts(value: Node | None) -> tuple[str | None, str | None]:
    """Return the shape of a returned expression, and its chain where proved.

    ``undefined`` has its own node type here -- it is neither an identifier nor
    ``null`` -- so it falls to ``other`` rather than being folded into
    ``none_literal``, which would erase a distinction TypeScript makes.

    Args:
        value: The returned expression, or None for a bare ``return``.

    Returns:
        The value kind and the proven dotted chain, each None where absent.
    """
    if value is None:
        return None, None
    if value.type == "identifier":
        return VALUE_KIND_NAME_CHAIN, _text(value)
    if value.type == "member_expression":
        chain = js_dotted_name(value)
        if chain is None:
            return VALUE_KIND_ATTRIBUTE, None
        return VALUE_KIND_NAME_CHAIN, chain
    return _RETURNED_KINDS.get(value.type, VALUE_KIND_OTHER), None


def _js_top_level_bodies(root: Node) -> list[tuple[Node, str]]:
    """Return the declarations whose insides are recorded, with their names."""
    bodies: list[tuple[Node, str]] = []
    for statement, _exported in _top_level_statements(root):
        name_node = statement.child_by_field_name("name")
        if name_node is None:
            continue
        if statement.type in _CLASS_DECLARATIONS:
            body = statement.child_by_field_name("body")
            for member in (body.named_children if body is not None else ()):
                member_name = member.child_by_field_name("name")
                if member.type in _METHOD_MEMBERS and member_name is not None:
                    bodies.append(
                        (member, f"{_text(name_node)}.{_text(member_name)}")
                    )
            continue
        bodies.append((statement, _text(name_node)))
    return bodies




#: Functions that carry their own name, when they carry one.
_NAMED_FUNCTIONS = frozenset({"function_declaration", "generator_function_declaration"})

#: Expressions that take the name of what they are bound to.
_BOUND_EXPRESSIONS = frozenset(
    {"arrow_function", "function_expression", "generator_function", "class"}
)

#: Callables and classes: each opens a lexical scope. Methods are added where used.
_SCOPE_NODES = _BOUND_EXPRESSIONS | _NAMED_FUNCTIONS | frozenset(
    {"class_declaration", "abstract_class_declaration"}
)

#: Syntax that may stand between an expression and what binds it.
_BINDING_WRAPPERS = frozenset({
    "parenthesized_expression", "as_expression", "satisfies_expression",
    "non_null_expression", "type_assertion",
})

#: A class field names its value and is published as an attribute, not a symbol.
_FIELD_BINDERS = frozenset({"public_field_definition", "field_definition"})

#: Each binding form: its name field, its value field and the static name kinds.
_BINDER_FIELDS = {
    "variable_declarator": ("name", "value", frozenset({"identifier"})),
    "assignment_expression": ("left", "right", frozenset({"identifier"})),
    "pair": ("key", "value", frozenset({"property_identifier", "string", "number"})),
    "public_field_definition": (
        "name", "value",
        frozenset({"property_identifier", "private_property_identifier", "string"}),
    ),
    "field_definition": (
        "name", "value",
        frozenset({"property_identifier", "private_property_identifier", "string"}),
    ),
}


def _js_nested_declarations(root: Node) -> list[tuple[str, Node, Node, str, str]]:
    """Return every definition the top-level inventory does not already emit.

    Each is ``(name, name_node, declaration, symbol_kind, qualified_name)``. The
    qualified name is the complete lexical ancestry in dot notation: every
    enclosing function, method and class, and at module level the variable
    holding an object or a call. A callable or class with no name contributes
    ``<anonymous_N>``, where N counts from 1, in source order, the anonymous ones
    whose nearest enclosing callable or class is the same. Definitions sharing a
    name in one scope keep that name and differ by position; none is left out.
    """
    emitted: set[int] = set()
    for statement, _exported in _top_level_statements(root):
        emitted.add(statement.id)
        if statement.type in _CLASS_DECLARATIONS:
            body = statement.child_by_field_name("body")
            emitted.update(
                member.id for member in (body.named_children if body is not None else ())
                if member.type in _METHOD_MEMBERS
            )
        elif statement.type in _VARIABLE_STATEMENTS:
            emitted.update(
                one.id for one in statement.named_children if one.type == "variable_declarator"
            )
    found: list[tuple[str, Node, Node, str, str]] = []
    anonymous: Counter[int] = Counter()
    # Each entry: the node, its ancestry, the nearest enclosing callable or class,
    # and whether any callable encloses it.
    pending: list[tuple[Node, str, int, bool]] = [(root, "", root.id, False)]
    while pending:
        node, prefix, scope, inside = pending.pop()
        binding = _js_binding(node)
        name, name_node, binder, kind = None, None, None, SYMBOL_KIND_FUNCTION
        opens = node.type in _SCOPE_NODES
        if node.type in _CLASS_DECLARATIONS or node.type in _NAMED_FUNCTIONS:
            name_node = node.child_by_field_name("name")
            name = _text(name_node) if name_node is not None else None
            if node.type in _CLASS_DECLARATIONS:
                kind = SYMBOL_KIND_CLASS
        elif node.type in _METHOD_MEMBERS and node.parent.type in ("class_body", "object"):
            opens = True
            name_node = node.child_by_field_name("name")
            if (name_node is not None and name_node.type != "computed_property_name"
                    and ("." not in _text(name_node) or node.id in emitted)):
                name, kind = _text(name_node), SYMBOL_KIND_METHOD
        elif binding is not None:
            name, name_node, binder = binding
            if node.type == "class":
                kind = SYMBOL_KIND_CLASS
        segment = name
        if segment is None and opens:
            anonymous[scope] += 1
            segment = f"<anonymous_{anonymous[scope]}>"
        qualified = f"{prefix}.{segment}" if prefix and segment else segment or prefix
        # A bound expression, and a member of an object literal or of a bound
        # class expression, is a definition only inside a callable. A class
        # field is published as a class attribute, not as a symbol.
        if binder is not None:
            eligible = inside and binder.type not in _FIELD_BINDERS
        elif node.type == "method_definition" and node.parent.type == "object":
            eligible = inside
        elif node.type in _METHOD_MEMBERS and node.parent.parent.type == "class":
            eligible = inside or _js_binding(node.parent.parent) is None
        else:
            eligible = True
        if name is not None and eligible and node.id not in emitted:
            found.append((name, name_node, node, kind, qualified))
        if node.type == "variable_declarator" and not prefix and scope == root.id:
            held = node.child_by_field_name("name")
            value = node.child_by_field_name("value")
            while value is not None and value.type in _BINDING_WRAPPERS:
                value = value.named_children[0] if value.named_children else None
            if held is not None and held.type == "identifier" and (
                value is None or value.type not in _SCOPE_NODES
            ):
                qualified = _text(held)
        inner = node.id if opens else scope
        callable_ = inside or (opens and node.type not in _CLASS_DECLARATIONS
                               and node.type != "class")
        pending.extend(
            (child, qualified, inner, callable_) for child in reversed(node.named_children)
        )
    return found


def _or_recovered_class(binding):
    """Keep the name of a class declaration the grammar failed to read.

    The grammar cannot parse ``f<typeof import('x')>()``, and its error recovery
    reads the class declaration that follows as a class expression nothing binds.
    A named class that no binder holds, directly inside a statement carrying a
    parse error, is that declaration.
    """
    def bound(node: Node):
        found = binding(node)
        if found is None and node.type == "class" and node.parent is not None \
                and node.parent.has_error:
            name = node.child_by_field_name("name")
            if name is not None:
                return _text(name), name, node
        return found

    return bound


@_or_recovered_class
def _js_binding(node: Node) -> tuple[str, Node, Node] | None:
    """Return what a function or class expression is bound to, or ``None``.

    Bound means the initializer of a variable, the value assigned to a plain
    identifier, or the value of a statically named property or class field. The
    answer is ``(name, name_node, binding_node)``.
    """
    if node.type not in _BOUND_EXPRESSIONS:
        return None
    held = node
    while held.parent is not None and held.parent.type in _BINDING_WRAPPERS:
        held = held.parent
    binder = held.parent
    if binder is None or binder.type not in _BINDER_FIELDS:
        return None
    name_field, value_field, name_types = _BINDER_FIELDS[binder.type]
    if binder.child_by_field_name(value_field) != held:
        return None
    name_node = binder.child_by_field_name(name_field)
    if name_node is None:
        name_node = binder.child_by_field_name("property")
    if name_node is None or name_node.type not in name_types:
        return None
    name = _text(name_node)
    if name_node.type == "string":
        name = name[1:-1]
    # A segment holds no dot, so such a key names nothing.
    return (name, name_node, binder) if name and "." not in name else None


_JS_DECLARATION_STATEMENTS = frozenset({
    "import_statement", "function_declaration", "generator_function_declaration",
    "class_declaration", "abstract_class_declaration", "interface_declaration",
    "type_alias_declaration", "enum_declaration", "ambient_declaration",
    "function_signature", "internal_module", "comment", "empty_statement",
    "hash_bang_line",
})
_JS_LITERALS = frozenset({"number", "string", "true", "false", "null", "undefined", "regex"})


def _js_is_constant(node: Node | None) -> bool:
    """Whether a value is written out in literals, evaluating nothing else."""
    if node is None or node.type in _JS_LITERALS:
        return True
    parts = [child for child in node.named_children if child.type != "comment"]
    if node.type == "template_string":
        return all(child.type != "template_substitution" for child in parts)
    if node.type in ("as_expression", "satisfies_expression", "parenthesized_expression"):
        return bool(parts) and _js_is_constant(parts[0])
    if node.type == "unary_expression":
        return _js_is_constant(node.child_by_field_name("argument"))
    if node.type == "binary_expression":
        return (_js_is_constant(node.child_by_field_name("left"))
                and _js_is_constant(node.child_by_field_name("right")))
    if node.type == "array":
        return all(_js_is_constant(child) for child in parts)
    if node.type == "object":
        return all(
            child.type == "pair"
            and child.child_by_field_name("key").type != "computed_property_name"
            and _js_is_constant(child.child_by_field_name("value"))
            for child in parts)
    return False


def _js_is_executable(node: Node) -> bool:
    """Whether a module statement is behaviour, not a declaration or constant."""
    if node.type in _JS_DECLARATION_STATEMENTS:
        return False
    if node.type == "expression_statement":
        return node.named_children[0].type not in ("string", "internal_module")
    if node.type in ("lexical_declaration", "variable_declaration"):
        return not all(
            one.child_by_field_name("name").type == "identifier"
            and _js_is_constant(one.child_by_field_name("value"))
            for one in node.named_children if one.type == "variable_declarator")
    return True


def _js_module_statements(root: Node) -> list[Node]:
    """Return the file's module-level behaviour in source order (#3308)."""
    statements: list[Node] = []
    for node in root.named_children:
        if node.type == "export_statement":
            value = node.child_by_field_name("value")
            node = node.child_by_field_name("declaration")
            if node is None and value is not None and value.type != "identifier":
                node = None if _js_is_constant(value) else value
        if node is not None and _js_is_executable(node):
            statements.append(node)
    return statements


def _js_recorded_bodies(root: Node) -> list[tuple[Node, str]]:
    """Return the declarations whose insides are recorded, with their names."""
    return _js_top_level_bodies(root) + [
        (declaration, qualified)
        for _name, _node, declaration, kind, qualified in _js_nested_declarations(root)
        if kind != SYMBOL_KIND_CLASS
    ]


def _js_target_facts(target: Node) -> tuple[str, str | None, str | None, str | None] | None:
    """Return what a write target proves, or None when it is not a target shape.

    ``object_chain`` is the proven dotted chain and is None the moment the
    expression stops being one. No source text is stored.
    """
    if target.type == "identifier":
        return TARGET_KIND_NAME, _text(target), None, None
    if target.type == "member_expression":
        property_node = target.child_by_field_name("property")
        return (
            TARGET_KIND_ATTRIBUTE,
            js_dotted_name(target),
            _text(property_node) if property_node is not None else None,
            None,
        )
    if target.type == "subscript_expression":
        index = target.child_by_field_name("index")
        base = target.child_by_field_name("object")
        key = (_js_string_value(index)
               if index is not None and index.type == "string" else None)
        return (
            TARGET_KIND_SUBSCRIPT,
            js_dotted_name(base) if base is not None else None,
            None,
            key,
        )
    return None


def _js_string_value(node: Node) -> str:
    """Return a string literal's value, without its quotes."""
    fragment = next(
        (child for child in node.named_children
         if child.type == "string_fragment"), None
    )
    return _text(fragment) if fragment is not None else ""


def _js_write_of(
    recorded_path: str, node: Node, owner: Node, qualified_name: str
) -> AssignmentRecord | None:
    """Return the write one node performs, or None."""
    if node.type in {"assignment_expression", "augmented_assignment_expression"}:
        target = node.child_by_field_name("left")
        augmented = node.type == "augmented_assignment_expression"
    elif node.type == "variable_declarator":
        # A declaration with no value binds nothing.
        if node.child_by_field_name("value") is None:
            return None
        target, augmented = node.child_by_field_name("name"), False
    else:
        return None
    if target is None:
        return None

    facts = _js_target_facts(target)
    if facts is None:
        return None
    kind, chain, attribute, key = facts
    line, column = target.start_point
    owner_line, owner_column = _js_owner_position(owner)
    return AssignmentRecord(
        source_path=recorded_path,
        owner_qualified_name=qualified_name,
        owner_line=owner_line,
        owner_column=owner_column,
        source_line=line + 1,
        source_column=column,
        target_kind=kind,
        target_chain=chain,
        attribute_name=attribute,
        key=key,
        is_augmented=augmented,
    )


def _js_access_of(
    recorded_path: str, node: Node, owner: Node, qualified_name: str
) -> AccessRecord | None:
    """Return the access form one node is, or None."""
    owner_line, owner_column = _js_owner_position(owner)
    line, column = node.start_point
    common = {
        "source_path": recorded_path,
        "owner_qualified_name": qualified_name,
        "owner_line": owner_line,
        "owner_column": owner_column,
        "source_line": line + 1,
        "source_column": column,
    }
    if node.type == "subscript_expression":
        index = node.child_by_field_name("index")
        base = node.child_by_field_name("object")
        present, kind, literal = _js_argument_facts(index)
        return AccessRecord(
            **common,
            access_kind=ACCESS_KIND_SUBSCRIPT,
            object_chain=js_dotted_name(base) if base is not None else None,
            argument_present=True,
            argument_kind=kind,
            literal_argument=literal,
        )
    if node.type == "call_expression":
        callee = node.child_by_field_name("function")
        if callee is None or callee.type != "member_expression":
            return None
        property_node = callee.child_by_field_name("property")
        if property_node is None or _text(property_node) not in INDEXED_ACCESS_METHODS:
            return None
        arguments = node.child_by_field_name("arguments")
        first = next(
            (child for child in (arguments.named_children if arguments else ())
             if child.type != "comment"), None
        )
        present, kind, literal = _js_argument_facts(first)
        receiver = callee.child_by_field_name("object")
        return AccessRecord(
            **common,
            access_kind=ACCESS_KIND_METHOD_CALL,
            object_chain=js_dotted_name(receiver) if receiver is not None else None,
            method_name=_text(property_node),
            argument_present=present,
            argument_kind=kind,
            literal_argument=literal,
        )
    return None


def _js_call_argument_facts(value: Node) -> tuple[str, str | None, str]:
    """Return a call argument's kind, literal value and text.

    Shares the kind decision with ``_js_argument_facts`` so an argument is
    classified one way in this file, and adds what a call argument needs that
    a selecting argument does not: the expression as written.

    Args:
        value: The argument expression, with any spread already unwrapped.

    Returns:
        One of the ``ARGUMENT_KIND_*`` constants, the string literal's own
        value where it is one and None otherwise, and the expression text.
    """
    _present, kind, literal = _js_argument_facts(value)
    storable = storable_literal(literal) if literal is not None else None
    return kind or ARGUMENT_KIND_EXPRESSION, storable, rendered_expression(_text(value))


def _js_argument_facts(argument: Node | None) -> tuple[bool, str | None, str | None]:
    """Return what a selecting argument proves, in the shared vocabulary."""
    if argument is None:
        return False, None, None
    if argument.type == "string":
        return True, ARGUMENT_KIND_STRING_LITERAL, _js_string_value(argument)
    if argument.type in {"number", "true", "false", "null", "undefined"}:
        return True, ARGUMENT_KIND_OTHER_LITERAL, None
    return True, ARGUMENT_KIND_EXPRESSION, None


def _js_owner_position(owner: Node) -> tuple[int, int]:
    """Return the owning declaration's recorded start position.

    The symbol inventory locates a declaration at its *name*, so the owner
    reference has to use the same point or it would not join.
    """
    binding = _js_binding(owner)
    name_node = binding[1] if binding is not None else owner.child_by_field_name("name")
    line, column = (name_node or owner).start_point
    return line + 1, column


def _symbol(
    recorded_path: str,
    node: Node,
    declaration: Node,
    name: str,
    symbol_kind: str,
    *,
    exported: bool,
    owner: str = "",
) -> SymbolRecord:
    """Build one symbol record located at a syntax node, spanning its declaration.

    Two nodes, because they answer two different questions. ``node`` says where
    the name is written and is what ``record_id`` is built from, so it must
    never move: every review decision keys on that id. ``declaration`` says how
    far the thing itself extends, which is what a reader retrieves.

    They are frequently different. The locating node of a class is its
    identifier, and that identifier ends where the name ends, not where the
    class body does. Passing one node for both would record a span one word
    long and call it a declaration.

    The span is proved from the parse tree and never estimated. This is the one
    construction point for a JavaScript or TypeScript symbol, so the end line is
    computed here and call sites only declare which node is the declaration.

    Args:
        recorded_path: Path to record on the symbol.
        node: Node giving the declaration position.
        declaration: The enclosing declaration, giving the extent.
        name: Declared name.
        symbol_kind: One of the ``SYMBOL_KIND_*`` constants.
        exported: Whether the name is publicly reachable.
        owner: The declaring class, empty at top level.

    Returns:
        The symbol record.
    """
    line, column = node.start_point
    end_line, end_column = declaration.end_point
    # Where the name itself is written (backlog 872): the locating node, when
    # it is exactly the name. tree-sitter already counts zero-based rows and
    # UTF-8 byte columns -- Rey's canonical position as it stands.
    # A quoted key spells its name between quotes and is still where it is named.
    named_here = _text(node) == name or (
        node.type == "string" and _text(node)[1:-1] == name)
    return SymbolRecord(
        source_path=recorded_path,
        source_line=line + 1,
        source_column=column,
        name=name,
        symbol_kind=symbol_kind,
        exported=exported,
        owner=owner,
        # The declared return, where the grammar carries one. A class has none
        # and answers None, which is absence rather than a claim.
        returns_annotation=_js_return_annotation(declaration),
        end_line=end_line + 1,
        # Exclusive, as tree-sitter reports it: 'const x=1;const y=2;' parses
        # as [0,10) and [10,20), so column 10 ends the first and starts the
        # second. Keeping it exclusive is what lets a position on that boundary
        # belong to exactly one of them.
        end_column=end_column,
        # A generator form, or a body that yields. Both are needed: `function*`
        # with no yield is still a generator, and a `*` method carries the star
        # rather than a distinct node type.
        is_generator=_js_is_generator(declaration),
        name_line=line if named_here else None,
        name_column=column if named_here else None,
        docstring=_js_jsdoc(declaration),
        is_async=_js_is_async(declaration),
        decorators=_js_decorators(declaration),
        # A Python class's keyword arguments: no such thing here, so absent.
        class_keywords=None,
    )


#: Wrappers that sit between a declaration and the statement it is written in.
_OUTER_WRAPPERS = frozenset({"export_statement", "lexical_declaration", "variable_declaration"})


def _js_outer(declaration: Node) -> Node:
    """Return the outermost statement a declaration is written within.

    Args:
        declaration: A declaration, member or declarator node.

    Returns:
        The enclosing export or variable statement, or the node itself.
    """
    node = declaration
    while node.parent is not None and node.parent.type in _OUTER_WRAPPERS:
        node = node.parent
    return node


def _js_decorator_nodes(declaration: Node) -> list[Node]:
    """Return a declaration's decorator nodes in source order.

    Args:
        declaration: A declaration, member or declarator node.

    Returns:
        Decorators written on the declaration, on its export statement, or --
        for a class member, where tree-sitter makes them siblings -- directly
        before the member inside the class body.
    """
    outer = _js_outer(declaration)
    found = [child for child in declaration.children if child.type == "decorator"]
    if outer is not declaration:
        found += [child for child in outer.children if child.type == "decorator"]
    if declaration.type in _METHOD_MEMBERS or declaration.type in _FIELD_MEMBERS:
        previous = declaration.prev_sibling
        # Comments may sit between decorators; anything else ends the run.
        while previous is not None and previous.type in {"decorator", "comment"}:
            if previous.type == "decorator":
                found.append(previous)
            previous = previous.prev_sibling
    return sorted(found, key=lambda one: one.start_byte)


def _js_decorators(declaration: Node) -> tuple[str, ...]:
    """Return a declaration's decorators as written, without the ``@``.

    Args:
        declaration: A declaration, member or declarator node.

    Returns:
        The decorators' expression text, outermost first.
    """
    return tuple(_text(one).removeprefix("@").strip() for one in _js_decorator_nodes(declaration))


def _js_is_async(declaration: Node) -> bool:
    """Return whether a declaration is written ``async``.

    Args:
        declaration: A declaration, member or declarator node. For a declarator
            the function it binds is read.

    Returns:
        True when an ``async`` keyword is part of the declaration.
    """
    node = declaration
    if node.type == "variable_declarator":
        value = node.child_by_field_name("value")
        if value is None:
            return False
        node = value
    return any(child.type == "async" for child in node.children)


def _js_first_row(declaration: Node) -> int:
    """Return the zero-based row a declaration's written form begins on.

    Args:
        declaration: A declaration, member or declarator node.

    Returns:
        The first row of its decorators or its outer statement.
    """
    rows = [_js_outer(declaration).start_point[0]]
    rows += [one.start_point[0] for one in _js_decorator_nodes(declaration)]
    return min(rows)


def _js_jsdoc(declaration: Node) -> str | None:
    """Return the JSDoc block directly above a declaration, as written.

    Args:
        declaration: A declaration, member or declarator node.

    Returns:
        The ``/** ... */`` comment text, delimiters included, where one ends on
        the row before the declaration's first row; otherwise None.
    """
    binding = _js_binding(declaration)
    if binding is not None:
        # The block sits above the whole binding statement.
        declaration = binding[2]
        if declaration.type in ("variable_declarator", "assignment_expression"):
            declaration = declaration.parent
    first_row = _js_first_row(declaration)
    outer = _js_outer(declaration)
    # Class-member decorators are siblings of the member, and an ordinary
    # comment may sit between them. Everything from the first decorator on
    # belongs to the member's own header; the JSDoc is what precedes it.
    decorators = _js_decorator_nodes(declaration)
    header_start = decorators[0].start_byte if decorators else outer.start_byte
    previous = outer.prev_sibling
    while previous is not None and (
        previous.type == "decorator"
        or (previous.type == "comment" and previous.start_byte >= header_start)
    ):
        previous = previous.prev_sibling
    if (
        previous is not None
        and previous.type == "comment"
        and _text(previous).startswith("/**")
        and previous.end_point[0] + 1 == first_row
    ):
        return _text(previous)
    return None


def extract_js_comments(
    path: Path,
    language: str,
    source_path: str | None = None,
) -> list[CommentRecord]:
    """Return every comment a JS, TS or TSX file contains, as written (#3046).

    Association is optional and follows the Python rule over the same four
    kinds -- symbol, class attribute, parameter and assignment: an own-line
    block ending on the row before a fact's first row (its first decorator
    included), or a trailing comment on a row where a fact is anchored. Every
    other comment is stored unassociated.

    Args:
        path: Source file to read and parse.
        language: One of the names in ``supported_js_languages()``.
        source_path: Path to record. Defaults to POSIX ``path``.

    Returns:
        The comments in source order.
    """
    root = _parse(path, language)
    recorded_path = source_path if source_path is not None else path.as_posix()
    source_lines = read_bytes_file(path).replace(b"\r\n", b"\n").split(b"\n")

    # (first row, anchor row, column, kind, line, column, name) per fact, the
    # same shape the Python extractor uses; rows are one-based.
    facts: list[tuple[int, int, int, str, int, int, str]] = []
    for symbol in extract_js_symbols(path, language, recorded_path).symbols:
        point = (symbol.source_line - 1, symbol.source_column)
        located = root.descendant_for_point_range(point, point)
        declaration = located
        while declaration is not None and not (
            declaration.type in _DECLARATION_KINDS
            or declaration.type in _METHOD_MEMBERS
            or declaration.type == "variable_declarator"
            or (declaration.type == "pair"
                and _js_binding(declaration.child_by_field_name("value")) is not None)
            or (declaration.type == "assignment_expression"
                and _js_binding(declaration.child_by_field_name("right")) is not None)
        ):
            declaration = declaration.parent
        first_row = _js_first_row(declaration) if declaration is not None else point[0]
        facts.append((first_row + 1, symbol.source_line, symbol.source_column, "symbol",
                      symbol.source_line, symbol.source_column, symbol.name))
    facts.extend(_js_comment_member_facts(root))
    writes, _accesses = extract_js_writes_and_accesses(path, language, recorded_path)
    for one in writes:
        facts.append((one.source_line, one.source_line, one.source_column, "assignment",
                      one.source_line, one.source_column,
                      one.target_chain or one.attribute_name or ""))
    by_first: dict[int, list] = {}
    by_anchor: dict[int, list] = {}
    for fact in facts:
        by_first.setdefault(fact[0], []).append(fact)
        by_anchor.setdefault(fact[1], []).append(fact)

    nodes = [node for node in _walk(root) if node.type == "comment"]
    own_line = [
        source_lines[node.start_point[0]][:node.start_point[1]].strip() == b""
        if node.start_point[0] < len(source_lines) else False
        for node in nodes
    ]
    comments: list[CommentRecord] = []
    for index, node in enumerate(nodes):
        start_line, start_column = node.start_point[0] + 1, node.start_point[1]
        end_line, end_column = node.end_point[0] + 1, node.end_point[1]
        if own_line[index]:
            block_end = end_line
            for later in range(index + 1, len(nodes)):
                if own_line[later] and nodes[later].start_point[0] + 1 == block_end + 1:
                    block_end = nodes[later].end_point[0] + 1
                else:
                    break
            candidates = by_first.get(block_end + 1, [])
        else:
            candidates = by_anchor.get(start_line, [])
        chosen = min(candidates, key=lambda f: (f[2], _JS_ASSOCIATION_ORDER[f[3]]), default=None)
        comments.append(CommentRecord(
            source_path=recorded_path,
            start_line=start_line, start_column=start_column,
            end_line=end_line, end_column=end_column,
            text=_text(node),
            comment_form="own_line" if own_line[index] else "trailing",
            associated_kind=chosen[3] if chosen else None,
            associated_line=chosen[4] if chosen else None,
            associated_column=chosen[5] if chosen else None,
            associated_name=chosen[6] if chosen else None,
        ))
    return comments


#: Preference among facts anchored at the same column, as the Python rule has it.
_JS_ASSOCIATION_ORDER = {"symbol": 0, "class_attribute": 1, "parameter": 2, "assignment": 3}


def _js_comment_member_facts(root: Node) -> list[tuple[int, int, int, str, int, int, str]]:
    """Return the class attributes and parameters comments may associate with.

    Both are addressed by their owner's recorded position and their own name,
    as their records are, over the same declarations those extractors cover.

    Args:
        root: The parsed module.

    Returns:
        Facts as (first row, anchor row, column, kind, owner line, owner
        column, name), rows one-based.
    """
    facts: list[tuple[int, int, int, str, int, int, str]] = []
    for statement, _exported in _top_level_statements(root):
        name_node = statement.child_by_field_name("name")
        if name_node is None:
            continue
        if statement.type in _CLASS_DECLARATIONS:
            body = statement.child_by_field_name("body")
            owner_line, owner_column = _js_owner_position(statement)
            for member in (body.named_children if body is not None else ()):
                member_name = member.child_by_field_name("name")
                if member_name is None:
                    continue
                if member.type in _FIELD_MEMBERS:
                    facts.append((_js_first_row(member) + 1, member.start_point[0] + 1,
                                  member.start_point[1], "class_attribute",
                                  owner_line, owner_column, _text(member_name)))
                elif member.type in _METHOD_MEMBERS:
                    facts.extend(_js_parameter_facts(member, member_name))
            continue
        facts.extend(_js_parameter_facts(statement, name_node))
    for _name, name_node, declaration, kind, _qualified in _js_nested_declarations(root):
        if kind != SYMBOL_KIND_CLASS:
            facts.extend(_js_parameter_facts(declaration, name_node))
            continue
        body = declaration.child_by_field_name("body")
        owner_line, owner_column = _js_owner_position(declaration)
        for member in (body.named_children if body is not None else ()):
            member_name = (member.child_by_field_name("name")
                           or member.child_by_field_name("property"))
            if member.type in _FIELD_BINDERS and member_name is not None:
                facts.append((_js_first_row(member) + 1, member.start_point[0] + 1,
                              member.start_point[1], "class_attribute",
                              owner_line, owner_column, _text(member_name)))
    return facts


def _js_parameter_facts(
    declaration: Node,
    locating: Node,
) -> list[tuple[int, int, int, str, int, int, str]]:
    """Return one declaration's parameters as comment-association facts.

    Args:
        declaration: The function, method or signature node.
        locating: The node the owning symbol is located at.

    Returns:
        Facts in the shape ``_js_comment_member_facts`` returns.
    """
    formal = declaration.child_by_field_name("parameters")
    # 'x => x' carries its one parameter in a field of its own.
    bare = declaration.child_by_field_name("parameter")
    if formal is None and bare is None:
        return []
    line, column = locating.start_point
    facts = []
    for node in (child for child in formal.named_children if child.type != "comment"):
        name_node = node.child_by_field_name("pattern") or _js_first_identifier(node)
        if name_node is None:
            continue
        facts.append((node.start_point[0] + 1, node.start_point[0] + 1, node.start_point[1],
                      "parameter", line + 1, column,
                      _text(_js_first_identifier(name_node) or name_node)))
    return facts


#: Declaration node types that are generators by their own grammar.
_GENERATOR_DECLARATIONS = frozenset({
    "generator_function_declaration", "generator_function",
})


def _js_is_generator(declaration: Node) -> bool:
    """Return whether a declaration is a generator.

    Args:
        declaration: The declaring node.

    Returns:
        True for a generator node type, for a ``*``-marked member, or for a
        declaration whose own body yields. The body check uses the ownership
        boundary, so a ``yield`` inside a nested declaration makes *that* one a
        generator and not this.
    """
    if declaration.type in _GENERATOR_DECLARATIONS:
        return True
    if any(child.type == "*" for child in declaration.children):
        return True
    return any(
        node.type == "yield_expression" for node in _own_nodes(declaration)
    )


def _edge(
    recorded_path: str,
    node: Node,
    from_id: str,
    target: str,
    edge_kind: str,
    evidence: str,
    end: Node | None = None,
) -> ReferenceEdge:
    """Build one reference edge located at a syntax node.

    Args:
        recorded_path: Path to record on the edge.
        node: Node proving the reference.
        from_id: record_id of the fact making the reference.
        target: Referenced name as written.
        edge_kind: One of the ``EDGE_KIND_*`` constants.
        evidence: The syntax node type proving the reference.
        end: The node the referenced name ends with, when it is not ``node``
            itself -- a call's callee, an imported name.

    Returns:
        The edge.
    """
    line, column = node.start_point
    # tree-sitter already counts rows from zero and columns in bytes of the
    # UTF-8 source: Rey's canonical reference position as it stands (871).
    end_line, end_column = (end if end is not None else node).end_point
    return ReferenceEdge(
        source_path=recorded_path,
        source_line=line + 1,
        source_column=column,
        from_id=from_id,
        to=target,
        edge_kind=edge_kind,
        evidence=evidence,
        end_line=end_line,
        end_column=end_column,
    )


def _top_level_statements(root: Node) -> list[tuple[Node, bool]]:
    """Return each top-level statement and whether an export wraps it.

    Args:
        root: The ``program`` node.

    Returns:
        Pairs of statement node and inline-export flag. An export statement is
        unwrapped to the declaration it exports.
    """
    statements: list[tuple[Node, bool]] = []
    for child in root.named_children:
        if child.type != "export_statement":
            statements.append((child, False))
            continue
        declaration = child.child_by_field_name("declaration")
        if declaration is not None:
            statements.append((declaration, True))
    return statements


def _declarations(statement: Node) -> list[tuple[str, Node, Node, str]]:
    """Return the names one top-level statement declares.

    Args:
        statement: A top-level statement node.

    Returns:
        Tuples of name, locating node, declaring node and symbol kind. Empty
        when the statement declares nothing.

        The locating node is the identifier and the declaring node is what it
        names -- the statement for a function, class, interface, enum or type
        alias, and the individual declarator for a variable, so that one
        binding of a multi-name ``const`` spans its own initializer rather than
        the whole statement.
    """
    kind = _DECLARATION_KINDS.get(statement.type)
    if kind is not None:
        name_node = statement.child_by_field_name("name")
        return (
            [(_text(name_node), name_node, statement, kind)]
            if name_node is not None
            else []
        )
    if statement.type in _VARIABLE_STATEMENTS:
        declarations = []
        for declarator in statement.named_children:
            if declarator.type != "variable_declarator":
                continue
            name_node = declarator.child_by_field_name("name")
            # A destructuring pattern binds several names; only a plain
            # identifier is recorded as one named declaration.
            if name_node is not None and name_node.type == "identifier":
                declarations.append(
                    (_text(name_node), name_node, declarator, SYMBOL_KIND_VARIABLE)
                )
        return declarations
    return []


def _methods(statement: Node) -> list[tuple[str, Node, Node, bool]]:
    """Return the methods one class declares, with their visibility.

    Args:
        statement: A class or abstract class declaration.

    Returns:
        Tuples of method name, locating node, declaring node, and whether the
        member is public. The declaring node is the member itself, so a
        method's span is its own body rather than the class's.

        TypeScript members are public by default, so a member is non-public
        only when it says so -- an accessibility modifier of private or
        protected, or a #-prefixed name, which is private in JavaScript itself.
    """
    body = statement.child_by_field_name("body")
    if body is None:
        return []
    members: list[tuple[str, Node, Node, bool]] = []
    for member in body.named_children:
        if member.type not in _METHOD_MEMBERS:
            continue
        name_node = member.child_by_field_name("name")
        if name_node is None:
            continue
        modifiers = {
            _text(child)
            for child in member.children
            if child.type == "accessibility_modifier"
        }
        public = (
            not (modifiers & {"private", "protected"})
            and name_node.type != "private_property_identifier"
        )
        members.append((_text(name_node), name_node, member, public))
    return members


def _export_clauses(root: Node) -> list[tuple[Node, Node | None]]:
    """Return every export clause with the module it re-exports from.

    Args:
        root: The ``program`` node.

    Returns:
        Pairs of export_statement node and its source node, which is None for
        a local export.
    """
    clauses = []
    for child in root.named_children:
        if child.type == "export_statement":
            clauses.append((child, child.child_by_field_name("source")))
    return clauses


def _exported_names(root: Node) -> frozenset[str]:
    """Return names published by a local export clause.

    Args:
        root: The ``program`` node.

    Returns:
        The exported local names. Re-exports are excluded: they publish a name
        this module never declared.
    """
    names: set[str] = set()
    for statement, source in _export_clauses(root):
        if source is not None:
            continue
        for specifier in _export_specifiers(statement):
            alias = specifier.child_by_field_name("alias")
            name = specifier.child_by_field_name("name")
            if name is not None:
                names.add(_text(alias if alias is not None else name))
    return frozenset(names)


def _export_specifiers(statement: Node) -> list[Node]:
    """Return the export specifiers inside an export statement.

    Args:
        statement: An ``export_statement`` node.

    Returns:
        Its ``export_specifier`` nodes.
    """
    specifiers = []
    for child in statement.named_children:
        if child.type == "export_clause":
            specifiers.extend(
                node for node in child.named_children if node.type == "export_specifier"
            )
    return specifiers


def _re_export_names(root: Node) -> list[tuple[str, Node, Node]]:
    """Return names this module republishes from another module.

    Args:
        root: The ``program`` node.

    Returns:
        Triples of published name, locating node and declaring node. A star
        re-export is recorded under the name '*'.

        The declaring node is the whole ``export_statement``, never the
        specifier. A specifier is a fragment of a declaration: in a re-export
        written across several lines, the specifier for one name spans that
        name alone, so a span taken from it would describe the identifier
        instead of the statement that republishes it. The specifier stays the
        locating node, because ``record_id`` is built from it.
    """
    results: list[tuple[str, Node, Node]] = []
    for statement, source in _export_clauses(root):
        if source is None:
            continue
        specifiers = _export_specifiers(statement)
        if not specifiers:
            # export * from "mod" republishes everything under one fact.
            results.append(("*", statement, statement))
            continue
        for specifier in specifiers:
            alias = specifier.child_by_field_name("alias")
            name = specifier.child_by_field_name("name")
            if name is not None:
                results.append(
                    (
                        _text(alias if alias is not None else name),
                        specifier,
                        statement,
                    )
                )
    return results


def _module_edges(recorded_path: str, from_id: str, statement: Node) -> list[ReferenceEdge]:
    """Return import and re-export edges for one module statement.

    Args:
        recorded_path: Path to record on each edge.
        from_id: record_id of the fact making the reference.
        statement: An ``import_statement`` or ``export_statement`` node.

    Returns:
        The edges the statement proves. An export with no source imports
        nothing and yields none.
    """
    source = statement.child_by_field_name("source")
    if source is None:
        return []
    specifier = _text(source).strip("\"'`")
    is_import = statement.type == "import_statement"
    kind = EDGE_KIND_IMPORT if is_import else EDGE_KIND_RE_EXPORT

    members = _imported_members(statement) if is_import else _reexported_members(statement)
    if not members:
        # A side-effect import, namespace import or star re-export references
        # the module itself, written as its source string.
        return [
            _edge(recorded_path, statement, from_id, specifier, kind, statement.type, end=source)
        ]
    # Each member edge ends where that member's name ends.
    return [
        _edge(
            recorded_path, statement, from_id, f"{specifier}.{_text(member)}", kind,
            statement.type, end=member,
        )
        for member in members
    ]


def _imported_members(statement: Node) -> list[Node]:
    """Return the member name nodes a named import binds.

    Args:
        statement: An ``import_statement`` node.

    Returns:
        The imported member name nodes, empty for default, namespace and
        side-effect imports.
    """
    members: list[Node] = []
    for clause in statement.named_children:
        if clause.type != "import_clause":
            continue
        for child in clause.named_children:
            if child.type != "named_imports":
                continue
            for specifier in child.named_children:
                if specifier.type != "import_specifier":
                    continue
                name = specifier.child_by_field_name("name")
                if name is not None:
                    members.append(name)
    return members


def _reexported_members(statement: Node) -> list[Node]:
    """Return the member name nodes an export-from statement republishes.

    Args:
        statement: An ``export_statement`` node with a source.

    Returns:
        The republished member name nodes, empty for a star re-export.
    """
    members: list[Node] = []
    for specifier in _export_specifiers(statement):
        name = specifier.child_by_field_name("name")
        if name is not None:
            members.append(name)
    return members


def _global_publications(root: Node) -> list[tuple[str, Node, Node]]:
    """Return every assignment that publishes onto the global object.

    Args:
        root: The ``program`` node.

    Returns:
        Triples of published name, such as window.ReyX, the assigned member
        expression node, and the whole assignment.

        The assignment is the declaring node because what is published is the
        expression on its right: a span taken from the member expression would
        cover ``window.ReyX`` and stop before the implementation it names.
    """
    results: list[tuple[str, Node, Node]] = []
    for node in _walk(root):
        if node.type != "assignment_expression":
            continue
        left = node.child_by_field_name("left")
        if left is None or left.type != "member_expression":
            continue
        target = _dotted_name(left)
        if target is not None and js_is_global_rooted(target):
            results.append((target, left, node))
    return results


def _dotted_name(node: Node) -> str | None:
    """Return the dotted name for a pure identifier/member chain.

    Args:
        node: Expression node to describe.

    Returns:
        The dotted name, or None when the expression is not a plain chain,
        such as a computed access or a call result.
    """
    if node.type in {"identifier", "shorthand_property_identifier", "property_identifier"}:
        return _text(node)
    if node.type == "this":
        return "this"
    if node.type == "super":
        return "super"
    if node.type != "member_expression":
        return None
    obj = node.child_by_field_name("object")
    prop = node.child_by_field_name("property")
    if obj is None or prop is None or prop.type != "property_identifier":
        return None
    base = _dotted_name(obj)
    return None if base is None else f"{base}.{_text(prop)}"


def _is_internal(target: str) -> bool:
    """Return True when a reference target is rooted at this or super.

    Args:
        target: Dotted reference target.

    Returns:
        True when the reference stays inside the owning object.
    """
    return target.split(".", 1)[0] in _SELF_ROOTS


def _heritage_edges(
    recorded_path: str, from_id: str, node: Node
) -> list[ReferenceEdge]:
    """Return the inherits and implements edges one class declares.

    Two kinds, because they are two relations: extending a class brings its
    members, implementing an interface brings none. One kind would answer
    neither question and would not say which row was which.

    Located at the named type itself, which sits on the class's own line
    before any method, so attribution names the subclass with no rule of its
    own.

    Args:
        recorded_path: Path to record on the edges.
        from_id: record_id of the file making the reference.
        node: A class_declaration or abstract_class_declaration node.

    Returns:
        One edge per named base, empty when the class declares none.
    """
    heritage = next(
        (child for child in node.children if child.type == "class_heritage"), None
    )
    if heritage is None:
        return []

    edges: list[ReferenceEdge] = []
    for clause in heritage.children:
        kind = _HERITAGE_KINDS.get(clause.type)
        if kind is None:
            continue
        for named in clause.named_children:
            # Type arguments are not a base. Panel<T> derives from Panel, and
            # recording the parameters would give a target matching no class.
            if named.type == "type_arguments":
                continue
            target = _dotted_name(named) or _text(named).split("<", 1)[0].strip()
            if not target:
                continue
            # Foo<T> as one generic type names Foo: its end, not the brackets'.
            name = named.child_by_field_name("name") if named.type == "generic_type" else None
            edges.append(
                _edge(recorded_path, named, from_id, target, kind, clause.type, end=name)
            )
    return edges


def _callee(node: Node) -> Node | None:
    """Return what a call or a construction invokes.

    The grammar names it differently for the two: a call_expression's callee
    is its ``function`` field, a new_expression's its ``constructor``. Reading
    ``function`` from both recorded no edge at all for ``new X(...)`` (backlog
    768), where Python records the same construction, ``X()``, as a call.

    Args:
        node: A call_expression or new_expression node.

    Returns:
        The invoked expression, or None where the grammar gives none.
    """
    return node.child_by_field_name(
        "constructor" if node.type == "new_expression" else "function"
    )


def _classify_call(node: Node) -> tuple[str, str] | None:
    """Return what a call targets and the edge kind it is recorded as.

    The single place that decides both, because two readers need the same
    answer: the reference walk writes the edge, and the call-argument
    extractor stamps each argument with the kind of the edge it belongs to.

    Unlike Python, not every call here yields an edge: an unresolvable
    callee is recorded as nothing at all, which is what keeps the argument
    extractor from producing a row with no edge to belong to. Everything
    else is recorded under the kind it is -- a this/super call naming one
    segment is internal, a global-rooted one is a global reference, and a
    call through a field reaches another object and is an ordinary call.

    Args:
        node: A call_expression or new_expression node.

    Returns:
        The target and one of the ``EDGE_KIND_*`` constants, or None when no
        edge is recorded for this call.
    """
    callee = _callee(node)
    target = _dotted_name(callee) if callee is not None else None
    if target is None:
        return None
    if is_internal_call_target(target, _SELF_ROOTS):
        return target, EDGE_KIND_INTERNAL_CALL
    kind = EDGE_KIND_GLOBAL_REFERENCE if js_is_global_rooted(target) else EDGE_KIND_CALL
    return target, kind


def js_is_global_rooted(name: str) -> bool:
    """Return whether a dotted JavaScript name is rooted at the global object.

    The one definition of what "global" means for JavaScript facts. Both the
    reference extractor and the globals scanner consume it, so a publication
    and a consumer can never be judged by two different rules.

    Args:
        name: Dotted reference target or published name.

    Returns:
        True when the name is the global object or one of its members.
    """
    return name.split(".", 1)[0] == JS_GLOBAL_ROOT
