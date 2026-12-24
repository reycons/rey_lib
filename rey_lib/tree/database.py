"""A configured connection, as canonical node records.

One feeder among several, structurally identical to the others: it is handed a
record, reads what that record's configuration names, and returns records in the
shape every feeder returns. It holds nothing between calls -- the projection
owns what survives -- and it decides nothing about what a node means.

Where meaning comes from, precisely:

    persisted node   the persisted tree data
    sourced node     the source object being projected

A table and a view are sourced, so what addresses them comes from the database
objects themselves: ``schema_projection`` supplies the connection, schema, name
and statement each is known by. This carries them through untouched. Which
action a relation is assigned is ``tree.node_type_action``'s answer, and no
action is named here.

The levels are the record's own configuration, never a guess:

    {}                              providers of the browsable connections (#1624)
    {provider}                      that provider's connections
    {connection}                    catalogs
    {connection, catalog}           schemas
    {connection, catalog, schema}   the collections the schema holds
    {..., collection}               that collection's objects

The same two reads the old tree performed, through the same boundaries:
``connection_snapshot`` once for the connection, and ``load_database_schema``
once per schema.

Moved from the Console with those two readers and ``schema_projection``
(backlog 1057), unchanged in code but for the error vocabulary -- a missing name
or a mis-shaped declaration is a ConfigError, a failed open or read a
DatabaseError -- with the readers' module docstrings folded into theirs.
The readers' broad catches are the database-read boundary, admitted by name.
"""

from __future__ import annotations

import json
from dataclasses import fields, replace
from typing import Any, Callable

from rey_lib.db.connection import connection_owner, shared_connection
from rey_lib.db.database_objects import (
    DatabaseFunction,
    DatabaseObjectListing,
    DatabaseProcedure,
    DatabaseCatalog,
    DatabaseSchema,
    DatabaseSchemaIdentity,
    DatabaseTable,
    DatabaseView,
    UnsupportedDatabaseCapabilityError,
)
from rey_lib.errors.error_utils import ConfigError, DatabaseError
from rey_lib.logs import AppLogger
from rey_lib.repository_map.indexed_database_object import (
    IndexedCodeReach,
    IndexedDatabaseObject,
    IndexedRelation,
)
from rey_lib.tree.persisted import TREE_SCHEMA, TREE_VIEW_NAME, TreeDataObject
from rey_lib.tree.sources import DATABASE_SOURCE

__all__ = [
    "INVENTORY_NODE_TYPES",
    "DatabaseDataObject",
    "connection_snapshot",
    "inventory_projection",
    "load_database_inventory",
    "load_database_schema",
    "schema_projection",
]

_logger = AppLogger(__name__)

#: The two dependency readings an object offers, and which way each one asks.
#: Outgoing is what this object needs; incoming is what needs it.
_RELATIONSHIPS = (
    ("depends", "Depends On", False),
    ("used", "Used By", True),
)


#: Where a code symbol's file is rooted, in the token the code tree already
#: uses. The open_file action reads source_root and relative_path off the row.
_SOURCE_ROOT = "{apps}"

#: Each collection heading: one per canonical object type (backlog 720). Its key is
#: its node type, whose icon alias is its icon (#1326). The order is the order the
#: old Console listed them; whether a kind appears is whether the schema read holds one.
#:
#: The first four are the schema read's. The kinds after them are the INVENTORY's (#3117):
#: the schema's own objects that ``DatabaseObjectListing`` lists and the schema read does
#: not hold, in the order their headings are drawn, each only where the inventory holds
#: one. Each key is the ``KIND`` its database object type states.
_COLLECTIONS = (
    ("tables", "Tables"),
    ("views", "Views"),
    ("procedures", "Procedures"),
    ("functions", "Functions"),
    ("types", "Types"),
    ("sequences", "Sequences"),
    ("temps", "Temporary Tables"),
    ("materialized_views", "Materialized Views"),
    ("extended_statistics", "Extended Statistics"),
    ("collations", "Collations"),
    ("conversions", "Conversions"),
    ("text_search_configurations", "Text Search Configurations"),
    ("text_search_dictionaries", "Text Search Dictionaries"),
    ("text_search_parsers", "Text Search Parsers"),
    ("text_search_templates", "Text Search Templates"),
    ("aggregates", "Aggregates"),
)

#: The headings a CATALOG offers, after its schemas (#3117): objects named in a catalog and
#: in no schema. A kind named at the server is in no catalog, so is shown under none.
_CATALOG_COLLECTIONS = (
    ("extensions", "Extensions"),
    ("languages", "Languages"),
    ("access_methods", "Access Methods"),
    ("event_triggers", "Event Triggers"),
)


#: The configuration key restricting which collection kinds a level offers.
#:
#: **A RESTRICTION OVER AN EXISTING SET, not a second way to decide what a
#: database has.** The schema read still answers which kinds it holds; this
#: narrows that answer to the ones a root asked for. Naming a kind the schema
#: holds none of admits nothing.
#:
#: Named for the concept rather than for whoever wanted it first. `collection`
#: singular is already taken and means the opposite -- "this node STANDS AT that
#: collection" -- so a plural beside it would be two near-identical keys with
#: unrelated meanings.
#:
#: GENERIC ON PURPOSE. `CollectionDataObject` asks the same question of its own
#: `_COLLECTIONS`, and can adopt this key unchanged when something needs it to.
#: Nothing else implements it today.
ALLOWED_COLLECTIONS = "allowed_collections"


def _allowed_collections(configured: dict[str, Any]) -> set[str] | None:
    """Which collection kinds this configuration admits, or None for all.

    Args:
        configured: The node's carried tree configuration.

    Returns:
        The restriction as a set, or None where none is declared -- which is
        every root that existed before this key did.

    Raises:
        ConfigError: When a named kind is not a collection. Refused rather
            than skipped: a typo that silently removed a level would render a
            tree that looks finished and is missing part of the database.
    """
    declared = configured.get(ALLOWED_COLLECTIONS)
    if declared is None:
        return None
    named = {str(one) for one in declared}
    known = {kind for kind, _label in _COLLECTIONS + _CATALOG_COLLECTIONS}
    unknown = sorted(named - known)
    if unknown:
        raise ConfigError(
            f"{ALLOWED_COLLECTIONS} names {', '.join(unknown)}, which "
            f"{'is' if len(unknown) == 1 else 'are'} not "
            f"{'a collection' if len(unknown) == 1 else 'collections'}. "
            f"The collections are: {', '.join(sorted(known))}."
        )
    return named


#: Whether this root presents objects directly beneath their schema.
#:
#: A PRESENTATION SHAPE, not a second tree. It changes which levels are DRAWN
#: and nothing about what a node is: every node still carries its catalog and
#: its collection, so what is addressed beneath one is unchanged.
OBJECTS_UNDER_SCHEMA = "objects_under_schema"


def _objects_under_schema(configured: dict[str, Any]) -> str | None:
    """The one collection whose objects hang from the schema, or None.

    Answers both questions the two dispatch branches ask -- whether this root
    presents the alternate shape, and which kind it presents -- so neither reads
    the key itself and they cannot come to different conclusions.

    ``allowed_collections`` says WHICH kinds are allowed; this says WHETHER those
    objects appear directly beneath each schema. Neither answers the other's
    question, which is why they are two keys.

    Args:
        configured: The node's carried tree configuration.

    Returns:
        The single admitted collection kind, or None where this root presents
        the ordinary catalog -> schema -> collection -> object shape.

    Raises:
        ConfigError: When the shape is declared without exactly one allowed
            collection. Refused rather than resolved: over several kinds a table
            and a view of the same name would sit side by side with nothing
            telling them apart, and choosing one for the reader would be this
            object deciding what the configuration failed to say.
    """
    if not configured.get(OBJECTS_UNDER_SCHEMA):
        return None
    allowed = _allowed_collections(configured)
    if allowed is None or len(allowed) != 1:
        named = "no collections" if allowed is None else f"{len(allowed)} collections"
        raise ConfigError(
            f"{OBJECTS_UNDER_SCHEMA} presents one collection's objects beneath "
            f"each schema, so it requires exactly one {ALLOWED_COLLECTIONS}; "
            f"this root declares {named}."
        )
    return next(iter(allowed))


class DatabaseDataObject:
    """The children of a record that stands at a connection, or within one.

    A record naming a connection is shown whatever that connection's authentication
    (#1626): which connections exist is ConnectionOwner's answer, and how each one
    authenticates is its own definition's -- the Explorer filters on neither.
    """

    def state_key(self, record: dict[str, Any]) -> str | tuple[str, ...] | None:
        """What the source state this record needs is held under.

        A connection's snapshot serves every level beneath it, and a schema's
        objects serve the collections within it. Both are named by what the
        record already carries, so nothing walks up a tree to find them.

        An object and its structure are answered from its schema's read -- the
        same one the object was built from, already held when the object was
        reached by browsing. What it depends on is the index's answer, so a
        dependency level names no state.

        Where a level can show a kind of the INVENTORY (#3117) it names a second
        key beside that one, the connection's inventory, which the catalog, every
        schema and every object share: the traversal holds it once for the reader
        and hands this level both, in the order named here. A level that cannot
        show one names the single key it always did.
        """
        configured = dict(record.get("tree_configuration") or {})
        connection = str(configured.get("connection") or "")
        schema = str(configured.get("schema") or "")
        if configured.get("object") and configured.get("relationship"):
            return None
        if not connection:
            return None
        if not schema:
            key = f"database:{connection}"
        else:
            catalog = str(configured.get("catalog") or "")
            key = f"database:{connection}:{catalog}:{schema}"
        if not self._shows_inventory(configured):
            return key
        return (key, f"{_INVENTORY_KEY}{connection}")

    def _shows_inventory(self, configured: dict[str, Any]) -> bool:
        """Whether this level can draw a kind the inventory holds (#3117).

        A root restricted to kinds the schema read holds -- ``allowed_collections``
        naming none of the inventory's -- draws none, so it is answered as it always
        was and reads no inventory. Otherwise every level beneath the connection can;
        the connection itself only where its catalog may not be drawn, which is the
        Connections tree's (a provider is declared) and not the shape that presents
        one collection beneath each schema.
        """
        allowed = _allowed_collections(configured)
        if allowed is not None and not allowed & _INVENTORY_COLLECTIONS:
            return False
        if any(configured.get(level) for level in ("schema", "catalog", "collection", "object")):
            return True
        return bool(configured.get("provider")) and not _objects_under_schema(configured)

    def state(self, ctx: Any, record: dict[str, Any], key: str | None = None) -> Any:
        """Read whatever this record's level is answered from.

        The connection's snapshot, or one schema's objects -- or, where the traversal
        asks for the inventory's key (#3117), the connection's inventory. Read here
        because reading is this object's business; held by the projection because
        surviving between requests is not.

        An inventory the provider cannot list is read as holding nothing, and held
        so it is asked once: no heading is drawn over it, and nothing is claimed.
        """
        configured = dict(record.get("tree_configuration") or {})
        connection = str(configured.get("connection") or "")
        schema = str(configured.get("schema") or "")
        if key is not None and str(key).startswith(_INVENTORY_KEY):
            inventory = load_database_inventory(ctx, connection)
            if inventory is None:
                _logger.debug("Connection %s lists no inventory", connection)
                return {}
            return inventory
        if not schema:
            return connection_snapshot(ctx, connection)
        # The schema's objects, and nothing beside them: the kinds are the
        # canonical object types, and which instances exist is the schema
        # read's answer (backlog 720). No provider capability is asked.
        return schema_projection(load_database_schema(
            ctx, connection, str(configured.get("catalog") or ""), schema,
        ))

    def children(
        self,
        ctx: Any,
        record: dict[str, Any],
        state: Any = None,
    ) -> list[dict[str, Any]]:
        """Whatever hangs beneath one record, as canonical records.

        Args:
            ctx: The installation context. Unread here: everything this level
                needs was read into ``state``.
            record: The parent, carrying the configuration that says where it
                stands.
            state: What its level is answered from, held by the projection.

        Returns:
            Records without identity, in the order the source gave them.
        """
        configured = dict(record.get("tree_configuration") or {})
        collection = str(configured.get("collection") or "")
        schema = str(configured.get("schema") or "")
        catalog = str(configured.get("catalog") or "")
        # A level that can show an inventory kind is handed two states (#3117): the one
        # it always read, and the connection's inventory. Every other level one.
        state, inventory = state if isinstance(state, tuple) else (state, None)

        # THE CONNECTIONS LEVELS (#1624): a record naming no connection stands above
        # every connection -- the providers of the connections this context may
        # browse, then one provider's connections. Each connection is answered
        # below exactly as a record naming it always was.
        if not configured.get("connection"):
            provider = str(configured.get("provider") or "")
            if provider:
                return self._connections(ctx, configured, provider)
            return self._providers(ctx, configured)

        # Object levels first: they are named by keys the levels below do not
        # carry, and testing them last would hand an object to _collections.
        if configured.get("object"):
            structure = str(configured.get("structure") or "")
            if structure:
                return self._structure(configured, state, structure, inventory)
            relationship = str(configured.get("relationship") or "")
            if not relationship:
                # What the object is made of, then what it depends on and
                # what uses it -- the latter exactly as before. A kind only the
                # inventory holds is in no dependency index, so it is offered none:
                # a reading of "not indexed" beneath it would claim a child that is
                # not held (#3117).
                held_by_index = _COLLECTION_OF.get(
                    str(configured.get("object_type") or "")) not in _INVENTORY_COLLECTIONS
                return (
                    self._structure_headings(configured, state, inventory)
                    + (self._relationships(ctx, configured) if held_by_index else [])
                )
            results = str(configured.get("results") or "")
            if results == "code":
                return self._code_level(ctx, configured)
            if results:
                return self._related(ctx, configured, relationship)
            return self._result_groups(ctx, configured, relationship)
        if collection:
            return self._members(configured, state, inventory, collection)
        # WHICH LEVELS ARE DRAWN, asked once and answered for both branches
        # below. A root presenting the alternate shape skips the two levels
        # that would each hold exactly one thing -- the connection's single
        # catalog, and a heading over the only kind it admits.
        beneath_schema = _objects_under_schema(configured)
        if schema:
            if beneath_schema:
                return self._schema_objects(configured, state, beneath_schema, inventory)
            return self._collections(configured, state, inventory)
        if catalog:
            return (self._schemas(configured, state, catalog, inventory)
                    + self._catalog_collections(configured, inventory, catalog))
        # A connection beneath Connections > provider that reports one catalog
        # (#1624): that level would hold exactly one thing, so it is removed as the
        # alternate shape removes it. Several catalogs are each drawn as before.
        catalogs = (state or {}).get("catalogs") or []
        one_catalog = bool(configured.get("provider")) and len(catalogs) == 1
        if beneath_schema or one_catalog:
            # Every schema the connection reported, which is its one catalog's:
            # the level is removed, not summarized. The catalog's own kinds go with
            # it, naming that catalog -- except where one collection is presented
            # beneath each schema, which draws nothing else.
            elided = [] if beneath_schema else self._catalog_collections(
                configured, inventory, str(catalogs[0].get("name") or ""))
            return self._schemas(configured, state, "", inventory) + elided
        return self._catalogs(configured, state)

    # -- one level each ---------------------------------------------------------

    def _browsable(self, ctx: Any) -> list[Any]:
        """The connections the Connections tree shows (#1624, #1626, #1627).

        The connections ``ConnectionOwner.available`` answers for the context that declare
        ``show_in_tree``: which ones exist and may be used is that owner's answer, and
        whether one is shown is its own definition's. An internal connection stays
        available to its applications; the tree does not show it. No authentication mode
        is consulted.
        """
        return [connection for connection in connection_owner().available(ctx).values()
                if connection.show_in_tree]

    def _providers(self, ctx: Any, configured: dict[str, Any]) -> list[dict[str, Any]]:
        """One heading per provider of the browsable connections, by name.

        A connection declaring no provider names no heading to stand under.
        """
        providers = {str(connection.provider or "") for connection in self._browsable(ctx)}
        return [
            self._branch(provider, {**configured, "provider": provider}, _PROVIDER_TYPE)
            for provider in sorted(providers - {""}, key=lambda one: (one.casefold(), one))
        ]

    def _connections(
        self, ctx: Any, configured: dict[str, Any], provider: str,
    ) -> list[dict[str, Any]]:
        """The browsable connections of one provider, each standing at itself.

        Each reads as its declared display name (#1624), or its name where it declares
        none, and is listed in that order; it is addressed by its name.
        """
        labelled = [
            (connection.display_name or connection.name, connection.name,
             connection.subject_reference())
            for connection in self._browsable(ctx)
            if str(connection.provider or "") == provider
        ]
        return [
            {**self._branch(label, {**configured, "connection": name}, _CONNECTION_TYPE),
             # The configured connection's own reference, as it states it (#2181).
             "subject_reference": reference}
            for label, name, reference in sorted(
                labelled, key=lambda one: (one[0].casefold(), one[0], one[1]))
        ]

    def _catalogs(self, configured: dict[str, Any], state: Any) -> list[dict[str, Any]]:
        """The catalogs the connection reported."""
        return [
            {**self._branch(
                str(entry.get("name") or ""),
                {**configured, "catalog": entry.get("name")},
                _CATALOG_TYPE,
            ),
             # The catalog's own reference, as it stated it (#2181).
             "subject_reference": entry.get("subject_reference")}
            for entry in (state or {}).get("catalogs") or []
        ]

    def _schemas(
        self,
        configured: dict[str, Any],
        state: Any,
        catalog: str = "",
        inventory: Any = None,
    ) -> list[dict[str, Any]]:
        """The schemas recorded under one catalog, or under the connection's.

        Known without a read of their own: the connection's answer said which
        schemas each catalog holds, which is why one snapshot serves the whole
        branch.

        **The catalog is taken from the ENTRY, not inherited.** Standing under a
        catalog node it is inherited and the two agree -- the filter below
        matched on it -- so the configuration produced there is unchanged. Where
        the catalog level is not drawn there is no parent to inherit from, and
        the schema must still carry the catalog it belongs to, because what is
        addressed beneath a node is not what is drawn above it.

        Args:
            configured: The node's carried tree configuration.
            state: The connection's snapshot, holding its schemas.
            catalog: Which catalog's schemas, where a catalog node named one.
                Empty means every schema the connection reported -- which is
                that one catalog's, since ``DatabaseSchema.list`` answers
                with the single database a connection is attached to.
            inventory: The connection's inventory, where one was read (#3117). The
                schema listing stays the boundary of what is drawn; the inventory's
                own schemas are compared with it and a disagreement is reported.
        """
        self._report_schemas(state, inventory, catalog)
        return [
            {
                **self._branch(
                    str(entry.get("name") or ""),
                    {
                        **configured,
                        "catalog": entry.get("catalog"),
                        "schema": entry.get("name"),
                    },
                    _SCHEMA_TYPE,
                ),
                # What this schema is addressed by, on the record under its own
                # names, so a declared action can read it (backlog 869). The same
                # values the configuration above carries -- nothing is looked up.
                "connection": configured.get("connection"),
                "catalog": entry.get("catalog"),
                "schema": entry.get("name"),
                # The row's tree.subject_panel key (#1240): a schema opens as its map.
                "subject_key": "schema.map",
                # The schema's own reference, as it stated it (#2181).
                "subject_reference": entry.get("subject_reference"),
            }
            for entry in (state or {}).get("schemas") or []
            if not catalog or str(entry.get("catalog") or "") == catalog
        ]

    def _schema_objects(
        self,
        configured: dict[str, Any],
        state: Any,
        collection: str,
        inventory: Any = None,
    ) -> list[dict[str, Any]]:
        """One collection's objects, standing directly beneath their schema.

        The alternate shape's schema level. What it produces is what
        ``_objects`` produces under a collection node -- the same records, built
        the same way, addressing the same objects -- reached without drawing the
        heading.

        A kind the schema read holds none of yields nothing here, exactly as it
        yields no heading in ``_collections``: configuration narrows what the
        schema holds and can never add to it, whichever shape is being drawn.
        """
        return self._members(
            {**configured, "collection": collection}, state, inventory, collection)

    def _members(
        self, configured: dict[str, Any], state: Any, inventory: Any, collection: str,
    ) -> list[dict[str, Any]]:
        """One collection's members: the schema read's, or the inventory's (#3117).

        Which of the two answers is the kind's: every other kind is the inventory's;
        the four the schema read holds are the schema read's, then whatever only the
        inventory states of them, and any disagreement between the two is reported.
        """
        if collection in _INVENTORY_COLLECTIONS:
            return self._inventory_objects(configured, inventory, collection)
        self._report(
            state, inventory, collection, str(configured.get("catalog") or ""),
            str(configured.get("schema") or ""))
        return self._objects(configured, state, collection, inventory)

    def _held_entries(
        self, state: Any, inventory: Any, collection: str, catalog: str, schema: str,
    ) -> list[dict[str, Any]]:
        """Every object of one kind a schema holds, the two reads reconciled (#3117).

        An inventory-only kind is the inventory's. Of the four the schema read holds,
        the schema read's objects are kept as they were read -- the richer read -- and
        the objects only the inventory states are added, each told apart by its complete
        identity within the catalog and schema it states: its name, and its signature
        where it has one. An object both reads state is one node, the schema read's.
        Each read is carried once by typed identity, and the whole collection is then
        ordered as one: by name ignoring case, the exact name, then the identity. Where no
        inventory was read, the schema read's order is its own. An object is only ever
        drawn under a schema the connection listed, and only where its kind is admitted:
        this answers for one such place.
        """
        if collection in _INVENTORY_COLLECTIONS:
            return self._inventory_entries(
                inventory, collection, catalog, None if collection in _CATALOG_KINDS else schema)
        read = _resolved(list((state or {}).get(collection) or []))[0]
        if not inventory or collection not in _MEMBER_TYPE:
            return read
        known = {_typed(one) for one in read}
        added = [one for one in self._inventory_entries(inventory, collection, catalog, schema)
                 if _typed(one) not in known]
        return _by_identity(read + added)

    def _report(
        self, state: Any, inventory: Any, collection: str, catalog: str, schema: str,
    ) -> None:
        """Say where the schema read and the inventory disagree about one kind (#3117).

        Nothing is dropped for it: the objects of both are drawn, and the disagreement
        is said, so a stale read is seen rather than silently merged. Said only where
        both reads were made -- an unavailable or empty inventory contradicts nothing
        -- and, of what the schema read holds that the inventory does not list, only
        for a schema the inventory states something of.
        """
        if not inventory:
            return
        _say_repeats(f"Schema read of {catalog}.{schema}", collection,
                     _resolved(list((state or {}).get(collection) or []))[1])
        read = {_typed(one) for one in (state or {}).get(collection) or []}
        stated = {_typed(one) for one in self._inventory_entries(
            inventory, collection, catalog, schema)}
        for name, signature in sorted(stated - read):
            _logger.warning(
                "Inventory lists %s %s.%s%s that the schema read of %s.%s does not hold; "
                "it is drawn", collection, schema, name, f"({signature})" if signature else "",
                catalog, schema)
        if self._inventory_states(inventory, catalog, schema):
            for name, signature in sorted(read - stated):
                _logger.warning(
                    "Schema read of %s.%s holds %s %s%s that the inventory does not list; "
                    "it is drawn", catalog, schema, collection, name,
                    f"({signature})" if signature else "")
        if collection == "tables":
            tables = {name for name, _signature in read | stated}
            views = {_typed(one)[0] for one in self._held_entries(
                state, inventory, "views", catalog, schema)}
            for name in sorted(tables & views):
                _logger.warning(
                    "%s.%s is stated as both a table and a view; both are drawn", schema, name)

    def _inventory_states(self, inventory: Any, catalog: str, schema: str) -> bool:
        """Whether the inventory lists any object in this schema: it knows the schema."""
        return any(
            str((one.get("identity") or {}).get("catalog") or "") == catalog
            and str((one.get("identity") or {}).get("schema") or "") == schema
            for kind, entries in (inventory or {}).items() if kind != "schemas"
            for one in entries
        )

    def _report_schemas(self, state: Any, inventory: Any, catalog: str) -> None:
        """Say where the connection's schema listing and the inventory's schemas differ.

        The listing is the boundary of what is drawn -- the inventory never adds a
        schema -- so a schema only the inventory states is said and not drawn.
        """
        if not (inventory or {}).get("schemas"):
            return
        listed = {str(one.get("name") or "") for one in (state or {}).get("schemas") or []
                  if not catalog or str(one.get("catalog") or "") == catalog}
        stated = {
            str((one.get("identity") or {}).get("schema") or one.get("name") or "")
            for one in inventory["schemas"]
            if not catalog or str((one.get("identity") or {}).get("catalog") or "") == catalog
        }
        for name in sorted(stated - listed):
            _logger.warning(
                "Inventory lists schema %s that the connection's schema listing does not "
                "hold; it is not drawn", name)
        for name in sorted(listed - stated):
            _logger.warning(
                "Connection lists schema %s that the inventory does not; it is drawn", name)

    def _collections(
        self, configured: dict[str, Any], state: Any, inventory: Any = None,
    ) -> list[dict[str, Any]]:
        """The collections one schema offers.

        The kinds are the canonical object types -- tables, views, procedures,
        functions -- and a kind appears when the schema read holds one
        (backlog 720). No provider capability is asked: what a provider cannot
        hold, its schema read holds none of. After them come the kinds the
        INVENTORY holds for this schema (#3117), in their declared order, on
        the same terms: a kind appears when its read holds one.

        ``allowed_collections`` NARROWS that answer where a root declares one.
        It is a restriction and never a grant: a kind the schema holds none of
        cannot be admitted by naming it. Absent -- which every root carries
        today -- the answer is exactly what it has always been.

        Inherited like every other configuration key, so a root states it once
        and each level below carries it forward.

        Raises:
            ConfigError: When the restriction names a kind that is not a
                collection. A mistyped root fails where it is configured rather
                than rendering a tree quietly missing a level.
        """
        allowed = _allowed_collections(configured)
        catalog = str(configured.get("catalog") or "")
        schema = str(configured.get("schema") or "")
        made: list[dict[str, Any]] = []
        for kind, label in _COLLECTIONS:
            if allowed is not None and kind not in allowed:
                continue
            # The read a kind is answered from is what this heading's children are
            # read from, so a kind it holds none of would be a folder that opens on
            # nothing.
            if not self._held_entries(state, inventory, kind, catalog, schema):
                continue
            made.append(self._branch(
                label, {**configured, "collection": kind}, kind,
            ))
        return made

    def _catalog_collections(
        self, configured: dict[str, Any], inventory: Any, catalog: str,
    ) -> list[dict[str, Any]]:
        """The collections one catalog offers beside its schemas (#3117).

        Objects named in a catalog and in no schema: extensions, languages,
        access methods and event triggers, each only where the inventory holds
        one the catalog states. The heading names its catalog, so it is the same
        whether the catalog level is drawn or removed. A connection with no
        catalog has none to offer: what is named at the server is the server's
        and is never drawn beneath a catalog.
        """
        if not catalog:
            return []
        allowed = _allowed_collections(configured)
        return [
            self._branch(label, {**configured, "catalog": catalog, "collection": kind}, kind)
            for kind, label in _CATALOG_COLLECTIONS
            if (allowed is None or kind in allowed)
            and self._inventory_entries(inventory, kind, catalog)
        ]

    def _inventory_entries(
        self, inventory: Any, kind: str, catalog: str, schema: str | None = None,
    ) -> list[dict[str, Any]]:
        """The inventory's objects of one kind that sit where they are asked for (#3117).

        An object is placed by what its own identity states -- its catalog, and for a
        schema's objects its schema -- never by where it was reached from, so an object
        of another catalog or schema is never relabelled as this one's. ``schema`` None
        asks for the catalog's own.
        """
        return [
            entry for entry in (inventory or {}).get(kind) or []
            if str((entry.get("identity") or {}).get("catalog") or "") == catalog
            and (schema is None
                 or str((entry.get("identity") or {}).get("schema") or "") == schema)
        ]

    def _inventory_objects(
        self, configured: dict[str, Any], inventory: Any, collection: str,
    ) -> list[dict[str, Any]]:
        """One inventory kind's members, as they are listed (#3117).

        A materialized view is a relation, so it is built as one -- and offers what
        is attached to it. The other members are leaves. Their declared clicks
        read the same address fields as a relation's.
        """
        catalog = str(configured.get("catalog") or "")
        schema = None if collection in _CATALOG_KINDS else str(configured.get("schema") or "")
        entries = _by_identity(self._inventory_entries(inventory, collection, catalog, schema))
        if collection == "materialized_views":
            return [self._relation_record(configured, entry, collection, inventory)
                    for entry in entries]
        return [
            self._leaf(self._inventory_label(entry, collection), _INVENTORY_MEMBER_TYPE[collection],
                       entry.get("subject_reference"))
            for entry in entries
        ]

    def _inventory_label(self, entry: dict[str, Any], collection: str) -> str:
        """What one inventory member reads as: its name, and for an aggregate its signature.

        Two aggregates share a name and differ only in their arguments, which are part
        of their identity, so the label states them: ``tally(int)``. Every other kind
        is told by its name.
        """
        label = self._object_label(entry)
        signature = str((entry.get("identity") or {}).get("signature") or "")
        return f"{label}({signature})" if collection == "aggregates" and signature else label

    def _relation_record(
        self, configured: dict[str, Any], entry: dict[str, Any], collection: str,
        inventory: Any,
    ) -> dict[str, Any]:
        """A relation only the inventory holds, claiming the children it holds and no more.

        It is built as any object is, but nothing indexes it for what it depends on, so
        it opens into what is attached to it and into nothing else: whether it has
        children is whether any are held.
        """
        record = self._object_record(configured, entry, collection)
        record.update(self._identity(entry["subject_reference"]))
        record["has_children"] = bool(
            self._structure_headings(record["tree_configuration"], None, inventory))
        return record

    def _objects(
        self,
        configured: dict[str, Any],
        state: Any,
        collection: str,
        inventory: Any = None,
    ) -> list[dict[str, Any]]:
        """One collection's objects, as they were constructed.

        A relation arrives already declaring what clicking it means and holding
        the authorization for it. Both are carried exactly as they came: this
        signs nothing and names no action of its own. After the schema read's come
        the objects only the inventory states of the kind (#3117).
        """
        return [
            self._object_record(configured, entry, collection)
            for entry in self._held_entries(
                state, inventory, collection, str(configured.get("catalog") or ""),
                str(configured.get("schema") or ""))
        ]

    def _object_record(
        self,
        configured: dict[str, Any],
        entry: dict[str, Any],
        collection: str,
        suffix: str = "",
    ) -> dict[str, Any]:
        """One database object, however it was arrived at.

        The single construction. A dependency result is the same object as the
        one reached by browsing -- same identity, same payload, same actions,
        same children -- because it is built here from the same entry the
        schema read produced, never assembled from index columns. The index
        says WHICH object; this says what an object is.
        """
        return {
            "row_type": "node",
            "source_id": self._addressed(configured, entry, collection),
            "node_type": _member_type(collection),
            "label": self._object_label(entry) + suffix,
            # No longer terminal: an object offers what it depends on and what
            # uses it, both answered from the index.
            "has_children": True,
            "is_enabled": True,
            "refreshable": False,
            "tree_object_key": DATABASE_SOURCE,
            "tree_configuration": self._addressed(configured, entry, collection),
            "catalog": configured.get("catalog"),
            # The object's own reference, as it stated it (#2181).
            "subject_reference": entry.get("subject_reference"),
            **self._identity(entry),
            # The row's tree.subject_panel key (#1240): what this object opens as.
            **({"subject_key": f"database.{_MEMBER_TYPE[collection]}"}
               if collection in _MEMBER_TYPE else {}),
        }

    # -- what an object is made of ----------------------------------------------

    def _structured(
        self, configured: dict[str, Any], state: Any, inventory: Any = None,
    ) -> dict[str, Any] | None:
        """The object's own entry in its schema's read, or None where it has none.

        Found by the identity the object carries, signature included, in the
        same read the object itself was built from -- or, for a kind only the
        inventory holds (a materialized view), in the inventory's. What the
        inventory attaches to it (#3117) is then added to the entry.
        """
        object_type = str(configured.get("object_type") or "")
        collection = _COLLECTION_OF.get(object_type, object_type)
        name = str(configured.get("object") or "")
        signature = str(configured.get("signature") or "")
        catalog = str(configured.get("catalog") or "")
        schema = str(configured.get("schema") or "")
        entry = self._entry_for(
            {collection: self._held_entries(state, inventory, collection, catalog, schema)},
            collection, name, signature)
        if entry is None:
            return None
        if collection not in _RELATION_KINDS:
            # A routine is not a relation: what the inventory attaches to a relation of its
            # name is not attached to it, whatever the two share (#3117 review).
            return entry
        if not inventory or self._owner_kind(
                state, inventory, catalog, schema, name) != collection:
            # What the inventory attaches belongs to one relation: the kind it states the
            # relation as. A relation of the same name read as another kind is not it, and
            # an inventory that is empty or unavailable attaches nothing. What the schema
            # read itself holds is reconciled all the same: its contradictions are said
            # and settled whether or not an inventory is there to add to it.
            return self._with_attached(entry, None, catalog, schema, name)
        return self._with_attached(entry, inventory, catalog, schema, name)

    def _owner_kind(
        self, state: Any, inventory: Any, catalog: str, schema: str, name: str,
    ) -> str | None:
        """The one kind of relation that owns what the inventory attaches to this name (#3117).

        A child states its table's name and not its kind, so the owner is the kind the
        inventory itself states the relation as; where the inventory does not list the
        relation, the kind the schema read holds it as. Where that is more than one kind
        the owner is ambiguous: it is said, and the child is attached to none of them
        rather than to every one.
        """
        stated = sorted(
            kind for kind in _RELATION_KINDS
            if any(_typed(one)[0] == name
                   for one in self._inventory_entries(inventory, kind, catalog, schema)))
        kinds = stated or sorted(
            kind for kind in ("tables", "views")
            if any(_typed(one)[0] == name for one in (state or {}).get(kind) or []))
        if len(kinds) == 1:
            return kinds[0]
        if kinds:
            _logger.warning(
                "%s.%s is stated as %s by %s; the owner of what is attached to it is "
                "ambiguous, so none is attached", schema, name, " and ".join(kinds),
                "the inventory" if stated else "the schema read")
        return None

    def _with_attached(
        self, entry: dict[str, Any], inventory: Any, catalog: str, schema: str, name: str,
    ) -> dict[str, Any]:
        """The object's entry, with what the inventory attaches to it (#3117).

        Its triggers, rules and policies, and the indexes, keys and constraints the
        inventory lists for it. A child is its table and its name, so the same name is the
        same child: each read is carried once, a contradiction between repeated definitions
        is said and settled the same way whatever order they came in, and where the two
        reads state one child the schema read's -- the richer read -- is kept. A constraint
        is looked for across the groups it is listed in -- primary key, foreign keys, other
        constraints -- because a table has one constraint of a name whatever its kind:
        where the reads state it as two kinds, or state a key's columns or a foreign key's
        target differently, the disagreement is said and the schema read's is drawn. A
        constraint of a kind no group names stays out of every group, which is what
        ``_constraint_groups`` makes of it.
        """
        where = f"Schema read of {schema}.{name}"

        def attached(kind: str) -> list[dict[str, Any]]:
            """The inventory's objects of one kind that belong to this relation."""
            return _resolved([
                one for one in self._inventory_entries(inventory, kind, catalog, schema)
                if (one.get("identity") or {}).get("table") == name
            ])[0]

        def read(key: str) -> list[dict[str, Any]]:
            """The object's own list of one kind, each child once."""
            kept, repeats = _resolved(list(entry.get(key) or []))
            _say_repeats(where, key, repeats)
            return kept

        indexes = read("indexes")
        known_indexes = {_typed(one)[0]: one for one in indexes}
        for one in _by_identity(attached("indexes")):
            held = known_indexes.get(_typed(one)[0])
            if held is None:
                indexes.append(one)
            else:
                self._report_differences("index", schema, name, held, one)

        read_key = entry.get("primary_key")
        groups: dict[str, list[dict[str, Any]]] = {
            "primary_key": [read_key] if read_key else [],
            "foreign_keys": read("foreign_keys"),
            "constraints": read("constraints"),
        }
        owners: dict[str, tuple[str, dict[str, Any]]] = {}
        for group, held_ones in groups.items():
            for one in held_ones:
                kind = _constraint_kind(group, one)
                known = owners.setdefault(_typed(one)[0], (kind, one))
                if known[0] != kind:
                    _logger.warning(
                        "%s states constraint %s as %s and as %s; both are drawn", where,
                        _typed(one)[0], known[0], kind)
        for stated_kind, group in (("primary_keys", "primary_key"),
                                   ("foreign_keys", "foreign_keys"),
                                   ("constraints", "constraints")):
            for one in _by_identity(attached(stated_kind)):
                self._admit_constraint(groups, owners, group, one, where, (schema, name))
        return {
            **entry,
            "indexes": indexes,
            "foreign_keys": groups["foreign_keys"],
            "constraints": groups["constraints"],
            "primary_key": next(iter(groups["primary_key"]), None),
            "triggers": attached("triggers"),
            "rules": attached("rules"),
            "policies": attached("policies"),
        }

    def _admit_constraint(
        self, groups: dict[str, list[dict[str, Any]]],
        owners: dict[str, tuple[str, dict[str, Any]]], group: str, one: dict[str, Any],
        where: str, owner: tuple[str, str],
    ) -> None:
        """Add one inventory constraint where the table holds none of its name.

        Where it holds one -- the schema read's, or one the inventory stated before this
        in the order primary key, foreign keys, other constraints -- the held one stays.
        Said when the two are of different kinds, or state different columns or targets.
        """
        name, kind = _typed(one)[0], _constraint_kind(group, one)
        if group == "primary_key" and groups["primary_key"]:
            held = groups["primary_key"][0]
            if _typed(held)[0] != name:
                _logger.warning(
                    "%s states primary key %s and the inventory %s; the first is drawn",
                    where, _typed(held)[0], name)
            else:
                self._report_differences("primary key", *owner, held, one)
            return
        known = owners.get(name)
        if known is None:
            owners[name] = (kind, one)
            groups[group].append(one)
        elif known[0] != kind:
            _logger.warning(
                "%s states constraint %s as %s and the inventory as %s; the first is drawn",
                where, name, known[0], kind)
        else:
            self._report_differences(kind, *owner, known[1], one)

    def _report_differences(
        self, kind: str, schema: str, table: str, held: dict[str, Any], stated: dict[str, Any],
    ) -> None:
        """Say what two reads state differently of one child, where both state it.

        What only one read states is not a difference: the inventory lists children without
        their columns, and that is not a disagreement with a read that has them.
        """
        differing = [
            f"{field} {_shown(held[field])} against {_shown(stated[field])}"
            for field in ("columns", "referenced_schema", "referenced_table",
                          "referenced_columns")
            if held.get(field) and stated.get(field) and held[field] != stated[field]
        ]
        if differing:
            _logger.warning(
                "Schema read of %s.%s and the inventory state %s %s differently (%s); the "
                "schema read's is drawn", schema, table, kind, _typed(held)[0],
                "; ".join(differing))

    def _structure_headings(
        self, configured: dict[str, Any], state: Any, inventory: Any = None,
    ) -> list[dict[str, Any]]:
        """The structural collections this object has, each only where non-empty.

        A heading over nothing would claim children the object does not have.
        """
        entry = self._structured(configured, state, inventory)
        if entry is None:
            return []
        present = {
            "columns": bool(entry.get("columns")),
            "parameters": bool(entry.get("parameters")),
            "indexes": bool(entry.get("indexes")),
            "constraints": any(self._constraint_groups(entry).values()),
            "triggers": bool(entry.get("triggers")),
            "rules": bool(entry.get("rules")),
            "policies": bool(entry.get("policies")),
        }
        return [
            self._branch(label, {**configured, "structure": key}, node_type)
            for key, label, node_type in _STRUCTURES
            if present.get(key)
        ]

    def _structure(
        self, configured: dict[str, Any], state: Any, structure: str, inventory: Any = None,
    ) -> list[dict[str, Any]]:
        """One structural level beneath an object.

        Columns and parameters keep their declared ordinal position.
        Everything else listed by name is listed ignoring case, with
        the raw name settling a tie.
        """
        entry = self._structured(configured, state, inventory) or {}
        groups = self._constraint_groups(entry)
        if structure in _ATTACHED_MEMBER_TYPE:
            return [
                self._leaf(str(one.get("name") or ""), _ATTACHED_MEMBER_TYPE[structure],
                           one.get("subject_reference"))
                for one in _by_name(entry.get(structure) or [])
            ]
        if structure == "parameters":
            parameters = sorted(
                entry.get("parameters") or [], key=lambda one: int(one.get("ordinal") or 0),
            )
            return [
                self._leaf(
                    "  ".join(str(one.get(key) or "") for key in ("name", "type", "mode")).strip(),
                    "parameter", one.get("subject_reference"),
                )
                for one in parameters
            ]
        if structure == "columns":
            columns = sorted(
                entry.get("columns") or [], key=lambda one: int(one.get("ordinal") or 0),
            )
            return [
                self._leaf(
                    f"{one.get('name') or ''}  {one.get('type') or ''}".rstrip(),
                    "column", one.get("subject_reference"),
                )
                for one in columns
            ]
        if structure == "indexes":
            return [
                self._leaf(
                    f"{self._named_columns(one)}{' unique' if one.get('unique') else ''}",
                    "index", one.get("subject_reference"),
                )
                for one in _by_name(entry.get("indexes") or [])
            ]
        if structure == "constraints":
            return [
                self._branch(label, {**configured, "structure": key}, node_type)
                for key, label, node_type in _CONSTRAINT_GROUPS
                if groups.get(key)
            ]
        if structure in groups:
            return [
                self._leaf(
                    self._constraint_label(structure, one),
                    _CONSTRAINT_TYPE[structure], one.get("subject_reference"),
                )
                for one in _by_name(groups[structure])
            ]
        return []

    def _constraint_groups(self, entry: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        """The object's constraints, by the group each is listed under."""
        key = entry.get("primary_key")
        constraints = list(entry.get("constraints") or [])
        return {
            "primary_key": [key] if key else [],
            "foreign_keys": list(entry.get("foreign_keys") or []),
            "unique": [one for one in constraints if one.get("kind") == "unique"],
            "checks": [one for one in constraints if one.get("kind") == "check"],
        }

    def _constraint_label(self, group: str, one: dict[str, Any]) -> str:
        """What one constraint reads as: its name, and the columns it holds."""
        if group == "checks":
            return str(one.get("name") or "")
        if group == "foreign_keys":
            table = str(one.get("referenced_table") or "")
            if not table:
                return self._named_columns(one)
            schema = str(one.get("referenced_schema") or "")
            target = f"{schema}.{table}" if schema else table
            referenced = [str(column) for column in one.get("referenced_columns") or []]
            if referenced:
                target = f"{target}({', '.join(referenced)})"
            return f"{self._named_columns(one)} → {target}"
        return self._named_columns(one)

    def _named_columns(self, one: dict[str, Any]) -> str:
        """A name and the columns it covers, as `name (a, b)`; the name alone where none are held.

        An object the inventory lists states no columns, and a label claiming it covers
        none -- ``name ()`` -- would say what the read did not (#3117 review).
        """
        name = str(one.get("name") or "")
        columns = [str(column) for column in one.get("columns") or []]
        return f"{name} ({', '.join(columns)})" if columns else name

    def _leaf(self, label: str, node_type: str,
              reference: dict[str, Any] | None = None) -> dict[str, Any]:
        """A non-expandable member. Its declared actions read its own address (#3128)."""
        return {
            "subject_reference": reference,
            **(self._identity(reference) if reference is not None else {}),
            "row_type": "node",
            "node_type": node_type,
            "label": label,
            "has_children": False,
            "is_enabled": True,
            "selectable": False,
            "refreshable": False,
            "tree_object_key": None,
            "tree_configuration": {},
        }

    # -- what an object depends on, and what uses it ----------------------------

    def _relationships(
        self, ctx: Any, configured: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """The dependency readings this object actually has.

        A heading appears only where there is something beneath it. An empty
        ``Depends On`` would say this object needs nothing, which is a claim the
        index may simply not be in a position to make.
        """
        if not self._indexed(ctx, configured):
            # Said outright, because an absent heading would read as "this
            # object needs nothing", and the honest answer is that nobody has
            # looked. Not indexed and no dependencies are different answers.
            return [self._status("Not in the published database index")]
        made: list[dict[str, Any]] = []
        for key, label, reverse in _RELATIONSHIPS:
            if not self._related_rows(ctx, configured, reverse):
                continue
            made.append(self._branch(
                label,
                {**configured, "relationship": key},
                _RELATIONSHIP_TYPE,
            ))
        if made:
            return made
        # Indexed, analysed, and genuinely standing alone. Said rather than
        # left blank: an object offers this level, so returning nothing would
        # make it claim children it does not have -- and the reader could not
        # tell that from a failure to answer.
        return [self._status("No dependencies recorded in the index")]

    def _status(self, label: str) -> dict[str, Any]:
        """One node that reports what the index knows, not a thing in it."""
        return {
            "row_type": "node",
            "node_type": _INDEX_STATUS_TYPE,
            "label": label,
            "has_children": False,
            "is_enabled": True,
            "selectable": False,
            "refreshable": False,
            "tree_object_key": None,
            "tree_configuration": {},
        }

    def _indexed(self, ctx: Any, configured: dict[str, Any]) -> bool:
        """Whether the index has ever seen this object.

        The browsed connection may be any database; the index was published
        about a particular one. So an object being absent here is ordinary, and
        it is the difference between "nothing depends on this" and "nobody
        looked".
        """
        return _indexed_object(configured).is_indexed(_index_control(ctx))

    def _result_groups(
        self, ctx: Any, configured: dict[str, Any], relationship: str,
    ) -> list[dict[str, Any]]:
        """What kinds of thing answer this reading.

        Database objects today. Code belongs here too and is deferred: the
        bridge that resolves a code symbol to a routine is not published yet,
        and a heading with nothing under it would misstate that as "no code".
        """
        made: list[dict[str, Any]] = []
        if self._related_rows(ctx, configured, self._reverse(relationship)):
            made.append(self._branch(
                "Database Objects",
                {**configured, "results": "database"},
                _DATABASE_RESULT_TYPE,
            ))
        # Code appears under the INCOMING reading only. Code reaches a database
        # object; a database object does not reach code, so offering it under
        # Depends On would be a heading that can never have anything in it.
        if relationship == "used" and self._bridge_rows(ctx, configured):
            made.append(self._branch(
                "Code",
                {**configured, "results": "code"},
                _CODE_RESULT_TYPE,
            ))
        return made

    def _related(
        self, ctx: Any, configured: dict[str, Any], relationship: str,
    ) -> list[dict[str, Any]]:
        """The related objects, as the database objects they actually are.

        The index answers WHICH objects, by identity. Each one is then read
        from the database the same way browsing reads it, and built by the same
        constructor -- so it arrives with its real statement and definition,
        and opens in the Workbench exactly as it does when reached through its
        schema.

        Synthesising the record from index columns instead is what made a table
        unopenable: the index holds no definition for a relation, so the row
        carried neither a statement nor a DDL and the open refused it. The
        object model has both; it just had to be asked.
        """
        connection = str(configured.get("connection") or "")
        catalog = str(configured.get("catalog") or "")
        held: dict[str, dict[str, Any]] = {}
        made: list[dict[str, Any]] = []

        for relation in self._related_rows(ctx, configured, self._reverse(relationship)):
            schema_name, name, signature, kind = (
                relation.schema, relation.name, relation.signature, relation.reference_kind,
            )
            object_type = relation.object_type
            collection = _COLLECTION_OF.get(object_type, object_type)
            if schema_name not in held:
                held[schema_name] = schema_projection(load_database_schema(
                    ctx, connection, catalog, schema_name,
                ))
            entry = self._entry_for(held[schema_name], collection, name, signature)
            if entry is None:
                # In the index and not in the database: the publication is
                # older than the schema. Said, because silently dropping it
                # would make the graph look complete when it is stale.
                made.append(self._status(
                    f"{schema_name}.{name} is in the index and not in the database"
                ))
                continue
            made.append(self._object_record(
                {**configured, "schema": schema_name}, entry, collection,
                suffix=f"  ({kind})",
            ))
        return made

    def _entry_for(
        self, objects: Any, collection: str, name: str, signature: str,
    ) -> dict[str, Any] | None:
        """One object out of a schema read, matched on its full identity.

        Signature included, because two overloads share a name and differ only
        here. A match on name alone would hand back whichever came first.
        """
        for entry in (objects or {}).get(collection) or []:
            identity = dict(entry.get("identity") or {})
            if str(identity.get("name") or entry.get("name") or "") != name:
                continue
            if str(identity.get("signature") or "") == signature:
                return entry
        return None

    # -- what code reaches this object, and through which mapping ---------------

    def _code_level(
        self, ctx: Any, configured: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """One of the three levels beneath Code, by what the record names.

        Mappings -> installation -> map -> symbol. The installation and the map
        are levels of their own rather than a flattened label because the
        resolution IS installation-specific: the same binding reaches a
        different routine under a different installation, and burying that in a
        caption would hide the one thing the bridge exists to make visible.
        """
        rows = self._bridge_rows(ctx, configured)
        installation = str(configured.get("bridge_installation") or "")
        map_name = str(configured.get("bridge_map") or "")

        if str(configured.get("bridge") or "") == "mappings" and not installation:
            return [
                self._branch(
                    name,
                    {**configured, "bridge_installation": name},
                    _BRIDGE_INSTALLATION_TYPE,
                )
                for name in sorted({reach.installation for reach in rows})
            ]

        if not installation:
            # Only "Mappings" today. Direct Access belongs here too and has no
            # fact source: measured across 243 objects, code never names a
            # database object. The slot is the structure's, not a branch to
            # build before something fills it.
            return [self._branch(
                "Mappings", {**configured, "bridge": "mappings"},
                _RELATIONSHIP_TYPE,
            )] if rows else []

        if not map_name:
            return [
                self._branch(
                    name,
                    {**configured, "bridge_map": name},
                    _BRIDGE_INSTALLATION_TYPE,
                )
                for name in sorted({reach.map_name for reach in rows
                                    if reach.installation == installation})
            ]

        return [
            self._code_record(reach)
            for reach in rows
            if reach.installation == installation and reach.map_name == map_name
        ]

    def _code_record(self, reach: IndexedCodeReach) -> dict[str, Any]:
        """One code symbol, as the module record the code tree already uses.

        node_type 'module' because tree.node_type_action already declares
        module -> open_file reading source_root and relative_path. Nothing new
        is registered and no action is named here.

        The LABEL is the symbol; the clickthrough is its file. Several methods
        of one class open the same module, and the label is what tells them
        apart -- 'symbol' carries no action of its own, so collapsing them to
        the file would lose the only thing that distinguishes them.
        """
        repository, relative_path, qualified, binding = (
            reach.repository_key, reach.relative_path, reach.qualified_name,
            reach.binding_name,
        )
        return {
            "row_type": "node",
            "node_type": "module",
            "label": f"{qualified}  ({binding})",
            "has_children": False,
            "is_enabled": True,
            "refreshable": False,
            "tree_object_key": None,
            "tree_configuration": {},
            "source_root": _SOURCE_ROOT,
            # The repository leads, as it does in the code tree's own paths.
            "relative_path": f"{repository}/{relative_path}",
        }

    def _bridge_rows(
        self, ctx: Any, configured: dict[str, Any],
    ) -> tuple[IndexedCodeReach, ...]:
        """Code that reaches this object through a mapping, in one read.

        Read once per level and filtered in memory: the levels beneath Code are
        groupings of the same answer, and asking again for each would be the
        same question three times.
        """
        return _indexed_object(configured).reached_by_code(_index_control(ctx))

    def _related_rows(
        self, ctx: Any, configured: dict[str, Any], reverse: bool,
    ) -> tuple[IndexedRelation, ...]:
        """One direction of one object's edges, read from the index.

        Read through the connection the Console reads its own projections
        through, never the browsed one: the browsed connection may be any
        database, and the index was published about a particular one.

        An object the index has never seen returns nothing here, and that is
        why no heading is offered for it -- "not indexed" and "no dependencies"
        must not read the same, and an absent heading says the first.
        """
        return _indexed_object(configured).related(_index_control(ctx), reverse=reverse)

    def _reverse(self, relationship: str) -> bool:
        """Which way a named reading asks."""
        for key, _label, reverse in _RELATIONSHIPS:
            if key == relationship:
                return reverse
        return False

    def _addressed(
        self, configured: dict[str, Any], entry: dict[str, Any], collection: str,
    ) -> dict[str, Any]:
        """How one object is addressed once it owns what is beneath it.

        A root's restriction is carried on, where it declares one: what the root may draw
        is as true beneath an object as above it, and an object that forgot it would draw
        what the root was declared not to (#3117).
        """
        identity = dict(entry.get("identity") or {})
        return {
            **{k: v for k, v in configured.items()
               if k in ("connection", "catalog", ALLOWED_COLLECTIONS)},
            "schema": str(configured.get("schema") or ""),
            "object": str(identity.get("name") or entry.get("name") or ""),
            "object_type": _member_type(collection),
            "signature": str(identity.get("signature") or ""),
        }

    # -- shaping ----------------------------------------------------------------

    def _branch(
        self,
        label: str,
        configuration: dict[str, Any],
        node_type: str,
    ) -> dict[str, Any]:
        """One level that opens into another, carrying its source forward.

        It refuses the selection, as every other heading in the tree does. The
        contract is stated where selection is decided: Applications, Workflows,
        Pipelines, Run History, Tools, the File Manifest and the database
        collections all declare it. Opening one is expanding it, and selecting
        it would say nothing for anything to respond to. Its icon is its node
        type's (#1326): no producer names one.
        """
        return {
            "row_type": "node",
            "source_id": configuration,
            "node_type": node_type,
            "label": label,
            "has_children": True,
            "is_enabled": True,
            "refreshable": False,
            "tree_object_key": DATABASE_SOURCE,
            "tree_configuration": configuration,
        }

    def _object_label(self, entry: dict[str, Any]) -> str:
        """What one object reads as.

        Carry the owning object's label. Other objects already supply their
        name through their canonical identity. No routine formatting belongs here.
        """
        identity = dict(entry.get("identity") or {})
        return str(entry.get("label") or identity.get("name") or "")

    def _identity(self, entry: dict[str, Any]) -> dict[str, Any]:
        """What this object is addressed by.

        The schema read and inventory supply the record fields. A subject's
        schema is the record's schema_name, as for tables and routines.
        The declaration in ``tree.node_type_action`` selects the fields it needs.

        ``ddl`` is among them because the object already has it: the schema
        reader asks the adapter for it once, when the object is built. Dropping
        it here would mean an action had to go and fetch a value the row was
        holding a moment earlier.
        """
        fields = {
            field: entry[field]
            for field in ("connection", "catalog", "schema_name", "table", "name", "signature",
                          "scope", "statement", "ddl")
            if field in entry
        }
        if "schema" in entry:
            fields["schema_name"] = entry["schema"]
        return fields


#: The headings beneath a database object: a dependency reading (and the code
#: bridge's Mappings), its database and code result kinds, and the bridge's
#: installation and map levels. Each is its own node type, so each carries its own
#: icon alias (#1326). All expand and refuse selection, like every other heading.
_RELATIONSHIP_TYPE = "relationship_group"
_DATABASE_RESULT_TYPE = "database_result_group"
_CODE_RESULT_TYPE = "code_result_group"
_BRIDGE_INSTALLATION_TYPE = "bridge_installation_group"

#: A node that reports the INDEX's coverage rather than a thing in the
#: database. NEW VOCABULARY, and deliberate: without it, an object the index
#: has never seen is indistinguishable from one that genuinely depends on
#: nothing, which is the negative-trust failure this estate keeps paying for.
_INDEX_STATUS_TYPE = "index_status"

#: Which collection an object type belongs to. The reverse of _MEMBER_TYPE, which
#: maps the collection to the member. A materialized view is the one inventory kind
#: that is itself a relation, so the one that can be reached as an object.
_COLLECTION_OF = {
    "table": "tables", "view": "views",
    "procedure": "procedures", "function": "functions",
    "materialized_view": "materialized_views",
}

#: What each level *is*. The plural names the heading, the singular one of its
#: members -- the convention the collection keys already follow. A provider heading
#: and the connections beneath it stand above the catalogs (#1624).
_PROVIDER_TYPE = "database_provider"
_CONNECTION_TYPE = "database"
_CATALOG_TYPE = "catalog"
_SCHEMA_TYPE = "schema"
_MEMBER_TYPE = {
    "tables": "table",
    "views": "view",
    "procedures": "procedure",
    "functions": "function",
}

#: What an object is made of, in the order its headings are listed: (key, label,
#: node type). Each heading is its own node type, which carries its icon alias
#: (#1326); each expands and refuses selection, like every other heading. Each
#: appears only where the object has some.
_STRUCTURES = (
    ("columns", "Columns", "column_group"),
    ("parameters", "Parameters", "parameter_group"),
    ("indexes", "Indexes", "index_group"),
    ("constraints", "Constraints", "constraint_group"),
    # What the inventory attaches to a relation (#3117). Rules are named for what they are
    # -- a rewrite rule -- because the development rules already own the node type `rules`.
    ("triggers", "Triggers", "triggers"),
    ("rules", "Rules", "rewrite_rules"),
    ("policies", "Policies", "policies"),
)

#: What one member of each INVENTORY kind is (#3117): the singular of its heading, which is
#: its own node type and so carries its own icon alias. The heading's node type is the kind.
_INVENTORY_MEMBER_TYPE = {
    "types": "type",
    "sequences": "sequence",
    "temps": "temporary_table",
    "materialized_views": "materialized_view",
    "extended_statistics": "extended_statistic",
    "collations": "collation",
    "conversions": "conversion",
    "text_search_configurations": "text_search_configuration",
    "text_search_dictionaries": "text_search_dictionary",
    "text_search_parsers": "text_search_parser",
    "text_search_templates": "text_search_template",
    "aggregates": "aggregate",
    "extensions": "extension",
    "languages": "language",
    "access_methods": "access_method",
    "event_triggers": "event_trigger",
}

#: What one object attached to a relation is, by the structure heading it hangs from.
_ATTACHED_MEMBER_TYPE = {"triggers": "trigger", "rules": "rewrite_rule", "policies": "policy"}

#: The kinds only the inventory holds: every collection the schema read does not.
_INVENTORY_COLLECTIONS = frozenset(
    kind for kind, _label in _COLLECTIONS + _CATALOG_COLLECTIONS if kind not in _MEMBER_TYPE)

#: The kinds that are relations: the only owners of indexes, keys, constraints, triggers,
#: rules and policies (#3117). A routine of the same name owns none of them.
_RELATION_KINDS = frozenset({"tables", "views", "materialized_views"})

#: The inventory kinds a catalog holds beside its schemas.
_CATALOG_KINDS = frozenset(kind for kind, _label in _CATALOG_COLLECTIONS)

#: Every node type this feeder emits for the inventory (#3117): the headings, then what hangs
#: beneath them. Each is declared in ``tree.node_type`` and aliased in the Console's icons.
INVENTORY_NODE_TYPES: tuple[str, ...] = (
    tuple(kind for kind, _label in _COLLECTIONS + _CATALOG_COLLECTIONS
          if kind in _INVENTORY_COLLECTIONS)
    + tuple(node_type for _key, _label, node_type in _STRUCTURES[4:])
    + tuple(_INVENTORY_MEMBER_TYPE.values())
    + tuple(_ATTACHED_MEMBER_TYPE.values())
)

#: What the traversal holds the connection's inventory under, beside its other reads.
_INVENTORY_KEY = "inventory:"

#: The groups beneath Constraints, in their stated order: (key, label, node type).
_CONSTRAINT_GROUPS = (
    ("primary_key", "Primary Keys", "primary_key_group"),
    ("foreign_keys", "Foreign Keys", "foreign_key_group"),
    ("unique", "Unique", "unique_constraint_group"),
    ("checks", "Checks", "check_constraint_group"),
)

#: What one constraint in each group is.
_CONSTRAINT_TYPE = {
    "primary_key": "primary_key",
    "foreign_keys": "foreign_key",
    "unique": "unique_constraint",
    "checks": "check_constraint",
}


def _by_name(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Entries by name ignoring case, the raw name settling a tie."""
    return sorted(entries, key=lambda one: (
        str(one.get("name") or "").casefold(), str(one.get("name") or ""),
    ))


def _typed(entry: dict[str, Any]) -> tuple[str, str]:
    """What names one object within its schema: its name, and its signature where it has one.

    The catalog and schema are the place the object is looked for in, so within that place
    these two are its complete identity; two overloads differ only in the second.
    """
    identity = dict(entry.get("identity") or {})
    return (str(identity.get("name") or entry.get("name") or ""),
            str(identity.get("signature") or ""))


def _by_identity(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Entries by name ignoring case, the raw name settling a tie, then the identity (#3117).

    Two objects may share a name -- two overloads, two aggregates differing in their
    arguments -- and differ only in what their identity states, which is then what settles
    their order: its signature first, then the rest of it. Read from the identity, so an
    object of either read is ordered by the same answer.
    """
    def order(one: dict[str, Any]) -> tuple[Any, ...]:
        name, signature = _typed(one)
        return (name.casefold(), name, signature, tuple(sorted(
            (str(part), str(value)) for part, value in (one.get("identity") or {}).items())))

    return sorted(entries, key=order)


def _constraint_kind(group: str, one: dict[str, Any]) -> str:
    """What kind of constraint an entry is, by the group it is listed in and what it states."""
    if group == "constraints":
        return str(one.get("kind") or "constraint")
    return {"primary_key": "primary_key", "foreign_keys": "foreign_key"}[group]


def _shown(value: Any) -> str:
    """One stated value as a message shows it."""
    if isinstance(value, (list, tuple)):
        return "(" + ", ".join(str(one) for one in value) + ")"
    return str(value)


def _named(one: dict[str, Any]) -> str:
    """What one entry is called in a message: its name, and its signature where it has one."""
    name, signature = _typed(one)
    return f"{name}({signature})" if signature else name


def _detail(one: dict[str, Any]) -> tuple[int, str]:
    """How one of several conflicting definitions ranks: most stated first, then by content.

    Content is its own canonical serialization, so the same two definitions rank the same
    whichever order they arrived in.
    """
    stated = sum(1 for value in one.values() if value not in (None, "", [], {}, ()))
    return (-stated, json.dumps(one, sort_keys=True, default=str))


def _resolved(
    entries: list[dict[str, Any]],
    key: Callable[[dict[str, Any]], Any] = _typed,
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], int]]]:
    """Entries carried once each by identity, and what was repeated (#3117).

    An identity stated again with the same definition is a repeat. An identity stated with
    different definitions is a contradiction: the definition with the most detail is carried,
    then the least by content, so the choice does not depend on the order the entries came
    in. Both are returned for the caller to say.

    Returns:
        The kept entries, in the order their identities first appeared; and, for each
        identity stated more than once, its first entry and how many distinct definitions it
        was stated with (one for a repeat, more for a contradiction).
    """
    groups: dict[Any, list[dict[str, Any]]] = {}
    for one in entries:
        groups.setdefault(key(one), []).append(one)
    kept: list[dict[str, Any]] = []
    repeats: list[tuple[dict[str, Any], int]] = []
    for group in groups.values():
        distinct = [one for index, one in enumerate(group) if one not in group[:index]]
        if len(group) > 1:
            repeats.append((group[0], len(distinct)))
        kept.append(distinct[0] if len(distinct) == 1 else min(distinct, key=_detail))
    return kept, repeats


def _say_repeats(
    where: str, kind: str, repeats: list[tuple[dict[str, Any], int]],
    label: Callable[[dict[str, Any]], str] = _named,
) -> None:
    """Say what was stated more than once: a repeat, or a contradiction between definitions."""
    for first, definitions in repeats:
        if definitions == 1:
            _logger.warning("%s lists %s %s twice; one node is drawn", where, kind, label(first))
        else:
            _logger.warning(
                "%s lists %s %s with %d conflicting definitions; the one with the most detail "
                "is drawn", where, kind, label(first), definitions)


def _member_type(collection: str) -> str:
    """What one member of a collection is: the schema read's four, else the inventory's (#3117)."""
    return _MEMBER_TYPE.get(collection) or _INVENTORY_MEMBER_TYPE.get(collection, collection)


def _index_control(ctx: Any) -> Any:
    """The shared Control the code index is read through (#541), as the Tree's rows are.

    Never the browsed connection, which may be any database at all and is not
    where the index was published. What the index knows is IndexedDatabaseObject's
    (backlog 696, 729).

    Raises:
        ConfigError: When this runtime has no control database.
    """
    # Imported here, as tree/persisted.py does: the bootstrap reaches the tree package.
    from rey_lib.config.bootstrap import open_shared_control  # noqa: PLC0415

    control = open_shared_control(ctx).shared_control
    if control is None:
        raise ConfigError("The code index is read through Control, and this runtime has no "
                          "control database.")
    return control


def _indexed_object(configured: dict[str, Any]) -> IndexedDatabaseObject:
    """The object a record stands at, as the code index knows it (backlog 729).

    Its natural identity, signature always carried: two overloads differ only
    there, and the index answers each separately.
    """
    return IndexedDatabaseObject(
        schema=str(configured.get("schema") or ""),
        name=str(configured.get("object") or ""),
        object_type=str(configured.get("object_type") or ""),
        signature=str(configured.get("signature") or ""),
    )


# -- the two reads, and the projection that crosses (moved, backlog 1057) ----


def _explorer_connection(ctx: Any, named: str) -> Any:
    """The connection the Database Explorer reads through, as ConnectionOwner holds it (#1626).

    It authenticates as its definition declares: a signed-in-user connection only as
    the signed-in user, never with another identity; an explicitly configured
    saved-credentials connection with its saved login.
    """
    return shared_connection(ctx, named)


def connection_snapshot(ctx: Any, connection: str) -> dict[str, Any]:
    """
    What one configured connection contains.

    What one configured connection contains -- its catalogs and the schemas in
    them -- is the canonical schema object's answer: ``DatabaseSchema.list``
    (backlog 720). Nothing here reaches the provider adapter, names a provider,
    or decides what a provider supports.

    Parameters
    ----------
    ctx : Any
        Finalized installation context.
    connection : str
        The configured connection, by name.

    Returns
    -------
    dict[str, Any]
        ``catalogs`` -- each distinct catalog of the listed schemas, in the
        order first listed -- and ``schemas``, each with the catalog it sits
        in, composed from ``DatabaseSchema.list``.

    Raises
    ------
    ConfigError
        When no connection is named.
    DatabaseError
        When the connection is not configured or cannot be opened, or its
        schemas cannot be listed -- including by a provider that cannot list
        them, which is said, never shown as a database with none.
    """
    named = str(connection or "").strip()
    if not named:
        raise ConfigError("A connection's contents are read on a named connection.")
    try:
        handle = _explorer_connection(ctx, named).handle()
    except Exception as exc:  # noqa: BLE001 -- the database-read boundary (#1057)
        raise DatabaseError(str(exc)) from exc
    try:
        listed = DatabaseSchema.list(handle, named)
    except Exception as exc:  # noqa: BLE001 -- the database-read boundary (#1057)
        raise DatabaseError(str(exc)) from exc
    # The connection is not closed: it is shared and outlives this read.
    return {
        # Each catalog the listed schemas sit in, as the catalog states itself (#2181).
        "catalogs": [{"name": catalog.catalog, "subject_reference": catalog.subject_reference()}
                     for catalog in DatabaseCatalog.of_schemas(listed)],
        # Each schema with the reference it states (#2181).
        "schemas": [{"catalog": schema.catalog, "name": schema.schema,
                     "subject_reference": schema.subject_reference()} for schema in listed],
    }


def load_database_schema(
    ctx: Any,
    connection: str,
    catalog: str,
    schema: str,
) -> DatabaseSchema:
    """Return one schema as the objects it holds.

    Reading a schema into the database objects that describe it is
    :meth:`rey_lib.db.database_objects.DatabaseSchema.read`; this resolves the
    shared connection, turns a failed read into a DatabaseError, and adapts the
    one view the tree is loaded from into ``TreeDataObject``.

    Args:
        ctx: Finalized installation context.
        connection: The configured connection, by name.
        catalog: Which catalog the schema sits in, as the caller knows it.
        schema: The schema to read.

    Raises:
        ConfigError: When no connection is named.
        DatabaseError: When the connection cannot be opened or the schema cannot
            be read. A failed read raises rather than returning a half-built
            schema.
    """
    named = str(connection or "").strip()
    if not named:
        raise ConfigError("A schema is read on a named connection.")

    # Intent before the fallible boundary: which connection and schema, never
    # what comes back. The one place every schema read passes through.
    _logger.debug("Reading schema %s.%s on connection %s", catalog, schema, named)
    try:
        handle = _explorer_connection(ctx, named).handle()
    except Exception as exc:  # noqa: BLE001 -- the database-read boundary (#1057)
        raise DatabaseError(str(exc)) from exc

    try:
        read = DatabaseSchema.read(
            handle, DatabaseSchemaIdentity(connection=named, catalog=catalog, schema=schema))
    except Exception as exc:  # noqa: BLE001 -- the database-read boundary (#1057)
        raise DatabaseError(str(exc)) from exc
    # The connection is not closed: it is shared and outlives this read.

    if schema != TREE_SCHEMA:
        return read
    return replace(read, views=tuple(_as_tree_view(view) for view in read.views))


def load_database_inventory(ctx: Any, connection: str) -> dict[str, list[dict[str, Any]]] | None:
    """Return what one connection's database holds beyond a schema's read (#3117).

    The listing is the canonical inventory read: ``DatabaseObjectListing.read`` on the
    connection the Explorer reads through, once, for the connection's own catalog. It is
    never asked for another catalog, so no object is ever relabelled as another database's;
    each object states the catalog it is in, and is placed by that.

    Args:
        ctx: Finalized installation context.
        connection: The configured connection, by name.

    Returns:
        The objects by kind (``inventory_projection``), or None where the provider cannot
        list its objects -- unavailable, which is not the same answer as none.

    Raises:
        ConfigError: When no connection is named.
        DatabaseError: When the connection cannot be opened or the inventory cannot be
            read. A failed read raises rather than returning a half-built listing.
    """
    named = str(connection or "").strip()
    if not named:
        raise ConfigError("An inventory is read on a named connection.")
    _logger.debug("Reading inventory on connection %s", named)
    try:
        handle = _explorer_connection(ctx, named).handle()
    except Exception as exc:  # noqa: BLE001 -- the database-read boundary (#1057)
        raise DatabaseError(str(exc)) from exc
    try:
        listing = DatabaseObjectListing.read(handle, named)
    except UnsupportedDatabaseCapabilityError:
        return None
    except Exception as exc:  # noqa: BLE001 -- the database-read boundary (#1057)
        raise DatabaseError(str(exc)) from exc
    # The connection is not closed: it is shared and outlives this read.
    return inventory_projection(listing)


def inventory_projection(listing: DatabaseObjectListing) -> dict[str, list[dict[str, Any]]]:
    """Return one listing's objects as the projection that crosses (#3117).

    Args:
        listing: The canonical objects the inventory listed.

    Returns:
        The objects by their kind, each with the identity it states, its name, and the
        reference it states as a subject. Nothing is parsed or built here: every value is
        the object's own answer. A table, view or routine is stated exactly as the schema
        read states it (``schema_projection``), so the one node built from either read is
        built the same way; a schema is stated as what it is and no more -- the connection's
        schema listing is what places schemas. An object listed twice under one typed
        identity is carried once: a repeat is said as a repeat, and two different
        definitions of one identity are said as a contradiction and settled the same way
        whatever order they were listed in (``_resolved``).
    """
    listed: dict[str, list[dict[str, Any]]] = {}
    for held in listing.objects:
        kind = type(held).KIND
        identity = held.identity.to_dict()
        listed.setdefault(kind, []).append({
            **_inventory_entry(held, kind),
            "identity": identity,
            "name": identity.get("name") or identity.get("schema") or "",
            "subject_reference": held.subject_reference(),
        })
    projection: dict[str, list[dict[str, Any]]] = {}
    for kind, entries in listed.items():
        projection[kind], repeats = _resolved(entries, key=_whole_identity)
        _say_repeats("Inventory", kind, repeats, _whole_label)
    return projection


def _whole_identity(one: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """Everything an inventory entry's identity states: what tells one listed object apart."""
    return tuple(sorted((str(part), str(value)) for part, value in one["identity"].items()))


def _whole_label(one: dict[str, Any]) -> str:
    """An inventory entry as a message names it: its identity, most general first."""
    return ".".join(str(value) for value in one["identity"].values() if value)


def _inventory_entry(held: Any, kind: str) -> dict[str, Any]:
    """One listed object's own serialization, shaped as the schema read shapes its kind."""
    if kind in ("tables", "views"):
        return _referenced(held, _opens(held))
    if kind in ("procedures", "functions"):
        return _referenced(held, _addresses(held))
    if kind == "schemas":
        return {}
    return held.to_dict()


def _as_tree_view(view: DatabaseView) -> DatabaseView:
    """The view the tree is loaded from, as TreeDataObject; any other as it is.

    The tree projection arrives as the object it is rather than being
    recognised later by name. Everything else about it is a view's, because it
    is one: it is built from exactly the fields rey_lib read.
    """
    if view.identity.name != TREE_VIEW_NAME:
        return view
    return TreeDataObject(**{field.name: getattr(view, field.name) for field in fields(view)})


def schema_projection(schema: DatabaseSchema) -> dict[str, Any]:
    """Return one schema's objects as the projection that crosses.

    Args:
        schema: The constructed objects.

    Returns:
        The schema's own serialization, with every object carrying what it is
        addressed by. A table and a view also carry the statement that opens
        them -- the select written when they were read. A routine carries one
        where its provider rendered the call, and carries none where it did
        not: opening a routine is a call, and only the provider knows how one
        is written.
    """
    projection = schema.to_dict()
    projection["tables"] = [_referenced(table, _opens(table)) for table in schema.tables]
    projection["views"] = [_referenced(view, _opens(view)) for view in schema.views]
    projection["procedures"] = [
        _referenced(procedure, _addresses(procedure)) for procedure in schema.procedures
    ]
    projection["functions"] = [
        _referenced(function, _addresses(function)) for function in schema.functions
    ]
    return projection


#: The children an object's serialization lists, each a database object stating its own
#: reference (#2181): its keys, indexes and constraints.
_CHILD_LISTS = ("foreign_keys", "indexes", "constraints")


def _referenced(held: Any, addressed: dict[str, str]) -> dict[str, Any]:
    """One object's serialization, with the reference each object in it states (#2181).

    The object's own ``subject_reference``; each member it holds (a column, a
    parameter) its own, the object supplying its identity; each key, index and
    constraint its own. Nothing is built here: every reference is its object's answer.
    """
    entry = {**held.to_dict(), **addressed, "subject_reference": held.subject_reference()}
    members = getattr(held, held.MEMBERS, None) if held.MEMBERS else None
    if members and held.MEMBERS in entry:
        entry[held.MEMBERS] = [
            {**stated, "subject_reference": member.subject_reference(held.identity)}
            for stated, member in zip(entry[held.MEMBERS], members)
        ]
    for key in _CHILD_LISTS:
        children = getattr(held, key, None)
        if children and key in entry:
            entry[key] = [{**stated, "subject_reference": child.subject_reference()}
                          for stated, child in zip(entry[key], children)]
    key = getattr(held, "primary_key", None)
    if key is not None and entry.get("primary_key"):
        entry["primary_key"] = {**entry["primary_key"], "subject_reference": key.subject_reference()}
    return entry


def _addresses(routine: DatabaseProcedure | DatabaseFunction) -> dict[str, str]:
    """What one routine is addressed by.

    A routine keeps its identity nested, because a signature is part of it and a
    relation has none. The tree reads ordinary fields, so the ordinary ones are
    lifted alongside -- the same three a relation carries, under the same names.

    The signature is lifted too (backlog 1102): it is identity, naming the
    routine among its overloads, so a declaration can address exactly this one.
    """
    identity = routine.identity
    addressed = {
        "connection": identity.connection,
        "schema_name": identity.schema,
        "name": identity.name,
        "signature": identity.signature,
    }
    # The statement that opens a routine is the call its provider rendered, as
    # a relation's is the select written when it was read. Carried, never
    # parsed, and omitted entirely where the provider rendered none -- a
    # routine with no statement is addressed by nothing, exactly as a relation
    # with none is.
    if routine.invocation:
        addressed["statement"] = routine.invocation
    return addressed


def _opens(relation: DatabaseTable | DatabaseView) -> dict[str, str]:
    """What one relation is addressed by.

    The identity and nothing else: which action a relation gets, and whether it
    gets one, is the node type's answer through ``tree.node_type_action``. A
    relation with no statement is addressed by nothing, because there is
    nothing to open.
    """
    if not relation.initial_select:
        return {}
    identity = relation.identity
    return {
        "connection": identity.connection,
        "schema_name": identity.schema,
        "name": identity.name,
        "statement": relation.initial_select,
    }
