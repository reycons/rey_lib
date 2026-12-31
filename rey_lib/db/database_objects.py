"""What a database holds, as objects rather than as rows of metadata.

A schema read answers with these: a schema holding tables and views, each table
or view carrying its own identity, what it is made of, the SQL that created it
and the statement that opens it. Everything downstream consumes the object
instead of rediscovering what it describes.

Concrete classes and no marker types. A table is a ``DatabaseTable`` and a
view is a ``DatabaseView`` -- the class says which, so nothing carries a type
discriminator for other code to branch on. What every object with an identity
shares -- its identity, reference and listing -- is ``DatabaseObject``'s (#1439),
the one base; nothing else is.
``DatabaseObjectIdentity`` is a field these objects have rather than something
they are: a table *has* an identity, it is not one.

They are values, and they hold no connection. ``DatabaseTable`` is also the
canonical table object (backlog 690): it owns what a table's existence means,
creating one from a Rey logical schema, and widening a column -- the table DDL
and the provider differences in it -- reaching the database only through the
connector's primitives (``DBAdapter.provider`` / ``quote_identifier`` /
``table_exists``) and running its statements through ``DatabaseQuery.run``
(#1686), with every column type from
``DatabaseType``. An operation is handed the connection; the object never keeps
one, so the same value is what the Console's tree draws.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields as dataclass_fields, replace
from hashlib import sha1
from types import MethodType
from typing import TYPE_CHECKING, Any, ClassVar, Iterable, Mapping

from rey_lib.db.db_adapter import _one_operation as _one_read
from rey_lib.config.applications import allowed_values
from rey_lib.data.logical_type import LogicalType
from rey_lib.db.database_query import DatabaseQuery
from rey_lib.db.database_type import DatabaseType
from rey_lib.errors.error_utils import (
    ConfigError,
    DatabaseError,
    UnsupportedDatabaseCapabilityError,
)
from rey_lib.logs import AppLogger

_logger = AppLogger(__name__)

__all__ = [
    "DatabaseChildIdentity",
    "DatabaseColumn",
    "DatabaseFunction",
    "DatabaseConstraint",
    "DatabaseForeignKey",
    "DatabaseIndex",
    "DatabaseObject",
    "DatabaseObjectIdentity",
    "DatabaseObjectListing",
    "DatabaseObjectReference",
    "DatabaseParameter",
    "DatabasePrimaryKey",
    "DatabaseProcedure",
    "DatabaseRoutine",
    "DatabaseRoutineIdentity",
    "DatabaseSchema",
    "DatabaseSchemaIdentity",
    "DatabaseSequence",
    "DatabaseTable",
    "DatabaseTemporaryTable",
    "DatabaseTrigger",
    "DatabaseUserDefinedType",
    "DatabaseView",
    "data_type_category",
    "parameter_role",
    "schema_and_table",
    "supported_object_kinds",
]


def _require_schema(kind: str, row: Mapping[str, Any]) -> None:
    """Refuse an inventory row that does not state its schema (#3040).

    A schema is part of what names an object that is in one: a row without it names none, and
    is not given one it was never listed in. The identities that existed before #3040 are built
    by builders that default it, as the listed types always were; an identity that builds
    itself from a row asks for it first.

    Raises:
        DatabaseError: When the row states no schema.
    """
    if not str(row.get("schema") or "").strip():
        raise DatabaseError(
            f"A '{kind}' row states its schema, and none is given to it; this one does not.")


@dataclass(frozen=True)
class DatabaseObjectIdentity:
    """Which object, said in the vocabulary a connection answered in.

    Four names, kept apart. Never a rendered SQL reference: how an object is
    written into a statement belongs to the provider, and a caller holding this
    holds an identity rather than a piece of SQL.
    """

    connection: str
    catalog: str
    schema: str
    name: str

    @classmethod
    def from_address(
        cls, kind: str, given: tuple[Any, ...],
    ) -> tuple["DatabaseObjectIdentity", Any]:
        """The identity an object is addressed by and the adapter that may follow it (#3040).

        It addresses its object as ``read_identified`` does: by itself, and perhaps an
        adapter after it.

        Raises:
            TypeError: When it is not addressed by its identity, and perhaps an adapter.
        """
        if not 1 <= len(given) <= 2 or not isinstance(given[0], cls):
            raise TypeError(
                f"A '{kind}' is addressed by its {cls.__name__}, and perhaps an adapter; "
                f"{', '.join(type(one).__name__ for one in given) or 'nothing'} was given.")
        return given[0], given[1] if len(given) > 1 else None

    def held_by(self, cls: type, **state: Any) -> Any:
        """The object of ``cls`` that holds this identity in its ``identity`` field (#3040)."""
        return cls(identity=self, **state)

    @classmethod
    def from_row(
        cls, kind: str, row: Mapping[str, Any], connection: str, catalog: str,
    ) -> "DatabaseObjectIdentity":
        """The identity a flat inventory row states, in the connection and catalog it was
        listed from (#3040): built as every listed type builds it, from a row that states
        its schema.

        Raises:
            DatabaseError: When the row states no schema.
        """
        _require_schema(kind, row)
        return _row_identity(dict(row), connection, catalog)

    def to_dict(self) -> dict[str, Any]:
        return {
            "connection": self.connection,
            "catalog": self.catalog,
            "schema": self.schema,
            "name": self.name,
        }

    @classmethod
    def from_parts(cls, of: str, **parts: Any) -> "DatabaseObjectIdentity":
        """The identity of a ``of`` object from its named parts (#1141).

        Takes connection, catalog, schema and name; any other part given is
        refused, and a partial identity is refused as :meth:`from_dict` refuses it.

        Raises:
            ConfigError: When a part it is not identified by is given, or it is partial.
        """
        return cls.from_dict(_parts(parts, ("connection", "catalog", "schema", "name"), of))

    @classmethod
    def from_dict(cls, stored: Mapping[str, Any]) -> "DatabaseObjectIdentity":
        """The identity :meth:`to_dict` wrote, read back (backlog 733).

        THE INVERSE, AND ONLY THAT: the same four names. ``catalog`` may be
        empty, as ``to_dict`` writes it for a provider with no catalog; the
        others are what make an identity whole.

        Raises:
            ConfigError: When ``connection``, ``schema`` or ``name`` is absent --
                naming which -- because an identity without one is partial.
        """
        held = {key: str((stored or {}).get(key) or "").strip()
                for key in ("connection", "catalog", "schema", "name")}
        missing = [key for key in ("connection", "schema", "name") if not held[key]]
        if missing:
            raise ConfigError(
                f"A database object identity names its {', '.join(missing)}; "
                f"this one does not."
            )
        return cls(**held)


@dataclass(frozen=True)
class DatabaseRoutineIdentity:
    """Which routine, including the arguments that tell it from its overloads.

    A routine is not identified by name alone: a database may hold several of
    one name, differing only in what they take. The signature is the argument
    list the provider itself uses to name one among them, so two overloads are
    two objects and the identity is what says so.

    Kept apart from :class:`DatabaseObjectIdentity` rather than adding a
    signature to it: a table has no signature, and a routine is not identified
    without one.
    """

    connection: str
    catalog: str
    schema: str
    name: str
    signature: str

    @classmethod
    def from_address(
        cls, kind: str, given: tuple[Any, ...],
    ) -> tuple["DatabaseRoutineIdentity", Any]:
        """The identity a routine is addressed by and the adapter that may follow it (#3040).

        It addresses its routine as ``read_identified`` does: by itself, and perhaps an
        adapter after it.

        Raises:
            TypeError: When it is not addressed by its identity, and perhaps an adapter.
        """
        if not 1 <= len(given) <= 2 or not isinstance(given[0], cls):
            raise TypeError(
                f"A '{kind}' is addressed by its {cls.__name__}, and perhaps an adapter; "
                f"{', '.join(type(one).__name__ for one in given) or 'nothing'} was given.")
        return given[0], given[1] if len(given) > 1 else None

    def held_by(self, cls: type, **state: Any) -> Any:
        """The routine of ``cls`` that holds this identity in its ``identity`` field (#3040)."""
        return cls(identity=self, **state)

    @classmethod
    def from_row(
        cls, kind: str, row: Mapping[str, Any], connection: str, catalog: str,
    ) -> "DatabaseRoutineIdentity":
        """The identity a flat routine row states, in the connection and catalog it was
        listed from (#3040): built as every listed routine is, from a row that states its
        schema.

        Raises:
            DatabaseError: When the row states no schema.
        """
        _require_schema(kind, row)
        return _row_routine_identity(dict(row), connection, catalog)

    def to_dict(self) -> dict[str, Any]:
        return {
            "connection": self.connection,
            "catalog": self.catalog,
            "schema": self.schema,
            "name": self.name,
            "signature": self.signature,
        }

    @classmethod
    def from_parts(cls, of: str, **parts: Any) -> "DatabaseRoutineIdentity":
        """The identity of a ``of`` routine from its named parts (#1141).

        Its object identity -- connection, catalog, schema, name, whole as
        :meth:`DatabaseObjectIdentity.from_dict` requires -- and its signature,
        as given. A table is not one of its parts.

        Raises:
            ConfigError: When a part it is not identified by is given, or it is partial.
        """
        given = _parts(parts, ("connection", "catalog", "schema", "name", "signature"), of)
        base = DatabaseObjectIdentity.from_dict(given)
        return cls(connection=base.connection, catalog=base.catalog, schema=base.schema,
                   name=base.name, signature=given["signature"])


@dataclass(frozen=True)
class DatabaseChildIdentity:
    """Which child of a table: the table's identity and the child's own name (#1141).

    A key, index, constraint or trigger is identified within its table, so its
    identity is both -- never its name alone.
    """

    table: DatabaseObjectIdentity
    name: str

    @classmethod
    def from_row(
        cls, kind: str, row: Mapping[str, Any], connection: str, catalog: str,
    ) -> "DatabaseChildIdentity":
        """The identity a flat child row states: its table's, in the connection and catalog it
        was listed from, and its own name (#3040). The row states the table's schema.

        Raises:
            DatabaseError: When the row states no schema.
        """
        _require_schema(kind, row)
        return cls(table=_row_table(dict(row), connection, catalog), name=_row_name(dict(row)))

    @classmethod
    def from_address(
        cls, kind: str, given: tuple[Any, ...],
    ) -> tuple["DatabaseChildIdentity", Any]:
        """The identity a child is addressed by -- its table and its name -- and the adapter
        that may follow them (#3040).

        Raises:
            TypeError: When it is not addressed by its table and name, and perhaps an adapter.
        """
        if not 2 <= len(given) <= 3:
            raise TypeError(
                f"A '{kind}' is addressed by its table and name, and perhaps an adapter; "
                f"{len(given)} were given.")
        return cls(table=given[0], name=given[1]), given[2] if len(given) > 2 else None

    def held_by(self, cls: type, **state: Any) -> Any:
        """The object of ``cls`` that holds this identity: a child holds its table and name,
        and has the identity they make (#3040)."""
        return cls(name=self.name, table=self.table, **state)

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them (#2149): its table's
        connection, catalog and schema, the table's name, and its own name."""
        return {
            "connection": self.table.connection,
            "catalog": self.table.catalog,
            "schema": self.table.schema,
            "table": self.table.name,
            "name": self.name,
        }

    @classmethod
    def from_parts(cls, of: str, **parts: Any) -> "DatabaseChildIdentity":
        """The identity of a ``of`` child from its named parts.

        Its table's identity -- connection, catalog, schema and the table's
        name, whole -- and its own name. A signature is not one of its parts.

        Raises:
            ConfigError: When a part it is not identified by is given, or it is partial.
        """
        given = _parts(parts, ("connection", "catalog", "schema", "table", "name"), of)
        if not given["name"]:
            raise ConfigError(f"A '{of}' is identified by its name.")
        table = DatabaseObjectIdentity.from_dict({**given, "name": given["table"]})
        return cls(table=table, name=given["name"])


@dataclass(frozen=True)
class DatabaseSchemaIdentity:
    """Which schema: the connection and catalog it is in, and its name (#1141)."""

    connection: str
    catalog: str
    schema: str

    @classmethod
    def from_address(
        cls, kind: str, given: tuple[Any, ...],
    ) -> tuple["DatabaseSchemaIdentity", Any]:
        """The identity a schema is addressed by and the adapter that may follow it (#3040).

        A schema is addressed by its identity, as every object is, and perhaps an adapter
        after it.

        Raises:
            TypeError: When it is not addressed by its identity, and perhaps an adapter.
        """
        if not 1 <= len(given) <= 2 or not isinstance(given[0], cls):
            raise TypeError(
                f"A '{kind}' is addressed by its {cls.__name__}, and perhaps an adapter; "
                f"{', '.join(type(one).__name__ for one in given) or 'nothing'} was given.")
        return given[0], given[1] if len(given) > 1 else None

    @classmethod
    def from_parts(cls, of: str, **parts: Any) -> "DatabaseSchemaIdentity":
        """The identity of a ``of`` from its named parts: connection, catalog, schema.

        Raises:
            ConfigError: When a part it is not identified by is given, or the
                connection or schema is absent.
        """
        given = _parts(parts, ("connection", "catalog", "schema"), of)
        if not (given["connection"] and given["schema"]):
            raise ConfigError(f"A '{of}' is identified by its connection and schema.")
        return cls(**given)

    @classmethod
    def from_row(
        cls, kind: str, row: Mapping[str, Any], connection: str, catalog: str,
    ) -> "DatabaseSchemaIdentity":
        """The identity a schema's inventory row states, in the connection and catalog it was
        listed from: the schema is the one the row names.

        Raises:
            DatabaseError: When the row states no schema.
        """
        _require_schema(kind, row)
        return cls(connection=connection, catalog=catalog, schema=_row_schema(dict(row)))

    def held_by(self, cls: type, **state: Any) -> Any:
        """The schema of ``cls`` that this identity names: it holds its parts as fields."""
        return cls(connection=self.connection, catalog=self.catalog, schema=self.schema, **state)

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them (#2149)."""
        return {"connection": self.connection, "catalog": self.catalog, "schema": self.schema}


@dataclass(frozen=True)
class DatabaseCatalogIdentity:
    """Which catalog: the connection it is reached through, and its name (#2181)."""

    connection: str
    catalog: str

    @classmethod
    def from_address(
        cls, kind: str, given: tuple[Any, ...],
    ) -> tuple["DatabaseCatalogIdentity", Any]:
        """The identity a catalog is addressed by and the adapter that may follow it (#3040).

        A catalog is addressed by its identity, and perhaps an adapter after it.

        Raises:
            TypeError: When it is not addressed by its identity, and perhaps an adapter.
        """
        if not 1 <= len(given) <= 2 or not isinstance(given[0], cls):
            raise TypeError(
                f"A '{kind}' is addressed by its {cls.__name__}, and perhaps an adapter; "
                f"{', '.join(type(one).__name__ for one in given) or 'nothing'} was given.")
        return given[0], given[1] if len(given) > 1 else None

    @classmethod
    def from_parts(cls, of: str, **parts: Any) -> "DatabaseCatalogIdentity":
        """The identity of a ``of`` from its named parts: connection, catalog.

        Raises:
            ConfigError: When a part it is not identified by is given, or the
                connection is absent.
        """
        given = _parts(parts, ("connection", "catalog"), of)
        if not given["connection"]:
            raise ConfigError(f"A '{of}' is identified by its connection and catalog.")
        return cls(**given)

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "catalog": self.catalog}


def _parts(given: Mapping[str, Any], takes: tuple[str, ...], of: str) -> dict[str, str]:
    """The named parts an identity takes; a part it does not take, given, is refused.

    Raises:
        ConfigError: When a part outside ``takes`` carries a value.
    """
    for part, value in given.items():
        if part not in takes and str(value or "").strip():
            raise ConfigError(f"A '{of}' is not identified by its {part}.")
    return {part: str(given.get(part) or "").strip() for part in takes}


def _identify(cls: type, **parts: Any) -> Any:
    """This type's own identity, from the named parts it is identified by (#1141).

    Its ``IDENTITY`` states which identity that is; the identity constructs
    itself and refuses any part it does not take.

    Raises:
        ConfigError: When a part it is not identified by is given, or it is partial.
    """
    return cls.IDENTITY.from_parts(cls.KIND, **parts)


def _read_identified(cls: type, conn: Any, identity: Any, adapter: Any = None) -> Any:
    """This type's object the identity names, read as its own ``read`` reads it (#1141).

    Raises:
        ConfigError: When ``identity`` is not this type's kind of identity.
        DatabaseError: When the database holds no such object.
    """
    if not isinstance(identity, cls.IDENTITY):
        raise ConfigError(
            f"A '{cls.KIND}' is identified by a {cls.IDENTITY.__name__}, "
            f"not a {type(identity).__name__}."
        )
    if cls.IDENTITY is DatabaseChildIdentity:
        return cls.read(conn, identity.table, identity.name, adapter)
    return cls.read(conn, identity, adapter)


def _require_table(kind: str, table: Any) -> None:
    """Refuse an owner that is not a table's identity (#3040).

    A child of a table is identified by its table and its name, and the table is a
    ``DatabaseObjectIdentity``: a routine's identity, a schema's or a catalog's has the same
    parts and names no table, so a child owned by one would have the reference of the child
    of the table of that name.

    Raises:
        ConfigError: When ``table`` is not a ``DatabaseObjectIdentity``.
    """
    if not isinstance(table, DatabaseObjectIdentity):
        raise ConfigError(
            f"A '{kind}' is a child of a table, which a DatabaseObjectIdentity names; "
            f"a {type(table).__name__} is not one.")


def _child_identity(self: Any) -> DatabaseChildIdentity:
    """A table child's identity (#1141, #2149): its table's identity and its own name, so
    its subject reference is the one construction's (``DatabaseObject.subject_reference``)."""
    return DatabaseChildIdentity(table=self.table, name=self.name)


@dataclass(frozen=True)
class DatabaseObjectReference:
    """Which canonical object another depends on: an identity, never the object (backlog 723).

    Kind, schema and name address it. A child's table and a routine's
    signature are carried as well, so two objects are never collapsed into one
    reference. Any further part its identity is made of -- a scope, a host, an
    access method, an operand type -- is carried in ``parts``, by name, in one
    order, so no identity is stated by fewer parts than it has (#3040). The
    connection is the listing's context and is never in it. The catalog is the
    listing's too for the identities that existed before, and is in ``parts``
    for every other, where it tells one native object from another. Its parts
    are held in one order and each is named once, so two references to one
    object are equal and none loses a part. A value with little behaviour; an
    empty name is a reference the inventory could not state.
    """

    kind: str
    schema: str
    name: str
    table: str = ""
    signature: str = ""
    parts: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        """Hold its parts in one order, each named once (#3040).

        Raises:
            ConfigError: When the parts are not a sequence of pairs (a mapping is not one: it
                iterates as its keys and its values would be lost), a part is not a pair of a
                name and a value, either is not text, the name is empty, or a name is given
                twice. A pair as JSON writes it, a list of two, is a pair; nothing is turned
                into text.
        """
        # a mapping iterates as its keys, so its values would be discarded unread: it is no
        # sequence of pairs, however its keys look
        if (isinstance(self.parts, (str, bytes, Mapping))
                or not isinstance(self.parts, Iterable)):
            raise ConfigError("A reference part is a name and a value; its parts are not.")
        held: list[tuple[str, str]] = []
        for part in self.parts:
            if (not isinstance(part, (tuple, list)) or len(part) != 2
                    or not isinstance(part[0], str) or not part[0]
                    or not isinstance(part[1], str)):
                raise ConfigError("A reference part is a name and a value; this one is not.")
            held.append((part[0], part[1]))
        names = [name for name, _ in held]
        if len(set(names)) != len(names):
            raise ConfigError("A reference names each of its parts once; one is named twice.")
        object.__setattr__(self, "parts", tuple(sorted(held)))

    def _to_dict(self) -> dict[str, Any]:
        """The reference as it is written (#3040): every part it has, its parts as pairs.

        Protected: it is reached only by the writing of what an object depends on.
        """
        return {
            "kind": self.kind,
            "schema": self.schema,
            "name": self.name,
            "table": self.table,
            "signature": self.signature,
            "parts": [[name, value] for name, value in self.parts],
        }


# -- the identities of the objects that are not in a schema (#3040) -------------------
#
# Each follows the existing identities: a frozen value of named parts, built by from_parts
# from exactly the parts it takes, written back by to_dict as from_parts takes it. What each
# names is whole: where an object may be named in a catalog or at the server, its scope says
# which; an account is its user and its host; a relationship is what it relates. A value is
# whole however it is made: from_parts and a direct construction state one contract.

#: The parts of a target that are its own five fields, and what prefixes any further part.
_TARGET_FIELDS: tuple[str, ...] = (
    "target_kind", "target_schema", "target_name", "target_table", "target_signature")
_TARGET_PART: str = "target_part_"


def _exact(given: Mapping[str, Any], takes: tuple[str, ...], of: str) -> dict[str, str]:
    """The named parts an identity takes, exactly as given; one it does not take is refused.

    Nothing is stripped, unlike ``_parts``: a quoted identifier may begin or end with a space,
    and a value that read back differently from how it was held would be two identities. A
    part not given is empty, and a part given is text.

    Raises:
        ConfigError: When a part outside ``takes`` carries a value, or a part is not text.
    """
    for part, value in given.items():
        if part not in takes and value not in (None, ""):
            raise ConfigError(f"A '{of}' is not identified by its {part}.")
    held: dict[str, str] = {}
    for part in takes:
        value = given.get(part)
        if value is not None and not isinstance(value, str):
            raise ConfigError(f"A '{of}' states its {part} as text.")
        held[part] = value or ""
    return held


def _hosted(given: dict[str, str], *hosts: str) -> dict[str, str]:
    """The parts with each named host in lower case, the other parts as they are.

    MySQL compares a host without regard to case and a user name with it, so alice@LOCALHOST
    is the account alice@localhost and Alice@localhost is another. Only a host is folded, in
    the identities that have one: no other part, of any provider, is.
    """
    return {**given, **{host: given[host].lower() for host in hosts}}


def _host_scope(
    given: Mapping[str, str], of: str, *hosts: str, anonymous: tuple[str, ...] = (),
) -> None:
    """Refuse a MySQL account in a catalog: accounts are server level, hosted or anonymous.

    So one hosted account, and the one anonymous account of a host, a blank one included, has
    one identity, not one for each catalog it was reached through. An identity without a host
    that is not anonymous, another provider's, may be in either scope.

    Raises:
        ConfigError: When a named host is stated, or an anonymous marker is, and the scope is
            not the server.
    """
    if any(given[host] for host in hosts) and given["scope"] != "server":
        raise ConfigError(
            f"A '{of}' with a host is named at the server: an account with a host is the "
            f"server's, not a catalog's.")
    if any(given[marker] for marker in anonymous) and given["scope"] != "server":
        raise ConfigError(
            f"A '{of}' that is anonymous is named at the server: the anonymous account of a "
            f"host is the server's, not a catalog's.")


def _anonymity(given: Mapping[str, str], of: str, name: str, marker: str, who: str) -> None:
    """Refuse an account stated two ways: unnamed without saying it is anonymous, or both.

    An anonymous account (MySQL: a blank user name, any host, a blank one included) says so
    with its marker, ``true``, and has no name; every other is named. So one native account
    has one identity, and a blank name by omission is never taken for it.

    Raises:
        ConfigError: When the marker is neither ``true`` nor empty, an anonymous account is
            named, or an account is neither named nor anonymous.
    """
    if given[marker] not in ("", "true"):
        raise ConfigError(f"A '{of}' is anonymous or not: its {marker} is 'true' or empty.")
    if given[marker] and given[name]:
        raise ConfigError(f"A '{of}' that is anonymous has no {name}.")
    if not given[marker] and not given[name]:
        raise ConfigError(
            f"A '{of}' is identified by its {name}, or is the anonymous {who} of a host.")


class _WholeIdentity:
    """What the identities of #3040 share: one statement of what makes each whole.

    A subclass states ``_given``: the parts it takes, and what it refuses. ``from_parts``
    builds the identity from it, and a direct construction states the same contract by
    asking it of its own serialization, and is refused unless it holds exactly what that
    gives, so no value is whole in one way and not the other, or held in two ways.
    """

    @classmethod
    def from_parts(cls, of: str, **parts: Any) -> Any:
        """The identity of a ``of`` from its named parts.

        Raises:
            ConfigError: When a part it is not identified by is given, or it is not whole.
        """
        return cls(**cls._given(of, parts))

    def __post_init__(self) -> None:
        """Refuse a value that is not whole, as :meth:`from_parts` refuses it.

        Raises:
            ConfigError: When it is not whole.
        """
        given = type(self)._given(type(self).__name__, self.to_dict())
        held = {item.name: getattr(self, item.name) for item in dataclass_fields(self)}
        if given != held:
            raise ConfigError(
                f"A '{type(self).__name__}' states each part as text, empty for none; "
                f"hosts are in lower case; this one does not.")

    @classmethod
    def from_address(cls, kind: str, given: tuple[Any, ...]) -> tuple[Any, Any]:
        """The identity an object is addressed by and the adapter that may follow it (#3040).

        It addresses its object as ``read_identified`` does: by itself, and perhaps an
        adapter after it.

        Raises:
            TypeError: When it is not addressed by its identity, and perhaps an adapter.
        """
        if not 1 <= len(given) <= 2 or not isinstance(given[0], cls):
            raise TypeError(
                f"A '{kind}' is addressed by its {cls.__name__}, and perhaps an adapter; "
                f"{', '.join(type(one).__name__ for one in given) or 'nothing'} was given.")
        return given[0], given[1] if len(given) > 1 else None

    def held_by(self, cls: type, **state: Any) -> Any:
        """The object of ``cls`` that holds this identity in its ``identity`` field (#3040)."""
        return cls(identity=self, **state)

    @classmethod
    def from_row(
        cls, kind: str, row: Mapping[str, Any], connection: str, catalog: str,
    ) -> Any:
        """The identity a row states, in the connection it was listed from (#3040).

        The row states the parts of its identity, by name, as its ``to_dict`` writes them,
        under ``identity``, and not the connection, which is the listing's. The catalog the
        listing resolved is not used: an identity that is in a catalog states its own, and
        the identity refuses what it does not take, whatever it is refused for.

        Raises:
            DatabaseError: When the row states no identity, or a connection of its own.
            ConfigError: When the identity refuses the parts the row states.
        """
        stated = row.get("identity")
        if not isinstance(stated, Mapping) or not all(isinstance(part, str) for part in stated):
            raise DatabaseError(
                f"A '{kind}' row states the parts of its identity, by name, under "
                f"'identity'; this one does not.")
        if "connection" in stated:
            raise DatabaseError(
                f"A '{kind}' row does not state its connection: that is the listing's.")
        return cls.from_parts(kind, connection=connection, **stated)

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """The fields of a whole identity from its named parts; each subclass states it."""
        raise NotImplementedError


def _scoped(given: Mapping[str, str], of: str) -> None:
    """Refuse a scope that is neither catalog nor server, or a catalog that disagrees with it.

    An object named at the server has no catalog and one named in a catalog has it, so one
    object is never named two ways by the catalog it was reached through.

    Raises:
        ConfigError: When the scope is neither, or the catalog does not agree with it.
    """
    if given["scope"] not in ("catalog", "server"):
        raise ConfigError(f"A '{of}' is scoped to its catalog or to the server.")
    if given["scope"] == "server" and given["catalog"]:
        raise ConfigError(f"A '{of}' named at the server has no catalog.")
    if given["scope"] == "catalog" and not given["catalog"]:
        raise ConfigError(f"A '{of}' named in a catalog is identified by its catalog.")


def _target_split(
    parts: Mapping[str, Any], of: str,
) -> tuple[dict[str, Any], dict[str, str]]:
    """The given parts without the target's further parts, and those further parts by name.

    Raises:
        ConfigError: When a further part is not text.
    """
    rest: dict[str, Any] = {}
    extra: dict[str, str] = {}
    for key, value in parts.items():
        if not key.startswith(_TARGET_PART):
            rest[key] = value
        elif value is not None and not isinstance(value, str):
            raise ConfigError(f"A '{of}' states its {key} as text.")
        else:
            part = key[len(_TARGET_PART):]
            hosted = part == "host" or part.endswith("_host")
            extra[part] = (value or "").lower() if hosted else value or ""
    return rest, extra


def _target_dict(target: DatabaseObjectReference) -> dict[str, Any]:
    """A target's named parts flat, as from_parts takes them: its five fields, and one
    further part for each of its parts."""
    return {
        "target_kind": target.kind, "target_schema": target.schema, "target_name": target.name,
        "target_table": target.table, "target_signature": target.signature,
        **{f"{_TARGET_PART}{key}": value for key, value in target.parts},
    }


def _target_given(
    parts: Mapping[str, Any], takes: tuple[str, ...], of: str,
) -> tuple[dict[str, str], DatabaseObjectReference]:
    """The parts of a relationship that has a target, and the target it names, whole.

    The target is complete as its own kind's identity states: it is reconstructed by that
    identity, and refused when that identity refuses it (``_whole_target``).

    Raises:
        ConfigError: When a part it is not identified by is given, the connection or the
            target is absent, the scope and the catalog disagree, or the target is not whole.
    """
    rest, extra = _target_split(parts, of)
    given = _exact(rest, takes, of)
    if not (given["connection"] and given["target_kind"]):
        raise ConfigError(f"A '{of}' is identified by its connection and target.")
    _scoped(given, of)
    target = DatabaseObjectReference(
        kind=given["target_kind"], schema=given["target_schema"], name=given["target_name"],
        table=given["target_table"], signature=given["target_signature"],
        parts=tuple((key, value) for key, value in extra.items() if value))
    _whole_target(target, given["connection"], given["catalog"], of)
    return given, target


@dataclass(frozen=True)
class DatabaseCatalogObjectIdentity(_WholeIdentity):
    """Which object is named in a catalog, or at the server, by the scope it states.

    For the objects that providers scope differently, and only those: an extension, event
    trigger, credential or external server is in a catalog for one provider and at
    the server for another. Its scope is ``catalog``, with the catalog it is in, or
    ``server``, with none: what a provider scopes where, not what the catalog it was reached
    through happens to be. An object every provider scopes one way has the identity of that
    scope (``DatabaseServerObjectIdentity``, ``DatabaseCatalogOnlyObjectIdentity``), and one
    that has a native category of its own states it (``DatabaseKeyIdentity``,
    ``DatabaseAuditIdentity``, ``DatabaseSecretIdentity``).
    """

    connection: str
    scope: str
    catalog: str
    name: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "scope": self.scope, "catalog": self.catalog,
                "name": self.name}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, scope, catalog, name; the connection and name are required.

        Raises:
            ConfigError: When a part it is not identified by is given, or the connection or
                name is absent, or the scope and the catalog do not agree.
        """
        given = _exact(parts, ("connection", "scope", "catalog", "name"), of)
        if not (given["connection"] and given["name"]):
            raise ConfigError(f"A '{of}' is identified by its connection and name.")
        _scoped(given, of)
        return given


@dataclass(frozen=True)
class DatabaseServerObjectIdentity(_WholeIdentity):
    """Which object is named at the server, and nowhere else: its connection and its name.

    A tablespace, login, endpoint, agent job or resource pool belongs to the server instance,
    not to a database. It has no catalog and no scope, and one given is refused, never
    ignored, so one native object is never named by the catalog it was reached through.
    """

    connection: str
    name: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "name": self.name}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection and name; both are required.

        Raises:
            ConfigError: When a part it is not identified by is given, or one is absent.
        """
        given = _exact(parts, ("connection", "name"), of)
        if not all(given.values()):
            raise ConfigError(f"A '{of}' is identified by its connection and name.")
        return given


@dataclass(frozen=True)
class DatabaseCatalogOnlyObjectIdentity(_WholeIdentity):
    """Which object is named in a catalog, and nowhere else: its catalog and its name.

    A publication, language, assembly or filegroup belongs to one database: the same name in
    two databases is two objects, and none is whole without its catalog. It has no scope, and
    one given is refused, as it can never be named at the server.
    """

    connection: str
    catalog: str
    name: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "catalog": self.catalog, "name": self.name}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, catalog and name; all are required.

        Raises:
            ConfigError: When a part it is not identified by is given, or one is absent.
        """
        given = _exact(parts, ("connection", "catalog", "name"), of)
        if not all(given.values()):
            raise ConfigError(f"A '{of}' is identified by its connection, catalog and name.")
        return given


@dataclass(frozen=True)
class DatabaseSecretIdentity(_WholeIdentity):
    """Which secret: the storage it is in and its name, at the server instance.

    DuckDB keeps secrets in storages (a temporary one in memory for the life of the instance,
    a persistent one on disk) and a secret of one name may be in more than one: the storage is
    part of what names it, and required. A secret has no catalog and no scope. Nothing here is,
    or reads, its value.
    """

    connection: str
    storage: str
    name: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "storage": self.storage, "name": self.name}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, storage and name; all are required.

        Raises:
            ConfigError: When a part it is not identified by is given, or one is absent.
        """
        given = _exact(parts, ("connection", "storage", "name"), of)
        if not all(given.values()):
            raise ConfigError(f"A '{of}' is identified by its connection, storage and name.")
        return given


class _CategorizedIdentity(_WholeIdentity):
    """What the identities of an object of a native category share: the category is required,
    is one the provider has, and states the scope.

    A subclass states ``_CATEGORIES``, each category with the scope its objects have, and the
    fields connection, scope, catalog, category and name. The scope is not a free part: it is
    the category's, enforced however the identity is made, so one native object has one
    identity and none is named in the scope it does not have.
    """

    _CATEGORIES: ClassVar[dict[str, str]] = {}
    #: The categories of which there is one, in the scope they have, each with the one name
    #: its object has: no other name is that object's, and no other category takes the name.
    _SINGLETONS: ClassVar[dict[str, str]] = {}

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {item.name: getattr(self, item.name) for item in dataclass_fields(self)}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, scope, catalog, category, name; the catalog follows the scope.

        Raises:
            ConfigError: When a part it is not identified by is given, or the connection,
                category or name is absent, or the category is not one the provider has, or
                the scope is not the category's, or the catalog does not agree with it.
        """
        given = _exact(parts, ("connection", "scope", "catalog", "category", "name"), of)
        if not (given["connection"] and given["category"] and given["name"]):
            raise ConfigError(f"A '{of}' is identified by its connection, category and name.")
        if given["category"] not in cls._CATEGORIES:
            raise ConfigError(
                f"A '{of}' is one of {', '.join(sorted(cls._CATEGORIES))}; "
                f"'{given['category']}' is not.")
        _scoped(given, of)
        expected = cls._CATEGORIES[given["category"]]
        if given["scope"] != expected:
            where = "at the server" if expected == "server" else "in a catalog"
            raise ConfigError(
                f"A '{of}' of the category '{given['category']}' is named {where}, not in "
                f"the scope '{given['scope']}'.")
        single = cls._SINGLETONS
        if given["category"] in single and given["name"] != single[given["category"]]:
            raise ConfigError(
                f"A '{of}' of the category '{given['category']}' is the one native object "
                f"named '{single[given['category']]}'; '{given['name']}' is not.")
        for category, name in single.items():
            if given["category"] != category and given["name"] == name:
                raise ConfigError(
                    f"A '{of}' of the category '{given['category']}' is not named '{name}': "
                    f"that is the name of the {category}.")
        return given


@dataclass(frozen=True)
class DatabaseEncryptionKeyIdentity(_WholeIdentity):
    """Which database encryption key: the one of a database, by its connection and catalog.

    SQL Server transparent data encryption keeps one key in a user database. It is created and
    dropped by statements that take no name and no argument, and the view that lists it has the
    database id and no name column (Microsoft: CREATE and DROP DATABASE ENCRYPTION KEY,
    Transparent Data Encryption, sys.dm_database_encryption_keys), so it is addressed by its
    database alone: an unnamed, catalog-scoped singleton. It has no name, no scope (it is never
    at the server) and no category, and none is invented for it: its reference states its
    kind and its catalog only. A catalog's own identity has the same two parts and is another
    thing (it is not a key and has no reference), so this is a class of its own. Never key
    material.
    """

    connection: str
    catalog: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "catalog": self.catalog}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection and catalog; both are required.

        Raises:
            ConfigError: When a part it is not identified by is given, or one is absent.
        """
        given = _exact(parts, ("connection", "catalog"), of)
        if not all(given.values()):
            raise ConfigError(
                f"A '{of}' is identified by its connection and catalog: a database has one "
                f"database encryption key, and it has no name.")
        return given


@dataclass(frozen=True)
class DatabaseKeyIdentity(_CategorizedIdentity):
    """Which encryption key: its category, its name, and the scope its category has.

    SQL Server: the service master key belongs to the instance; the database master key,
    symmetric and asymmetric keys and the column master and column encryption keys belong to
    a database, where a name is unique (Microsoft documentation of SQL Server and database
    encryption keys, sys.symmetric_keys, sys.asymmetric_keys, sys.column_master_keys and
    sys.column_encryption_keys). There is one of the service master key (an instance's) and
    one of the database master key (a database's, made by CREATE MASTER KEY without a name):
    each has the one name the catalog views show it under, which is the only name it has and
    is no other category's. The database encryption key is not a category here: it has no
    name (it is keyed by its database), and what names it is for the owner to decide. Never
    key material.
    """

    connection: str
    scope: str
    catalog: str
    category: str
    name: str

    _CATEGORIES: ClassVar[dict[str, str]] = {
        "service_master_key": "server",
        "database_master_key": "catalog",
        "symmetric_key": "catalog",
        "asymmetric_key": "catalog",
        "column_master_key": "catalog",
        "column_encryption_key": "catalog",
    }
    _SINGLETONS: ClassVar[dict[str, str]] = {
        "service_master_key": "##MS_ServiceMasterKey##",
        "database_master_key": "##MS_DatabaseMasterKey##",
    }


@dataclass(frozen=True)
class DatabaseAuditIdentity(_CategorizedIdentity):
    """Which audit object: its category, its name, and the scope its category has.

    SQL Server: a server audit and a server audit specification belong to the instance; a
    database audit specification belongs to a database (Microsoft documentation of SQL Server
    Audit, the audit and server audit specification being at the instance scope and the
    database audit specification at the database scope).
    """

    connection: str
    scope: str
    catalog: str
    category: str
    name: str

    _CATEGORIES: ClassVar[dict[str, str]] = {
        "server_audit": "server",
        "server_audit_specification": "server",
        "database_audit_specification": "catalog",
    }


@dataclass(frozen=True)
class DatabaseAccountIdentity(_WholeIdentity):
    """Which account: its user and its host, in the scope it states.

    A role of a provider whose accounts have hosts is its name and its host together: one
    name on two hosts is two accounts. The host is empty where the provider has none. A role
    is always named: the user part of a role name cannot be blank, so there is no anonymous
    role. The anonymous account is the user's (``DatabaseUserIdentity``).
    """

    connection: str
    scope: str
    catalog: str
    name: str
    host: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "scope": self.scope, "catalog": self.catalog,
                "name": self.name, "host": self.host}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, scope, catalog, name, host; the connection and name are required.

        Raises:
            ConfigError: When a part it is not identified by is given, or the connection or
                name is absent, or the scope and the catalog disagree.
        """
        given = _hosted(
            _exact(parts, ("connection", "scope", "catalog", "name", "host"), of), "host")
        if not (given["connection"] and given["name"]):
            raise ConfigError(f"A '{of}' is identified by its connection and name.")
        _scoped(given, of)
        _host_scope(given, of, "host")
        return given


@dataclass(frozen=True)
class DatabaseUserIdentity(_WholeIdentity):
    """Which user: its name and its host, in the scope it states; or the anonymous user.

    A user of a provider whose accounts have hosts is its name and its host together. A MySQL
    account with a blank user name is the anonymous user, which matches any user name; it is
    for a host, and a blank host is one (it matches any host). It says so with its
    ``anonymous`` marker, ``true``, and has no name; every other user is named and has the
    marker empty. It is named at the server, as an account with a host is, whatever its host:
    so one native account has one identity.
    """

    connection: str
    scope: str
    catalog: str
    name: str
    host: str
    anonymous: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "scope": self.scope, "catalog": self.catalog,
                "name": self.name, "host": self.host, "anonymous": self.anonymous}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, scope, catalog, name, host, anonymous; a name, or the marker.

        Raises:
            ConfigError: When a part it is not identified by is given, or the connection is
                absent, or it is neither named nor anonymous, or both, or the scope and the
                catalog disagree.
        """
        given = _hosted(_exact(
            parts, ("connection", "scope", "catalog", "name", "host", "anonymous"), of), "host")
        if not given["connection"]:
            raise ConfigError(f"A '{of}' is identified by its connection.")
        _anonymity(given, of, "name", "anonymous", "user")
        _scoped(given, of)
        _host_scope(given, of, "host", anonymous=("anonymous",))
        return given


@dataclass(frozen=True)
class DatabaseLocatedObjectIdentity(_WholeIdentity):
    """Which object is named within a project and a location: its catalog, location and name."""

    connection: str
    catalog: str
    location: str
    name: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "catalog": self.catalog,
                "location": self.location, "name": self.name}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, catalog (the project), location, name; all required.

        Raises:
            ConfigError: When a part it is not identified by is given, or one is absent.
        """
        given = _exact(parts, ("connection", "catalog", "location", "name"), of)
        if not all(given.values()):
            raise ConfigError(
                f"A '{of}' is identified by its connection, catalog, location and name.")
        return given


@dataclass(frozen=True)
class DatabaseReservationAssignmentIdentity(_WholeIdentity):
    """Which assignment: the reservation it is of, in its project and location, and its name."""

    connection: str
    catalog: str
    location: str
    reservation: str
    name: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "catalog": self.catalog,
                "location": self.location, "reservation": self.reservation, "name": self.name}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, catalog (the project), location, reservation, name; all required.

        Raises:
            ConfigError: When a part it is not identified by is given, or one is absent.
        """
        given = _exact(parts, ("connection", "catalog", "location", "reservation", "name"), of)
        if not all(given.values()):
            raise ConfigError(
                f"A '{of}' is identified by its connection, catalog, location, "
                f"reservation and name.")
        return given


@dataclass(frozen=True)
class DatabaseUserMappingIdentity(_WholeIdentity):
    """Which user mapping: the server it is of, in its catalog, and the user it maps.

    A user mapping lives in one database, so it states its catalog.
    """

    connection: str
    catalog: str
    server: str
    name: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "catalog": self.catalog,
                "server": self.server, "name": self.name}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, catalog, server, name; all required.

        Raises:
            ConfigError: When a part it is not identified by is given, or one is absent.
        """
        given = _exact(parts, ("connection", "catalog", "server", "name"), of)
        if not all(given.values()):
            raise ConfigError(
                f"A '{of}' is identified by its connection, catalog, server and name.")
        return given


@dataclass(frozen=True)
class DatabaseMethodObjectIdentity(_WholeIdentity):
    """Which object is named within a schema for an access method: operator class or family.

    Two of one name in a schema differ by the access method they are for, so the access
    method is part of the identity, as a routine's signature is of a routine's. Each lives in
    one database, so it states its catalog.
    """

    connection: str
    catalog: str
    schema: str
    name: str
    access_method: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "catalog": self.catalog, "schema": self.schema,
                "name": self.name, "access_method": self.access_method}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, catalog, schema, name, access method; all required.

        Raises:
            ConfigError: When a part it is not identified by is given, or one is absent.
        """
        given = _exact(parts, ("connection", "catalog", "schema", "name", "access_method"), of)
        if not all(given.values()):
            raise ConfigError(
                f"A '{of}' is identified by its connection, catalog, schema, name and "
                f"access method.")
        return given


@dataclass(frozen=True)
class DatabaseOperatorIdentity(_WholeIdentity):
    """Which operator: its name in its schema and the types of its operands.

    Operators of one name differ by their operands. Either operand may be absent, a prefix
    operator having no left one, but not both; an absent operand is empty. An operator lives
    in one database, so it states its catalog: the same operator of two databases is two.
    """

    connection: str
    catalog: str
    schema: str
    name: str
    left_type: str
    right_type: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "catalog": self.catalog, "schema": self.schema,
                "name": self.name, "left_type": self.left_type, "right_type": self.right_type}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, catalog, schema, name and the operand types, one at least.

        Raises:
            ConfigError: When a part it is not identified by is given, or the connection,
                catalog, schema or name is absent, or it has no operand type.
        """
        given = _exact(parts, (
            "connection", "catalog", "schema", "name", "left_type", "right_type"), of)
        if not (given["connection"] and given["catalog"] and given["schema"]
                and given["name"]):
            raise ConfigError(
                f"A '{of}' is identified by its connection, catalog, schema and name.")
        if not (given["left_type"] or given["right_type"]):
            raise ConfigError(f"A '{of}' is identified by its operand types.")
        return given


@dataclass(frozen=True)
class DatabaseCastIdentity(_WholeIdentity):
    """Which cast: it has no name, only the type it converts from and the type it converts to.

    A cast lives in one database, so it states its catalog.
    """

    connection: str
    catalog: str
    source: str
    target: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "catalog": self.catalog,
                "source": self.source, "target": self.target}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, catalog, source, target; all required.

        Raises:
            ConfigError: When a part it is not identified by is given, or one is absent.
        """
        given = _exact(parts, ("connection", "catalog", "source", "target"), of)
        if not all(given.values()):
            raise ConfigError(
                f"A '{of}' is identified by its connection, catalog, source and target.")
        return given


@dataclass(frozen=True)
class DatabaseTransformIdentity(_WholeIdentity):
    """Which transform: it has no name, only the data type it transforms and its language.

    A transform lives in one database, so it states its catalog.
    """

    connection: str
    catalog: str
    data_type: str
    language: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "catalog": self.catalog,
                "data_type": self.data_type, "language": self.language}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, catalog, data type, language; all required.

        Raises:
            ConfigError: When a part it is not identified by is given, or one is absent.
        """
        given = _exact(parts, ("connection", "catalog", "data_type", "language"), of)
        if not all(given.values()):
            raise ConfigError(
                f"A '{of}' is identified by its connection, catalog, data type and language.")
        return given


@dataclass(frozen=True)
class DatabaseDefaultPrivilegeIdentity(_WholeIdentity):
    """Which default privileges: the role they are for, the schema they hold in, the object type.

    The schema is empty where they hold for every schema. They live in one database, so they
    state their catalog.
    """

    connection: str
    catalog: str
    role: str
    schema: str
    object_type: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "catalog": self.catalog, "role": self.role,
                "schema": self.schema, "object_type": self.object_type}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, catalog, role, schema, object type; the schema is optional.

        Raises:
            ConfigError: When a part it is not identified by is given, or the connection,
                catalog, role or object type is absent.
        """
        given = _exact(parts, ("connection", "catalog", "role", "schema", "object_type"), of)
        if not (given["connection"] and given["catalog"] and given["role"]
                and given["object_type"]):
            raise ConfigError(
                f"A '{of}' is identified by its connection, catalog, role and object type.")
        return given


@dataclass(frozen=True)
class DatabaseRoleSettingIdentity(_WholeIdentity):
    """Which setting: the parameter, for a role, a catalog, both, or every role and catalog.

    The role is empty for every role and the catalog for every catalog, so a setting for
    neither is the one that holds everywhere.
    """

    connection: str
    catalog: str
    role: str
    name: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "catalog": self.catalog,
                "role": self.role, "name": self.name}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """Connection, catalog, role, name; the connection and name are required.

        Raises:
            ConfigError: When a part it is not identified by is given, or the connection or
                name is absent.
        """
        given = _exact(parts, ("connection", "catalog", "role", "name"), of)
        if not (given["connection"] and given["name"]):
            raise ConfigError(f"A '{of}' is identified by its connection and name.")
        return given


@dataclass(frozen=True)
class DatabaseMembershipIdentity(_WholeIdentity):
    """Which membership: the role, the member it was granted to, and who granted it.

    A role and a member are accounts, so each has its host where the provider has hosts. The
    grantor is empty where the provider records none. Both are named: roles cannot be granted
    to anonymous users, and a role has no anonymous form.
    """

    connection: str
    scope: str
    catalog: str
    role: str
    role_host: str
    member: str
    member_host: str
    grantor: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them."""
        return {"connection": self.connection, "scope": self.scope, "catalog": self.catalog,
                "role": self.role, "role_host": self.role_host, "member": self.member,
                "member_host": self.member_host, "grantor": self.grantor}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """The parts of a membership; the connection, role and member are required.

        Raises:
            ConfigError: When a part it is not identified by is given, or the connection,
                role or member is absent, or the scope and the catalog disagree.
        """
        given = _hosted(_exact(parts, (
            "connection", "scope", "catalog", "role", "role_host", "member", "member_host",
            "grantor"), of), "role_host", "member_host")
        if not (given["connection"] and given["role"] and given["member"]):
            raise ConfigError(f"A '{of}' is identified by its connection, role and member.")
        _scoped(given, of)
        _host_scope(given, of, "role_host", "member_host")
        return given


@dataclass(frozen=True)
class DatabasePrivilegeIdentity(_WholeIdentity):
    """Which privilege: granted on a target to a grantee by a grantor, in the scope it states.

    The target is a canonical reference, with the parts that tell it from its namesakes, and
    whole as its own kind's identity states. The grantee is an account, so it has its host
    where the provider has hosts; privileges may be granted to an anonymous user, which says
    so with ``grantee_anonymous`` and has no name, as a user does, and every other grantee is
    named. The grantor is empty where the provider records none. A binding that holds only
    under a condition (BigQuery IAM) states the condition: its expression, its title and
    its description, each exactly. A conditional binding is removed only by the condition that
    matches exactly, the description included, so a binding without the condition or under
    another is another binding. A condition has an expression and a title (IAM Conditions
    requires both) and may have a description; none is stated without an expression, and an
    empty expression is unconditional. A grantee with a host, and the anonymous grantee, are an
    account's: such a grant is named at the server and has no condition, which is an IAM
    binding's; a named grantee with no host may have either scope and a condition.
    """

    connection: str
    scope: str
    catalog: str
    target: DatabaseObjectReference
    privilege: str
    grantee: str
    grantee_anonymous: str
    grantee_host: str
    grantor: str
    condition: str
    condition_title: str
    condition_description: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them: the target's own flat."""
        return {"connection": self.connection, "scope": self.scope, "catalog": self.catalog,
                **_target_dict(self.target), "privilege": self.privilege,
                "grantee": self.grantee, "grantee_anonymous": self.grantee_anonymous,
                "grantee_host": self.grantee_host, "grantor": self.grantor,
                "condition": self.condition, "condition_title": self.condition_title,
                "condition_description": self.condition_description}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """The parts of a privilege, the target's flat; its target whole.

        Raises:
            ConfigError: When a part it is not identified by is given, or the connection,
                target or privilege is absent, or the grantee is neither named nor
                anonymous, or both, or the scope and the catalog disagree, or the target is
                not whole, or a condition has a title or description and no expression, or
                an expression and no title, or a host or the anonymous grantee is stated in a
                catalog, or a condition is stated with either.
        """
        given, target = _target_given(parts, (
            "connection", "scope", "catalog", *_TARGET_FIELDS, "privilege", "grantee",
            "grantee_anonymous", "grantee_host", "grantor", "condition", "condition_title",
            "condition_description"), of)
        given = _hosted(given, "grantee_host")
        if not given["privilege"]:
            raise ConfigError(
                f"A '{of}' is identified by its connection, target, privilege and grantee.")
        _anonymity(given, of, "grantee", "grantee_anonymous", "grantee")
        _host_scope(given, of, "grantee_host", anonymous=("grantee_anonymous",))
        if (given["condition_title"] or given["condition_description"]) and not (
                given["condition"]):
            raise ConfigError(
                f"A '{of}' condition is identified by its expression; a title or description "
                f"alone is not one.")
        if given["condition"] and not given["condition_title"]:
            raise ConfigError(
                f"A '{of}' condition is identified by its title as well as its expression; "
                f"only its description is optional.")
        if given["condition"] and (given["grantee_host"] or given["grantee_anonymous"]):
            raise ConfigError(
                f"A '{of}' to an account with a host, or to the anonymous user, is not "
                f"conditional: a condition is an IAM binding's, and a host is an account's.")
        return {"connection": given["connection"], "scope": given["scope"],
                "catalog": given["catalog"], "target": target,
                "privilege": given["privilege"], "grantee": given["grantee"],
                "grantee_anonymous": given["grantee_anonymous"],
                "grantee_host": given["grantee_host"], "grantor": given["grantor"],
                "condition": given["condition"], "condition_title": given["condition_title"],
                "condition_description": given["condition_description"]}


@dataclass(frozen=True)
class DatabaseCommentIdentity(_WholeIdentity):
    """Which comment: the one a target has, in the scope it states.

    The target is a canonical reference, with the parts that tell it from its namesakes, and
    whole as its own kind's identity states.
    """

    connection: str
    scope: str
    catalog: str
    target: DatabaseObjectReference

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them: the target's own flat."""
        return {"connection": self.connection, "scope": self.scope, "catalog": self.catalog,
                **_target_dict(self.target)}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """The parts of a comment, the target's flat; its target whole.

        Raises:
            ConfigError: When a part it is not identified by is given, or the connection or
                target is absent, or the scope and the catalog disagree, or the target is
                not whole.
        """
        given, target = _target_given(
            parts, ("connection", "scope", "catalog", *_TARGET_FIELDS), of)
        return {"connection": given["connection"], "scope": given["scope"],
                "catalog": given["catalog"], "target": target}


@dataclass(frozen=True)
class DatabaseSecurityLabelIdentity(_WholeIdentity):
    """Which security label: the one a target has from a label provider, in the scope it states.

    The target is a canonical reference, with the parts that tell it from its namesakes, and
    whole as its own kind's identity states.
    """

    connection: str
    scope: str
    catalog: str
    target: DatabaseObjectReference
    provider: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them: the target's own flat."""
        return {"connection": self.connection, "scope": self.scope, "catalog": self.catalog,
                **_target_dict(self.target), "provider": self.provider}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """The parts of a security label, the target's flat; its target whole.

        Raises:
            ConfigError: When a part it is not identified by is given, or the connection,
                target or provider is absent, or the scope and the catalog disagree, or the
                target is not whole.
        """
        given, target = _target_given(
            parts, ("connection", "scope", "catalog", *_TARGET_FIELDS, "provider"), of)
        if not given["provider"]:
            raise ConfigError(f"A '{of}' is identified by its provider.")
        return {"connection": given["connection"], "scope": given["scope"],
                "catalog": given["catalog"], "target": target, "provider": given["provider"]}


@dataclass(frozen=True)
class DatabaseExtendedPropertyIdentity(_WholeIdentity):
    """Which extended property: the one a target has by name, in the scope it states.

    The target is a canonical reference, with the parts that tell it from its namesakes, and
    whole as its own kind's identity states.
    """

    connection: str
    scope: str
    catalog: str
    target: DatabaseObjectReference
    name: str

    def to_dict(self) -> dict[str, Any]:
        """Its named parts, exactly as :meth:`from_parts` takes them: the target's own flat."""
        return {"connection": self.connection, "scope": self.scope, "catalog": self.catalog,
                **_target_dict(self.target), "name": self.name}

    @classmethod
    def _given(cls, of: str, parts: Mapping[str, Any]) -> dict[str, Any]:
        """The parts of an extended property, the target's flat; its target whole.

        Raises:
            ConfigError: When a part it is not identified by is given, or the connection,
                target or name is absent, or the scope and the catalog disagree, or the
                target is not whole.
        """
        given, target = _target_given(
            parts, ("connection", "scope", "catalog", *_TARGET_FIELDS, "name"), of)
        if not given["name"]:
            raise ConfigError(f"A '{of}' is identified by its name.")
        return {"connection": given["connection"], "scope": given["scope"],
                "catalog": given["catalog"], "target": target, "name": given["name"]}


#: The canonical kind words, and the words a provider's inventory uses for
#: each. The vocabulary is the database objects' (backlog 723), each of which
#: states its own ``KIND``.
_KIND_ALIASES: dict[str, str] = {
    "schema": "schemas",
    "schemas": "schemas",
    "type": "types",
    "types": "types",
    "sequence": "sequences",
    "sequences": "sequences",
    "table": "tables",
    "tables": "tables",
    "constraint": "constraints",
    "constraints": "constraints",
    "primary_key": "primary_keys",
    "primary_keys": "primary_keys",
    "foreign_key": "foreign_keys",
    "foreign_keys": "foreign_keys",
    "index": "indexes",
    "indexes": "indexes",
    "view": "views",
    "views": "views",
    "function": "functions",
    "functions": "functions",
    "procedure": "procedures",
    "procedures": "procedures",
    "trigger": "triggers",
    "triggers": "triggers",
}


def _kind_of(value: str) -> str:
    """A known kind in its canonical word; an unknown one stays as it is.

    Never a table by default: a kind no object owns must reach the listing's
    refusal, not become a DatabaseTable.
    """
    raw = (value or "").strip().lower()
    if raw in _KIND_ALIASES:
        return _KIND_ALIASES[raw]
    singular = raw.rstrip("s")
    if singular in _KIND_ALIASES:
        return _KIND_ALIASES[singular]
    return raw


def inventory_kind(kind: str) -> str:
    """The inventory's word for a canonical kind -- ``table`` for ``tables`` (#1429).

    The same vocabulary ``_KIND_ALIASES`` states, read the other way: the word a
    provider's inventory, and the database index built from it, call that kind.

    Raises:
        ConfigError: When the kind is no canonical kind with an inventory word.
    """
    canonical = _kind_of(kind)
    words = [word for word, of in _KIND_ALIASES.items() if of == canonical and word != of]
    if not words:
        raise ConfigError(f"'{kind}' is not a database object kind with an inventory word.")
    return words[0]


class _ReadDdl:
    """``read_ddl``: asked of a type with an address, or of an object for its own (723).

    One DDL contract under one name. Asked of the class, the caller addresses
    the object exactly as before. Asked of an object -- one a listing built --
    the object is the address: its identity, its table and name, or its
    schema's name. There is no second DDL method.
    """

    def __init__(self, read: Any) -> None:
        self._read = read
        self.__doc__ = read.__doc__

    def __get__(self, obj: Any, owner: type) -> Any:
        if obj is None:
            return MethodType(self._read, owner)
        read = self._read

        def own(conn: Any, adapter: Any = None, **options: Any) -> str:
            return read(owner, conn, *_address(obj), adapter, **options)

        own.__doc__ = read.__doc__
        return own


def _address(obj: Any) -> tuple[Any, ...]:
    """How an object addresses its own DDL: what its ``read_ddl`` is asked with."""
    if type(obj).IDENTITY is DatabaseChildIdentity:
        return (obj.table, obj.name)
    return (obj.identity,)


#: The identities of the objects that are listed in a catalog: the catalog is the listing's
#: context, so a reference to one never states it, as it never did. Every other identity
#: states its catalog in the reference, where it is not empty (#3040).
_LISTED_IN_CATALOG: tuple[type, ...] = (
    DatabaseObjectIdentity, DatabaseRoutineIdentity, DatabaseChildIdentity,
    DatabaseSchemaIdentity)


def _reference_of(kind: str, identity: Any) -> DatabaseObjectReference:
    """The canonical reference of an object of ``kind`` that ``identity`` names (#3040).

    The reference states what its identity states: schema, name and signature in their own
    fields and every other part, the catalog of an identity not listed in one among them, by
    name in ``parts``. The connection is never stated.

    Raises:
        AttributeError: For a catalog's identity, which has never had a reference: it is in
            no schema, and stating its empty name would collapse every catalog into one.
    """
    if isinstance(identity, DatabaseCatalogIdentity):
        raise AttributeError("'DatabaseCatalogIdentity' object has no attribute 'schema'")
    if isinstance(identity, DatabaseSchemaIdentity):
        return DatabaseObjectReference(kind=kind, schema=identity.schema, name=identity.schema)
    if isinstance(identity, DatabaseChildIdentity):
        return DatabaseObjectReference(
            kind=kind, schema=identity.table.schema, name=identity.name,
            table=identity.table.name)
    given = identity.to_dict()
    left_out = {"connection", "schema", "name", "signature"}
    if isinstance(identity, _LISTED_IN_CATALOG):
        left_out.add("catalog")
    parts = tuple((part, str(value or "")) for part, value in given.items()
                  if part not in left_out and str(value or ""))
    return DatabaseObjectReference(
        kind=kind, schema=str(given.get("schema") or ""), name=str(given.get("name") or ""),
        signature=str(given.get("signature") or ""), parts=parts,
    )


def _subtypes(root: type) -> list[type]:
    """Every type derived from ``root``, at any depth."""
    found: list[type] = []
    for sub in root.__subclasses__():
        found.append(sub)
        found.extend(_subtypes(sub))
    return found


def _identity_of_kind(kind: str) -> type:
    """The identity of the objects of ``kind``, as the type that states the kind states it.

    A column is not a database object but a member of a table, and the identity it has is
    the one a table child has (``DatabaseColumn.subject_reference``).

    Raises:
        ConfigError: When no database object states the kind.
    """
    if kind == DatabaseColumn.KIND:
        return DatabaseChildIdentity
    for owner in _subtypes(DatabaseObject):
        if getattr(owner, "KIND", None) == kind:
            return owner.IDENTITY
    raise ConfigError(f"A '{kind}' is not a kind of database object, so it cannot be a target.")


def _legacy_exact(owner: type, given: Mapping[str, str]) -> Any:
    """The identity of an existing kind, from its parts exactly as stated.

    The five existing identities strip what they are given, and are not changed: a target
    is whole when they say it is (``_whole_target``), and is then built here as it was
    stated, so a quoted identifier that begins or ends with a space is the identifier.
    """
    where = {"connection": given["connection"], "catalog": given["catalog"],
             "schema": given["schema"]}
    if owner is DatabaseSchemaIdentity:
        return DatabaseSchemaIdentity(**where)
    if owner is DatabaseChildIdentity:
        return DatabaseChildIdentity(
            table=DatabaseObjectIdentity(**where, name=given["table"]), name=given["name"])
    if owner is DatabaseRoutineIdentity:
        return DatabaseRoutineIdentity(**where, name=given["name"], signature=given["signature"])
    return DatabaseObjectIdentity(**where, name=given["name"])


def _whole_target(
    target: DatabaseObjectReference, connection: str, catalog: str, of: str,
) -> None:
    """Refuse a target that is not whole as its own kind's identity states it (#3040).

    The target is rebuilt as the identity of its kind from what it states, with the
    connection and, for an object listed in a catalog, the catalog of the relationship it is
    the target of; the identity refuses what is missing or foreign, and what that identity
    would state back must be the target itself, so a target is stated one way only.

    A comment, label, privilege or property is kept with the object it is on: PostgreSQL keeps
    them in the database of an object of a database, and in the shared catalogs for a role,
    database or tablespace; a provider with no catalog keeps them with objects that have
    none. So one named at the server, without a catalog, targets only an object that has
    none, and one named in a catalog targets only an object of that catalog. A cluster-wide
    role is therefore never stated with a catalog, and a target of a catalog is only ever
    stated with that catalog, so two of them in two catalogs are two.

    Raises:
        ConfigError: When the target's kind is not a database object's, its identity refuses
            it, it is not the reference its identity states, or it is not where its
            relationship is named.
    """
    owner = _identity_of_kind(target.kind)
    if owner is DatabaseCatalogIdentity:
        raise ConfigError(f"A '{of}' cannot target a catalog: a catalog has no reference.")
    if owner is DatabaseSchemaIdentity:
        stated = {"schema": target.schema}
    elif owner is DatabaseChildIdentity:
        stated = {"schema": target.schema, "table": target.table, "name": target.name}
    else:
        stated = {**dict(target.parts), "schema": target.schema, "name": target.name,
                  "signature": target.signature}
    stated["connection"] = connection
    if issubclass(owner, _LISTED_IN_CATALOG):
        stated["catalog"] = catalog
    try:
        if issubclass(owner, _LISTED_IN_CATALOG):
            # The existing identities decide what is whole, on the same parts with each value
            # that is stated made one character: they strip, and a name of spaces is a name.
            owner.from_parts(target.kind, **{
                part: "x" if value else "" for part, value in stated.items()})
            identity = _legacy_exact(owner, stated)
        else:
            identity = owner.from_parts(target.kind, **stated)
    except ConfigError as exc:
        raise ConfigError(f"A '{of}' target is not a whole '{target.kind}': {exc}") from exc
    if _reference_of(target.kind, identity) != target:
        raise ConfigError(
            f"A '{of}' target is not the canonical reference of a '{target.kind}'.")
    in_catalog = str(identity.to_dict().get("catalog") or "")
    if in_catalog == catalog:
        return
    if not catalog:
        raise ConfigError(
            f"A '{of}' named at the server cannot target a '{target.kind}' of the catalog "
            f"'{in_catalog}': that is named in the catalog.")
    if not in_catalog:
        raise ConfigError(
            f"A '{of}' named in the catalog '{catalog}' cannot target a '{target.kind}' "
            f"named at the server: that is named at the server.")
    raise ConfigError(
        f"A '{of}' named in the catalog '{catalog}' cannot target a '{target.kind}' of the "
        f"catalog '{in_catalog}'.")


def _reference(obj: Any) -> DatabaseObjectReference:
    """The object's canonical reference, from its own identity."""
    kind = type(obj).KIND
    if isinstance(obj, DatabaseSchema):
        return DatabaseObjectReference(kind=kind, schema=obj.schema, name=obj.schema)
    if type(obj).IDENTITY is DatabaseChildIdentity:
        return DatabaseObjectReference(
            kind=kind, schema=obj.table.schema, name=obj.name, table=obj.table.name,
        )
    return _reference_of(kind, obj.identity)


#: What a field declares, in its metadata, to be written by ``DatabaseObject.to_dict``
#: (#3040). The fields are the registry: a field that does not declare it is not written.
_WRITTEN: Mapping[str, bool] = {"serialize": True}


def _written(value: Any) -> Any:
    """A held value as it is written: a sequence as a list, an object by its own writing.

    None stays None, so what is not available is never written as what is empty.
    """
    if isinstance(value, (tuple, list)):
        return [_written(one) for one in value]
    if isinstance(value, DatabaseObjectReference):
        return value._to_dict()
    own = getattr(value, "to_dict", None)
    return value if own is None else own()


@dataclass(frozen=True)
class DatabaseObject:
    """What every database object with an identity shares (#1439), and nothing else.

    Its type's ``KIND`` and ``IDENTITY`` -- stated by each type -- and the behaviour
    that follows from them alone: building its identity from named parts, reading
    the object an identity names, its canonical reference, and listing every one
    the database holds. What an object is made of, how it reads itself, its DDL
    and its serialization stay with its own type. It carries no type
    discriminator: the class says which object it is.
    """

    #: Its kind in the canonical vocabulary (backlog 723). Stated by each type.
    KIND: ClassVar[str]
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type]
    #: Which of its fields holds what it contains (#1440): ``columns`` or
    #: ``parameters``; None for an object that contains no members. What it holds,
    #: never whether anything shows it.
    MEMBERS: ClassVar[str | None] = None
    identify = classmethod(_identify)
    read_identified = classmethod(_read_identified)
    reference = property(_reference)
    #: What it depends on (#3040): None where that is not available -- not established, or not
    #: established completely -- and an empty tuple where the dependency set is known to be
    #: empty. Never one for the other. Declared here, once, for every database object, and by
    #: name only: no type takes it positionally, so no argument is ever taken for it.
    depends_on: tuple[DatabaseObjectReference, ...] | None = field(
        default=None, kw_only=True, metadata=_WRITTEN)
    #: Whether it is written as its identity (#3040). Every type is, except where its own
    #: fields state what its identity is made of.
    _WRITES_IDENTITY: ClassVar[bool] = True

    def __post_init__(self) -> None:
        """Refuse an identity that is not this type's kind of identity (#3040).

        Construction, copying and replacing state what ``identify`` and ``read_identified``
        state: a shell holding another class's identity would have a reference its kind has no
        identity for. A table child holds no identity field, and has the one it is built from.

        Raises:
            ConfigError: When the identity it holds is not an instance of its ``IDENTITY``, or
                a table child is owned by anything but a ``DatabaseObjectIdentity``.
            TypeError: When the dependencies it holds are neither None nor a tuple of
                references.
        """
        held_dependencies = self.depends_on
        if held_dependencies is not None and not (
            isinstance(held_dependencies, tuple)
            and all(isinstance(one, DatabaseObjectReference) for one in held_dependencies)
        ):
            raise TypeError(
                f"{type(self).__name__}: depends_on is None (not available) or a tuple of "
                f"DatabaseObjectReference, not {held_dependencies!r}.")
        held = self.__dict__.get("identity")
        if "identity" in self.__dict__ and not isinstance(held, type(self).IDENTITY):
            raise ConfigError(
                f"A '{type(self).KIND}' is identified by a {type(self).IDENTITY.__name__}, "
                f"not a {type(held).__name__}.")
        if getattr(type(self), "IDENTITY", None) is DatabaseChildIdentity:
            # the identity of a table child is computed from its table, so it is the table
            # that is held to be one: a routine's identity names no table
            _require_table(type(self).KIND, getattr(self, "table", None))
        # a type that is also something else (a mapped object holds its own state) keeps
        # what it did: this one is cooperative, so neither shadows the other
        after = getattr(super(), "__post_init__", None)
        if after is not None:
            after()

    @classmethod
    def list(
        cls, conn: Any, connection: str, database: str | None = None, adapter: Any = None,
    ) -> tuple[Any, ...]:
        """Every object of this type the database holds, unread (backlog 723): the one listing
        of every type, whose members each type states (``_listing``)."""
        return cls._listing(conn, connection, database, adapter)

    @classmethod
    def _listing(
        cls, conn: Any, connection: str, database: str | None, adapter: Any,
    ) -> tuple[Any, ...]:
        """Where this type's members come from: its provider's inventory, asked for this kind
        only. A type that is enumerated from elsewhere (a schema, a catalog) states it."""
        return _listed(cls, conn, connection, database, adapter, kinds=cls._inventory_kinds())

    def subject_reference(self) -> dict[str, Any] | None:
        """This object as a subject: its kind and its identity alone (#1955).

        The one construction of a database object's subject reference, so the same
        object has the same reference whichever application holds it. Never its
        columns, keys or DDL, which change; None for an object with no identity.
        """
        identity = getattr(self, "identity", None)
        if identity is None:
            return None
        return {"kind": self.KIND, **identity.to_dict()}

    # -- what an object that states nothing of its own inherits (#3040) ----------------------
    #
    # An object that holds its identity and what it depends on, and nothing else, is built from
    # an inventory row, serialized and read back here. What differs between the ways an object
    # is named is its identity's -- how a row states it, how it is addressed, how the object
    # holds it -- and is asked of the identity; nothing here asks which identity it is. A type
    # that states any of it states it itself, and these are never reached for it.

    @classmethod
    def _inventory_kinds(cls) -> tuple[str, ...]:
        """The kinds the provider's inventory is asked for to list this type: its own, or, for
        a type that is a partition of another's entries (a key is a constraint), the word the
        provider states them by. The one use of the inventory's ``kinds`` filter, for a
        listing and for a read."""
        return ("constraints",) if hasattr(cls, "_owns_constraint") else (cls.KIND,)

    @classmethod
    def _require_operation(cls, conn: Any, adapter: Any, operation: str) -> None:
        """Refuse an operation the provider does not state for this kind (#3040).

        The one place a database object asks what its provider supports: the provider's one
        declaration, by kind and operation, before the operation is attempted. A kind or an
        operation a provider never supports is not an object that is not there: asking for it
        is unsupported, and answering "not found" would say the database lacks what the
        provider cannot see or do. A provider that does not say is refused by name, and is not
        taken to support everything.

        Raises:
            UnsupportedDatabaseCapabilityError: When the provider does not state the operation
                for the kind, or does not say what it supports, naming the type, provider,
                kind and operation.
        """
        try:
            adapter.require_object_operation(conn, cls.KIND, operation)
        except UnsupportedDatabaseCapabilityError as refused:
            raise UnsupportedDatabaseCapabilityError(
                f"{cls.__name__}: '{operation}' of '{cls.KIND}' is not supported: "
                f"{refused}") from refused

    @classmethod
    def _require_identity(cls, operation: str, identity: Any) -> None:
        """Refuse an identity that is not this type's kind of identity (#3040).

        Raises:
            ConfigError: When ``identity`` is not an instance of this type's ``IDENTITY``.
        """
        if not isinstance(identity, cls.IDENTITY):
            raise ConfigError(
                f"{cls.__name__}.{operation}: a '{cls.KIND}' is named by a "
                f"{cls.IDENTITY.__name__}, not a {type(identity).__name__}.")

    @classmethod
    def drop(cls, conn: Any, identity: Any, adapter: Any = None) -> None:
        """Destroy this object (#3040): the one structural drop, for every database object.

        The provider's declaration is asked first, by this type's kind: an object the provider
        does not state a drop for is refused, naming the provider, the kind and the operation,
        before anything is run. How it is dropped is the type's (``_drop``); its syntax is the
        provider's.

        Raises:
            ConfigError: When ``identity`` is not this type's kind of identity.
            UnsupportedDatabaseCapabilityError: When the provider does not state a drop of this
                kind, or no statement is composed for it.
            DatabaseError: Naming the object, if the drop fails.
        """
        cls._require_identity("drop", identity)
        adapter = adapter or _adapter()
        cls._require_operation(conn, adapter, "drop")
        cls._drop(conn, identity, adapter)

    @classmethod
    def _drop(cls, conn: Any, identity: Any, adapter: Any) -> None:
        """How this type is dropped: refused where no statement is composed for it (#3040).

        Raises:
            UnsupportedDatabaseCapabilityError: Always, naming the type, provider and kind.
        """
        raise UnsupportedDatabaseCapabilityError(
            f"{cls.__name__}: 'drop' of '{cls.KIND}' on provider '{adapter.provider(conn)}' "
            "has no statement composed for it.")

    @classmethod
    def create(
        cls, conn: Any, identity: Any, columns: list[tuple[str, LogicalType]],
        adapter: Any = None,
    ) -> "DatabaseObject":
        """Create this object (#3040): the one structural create, for every database object.

        Asked of the provider first, as ``drop`` is. ``columns`` is what the object is made of,
        as Rey logical types; how it is made is the type's (``_create``).

        Raises:
            ConfigError: When ``identity`` is not this type's kind of identity.
            UnsupportedDatabaseCapabilityError: When the provider does not state a create of
                this kind, or no statement is composed for it.
            DatabaseError: When it is not given what it is made of, or the create fails.
        """
        cls._require_identity("create", identity)
        adapter = adapter or _adapter()
        cls._require_operation(conn, adapter, "create")
        return cls._create(conn, identity, columns, adapter)

    @classmethod
    def _create(
        cls, conn: Any, identity: Any, columns: list[tuple[str, LogicalType]], adapter: Any,
    ) -> "DatabaseObject":
        """How this type is created: refused where no statement is composed for it (#3040).

        Raises:
            UnsupportedDatabaseCapabilityError: Always, naming the type, provider and kind.
        """
        raise UnsupportedDatabaseCapabilityError(
            f"{cls.__name__}: 'create' of '{cls.KIND}' on provider '{adapter.provider(conn)}' "
            "has no statement composed for it.")

    @classmethod
    def _row_state(cls, row: dict[str, Any]) -> dict[str, Any]:
        """What else a type holds that its inventory row states, by the name of its field:
        nothing, for a type that holds only its identity and what it depends on."""
        return {}

    @classmethod
    def _from_inventory(
        cls, row: dict[str, Any], connection: str, catalog: str,
    ) -> "DatabaseObject":
        """One object of this type from the inventory row it claimed, as ``list`` builds it.

        Its identity builds itself from the row, and refuses a row that does not state what
        names the object; the dependencies the row lists are the object's, and a row that
        states none leaves them not available.

        Raises:
            DatabaseError: When the row states no identity, or no schema where one is needed.
            ConfigError: When the identity refuses the parts the row states.
        """
        identity = cls.IDENTITY.from_row(cls.KIND, row, connection, catalog)
        return identity.held_by(
            cls, depends_on=_stated_dependencies(row), **cls._row_state(row))

    @classmethod
    @_one_read
    def read(cls, conn: Any, *given: Any) -> "DatabaseObject":
        """The object an identity names (#3040): the one read of every type.

        It is addressed as ``read_identified`` addresses it, by its identity's own address,
        and read as its type reads it (``_read_one``).

        Raises:
            TypeError: When it is not addressed as its identity is.
            DatabaseError: When there is no such object, or more than one.
        """
        identity, adapter = cls.IDENTITY.from_address(cls.KIND, given)
        return cls._read_one(conn, identity, adapter or _adapter())

    @classmethod
    def _read_one(cls, conn: Any, identity: Any, adapter: Any) -> "DatabaseObject":
        """The object an identity names, as the inventory holds it.

        Found among the objects of this type that ``list`` builds, by the claim and the build
        the listing uses: never a statement of its own, and so never an object the inventory
        does not list. A type whose object is read more fully than its listing builds it states
        its own.

        Raises:
            DatabaseError: When the inventory holds no such object, or holds it more than once.
        """
        return cls._exactly_one(identity, cls._candidates(conn, identity, adapter))

    @classmethod
    def _candidates(cls, conn: Any, identity: Any, adapter: Any) -> tuple[Any, ...]:
        """The objects ``read`` looks among: this type's own listing, in the connection and
        catalog the identity states, from the inventory asked for this kind only."""
        stated = identity.to_dict()
        return _listed(cls, conn, stated["connection"], stated.get("catalog") or None, adapter,
                       kinds=cls._inventory_kinds())

    @classmethod
    def _named_by(cls, identity: Any) -> str:
        """The parts of an identity that are stated, as a refusal names the object."""
        return ", ".join(f"{part}={value}" for part, value in identity.to_dict().items()
                         if value)

    @classmethod
    def _exactly_one(cls, identity: Any, candidates: Iterable[Any]) -> "DatabaseObject":
        """The one candidate that has this identity.

        Raises:
            DatabaseError: When there is none, or more than one.
        """
        found = [one for one in candidates if one.identity == identity]
        named = cls._named_by(identity)
        if not found:
            raise DatabaseError(f"{cls.KIND} not found: {named}")
        if len(found) > 1:
            raise DatabaseError(
                f"{cls.KIND} {named} is listed more than once; exactly one is required.")
        return found[0]

    @_ReadDdl
    def read_ddl(cls, conn: Any, *given: Any, **options: Any) -> str:
        """The DDL of the object an identity names (#3040): the one of every type.

        Addressed as ``read`` is, and answered as its type's definition is (``_definition``);
        asked of an object, the object is the address.

        Raises:
            TypeError: When it is not addressed as its identity is.
            UnsupportedDatabaseCapabilityError: When the provider supplies no definition for
                this kind, naming the type's kind and the provider.
            DatabaseError: When the provider holds no such object.
        """
        identity, adapter = cls.IDENTITY.from_address(cls.KIND, given)
        adapter = adapter or _adapter()
        cls._require_operation(conn, adapter, "definition")
        return cls._definition(conn, identity, adapter, **options)

    @classmethod
    def _definition(cls, conn: Any, identity: Any, adapter: Any, **options: Any) -> str:
        """The definition its provider supplies for this kind of object, as its catalog states it.

        What an object's DDL is, is what its provider's catalog says of that kind of object:
        nothing here knows it, so it is asked of the provider's one native-definition
        primitive, by the kind and the identity's parts, and what it answers is stated. A
        provider that supplies none is refused, never answered with guessed DDL. A type that
        states its definition itself states it here.

        Raises:
            UnsupportedDatabaseCapabilityError: When the provider supplies no definition for
                this kind, naming the type's kind and the provider.
            DatabaseError: When the provider holds no such object.
        """
        try:
            definition = str(adapter.object_native_definition(
                conn, cls.KIND, identity.to_dict()))
        except UnsupportedDatabaseCapabilityError as refused:
            raise UnsupportedDatabaseCapabilityError(
                f"{cls.__name__}.read_ddl: no DDL is stated for a '{cls.KIND}' on provider "
                f"'{adapter.provider(conn)}'.") from refused
        if not definition.strip():
            raise DatabaseError(f"{cls.KIND} not found: {cls._named_by(identity)}")
        return definition

    def _derived(self) -> dict[str, Any]:
        """What it writes that no field holds: a value it works out (#3040). None by default."""
        return {}

    def to_dict(self) -> dict[str, Any]:
        """The object as it is written (#3040): the one serialization of every database object.

        Its identity, unless its own fields state it; what the type works out (``_derived``);
        and each field that declares, in its metadata, that it is written. A field that
        declares nothing is not written. What it depends on is written as it is held: null
        where it is not available, an empty list where it is known to be none, and the
        references where there are some -- never one for another.
        """
        written: dict[str, Any] = {}
        if type(self)._WRITES_IDENTITY:
            written["identity"] = self.identity.to_dict()
        written.update(self._derived())
        for item in dataclass_fields(self):
            if item.metadata.get("serialize"):
                written[item.name] = _written(getattr(self, item.name))
        return written


@dataclass(frozen=True)
class DatabaseColumn:
    """One column, in the position the provider reported it.

    The one owner of a column definition (backlog 721): the fragment a table's
    DDL lists for it, composed from this column's own physical facts. Not a
    statement -- a column has no standalone CREATE, and table-level CREATE or
    ALTER syntax is DatabaseTable's.
    """

    name: str
    type: str
    nullable: bool
    default: str | None
    ordinal: int
    ddl: str = ""
    #: How the column is generated as an identity: ``always``, ``by_default``,
    #: or None for none (backlog 911). An identity column has no default.
    identity: str | None = None

    #: Its kind in the canonical vocabulary: what a table's ``MEMBERS`` names it.
    KIND: ClassVar[str] = "columns"

    def subject_reference(self, table: DatabaseObjectIdentity) -> dict[str, Any]:
        """This column as a subject (#1955, #2149): a child of its table. The table that
        holds it supplies its identity; the column names itself within it, as every table
        child is identified (``DatabaseChildIdentity``).

        Raises:
            ConfigError: When ``table`` is not a ``DatabaseObjectIdentity``.
        """
        _require_table(self.KIND, table)
        return {"kind": self.KIND, **DatabaseChildIdentity(table=table, name=self.name).to_dict()}

    def definition(self, conn: Any, adapter: Any = None) -> str:
        """This column's definition fragment: name, type, default or identity, nullability.

        ``type`` is the physical type the destination reported, or the one
        DatabaseType resolved for it. The name is quoted by the provider's own
        rule; a provider that takes no explicit NULL (``column_states_null``) gets none. An identity
        column keeps which identity it has (``always`` or ``by_default``); the provider
        states it in its own syntax, and it creates its sequence -- so that sequence is
        not exported on its own (911).

        Raises:
            DatabaseError: For an identity kind this column cannot state.
            UnsupportedDatabaseCapabilityError: When the provider states no identity syntax.
        """
        adapter = adapter or _adapter()
        parts = [adapter.quote_identifier(conn, self.name), self.type]
        if self.identity is not None:
            try:
                parts.append(adapter.identity_clause(conn, self.identity))
            except UnsupportedDatabaseCapabilityError:
                raise
            except DatabaseError as error:
                raise DatabaseError(f"column {self.name}: {error}") from error
        if self.default is not None:
            parts.append(f"DEFAULT {self.default}")
        if not self.nullable:
            parts.append("NOT NULL")
        elif adapter.column_states_null(conn):
            parts.append("NULL")
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "nullable": self.nullable,
            "default": self.default,
            "ordinal": self.ordinal,
            "ddl": self.ddl,
        }


#: Each parameter mode's role in a call (backlog 747). An input is passed by
#: the caller; an output comes back; INOUT is both. A TABLE parameter is a
#: column of the routine's result, so it is an output.
_PARAMETER_ROLES: dict[str, str] = {
    "IN": "input",
    "VARIADIC": "input",
    "OUT": "output",
    "TABLE": "output",
    "INOUT": "input_output",
}


def parameter_role(mode: str | None) -> str:
    """What a parameter mode means to a caller: input, output or input_output (747).

    The one reading of a provider's mode spelling; an unknown or missing mode
    is an input, as a parameter with no stated mode is.
    """
    return _PARAMETER_ROLES.get(str(mode or "").upper(), "input")


#: Each data-type category (#1426) and the type names that are of it, as a
#: database reports a column's or parameter's type: lower case, without its
#: bounds. A type is matched whole first, then by its first word ("timestamp
#: with time zone", "character varying").
_TYPE_CATEGORIES: dict[str, frozenset[str]] = {
    "text": frozenset({
        "text", "character", "char", "varchar", "bpchar", "citext", "name", "string",
        "nchar", "nvarchar", "ntext", "tinytext", "mediumtext", "longtext", "clob",
    }),
    "number": frozenset({
        "smallint", "integer", "int", "int2", "int4", "int8", "bigint", "tinyint",
        "mediumint", "decimal", "numeric", "real", "double", "double precision",
        "float", "float4", "float8", "money", "smallmoney", "smallserial", "serial",
        "bigserial", "hugeint", "ubigint", "uinteger", "usmallint", "utinyint",
    }),
    "temporal": frozenset({
        "date", "time", "timetz", "timestamp", "timestamptz", "interval", "datetime",
        "datetime2", "smalldatetime", "datetimeoffset", "year",
    }),
    "boolean": frozenset({"boolean", "bool", "bit"}),
    "json": frozenset({"json", "jsonb"}),
    "identifier": frozenset({"uuid", "uniqueidentifier"}),
}
#: The category of a type no category names (#1426).
_OTHER_TYPE_CATEGORY = "other"


def data_type_category(data_type: str | None) -> str:
    """The category of a reported data type (#1426): text, number, temporal,
    boolean, json, identifier, or other.

    Read from the type name alone -- its bounds ("(10,2)") dropped, matched
    whole and then by its first word. An array, and any type no category
    names, is ``other``; nothing is guessed from a column's name or values.
    """
    spelled = str(data_type or "").strip().lower()
    if spelled.endswith("]"):
        return _OTHER_TYPE_CATEGORY
    base = spelled.split("(", 1)[0].strip()
    words = base.split()
    for candidate in (base, words[0] if words else ""):
        for category, names in _TYPE_CATEGORIES.items():
            if candidate in names:
                return category
    return _OTHER_TYPE_CATEGORY


@dataclass(frozen=True)
class DatabaseParameter:
    """One routine parameter, in the position its provider reported it (backlog 747).

    ``mode`` is the provider's parameter mode in the canonical spelling -- IN,
    OUT, INOUT, VARIADIC or TABLE -- and ``role`` is what that mode means to a
    caller. ``has_default`` is authoritative where the provider states it and
    None where the provider cannot state it; it is never inferred from a
    default expression the reader could not see.
    ``default`` is that expression where the provider exposes it, else None.
    """

    name: str
    ordinal: int
    type: str
    mode: str
    has_default: bool | None
    default: str | None = None

    #: Its kind in the canonical vocabulary: what a routine's ``MEMBERS`` names it.
    KIND: ClassVar[str] = "parameters"

    @property
    def role(self) -> str:
        """input, output or input_output, from the mode."""
        return parameter_role(self.mode)

    def subject_reference(self, routine: "DatabaseRoutineIdentity") -> dict[str, Any]:
        """This parameter as a subject (#1955, #2149): a child of its routine, inheriting
        the routine's complete identity -- connection, catalog, schema, name and the
        signature that tells it from its overloads -- and naming itself within it, as a
        table child names itself within its table."""
        return {"kind": self.KIND, "connection": routine.connection, "catalog": routine.catalog,
                "schema": routine.schema, "routine": routine.name,
                "signature": routine.signature, "name": self.name}

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ordinal": self.ordinal,
            "type": self.type,
            "mode": self.mode,
            "role": self.role,
            "has_default": self.has_default,
            "default": self.default,
        }


@dataclass(frozen=True)
class DatabasePrimaryKey(DatabaseObject):
    """A relation's primary key. Its columns are ordered and that order means something."""

    name: str = field(metadata=_WRITTEN)
    #: The table it belongs to: half of its identity, always present (#1141).
    table: DatabaseObjectIdentity
    columns: tuple[str, ...] = field(default=(), metadata=_WRITTEN)
    ddl: str = field(default="", metadata=_WRITTEN)

    #: Whether it is written as its identity (#3040): not where its own fields
    #: state it, as a table child's name and a schema's parts do.
    _WRITES_IDENTITY: ClassVar[bool] = False
    #: Its kind in the canonical vocabulary (backlogs 723, 1102): its own, not
    #: the provider's shared word for every constraint.
    KIND: ClassVar[str] = "primary_keys"
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type] = DatabaseChildIdentity
    #: Its identity, as its table and name state it (#2149).
    identity = property(_child_identity)

    @staticmethod
    def _owns_constraint(kind: str) -> bool:
        """Which constraint kinds are this type's: the one partition, to list and to write."""
        return kind == "primary_key"

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseChildIdentity, adapter: Any,
    ) -> "DatabasePrimaryKey":
        """This one primary key, as its table's read builds it (backlog 1102).

        Raises:
            DatabaseError: When the table, or its primary key of that name, is absent.
        """
        return _table_child(
            cls, conn, identity.table, identity.name, adapter,
            lambda read: (read.primary_key,) if read.primary_key else (),
        )

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseChildIdentity, adapter: Any, *, database_name: str = "",
    ) -> str:
        """This primary key's own standalone DDL (backlog 695): added to its table afterwards.
        Where the table's own definition already creates it, that is the table's.

        Raises:
            DatabaseError: If there is no such constraint, or it is not a primary key.
            UnsupportedDatabaseCapabilityError: If the provider answers neither.
        """
        return _constraint_ddl(
            cls.__name__, cls._owns_constraint, conn, identity.table, identity.name, adapter,
            database_name=database_name,
        )


@dataclass(frozen=True)
class DatabaseForeignKey(DatabaseObject):
    """One foreign key: local columns, and what they point at.

    The target is named the same way anything else is -- by schema and name --
    so a reader can find it without being handed a second identity object for a
    relation this one does not own.
    """

    name: str = field(metadata=_WRITTEN)
    #: The table it belongs to: half of its identity, always present (#1141).
    table: DatabaseObjectIdentity
    columns: tuple[str, ...] = field(default=(), metadata=_WRITTEN)
    referenced_schema: str = field(default="", metadata=_WRITTEN)
    referenced_table: str = field(default="", metadata=_WRITTEN)
    referenced_columns: tuple[str, ...] = field(default=(), metadata=_WRITTEN)
    ddl: str = field(default="", metadata=_WRITTEN)

    #: Whether it is written as its identity (#3040): not where its own fields
    #: state it, as a table child's name and a schema's parts do.
    _WRITES_IDENTITY: ClassVar[bool] = False
    #: Its kind in the canonical vocabulary (backlogs 723, 1102): its own, not
    #: the provider's shared word for every constraint.
    KIND: ClassVar[str] = "foreign_keys"
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type] = DatabaseChildIdentity
    #: Its identity, as its table and name state it (#2149).
    identity = property(_child_identity)

    @staticmethod
    def _owns_constraint(kind: str) -> bool:
        """Which constraint kinds are this type's: the one partition, to list and to write."""
        return kind == "foreign_key"

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseChildIdentity, adapter: Any,
    ) -> "DatabaseForeignKey":
        """This one foreign key, as its table's read builds it (backlog 1102).

        Raises:
            DatabaseError: When the table, or its foreign key of that name, is absent.
        """
        return _table_child(
            cls, conn, identity.table, identity.name, adapter, lambda read: read.foreign_keys)

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseChildIdentity, adapter: Any, *, database_name: str = "",
    ) -> str:
        """This foreign key's own standalone DDL (backlog 695): added to its table afterwards.
        Where the table's own definition already creates it, that is the table's.

        Raises:
            DatabaseError: If there is no such constraint, or it is not a foreign key.
            UnsupportedDatabaseCapabilityError: If the provider answers neither.
        """
        return _constraint_ddl(
            cls.__name__, cls._owns_constraint, conn, identity.table, identity.name, adapter,
            database_name=database_name,
        )


@dataclass(frozen=True)
class DatabaseIndex(DatabaseObject):
    """One index, and whether it enforces uniqueness."""

    name: str = field(metadata=_WRITTEN)
    #: The table it belongs to: half of its identity, always present (#1141).
    table: DatabaseObjectIdentity
    columns: tuple[str, ...] = field(default=(), metadata=_WRITTEN)
    unique: bool = field(default=False, metadata=_WRITTEN)
    ddl: str = field(default="", metadata=_WRITTEN)

    #: Whether it is written as its identity (#3040): not where its own fields
    #: state it, as a table child's name and a schema's parts do.
    _WRITES_IDENTITY: ClassVar[bool] = False
    #: Its kind in the canonical vocabulary (backlog 723).
    KIND: ClassVar[str] = "indexes"
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type] = DatabaseChildIdentity
    #: Its identity, as its table and name state it (#2149).
    identity = property(_child_identity)

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseChildIdentity, adapter: Any,
    ) -> "DatabaseIndex":
        """This one index, as its table's read builds it (backlog 1102).

        Raises:
            DatabaseError: When the table, or its index of that name, is absent.
        """
        return _table_child(
            cls, conn, identity.table, identity.name, adapter, lambda read: read.indexes)

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseChildIdentity, adapter: Any, *, database_name: str = "",
    ) -> str:
        """This index's own DDL (backlog 695).

        What the statement is, and how it is spelled, is its provider's (``index_definition``):
        the one its server supplies, or one composed from the key columns the catalog states.
        Ordinary and unique indexes only: a primary key's backing index is the primary key,
        whose DDL is DatabasePrimaryKey's, and is refused here.

        Raises:
            DatabaseError: If there is no such index, or it backs the primary key.
            UnsupportedDatabaseCapabilityError: If the provider answers neither.
        """
        table, name = identity.table, identity.name
        where = f"{table.schema}.{table.name}.{name}"
        catalog = adapter.index_column_catalog(
            conn, table.schema, table.name, name, database_name=database_name,
        )
        if not catalog:
            raise DatabaseError(f"index not found: {where}")
        if catalog["primary"]:
            raise DatabaseError(
                f"index {where} backs the primary key; its DDL is DatabasePrimaryKey's"
            )
        definition = adapter.index_definition(conn, table.schema, table.name, name, catalog)
        if not definition.strip():
            raise DatabaseError(f"index not found: {where}")
        return definition


@dataclass(frozen=True)
class DatabaseFullTextIndex(DatabaseIndex):
    """A full-text index (#3040): an index -- its table, name and columns are DatabaseIndex's
    own -- that serves full-text search."""

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "full_text_indexes"

    # An index is read from its table's indexes and its DDL composed from the key columns the
    # catalog states, neither of which is a full-text index's: it is found in the inventory of
    # its own kind and defined as its provider defines that kind (#3040).

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseChildIdentity, adapter: Any,
    ) -> "DatabaseFullTextIndex":
        """The full-text index the inventory holds, as every listed object is read."""
        return super(DatabaseIndex, cls)._read_one(conn, identity, adapter)

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseChildIdentity, adapter: Any, **options: Any,
    ) -> str:
        """The definition its provider's catalog states for a full-text index."""
        return super(DatabaseIndex, cls)._definition(conn, identity, adapter, **options)


@dataclass(frozen=True)
class DatabaseConstraint(DatabaseObject):
    """One constraint, in the provider's own word for what kind it is."""

    name: str = field(metadata=_WRITTEN)
    #: The table it belongs to: half of its identity, always present (#1141).
    table: DatabaseObjectIdentity
    columns: tuple[str, ...] = field(default=(), metadata=_WRITTEN)
    kind: str = field(default="", metadata=_WRITTEN)
    ddl: str = field(default="", metadata=_WRITTEN)

    #: Whether it is written as its identity (#3040): not where its own fields
    #: state it, as a table child's name and a schema's parts do.
    _WRITES_IDENTITY: ClassVar[bool] = False
    #: Its kind in the canonical vocabulary (backlog 723).
    KIND: ClassVar[str] = "constraints"
    #: The kind a unique constraint carries (#1426: the map marks its columns).
    UNIQUE: ClassVar[str] = "unique"
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type] = DatabaseChildIdentity
    #: Its identity, as its table and name state it (#2149).
    identity = property(_child_identity)

    @staticmethod
    def _owns_constraint(kind: str) -> bool:
        """Which constraint kinds are this type's: the one partition, to list and to write."""
        return kind not in ("primary_key", "foreign_key")

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseChildIdentity, adapter: Any,
    ) -> "DatabaseConstraint":
        """This one unique or check constraint, as its table's read builds it (backlog 1102).

        Raises:
            DatabaseError: When the table, or its constraint of that name, is absent.
        """
        return _table_child(
            cls, conn, identity.table, identity.name, adapter, lambda read: read.constraints)

    @classmethod
    def _row_state(cls, row: dict[str, Any]) -> dict[str, Any]:
        """The kind of constraint its row states, which no other type holds."""
        return {"kind": str(row.get("kind") or "")}

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseChildIdentity, adapter: Any, *, database_name: str = "",
    ) -> str:
        """This unique or check constraint's own standalone DDL (backlog 695): added to its
        table afterwards. Where the table's own definition already creates it, that is the
        table's.

        Raises:
            DatabaseError: If there is no such constraint, or it is a primary or foreign key.
            UnsupportedDatabaseCapabilityError: If the provider answers neither.
        """
        return _constraint_ddl(
            cls.__name__, cls._owns_constraint,
            conn, identity.table, identity.name, adapter, database_name=database_name,
        )


@dataclass(frozen=True)
class DatabaseSequence(DatabaseObject):
    """One sequence, named within its schema (backlog 695).

    Its identity is schema and name -- never a name with the schema folded
    into it, and never a provider handle.
    """

    identity: DatabaseObjectIdentity
    ddl: str = field(default="", metadata=_WRITTEN)

    #: Its kind in the canonical vocabulary (backlog 723).
    KIND: ClassVar[str] = "sequences"
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any,
    ) -> "DatabaseSequence":
        """This one sequence, with its own DDL (backlog 1102).

        Raises:
            DatabaseError: When there is no such sequence.
        """
        return cls(identity=identity, ddl=cls.read_ddl(conn, identity, adapter))

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any,
    ) -> str:
        """This sequence's own DDL.

        What the statement is, and how it is spelled, is its provider's
        (``sequence_definition``): the one its server holds, or one composed from the
        start, increment, bounds and cycling its catalog states.

        Raises:
            DatabaseError: When there is no such sequence.
            UnsupportedDatabaseCapabilityError: If the provider has no sequences.
        """
        definition = adapter.sequence_definition(conn, identity.schema, identity.name)
        if not definition.strip():
            raise DatabaseError(f"sequence not found: {identity.schema}.{identity.name}")
        return definition


@dataclass(frozen=True)
class DatabaseUserDefinedType(DatabaseObject):
    """One user-defined type: a schema-scoped database object (backlog 695).

    ``kind`` is its variant -- ``enum`` or ``domain`` (PostgreSQL), ``alias``
    (SQL Server). Not :class:`~rey_lib.db.database_type.DatabaseType`, which
    is how a Rey logical type is spelled at a destination and has no identity.
    """

    identity: DatabaseObjectIdentity
    kind: str = field(default="", metadata=_WRITTEN)
    ddl: str = field(default="", metadata=_WRITTEN)

    #: Its kind in the canonical vocabulary (backlog 723).
    KIND: ClassVar[str] = "types"
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any,
    ) -> "DatabaseUserDefinedType":
        """This one user-defined type: its variant, as its catalog states it, and its DDL (1102).

        Raises:
            DatabaseError: When there is no such type, or its kind is one this
                object does not represent.
        """
        ddl = cls.read_ddl(conn, identity, adapter)
        catalog = adapter.user_type_catalog(conn, identity.schema, identity.name)
        return cls(identity=identity, kind=str(catalog["kind"]), ddl=ddl)

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any,
    ) -> str:
        """This type's own DDL, composed from what its catalog states.

        Raises:
            DatabaseError: When there is no such type, or its kind is one this
                object does not represent.
            UnsupportedDatabaseCapabilityError: If the provider has no such types.
        """
        where = f"{identity.schema}.{identity.name}"
        catalog = adapter.user_type_catalog(conn, identity.schema, identity.name)
        if not catalog:
            raise DatabaseError(f"type not found: {where}")
        kind = str(catalog["kind"])
        if kind not in ("enum", "domain", "alias"):
            raise DatabaseError(
                f"type {where} is a {kind}, which DatabaseUserDefinedType does not represent"
            )
        return adapter.user_type_definition(conn, identity.schema, identity.name, catalog)


@dataclass(frozen=True)
class DatabaseTrigger(DatabaseObject):
    """One trigger, named within the table it fires on (backlog 695).

    A trigger name is not unique on its own; its identity is its table's
    identity and its name, never a provider handle such as PostgreSQL's oid or
    SQL Server's object_id.
    """

    name: str = field(metadata=_WRITTEN)
    #: The table it belongs to: half of its identity, always present (#1141).
    table: DatabaseObjectIdentity
    ddl: str = field(default="", metadata=_WRITTEN)

    #: Whether it is written as its identity (#3040): not where its own fields
    #: state it, as a table child's name and a schema's parts do.
    _WRITES_IDENTITY: ClassVar[bool] = False
    #: Its kind in the canonical vocabulary (backlog 723).
    KIND: ClassVar[str] = "triggers"
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type] = DatabaseChildIdentity
    #: Its identity, as its table and name state it (#2149).
    identity = property(_child_identity)

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseChildIdentity, adapter: Any,
    ) -> "DatabaseTrigger":
        """This one trigger of its table, with its own DDL (backlog 1102).

        Raises:
            DatabaseError: When the table has no such trigger.
        """
        return identity.held_by(cls, ddl=cls.read_ddl(conn, identity.table, identity.name, adapter))

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseChildIdentity, adapter: Any,
    ) -> str:
        """This trigger's own DDL.

        The server's stored definition is a retrieved fact
        (``DBAdapter.trigger_native_definition``); the trigger ends the
        statement as its provider's script needs.

        Raises:
            DatabaseError: When the table has no such trigger.
            UnsupportedDatabaseCapabilityError: If the provider has no triggers.
        """
        table, name = identity.table, identity.name
        definition = adapter.trigger_native_definition(
            conn, table.schema, table.name, name,
        ).rstrip()
        if not definition:
            raise DatabaseError(f"trigger not found: {table.schema}.{table.name}.{name}")
        return adapter.stored_source_definition(conn, definition)


@dataclass(frozen=True)
class DatabaseTable(DatabaseObject):
    """One table: what it is, what it is made of, and how it opens.

    ``ddl`` and ``initial_select`` are written when the object is constructed,
    from the same read that produced its columns. They are values it carries,
    not questions it answers later.
    """

    identity: DatabaseObjectIdentity
    columns: tuple[DatabaseColumn, ...] | None = field(default=None, metadata=_WRITTEN)
    primary_key: DatabasePrimaryKey | None = field(default=None, metadata=_WRITTEN)
    foreign_keys: tuple[DatabaseForeignKey, ...] = field(default=(), metadata=_WRITTEN)
    indexes: tuple[DatabaseIndex, ...] = field(default=(), metadata=_WRITTEN)
    constraints: tuple[DatabaseConstraint, ...] = field(default=(), metadata=_WRITTEN)
    ddl: str = field(default="", metadata=_WRITTEN)
    initial_select: str = field(default="", metadata=_WRITTEN)

    #: Its kind in the canonical vocabulary (backlog 723).
    KIND: ClassVar[str] = "tables"
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity
    #: It contains its columns (#1440).
    MEMBERS: ClassVar[str | None] = "columns"

    @classmethod
    def exists(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any = None,
    ) -> bool:
        """Whether this table exists on the connection.

        What "exists" means is the table's: one row in the provider's
        ``information_schema.tables`` for this schema and name -- for SQL
        Server, the named database's own when the identity carries one. Asked
        directly, not as "has columns", so "no such table" is never confused
        with "no columns".
        """
        adapter = adapter or _adapter()
        # How the provider's catalog is asked is the connector's (backlog 698).
        return adapter.table_exists(conn, identity.catalog, identity.schema, identity.name)

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any,
    ) -> "DatabaseTable":
        """This one table, read back as a schema read would build it (backlog 727).

        Addressed exactly as ``create`` and ``exists`` address it: every read
        is of the identity's catalog, so a table in another database on the
        server (SQL Server) is read from that database, and providers to
        which a catalog means nothing ignore it. Built by the same ``_table``
        as a schema read -- there is one way a table is constructed.

        Raises:
            DatabaseError: When the schema holds no such table.
        """
        read = adapter.get_schema_metadata(
            conn, identity.schema, database_name=identity.catalog, table=identity.name,
        )
        for entry in read.get("tables") or []:
            if str(entry.get("name") or "") == identity.name:
                return _table(
                    adapter, conn, identity.connection, identity.catalog, identity.schema,
                    entry, identity.catalog,
                )
        raise DatabaseError(f"table not found: {_named(identity)}")

    @classmethod
    def _create(
        cls,
        conn: Any,
        identity: DatabaseObjectIdentity,
        columns: list[tuple[str, LogicalType]],
        adapter: Any,
    ) -> "DatabaseTable":
        """Create this table from a Rey logical schema, where it is not already there.

        How a table is made: ``create`` is the base's, which asks the provider first.

        Every column is nullable, typed by ``DatabaseType`` for the
        connection's provider, in the order given. An existing table is left
        untouched.

        Commits where the provider's DDL is not part of the load's transaction
        (SQL Server, MySQL), as table creation always has there. PostgreSQL
        and DuckDB DDL is transactional, so a table made for a load that then
        fails goes away with it.

        Returns:
            The table as the server now holds it, read back through ``read``
            -- whether this call created it or it was already there (backlog 727).

        Raises:
            DatabaseError: If no columns are given, the DDL fails, or the
                table cannot be read back.
        """
        if not columns:
            raise DatabaseError(
                f"DatabaseTable.create: no columns given for {_named(identity)}."
            )
        if cls.exists(conn, identity, adapter):
            return cls.read(conn, identity, adapter)
        provider = adapter.provider(conn)
        types = DatabaseType(provider)
        # DatabaseType resolves each physical type; each column writes its own
        # definition (backlog 721).
        listed = ",\n\t".join(
            DatabaseColumn(
                name=name, type=types.column_type(logical), nullable=True,
                default=None, ordinal=position,
            ).definition(conn, adapter)
            for position, (name, logical) in enumerate(columns, start=1)
        )
        table = _qualified(adapter, conn, identity)
        _run(adapter, conn, identity, adapter.create_table_statement(conn, table, listed))
        if adapter.commits_table_ddl(conn):
            conn.commit()
        return cls.read(conn, identity, adapter)

    def widen_column(
        self, conn: Any, column: str, logical: LogicalType, adapter: Any = None,
    ) -> None:
        """Change one existing column to this logical type, in place.

        The ALTER is this provider's own form, and the column type is
        ``DatabaseType``'s -- the same translation ``create`` uses.
        Nullability is kept as every created column has it.

        Raises:
            DatabaseError: If the provider has no ALTER here, or it fails.
        """
        adapter = adapter or _adapter()
        new_type = DatabaseType(adapter.provider(conn)).column_type(logical)
        table = _qualified(adapter, conn, self.identity)
        _run(adapter, conn, self.identity,
             adapter.widen_column_statement(conn, table, column, new_type))

    @classmethod
    def _drop(cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any) -> None:
        """Destroy this table itself, not merely its contents (backlog 722).

        **NAMED FOR WHAT IT DOES.** It is not called `recreate`: a load mode
        that rebuilds a destination is built FROM this and a create.

        **DESTRUCTIVE AT SCHEMA LEVEL, and that is the whole difference from
        ``delete_all_rows``.** Emptying a table keeps the thing it empties; this
        does not. WHAT THE TABLE OWNS GOES WITH IT -- its indexes, its
        constraints, its triggers -- and nothing here rebuilds any of them.

        What happens to objects that merely DEPEND on the table -- a view over
        it, a foreign key from elsewhere -- is the provider's answer: the drop
        may be refused, or may reach further. This does not decide it, and a
        caller that needs to know must ask the database it is talking to.

        ``DROP TABLE``, with no ``CASCADE``, spelled by the connector's
        ``quote_identifier`` and run through ``DatabaseQuery.run`` (#1686). It
        does not commit.

        Raises:
            DatabaseError: Naming the table, if the drop fails.
            UnsupportedDatabaseCapabilityError: If the provider cannot run it.
        """
        adapter = adapter or _adapter()
        table = _qualified(adapter, conn, identity)
        _run(adapter, conn, identity, adapter.drop_table_statement(conn, table))

    @classmethod
    def delete_all_rows(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any = None,
    ) -> int:
        """Remove every row from this table, leaving the table itself (backlog 722).

        **NAMED FOR WHAT IT DOES.** It is not called `replace`: a load mode
        that replaces a destination's contents is built FROM this.

        What it does NOT do, each because something else does:

        - it does not DROP the table. The schema, its constraints, its grants,
          its indexes and its triggers survive, because emptying a table is not
          the same act as destroying and rebuilding one;
        - it does not reset identity or sequence state. A sequence continues
          from where it was; anyone wanting it reset is asking for a different
          operation and should ask for it by name;
        - it does not create anything. A destination that is not there is
          ``create``'s business.

        ``DELETE FROM`` is the same statement on every provider; only the
        spelling of the name and the running of the statement differ, and
        those are the connector's ``quote_identifier`` and the provider's
        execution behind ``DatabaseQuery.run`` (#1686). It does not commit:
        whether the statement sits
        in a transaction is the connection's, and is the caller's to manage.

        Returns:
            Rows removed, as the ENGINE counted them. Zero means the table was
            already empty -- a real answer, not a failure.

        Raises:
            DatabaseError: Naming the table, if the delete fails.
            UnsupportedDatabaseCapabilityError: If the provider cannot run it.
        """
        adapter = adapter or _adapter()
        table = _qualified(adapter, conn, identity)
        # The provider's own count, carried: coercing it here would be having
        # an opinion about an answer this did not produce.
        return _run(adapter, conn, identity, adapter.delete_rows_statement(conn, table))

    @classmethod
    def bulk_insert(
        cls,
        conn: Any,
        identity: DatabaseObjectIdentity,
        rows: list[dict[str, Any]],
        columns: list[str],
        adapter: Any = None,
    ) -> int:
        """Insert these rows into this table, in this column order (backlog 751).

        The provider's own bulk path does the writing; which one, and how it
        binds, is the connector's. It does not commit: whether the insert sits
        in a transaction is the connection's, and is the caller's to manage.

        Returns:
            Rows inserted, as the provider counted them.

        Raises:
            DatabaseError: If the insert fails -- including the overflow
                ``is_truncation_error`` recognises.
        """
        adapter = adapter or _adapter()
        schema, table = schema_and_table(identity)
        statement, parameters, batch_size = adapter.bulk_insert(conn, schema, table, rows,
                                                                columns)
        if not parameters:
            return 0
        # Executed through the canonical entry point by the provider's own native
        # batch execution (#1688); its failure is raised exactly as the provider
        # raises it, for is_truncation_error to classify.
        DatabaseQuery(statement, parameters).run(
            conn, result_mode="no_return", batch_size=batch_size, adapter=adapter,
        )
        return len(rows)

    @classmethod
    def insert(
        cls,
        conn: Any,
        identity: DatabaseObjectIdentity,
        row: dict[str, Any],
        adapter: Any = None,
    ) -> Any:
        """Insert one row into this table and return that row's primary-key value.

        The table must have exactly one primary-key column. How the value comes
        back -- generated or supplied -- is the provider's. It does not commit:
        whether the insert sits in a transaction is the connection's.

        Raises:
            DatabaseError: If ``row`` is empty, the table has no single-column
                primary key, or the insert fails.
            UnsupportedDatabaseCapabilityError: If the provider cannot insert one row.
        """
        if not row:
            raise DatabaseError(f"{_named(identity)}: insert needs at least one column value.")
        adapter = adapter or _adapter()
        schema, table = schema_and_table(identity)
        statement, params = adapter.insert(conn, schema, table, row)
        results = _execute(adapter, conn, identity, statement, params, inserted_key=True)
        returned = results[-1].rows if results else []
        if not returned:
            raise DatabaseError(f"insert: {_named(identity)} returned no key.")
        return next(iter(returned[0].values()))

    @classmethod
    def update(
        cls,
        conn: Any,
        identity: DatabaseObjectIdentity,
        values: dict[str, Any],
        criteria: dict[str, Any],
        adapter: Any = None,
    ) -> int:
        """Set ``values`` on the rows matching ``criteria``; the rows affected.

        ``criteria`` are equalities on columns, all of which must hold. They
        are required: a change to every row is not an update this method makes.

        Raises:
            DatabaseError: If ``values`` or ``criteria`` is empty, or the update fails.
            UnsupportedDatabaseCapabilityError: If the provider cannot update.
        """
        if not values:
            raise DatabaseError(f"{_named(identity)}: update needs at least one column value.")
        if not criteria:
            raise DatabaseError(
                f"{_named(identity)}: update needs criteria; it never changes every row."
            )
        adapter = adapter or _adapter()
        schema, table = schema_and_table(identity)
        statement, params = adapter.update(conn, schema, table, values, criteria)
        return _counted(_execute(adapter, conn, identity, statement, params))

    @classmethod
    def delete(
        cls,
        conn: Any,
        identity: DatabaseObjectIdentity,
        criteria: dict[str, Any],
        adapter: Any = None,
    ) -> int:
        """Remove the rows matching ``criteria``; the rows affected.

        ``criteria`` are equalities on columns, all of which must hold. They
        are required: removing every row is ``delete_all_rows``, asked for by
        name.

        Raises:
            DatabaseError: If ``criteria`` is empty, or the delete fails.
            UnsupportedDatabaseCapabilityError: If the provider cannot delete.
        """
        if not criteria:
            raise DatabaseError(
                f"{_named(identity)}: delete needs criteria; removing every row is "
                "delete_all_rows."
            )
        adapter = adapter or _adapter()
        schema, table = schema_and_table(identity)
        statement, params = adapter.delete(conn, schema, table, criteria)
        return _counted(_execute(adapter, conn, identity, statement, params))

    @classmethod
    def insert_from_path(
        cls,
        conn: Any,
        identity: DatabaseObjectIdentity,
        source_path: Any,
        columns: list[str],
        adapter: Any = None,
    ) -> int:
        """Insert a file's rows into this table, read by the engine (backlog 751).

        The non-row sibling of ``bulk_insert``: the rows never pass through
        this process. The provider's statement is atomic; like every table
        operation here, it does not commit.

        Returns:
            Rows inserted, as the engine counted them.

        Raises:
            DatabaseError: If the insert fails.
            UnsupportedDatabaseCapabilityError: If the provider cannot read
                a path.
        """
        adapter = adapter or _adapter()
        schema, table = schema_and_table(identity)
        return adapter.insert_from_path(conn, schema, table, source_path, columns)

    @classmethod
    def can_insert_from_path(cls, conn: Any, adapter: Any = None) -> bool:
        """Whether this connection's provider can fill a table from a path (backlog 751).

        The question asked before ``insert_from_path`` is chosen: the
        provider's own capability answer, unchanged. A provider without the
        path read answers no, and the row-by-row load runs instead.
        """
        return bool(
            (adapter or _adapter()).supports_provider_capability(conn, "insert_from_path")
        )

    @classmethod
    def is_truncation_error(cls, exc: Exception, adapter: Any = None) -> bool:
        """Whether a failed write here was the provider's column overflow (backlog 751).

        The question ``widen_column`` answers: only an overflow is repaired by
        widening, so only an overflow is reported as one. Never raises.
        """
        return (adapter or _adapter()).is_truncation_error(exc)

    @classmethod
    def replace_rows(
        cls,
        conn: Any,
        identity: DatabaseObjectIdentity,
        staging: DatabaseObjectIdentity,
        adapter: Any = None,
    ) -> None:
        """Replace every row of this table with a staging table's, atomically (backlog 516).

        **ATOMIC, OR THE TABLE IS UNCHANGED.** The removal and the copy happen
        as one unit on every provider, so a failure leaves exactly the rows
        that were there. The table itself -- its constraints, grants, indexes
        and triggers -- is kept, which is what replacing contents means.

        The staging table is read, never changed; removing it is the caller's.
        How the unit is made is each provider's smallest sufficient answer, which
        the provider states with the statements themselves (``replace_rows_plan``)
        and this runs by the plan's mode: one statement at a time, one call holding
        its own transaction (rolled back on failure), or the connection's
        transaction, committed together or rolled back together.

        Raises:
            DatabaseError: Naming the table, if the replacement fails.
            UnsupportedDatabaseCapabilityError: For a provider with no atomic
                answer -- refused rather than run without the guarantee.
        """
        adapter = adapter or _adapter()
        if not adapter.supports_provider_capability(conn, "replace_rows_plan"):
            raise UnsupportedDatabaseCapabilityError(
                f"DatabaseTable.replace_rows: provider '{adapter.provider(conn)}' has no "
                f"atomic replacement for {_named(identity)}."
            )
        table = _qualified(adapter, conn, identity)
        source = _qualified(adapter, conn, staging)
        listed = ", ".join(
            adapter.quote_identifier(conn, name)
            for name in cls.column_names(conn, staging, adapter)
        )
        mode, statements, undo = adapter.replace_rows_plan(conn, table, source, listed)
        if mode == "atomic":
            for statement in statements:
                _atomic_call(adapter, conn, identity, statement, undo)
        elif mode == "committed":
            _committed_together(adapter, conn, identity, statements)
        else:
            for statement in statements:
                _run(adapter, conn, identity, statement)

    @classmethod
    def replace_table(
        cls,
        conn: Any,
        identity: DatabaseObjectIdentity,
        staging: DatabaseObjectIdentity,
        adapter: Any = None,
    ) -> None:
        """Replace this table itself with a staging table, atomically (backlog 516).

        **RECREATE'S MEANING, KEPT.** Recreating a destination drops the table
        and builds it again from the load's logical schema, and what the old
        table owned goes with it. The staging table was built by ``create``
        from that same schema, so it IS the table recreate would have built;
        this puts it in the old one's place under the old one's name.

        **ATOMIC, OR THE TABLE IS UNCHANGED.** A failure leaves the old table
        exactly as it was. What the statements are is each provider's
        (``replace_table_plan``), which says how they run: one by one, each atomic
        of itself (PostgreSQL's one block, DuckDB's one replacing statement, MySQL's one
        swap of both names), or in the connection's transaction, committed together or
        rolled back together, here (SQL Server). Statements the plan gives as follow-ups
        run after the swap; the staging table remains, for the caller to remove.

        Raises:
            DatabaseError: Naming the table, if the replacement fails -- or, on
                MySQL, if the old table could not be removed afterwards (the
                target is then already replaced, and the message says so).
            UnsupportedDatabaseCapabilityError: For a provider with no atomic
                answer -- refused rather than run without the guarantee.
        """
        adapter = adapter or _adapter()
        # Replacing drops this table, so the provider is asked, as every drop is, by this
        # type's kind: a kind it states no drop for is refused here (#3040).
        cls._require_operation(conn, adapter, "drop")
        if not adapter.supports_provider_capability(conn, "replace_table_plan"):
            raise UnsupportedDatabaseCapabilityError(
                f"DatabaseTable.replace_table: provider '{adapter.provider(conn)}' has no "
                f"atomic replacement for {_named(identity)}."
            )
        old = replace(identity, name=_beside(identity.name, "old"))
        mode, statements, follow_ups = adapter.replace_table_plan(
            conn,
            table=_qualified(adapter, conn, identity),
            source=_qualified(adapter, conn, staging),
            name=adapter.quote_identifier(conn, identity.name),
            retired=_qualified(adapter, conn, old),
            local_source=_qualified(adapter, conn, replace(staging, catalog="")),
            staging_catalog=staging.catalog,
            new_name=identity.name,
        )
        if mode == "committed":
            _committed_together(adapter, conn, identity, statements)
        else:
            for statement in statements:
                _run(adapter, conn, identity, statement)
        try:
            for statement in follow_ups:
                _run(adapter, conn, identity, statement)
        except DatabaseError as exc:
            raise DatabaseError(
                f"{_named(identity)} was replaced, but its previous table "
                f"{_named(old)} could not be removed: {exc}"
            ) from exc

    @classmethod
    def column_names(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any = None,
    ) -> list[str]:
        """This table's column names, in ordinal order (backlog 722).

        Asked through the connector's ``get_table_columns`` primitive, with the
        schema as providers have always received it: ``catalog.schema`` where
        the identity names a catalog. Empty when the table is not there -- a
        table that exists always has at least one column.

        Raises:
            UnsupportedDatabaseCapabilityError: If the provider cannot describe a table.
        """
        adapter = adapter or _adapter()
        schema = f"{identity.catalog}.{identity.schema}" if identity.catalog else identity.schema
        return adapter.get_table_columns(conn, schema, identity.name)

    @classmethod
    def create_includes_constraints(cls, conn: Any, adapter: Any = None) -> bool:
        """Whether this table's CREATE TABLE also creates its keys and constraints.

        Primary key, foreign keys, unique, check and exclusion constraints. A
        fact about the table's own creation statement (backlog 695), stated per
        provider. Where it is true, their standalone DDL would create them twice.

        Raises:
            DatabaseError: For a provider it is not stated for.
        """
        return (adapter or _adapter()).table_creation_includes(conn, "constraints")

    @classmethod
    def create_includes_indexes(cls, conn: Any, adapter: Any = None) -> bool:
        """Whether this table's CREATE TABLE also creates its indexes.

        A fact about the table's own creation statement (backlog 695), stated
        per provider. Where it is true, their standalone DDL would create them
        twice.

        Raises:
            DatabaseError: For a provider it is not stated for.
        """
        return (adapter or _adapter()).table_creation_includes(conn, "indexes")

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any, *, database_name: str = "",
        catalog_columns: Any = None,
    ) -> str:
        """This table's own DDL (backlog 695).

        Where the database supplies its own complete definition (MySQL, DuckDB) that
        definition IS the DDL, ENGINE and character set included, and nothing is
        reconstructed. Where it does not (PostgreSQL, SQL Server) the table composes its
        creation from the columns its catalog states. The DDL export asks this for a
        table; reading a schema does too.

        Raises:
            DatabaseError: If the table is not there, or the read fails.
            UnsupportedDatabaseCapabilityError: If the provider answers neither.
        """
        if adapter.supports_provider_capability(conn, "table_native_definition"):
            definition = adapter.table_native_definition(
                conn, identity.schema, identity.name,
            ).rstrip()
            _found(definition, identity)
            return definition if definition.endswith(";") else definition + ";"
        columns = catalog_columns if catalog_columns is not None else adapter.table_column_catalog(
            conn, identity.schema, identity.name, database_name=database_name,
        )
        _found(columns, identity)
        # Options a bare GENERATED ... AS IDENTITY would not recreate are
        # refused, never dropped: the table is their only owner (backlog 911).
        refused = _custom_identity_columns(columns)
        if refused:
            raise DatabaseError(
                f"table {identity.schema}.{identity.name}: identity column(s) "
                f"{', '.join(refused)} have non-default sequence options, which "
                f"this DDL cannot state yet"
            )
        # The catalog's facts become columns, and each writes its own
        # definition (backlog 721); the provider composes the table from them.
        fragments = [
            DatabaseColumn(
                name=column["name"], type=column["type"], nullable=column["nullable"],
                default=column["default"], ordinal=position,
                identity=column.get("identity"),
            ).definition(conn, adapter)
            for position, column in enumerate(columns, start=1)
        ]
        return adapter.table_definition(conn, identity.schema, identity.name, fragments)

    def column_keys(self) -> dict[str, frozenset[str]]:
        """Which of its columns are a primary key, a foreign key and unique (#1440).

        From its own primary key, foreign keys, unique indexes and unique
        constraints. Each answer is the columns' names; empty where it has none.
        """
        unique = {column for index in self.indexes if index.unique for column in index.columns}
        unique |= {column for constraint in self.constraints
                   if constraint.kind == DatabaseConstraint.UNIQUE for column in constraint.columns}
        return {
            "primary_key": frozenset(self.primary_key.columns if self.primary_key else ()),
            "foreign_key": frozenset(column for key in self.foreign_keys for column in key.columns),
            "unique": frozenset(unique),
        }

    def column(self, name: str) -> DatabaseColumn | None:
        """Its column of that name (#1545); None where it has none.

        Raises:
            DatabaseError: Where its columns are not available (#3040): then it cannot be
                said that it has none of that name.
        """
        if self.columns is None:
            raise DatabaseError(
                f"{_named(self.identity)}: its columns are not available, so none can be "
                f"looked up as {name!r}.")
        return next((one for one in self.columns if one.name == name), None)


@dataclass(frozen=True)
class DatabaseTemporaryTable(DatabaseTable):
    """A temporary table (#1494): a table -- its columns, keys and members are
    DatabaseTable's own -- that exists only for its session, so a catalog listing holds
    none; the code index publishes it by its own kind (``temp``)."""

    #: Its kind in the canonical vocabulary: its own, as the index states it.
    KIND: ClassVar[str] = "temps"

    # A schema's tables list none, and its DDL is not an ordinary table's composed from
    # catalog columns: it is found in the inventory of its own kind and defined as its
    # provider defines that kind (#3040).

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any,
    ) -> "DatabaseTemporaryTable":
        """The temporary table the inventory holds, as every listed object is read."""
        return super(DatabaseTable, cls)._read_one(conn, identity, adapter)

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any, **options: Any,
    ) -> str:
        """The definition its provider's catalog states for a temporary table."""
        return super(DatabaseTable, cls)._definition(conn, identity, adapter, **options)


@dataclass(frozen=True)
class DatabaseForeignTable(DatabaseTable):
    """A foreign table (#3040): a table -- its columns, keys and members are DatabaseTable's
    own -- whose rows the database reads from outside itself."""

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "foreign_tables"

    # A table is read from a schema's tables and its DDL composed from the columns its catalog
    # states, neither of which is a foreign table's: it is found in the inventory of its own
    # kind and defined as its provider defines that kind, as every kind is (#3040).

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any,
    ) -> "DatabaseForeignTable":
        """The foreign table the inventory holds, as every listed object is read."""
        return super(DatabaseTable, cls)._read_one(conn, identity, adapter)

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any, **options: Any,
    ) -> str:
        """The definition its provider's catalog states for a foreign table."""
        return super(DatabaseTable, cls)._definition(conn, identity, adapter, **options)

    @classmethod
    def _drop(cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any) -> None:
        """Refused: a foreign table is not a table to drop, and no other statement is stated.

        Raises:
            UnsupportedDatabaseCapabilityError: Always, naming the type, provider and kind.
        """
        raise UnsupportedDatabaseCapabilityError(
            f"{cls.__name__}: 'drop' of '{cls.KIND}' on provider '{adapter.provider(conn)}' "
            "has no statement of its own, and a foreign table is never dropped as a table.")

    @classmethod
    def _create(
        cls, conn: Any, identity: DatabaseObjectIdentity,
        columns: list[tuple[str, LogicalType]], adapter: Any,
    ) -> "DatabaseForeignTable":
        """Refused: a foreign table is made from the server it reads, not from columns alone.

        Raises:
            UnsupportedDatabaseCapabilityError: Always, naming the type, provider and kind.
        """
        raise UnsupportedDatabaseCapabilityError(
            f"{cls.__name__}: 'create' of '{cls.KIND}' on provider '{adapter.provider(conn)}' "
            "has no statement of its own, and a foreign table is never made as a table.")


@dataclass(frozen=True)
class DatabaseView(DatabaseObject):
    """One view: its columns, its definition, and how it opens.

    A view is columns and a definition. It carries no keys, indexes or
    constraints, because a view has none to carry.
    """

    identity: DatabaseObjectIdentity
    columns: tuple[DatabaseColumn, ...] | None = field(default=None, metadata=_WRITTEN)
    ddl: str = field(default="", metadata=_WRITTEN)
    initial_select: str = field(default="", metadata=_WRITTEN)

    #: Its kind in the canonical vocabulary (backlog 723).
    KIND: ClassVar[str] = "views"
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity
    #: It contains its columns (#1440).
    MEMBERS: ClassVar[str | None] = "columns"

    def column(self, name: str) -> DatabaseColumn | None:
        """Its column of that name (#1494); None where it has none.

        Raises:
            DatabaseError: Where its columns are not available (#3040): then it cannot be
                said that it has none of that name.
        """
        if self.columns is None:
            raise DatabaseError(
                f"{_named(self.identity)}: its columns are not available, so none can be "
                f"looked up as {name!r}.")
        return next((one for one in self.columns if one.name == name), None)

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any,
    ) -> "DatabaseView":
        """This one view, read back as a schema read would build it (backlog 1102).

        Addressed as a table is, and built by the same ``_view`` as a schema read -- there is
        one way a view is constructed.

        Raises:
            DatabaseError: When the schema holds no such view.
        """
        read = adapter.get_schema_metadata(
            conn, identity.schema, database_name=identity.catalog,
        )
        for entry in read.get("views") or []:
            if str(entry.get("name") or "") == identity.name:
                return _view(
                    adapter, conn, identity.connection, identity.catalog, identity.schema,
                    entry,
                )
        raise DatabaseError(f"view not found: {_named(identity)}")

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any,
    ) -> str:
        """This view's own DDL, as its provider writes it (backlog 695).

        The view's DDL is its provider's to write: the provider states how a view is
        created and ended (``view_definition``), reaching the database only through its own
        primitives, and this asks it. The DDL export asks this for a view; reading a schema
        does too.

        Raises:
            DatabaseError: If the provider has no view DDL here, or the read fails.
        """
        if not adapter.supports_provider_capability(conn, "view_definition"):
            raise DatabaseError(
                f"DatabaseView.read_ddl: provider '{adapter.provider(conn)}' has no view DDL.")
        return adapter.view_definition(conn, identity.schema, identity.name)


@dataclass(frozen=True)
class DatabaseMaterializedView(DatabaseView):
    """A materialized view (#3040): a view -- its columns and definition are DatabaseView's
    own -- whose result the database holds."""

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "materialized_views"

    # A view is read from a schema's views and its DDL replaces a view; neither is a
    # materialized view's, which a schema's views do not list and which is never replaced. Its
    # read and its definition are the base's: the inventory of its kind, and what its
    # provider's catalog says of it, reached past the view's own hooks (#3040).

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any,
    ) -> "DatabaseMaterializedView":
        """The materialized view the inventory holds, as every listed object is read."""
        return super(DatabaseView, cls)._read_one(conn, identity, adapter)

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseObjectIdentity, adapter: Any, **options: Any,
    ) -> str:
        """The definition its provider's catalog states, as every object's is asked."""
        return super(DatabaseView, cls)._definition(conn, identity, adapter, **options)


class DatabaseRoutine(DatabaseObject):
    """What a procedure and a function share as routines (#1440): their parameters.

    Each routine states its own fields -- ``parameters`` among them, in call order,
    None where no source reported them -- so this holds no field of its own: only
    the contract that a routine contains its parameters, and how they divide by
    what they mean to a caller (``parameter_role``). Nothing a procedure or a
    function does differently is here.
    """

    if TYPE_CHECKING:
        parameters: tuple["DatabaseParameter", ...] | None

    #: It contains its parameters (#1440).
    MEMBERS: ClassVar[str | None] = "parameters"

    @property
    def inputs(self) -> tuple["DatabaseParameter", ...]:
        """The parameters a caller supplies -- IN, VARIADIC and INOUT -- in call order.

        Empty where no source reported the parameters.
        """
        return tuple(one for one in self.parameters or ()
                     if one.role in ("input", "input_output"))

    @property
    def outputs(self) -> tuple["DatabaseParameter", ...]:
        """The parameters a call gives back -- OUT, TABLE and INOUT -- in call order.

        Empty where no source reported the parameters.
        """
        return tuple(one for one in self.parameters or ()
                     if one.role in ("output", "input_output"))


@dataclass(frozen=True)
class DatabaseProcedure(DatabaseRoutine):
    """One procedure: which one it is, the SQL that created it, and the call.

    What a call looks like is still not this object's to decide -- it carries
    the one its provider rendered. How a call is spelled, how its arguments are
    placed and how overloads are told apart differ by provider, so the object
    holds the answer rather than the rules.

    ``invocation`` is empty where the provider renders none, and that is an
    ordinary state: no statement is safer than one composed by something that
    does not know the provider's rules.
    """

    identity: DatabaseRoutineIdentity
    ddl: str = field(default="", metadata=_WRITTEN)
    invocation: str = field(default="", metadata=_WRITTEN)
    #: Its parameters in call order (backlog 747): None where no source
    #: reported them, empty where the provider reported that there are none. By name only,
    #: as the dependencies are, so no argument that followed them is taken for them.
    parameters: tuple[DatabaseParameter, ...] | None = field(
        default=None, kw_only=True, metadata=_WRITTEN)

    @property
    def label(self) -> str:
        """The procedure's displayed name; its signature remains identity."""
        return self.identity.name

    def _derived(self) -> dict[str, Any]:
        """Its label, which no field holds (#3040)."""
        return {"label": self.label}

    #: Its kind in the canonical vocabulary (backlog 723).
    KIND: ClassVar[str] = "procedures"
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type] = DatabaseRoutineIdentity

    @classmethod
    def resolve(
        cls, conn: Any, routine: str, adapter: Any = None, *, logged: bool = True,
    ) -> "DatabaseProcedure":
        """The one procedure ``schema.name`` names, as its provider lists it (backlog 822).

        Raises:
            ConfigError: When no procedure has that name, or several overloads do.
        """
        return _resolved_routine(cls, conn, routine, adapter or _adapter(), logged=logged)

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseRoutineIdentity, adapter: Any,
    ) -> "DatabaseProcedure":
        """This one procedure, its signature included, as a schema read builds it (1102).

        Raises:
            DatabaseError: When no procedure has this identity.
        """
        return _read_routine(cls, "procedures", conn, identity, adapter)

    def call(self, conn: Any, arguments: dict[str, Any], adapter: Any = None, *,
             logged: bool = True) -> Any:
        """Call this procedure with these named arguments (backlog 822).

        A procedure is CALLed whatever it returns; what comes back is its OUT
        row, or None. The arguments are checked against its parameters first.
        ``logged`` False: the caller does not record this call (#1989).

        Raises:
            ConfigError: When an argument names no input parameter, or a
                required input is missing.
        """
        return _called(self, conn, arguments, _procedure_shape(), adapter or _adapter(),
                       logged=logged)

    def check_arguments(self, names: Iterable[str]) -> None:
        """Refuse argument names this routine cannot take, or a required input left out (822).

        The one check of a call's arguments against this routine's parameters,
        used before every call and by whatever prepares one. Where no source
        reported the parameters there is nothing to check against.

        Raises:
            ConfigError: When a name is not an input parameter, or an input the
                provider says has no default is not named.
        """
        _check_arguments(self, names)

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseRoutineIdentity, adapter: Any,
    ) -> str:
        """This procedure's own DDL (backlog 695).

        The server's stored definition is a retrieved fact
        (``DBAdapter.routine_native_definition``), addressed by Rey's routine
        identity -- schema, name and signature, never a provider handle. The
        procedure ends the statement as its provider's script needs: a
        semicolon, and on SQL Server the batch separator.

        Raises:
            DatabaseError: When there is no such procedure.
            UnsupportedDatabaseCapabilityError: If the provider has no procedures.
        """
        definition = adapter.routine_native_definition(
            conn, identity.schema, identity.name, identity.signature, "procedure",
        ).rstrip()
        return adapter.stored_source_definition(conn, definition)


@dataclass(frozen=True)
class DatabaseFunction(DatabaseRoutine):
    """One function, identified as a procedure is: by name and arguments.

    Carries its provider's rendered call for the same reason, and on the same
    terms -- empty where none was rendered.
    """

    identity: DatabaseRoutineIdentity
    ddl: str = field(default="", metadata=_WRITTEN)
    invocation: str = field(default="", metadata=_WRITTEN)
    #: Its parameters in call order (backlog 747): None where no source
    #: reported them, empty where the provider reported that there are none. By name only,
    #: as the dependencies are, so no argument that followed them is taken for them.
    parameters: tuple[DatabaseParameter, ...] | None = field(
        default=None, kw_only=True, metadata=_WRITTEN)
    #: Whether a call answers with rows rather than one value (backlog 822):
    #: the function's own return characteristic, which decides how it is
    #: invoked. None where no source reported it.
    returns_rows: bool | None = field(default=None, kw_only=True, metadata=_WRITTEN)

    @property
    def label(self) -> str:
        """The function's displayed name; its signature remains identity."""
        return self.identity.name

    def _derived(self) -> dict[str, Any]:
        """Its label, which no field holds (#3040)."""
        return {"label": self.label}

    #: Its kind in the canonical vocabulary (backlog 723).
    KIND: ClassVar[str] = "functions"
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type] = DatabaseRoutineIdentity

    @classmethod
    def resolve(
        cls, conn: Any, routine: str, adapter: Any = None, *, logged: bool = True,
    ) -> "DatabaseFunction":
        """The one function ``schema.name`` names, as its provider lists it (backlog 822).

        ``logged`` False: the caller does not record this resolution (#1989).

        Raises:
            ConfigError: When no function has that name, or several overloads do.
        """
        return _resolved_routine(cls, conn, routine, adapter or _adapter(), logged=logged)

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseRoutineIdentity, adapter: Any,
    ) -> "DatabaseFunction":
        """This one function, its signature included, as a schema read builds it (1102).

        Raises:
            DatabaseError: When no function has this identity.
        """
        return _read_routine(cls, "functions", conn, identity, adapter)

    def call(self, conn: Any, arguments: dict[str, Any], adapter: Any = None, *,
             logged: bool = True) -> Any:
        """Call this function with these named arguments (backlog 822).

        Its own return characteristic decides the invocation: a function that
        returns rows answers its rows, any other its one value. The arguments
        are checked against its parameters first. ``logged`` False: the caller
        does not record this call (#1989).

        Raises:
            ConfigError: When an argument names no input parameter, a required
                input is missing, or no source said whether it returns rows.
        """
        return _called(self, conn, arguments, _function_shape(self), adapter or _adapter(),
                       logged=logged)

    def check_arguments(self, names: Iterable[str]) -> None:
        """Refuse argument names this routine cannot take, or a required input left out (822).

        The one check of a call's arguments against this routine's parameters,
        used before every call and by whatever prepares one. Where no source
        reported the parameters there is nothing to check against.

        Raises:
            ConfigError: When a name is not an input parameter, or an input the
                provider says has no default is not named.
        """
        _check_arguments(self, names)

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseRoutineIdentity, adapter: Any,
    ) -> str:
        """This function's own DDL (backlog 695).

        The server's stored definition is a retrieved fact
        (``DBAdapter.routine_native_definition``), addressed by Rey's routine
        identity -- schema, name and signature, never a provider handle. The
        function ends the statement as its provider's script needs.

        Raises:
            DatabaseError: When there is no such function.
            UnsupportedDatabaseCapabilityError: If the provider has no functions.
        """
        definition = adapter.routine_native_definition(
            conn, identity.schema, identity.name, identity.signature, "function",
        ).rstrip()
        return adapter.stored_source_definition(conn, definition)


@dataclass(frozen=True)
class DatabaseAggregate(DatabaseRoutine):
    """An aggregate (#3040): a routine, so its parameters and what they mean to a caller are
    DatabaseRoutine's own."""

    identity: DatabaseRoutineIdentity
    #: Its parameters in call order: None where no source reported them.
    parameters: tuple[DatabaseParameter, ...] | None = None

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "aggregates"
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type] = DatabaseRoutineIdentity


@dataclass(frozen=True)
class DatabaseSchema(DatabaseObject):
    """One schema, as the objects it holds.

    The unit a read answers with: a schema is opened once and everything under
    it arrives together.
    """

    connection: str = field(metadata=_WRITTEN)
    catalog: str = field(metadata=_WRITTEN)
    schema: str = field(metadata=_WRITTEN)
    tables: tuple[DatabaseTable, ...] = field(default=(), metadata=_WRITTEN)
    views: tuple[DatabaseView, ...] = field(default=(), metadata=_WRITTEN)
    procedures: tuple[DatabaseProcedure, ...] = field(default=(), metadata=_WRITTEN)
    functions: tuple[DatabaseFunction, ...] = field(default=(), metadata=_WRITTEN)
    #: Its own CREATE SCHEMA, carried as every other object carries its DDL (1102).
    ddl: str = field(default="", metadata=_WRITTEN)

    #: Whether it is written as its identity (#3040): not where its own fields
    #: state it, as a table child's name and a schema's parts do.
    _WRITES_IDENTITY: ClassVar[bool] = False
    #: Its kind in the canonical vocabulary (backlog 723).
    KIND: ClassVar[str] = "schemas"
    #: Which identity it has (#1141): what identify builds and read_identified takes.
    IDENTITY: ClassVar[type] = DatabaseSchemaIdentity

    @property
    def identity(self) -> DatabaseSchemaIdentity:
        """Its identity (#2181): the connection and catalog it is in, and its name -- so its
        subject reference is the one construction's (``DatabaseObject.subject_reference``)."""
        return DatabaseSchemaIdentity(connection=self.connection, catalog=self.catalog,
                                      schema=self.schema)

    @classmethod
    def _listing(
        cls, conn: Any, connection: str, database: str | None, adapter: Any,
    ) -> tuple["DatabaseSchema", ...]:
        """Every schema the connection holds, each unread (backlog 720).

        Schema enumeration is the schema's: one ``DatabaseSchema`` per schema,
        carrying its connection, catalog and name and nothing it holds --
        what a schema contains is ``read``'s answer. It is the connection's schemas the
        provider enumerates, not an inventory of a database, so ``database`` is not asked.

        Raises:
            UnsupportedDatabaseCapabilityError: Naming the provider, where it
                cannot enumerate schemas. Refused, never answered with none: a
                provider that cannot list schemas is not a database with zero.
        """
        adapter = adapter or _adapter()
        return tuple(
            cls(connection=connection, catalog=str(entry.get("catalog") or ""),
                schema=str(entry.get("name") or ""))
            for entry in adapter.list_schemas(conn)
            if str(entry.get("name") or "")
        )

    @classmethod
    def _definition(
        cls, conn: Any, identity: DatabaseSchemaIdentity, adapter: Any,
    ) -> str:
        """This schema's own CREATE SCHEMA (backlog 695): its native definition, not the DDL
        of what it holds.

        Written by the provider (``schema_definition``) from the schema's name alone --
        creating a schema needs no other fact. How the name is quoted and how the creation is
        guarded is its syntax, not the schema's.

        Raises:
            UnsupportedDatabaseCapabilityError: For a provider that states no schema creation.
        """
        return adapter.schema_definition(conn, identity.schema)

    @classmethod
    def _read_one(
        cls, conn: Any, identity: DatabaseSchemaIdentity, adapter: Any,
    ) -> "DatabaseSchema":
        """Read one schema as the objects it holds (backlog 684): its members are discovered
        and assembled here.

        Tables with their columns, keys, indexes and constraints, views with
        their columns, procedures and functions -- each carrying its own DDL
        and the statement that opens it, relations listed by name. The identity carries the
        configured connection's name, the catalog the schema sits in, and the schema.

        Raises:
            DatabaseError: When the schema cannot be read. A failed read raises
                rather than returning a half-built schema.
        """
        connection, catalog, schema = identity.connection, identity.catalog, identity.schema
        try:
            read = adapter.get_schema_metadata(conn, schema)
        except Exception as exc:
            # A driver's own message can quote a value; only rey_lib's is kept (#1357).
            reason = str(exc) if isinstance(exc, DatabaseError) else type(exc).__name__
            raise DatabaseError(f"The schema '{schema}' could not be read: {reason}") from None
        tables = _ordered(
            _table(adapter, conn, connection, catalog, schema, entry)
            for entry in read.get("tables") or []
            if str(entry.get("name") or "")
        )
        views = _ordered(
            _view(adapter, conn, connection, catalog, schema, entry)
            for entry in read.get("views") or []
            if str(entry.get("name") or "")
        )
        return cls(
            connection=connection,
            catalog=catalog,
            schema=schema,
            tables=tables,
            views=views,
            procedures=tuple(_routines(
                adapter, conn, connection, catalog, schema, "procedures", DatabaseProcedure,
            )),
            functions=tuple(_routines(
                adapter, conn, connection, catalog, schema, "functions", DatabaseFunction,
            )),
            ddl=_schema_ddl(adapter, conn, identity),
        )

    def table(self, name: str) -> "DatabaseTable | None":
        """Its table of that name (#1440); None when it holds none by that name."""
        return next((table for table in self.tables if table.identity.name == name), None)


@dataclass(frozen=True)
class DatabaseCatalog(DatabaseObject):
    """One catalog a connection reaches (#2181): what its schemas sit in. It owns its
    identity and states it as every database object does (``subject_reference``)."""

    connection: str
    catalog: str

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "catalogs"
    #: Which identity it has: what identify builds.
    IDENTITY: ClassVar[type] = DatabaseCatalogIdentity

    @property
    def identity(self) -> DatabaseCatalogIdentity:
        """Its identity: the connection it is reached through, and its name."""
        return DatabaseCatalogIdentity(connection=self.connection, catalog=self.catalog)

    @classmethod
    def _listing(
        cls, conn: Any, connection: str, database: str | None, adapter: Any,
    ) -> tuple["DatabaseCatalog", ...]:
        """Every catalog the connection's schemas sit in, in the order first listed --
        from the schema enumeration (``DatabaseSchema.list``), as a schema's catalog
        is reported there; none is invented.

        Raises:
            UnsupportedDatabaseCapabilityError: As ``DatabaseSchema.list`` does.
        """
        return cls.of_schemas(DatabaseSchema.list(conn, connection, database, adapter))

    @classmethod
    def _candidates(cls, conn: Any, identity: Any, adapter: Any) -> tuple[Any, ...]:
        """The catalogs ``read`` looks among: those ``list`` states, from the connection's
        schemas. A catalog has no inventory entry, and a ``list`` of its own that takes no
        database; nothing else of ``read`` is restated."""
        return cls.list(conn, identity.connection, None, adapter)

    @classmethod
    def of_schemas(cls, schemas: Iterable["DatabaseSchema"]) -> tuple["DatabaseCatalog", ...]:
        """The catalogs ``schemas`` sit in, each once, in the order first listed."""
        return tuple(cls(connection=connection, catalog=catalog)
                     for connection, catalog in dict.fromkeys(
                         (schema.connection, schema.catalog) for schema in schemas))


# -- the object class shells (#3040) -------------------------------------------------
#
# Each shell establishes one more database object in the hierarchy: its place under its
# parent, its kind and the identity that names it. Listing, reading, DDL, dependencies and
# provider support are later increments and are not here. A shell is named by an existing
# identity where one fits and otherwise by the identity its object needed (the requirements
# R1 to R6 of #3040), each of which is defined above, before the kind vocabulary.


@dataclass(frozen=True)
class DatabaseCollation(DatabaseObject):
    """A collation, named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "collations"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseConversion(DatabaseObject):
    """A character set conversion, named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "conversions"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseExtendedStatistics(DatabaseObject):
    """An extended statistics object, named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "extended_statistics"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseTextSearchConfiguration(DatabaseObject):
    """A text search configuration, named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "text_search_configurations"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseTextSearchDictionary(DatabaseObject):
    """A text search dictionary, named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "text_search_dictionaries"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseTextSearchParser(DatabaseObject):
    """A text search parser, named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "text_search_parsers"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseTextSearchTemplate(DatabaseObject):
    """A text search template, named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "text_search_templates"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseSynonym(DatabaseObject):
    """A synonym for another object, named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "synonyms"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseSecurityPolicy(DatabaseObject):
    """A security policy binding row predicates to tables, named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "security_policies"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseLegacyRule(DatabaseObject):
    """A legacy bound rule (CREATE RULE), named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "legacy_rules"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseLegacyDefault(DatabaseObject):
    """A legacy bound default (CREATE DEFAULT), named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "legacy_defaults"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseQueue(DatabaseObject):
    """A message queue, named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "queues"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseEvent(DatabaseObject):
    """A scheduled event, named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "events"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseMacro(DatabaseObject):
    """A macro, scalar or table, named within its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "macros"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseModel(DatabaseObject):
    """A machine learning model, named within its dataset, which is its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "models"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabasePropertyGraph(DatabaseObject):
    """A property graph, named within its dataset, which is its schema (#3040)."""

    identity: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "property_graphs"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseObjectIdentity


@dataclass(frozen=True)
class DatabaseRule(DatabaseObject):
    """A rewrite rule, named within the table it applies to (#3040)."""

    name: str
    #: The table it belongs to: half of its identity, always present (#1141).
    table: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "rules"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseChildIdentity
    #: Its identity, as its table and name state it (#2149).
    identity = property(_child_identity)


@dataclass(frozen=True)
class DatabasePolicy(DatabaseObject):
    """A row-level policy, named within the table it protects (#3040)."""

    name: str
    #: The table it belongs to: half of its identity, always present (#1141).
    table: DatabaseObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "policies"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseChildIdentity
    #: Its identity, as its table and name state it (#2149).
    identity = property(_child_identity)


# Identified by more than a name (R4).


@dataclass(frozen=True)
class DatabaseOperator(DatabaseObject):
    """An operator, told apart by its operand types (#3040)."""

    identity: DatabaseOperatorIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "operators"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseOperatorIdentity


@dataclass(frozen=True)
class DatabaseOperatorClass(DatabaseObject):
    """An operator class, told apart by its access method (#3040)."""

    identity: DatabaseMethodObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "operator_classes"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseMethodObjectIdentity


@dataclass(frozen=True)
class DatabaseOperatorFamily(DatabaseObject):
    """An operator family, told apart by its access method (#3040)."""

    identity: DatabaseMethodObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "operator_families"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseMethodObjectIdentity


@dataclass(frozen=True)
class DatabaseCast(DatabaseObject):
    """A cast, named by its source and target types (#3040)."""

    identity: DatabaseCastIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "casts"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCastIdentity


@dataclass(frozen=True)
class DatabaseTransform(DatabaseObject):
    """A transform, named by its type and language (#3040)."""

    identity: DatabaseTransformIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "transforms"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseTransformIdentity


@dataclass(frozen=True)
class DatabaseDefaultPrivilege(DatabaseObject):
    """Default privileges, scoped by role, schema and object type (#3040)."""

    identity: DatabaseDefaultPrivilegeIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "default_privileges"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseDefaultPrivilegeIdentity


@dataclass(frozen=True)
class DatabaseRoleSetting(DatabaseObject):
    """A per-role and per-database setting (#3040)."""

    identity: DatabaseRoleSettingIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "role_settings"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseRoleSettingIdentity


# A child of a parent that is neither a table nor a schema (R3).


@dataclass(frozen=True)
class DatabaseUserMapping(DatabaseObject):
    """A user mapping, a child of a foreign server (#3040)."""

    identity: DatabaseUserMappingIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "user_mappings"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseUserMappingIdentity


# A relationship between objects (R5).


@dataclass(frozen=True)
class DatabaseRoleMembership(DatabaseObject):
    """A role's membership of another role (#3040)."""

    identity: DatabaseMembershipIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "role_memberships"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseMembershipIdentity


@dataclass(frozen=True)
class DatabasePrivilege(DatabaseObject):
    """A privilege granted on an object to a grantee (#3040)."""

    identity: DatabasePrivilegeIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "privileges"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabasePrivilegeIdentity


@dataclass(frozen=True)
class DatabaseComment(DatabaseObject):
    """A comment on an object (#3040)."""

    identity: DatabaseCommentIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "comments"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCommentIdentity


@dataclass(frozen=True)
class DatabaseSecurityLabel(DatabaseObject):
    """A security label on an object (#3040)."""

    identity: DatabaseSecurityLabelIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "security_labels"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseSecurityLabelIdentity


@dataclass(frozen=True)
class DatabaseExtendedProperty(DatabaseObject):
    """A named extended property of an object (#3040)."""

    identity: DatabaseExtendedPropertyIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "extended_properties"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseExtendedPropertyIdentity


# Named in a catalog, at the server, or either as providers differ (#3040): each shell
# states the identity of the scope its providers give it, and none falls back to another.


@dataclass(frozen=True)
class DatabaseExtension(DatabaseObject):
    """An extension (#3040)."""

    identity: DatabaseCatalogObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "extensions"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogObjectIdentity


@dataclass(frozen=True)
class DatabaseLanguage(DatabaseObject):
    """A procedural language (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "languages"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseAccessMethod(DatabaseObject):
    """An access method (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "access_methods"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseEventTrigger(DatabaseObject):
    """A database or server level trigger (#3040)."""

    identity: DatabaseCatalogObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "event_triggers"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogObjectIdentity


@dataclass(frozen=True)
class DatabaseForeignDataWrapper(DatabaseObject):
    """A foreign data wrapper (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "foreign_data_wrappers"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseExternalServer(DatabaseObject):
    """A foreign, linked or external server definition (#3040)."""

    identity: DatabaseCatalogObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "external_servers"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogObjectIdentity


@dataclass(frozen=True)
class DatabasePublication(DatabaseObject):
    """A publication (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "publications"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseLargeObject(DatabaseObject):
    """A large object's metadata and access, not its payload (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "large_objects"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseRole(DatabaseObject):
    """A role (#3040)."""

    identity: DatabaseAccountIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "roles"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseAccountIdentity


@dataclass(frozen=True)
class DatabaseUser(DatabaseObject):
    """A user (#3040)."""

    identity: DatabaseUserIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "users"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseUserIdentity


@dataclass(frozen=True)
class DatabaseAssembly(DatabaseObject):
    """A registered assembly (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "assemblies"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseFullTextCatalog(DatabaseObject):
    """A full-text catalog (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "full_text_catalogs"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseFullTextStopList(DatabaseObject):
    """A full-text stop list (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "full_text_stop_lists"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseMessageType(DatabaseObject):
    """A message type of a message broker (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "message_types"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseContract(DatabaseObject):
    """A contract of a message broker (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "contracts"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseService(DatabaseObject):
    """A service of a message broker (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "services"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseRoute(DatabaseObject):
    """A route of a message broker (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "routes"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseRemoteServiceBinding(DatabaseObject):
    """A remote service binding of a message broker (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "remote_service_bindings"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabasePartitionFunction(DatabaseObject):
    """A partition function (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "partition_functions"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabasePartitionScheme(DatabaseObject):
    """A partition scheme (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "partition_schemes"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseFilegroup(DatabaseObject):
    """A filegroup (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "filegroups"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseFile(DatabaseObject):
    """A database file (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "files"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseKey(DatabaseObject):
    """An encryption key, its secret values excluded (#3040)."""

    identity: DatabaseKeyIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "keys"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseKeyIdentity


@dataclass(frozen=True)
class DatabaseEncryptionKey(DatabaseObject):
    """The database encryption key of one database, its key material excluded (#3040).

    Unnamed: a database has one, and its identity is its connection and its catalog. It is not
    a ``DatabaseKey``, whose every key has a name and a category.
    """

    identity: DatabaseEncryptionKeyIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "database_encryption_keys"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseEncryptionKeyIdentity


@dataclass(frozen=True)
class DatabaseCertificate(DatabaseObject):
    """A certificate, its secret values excluded (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "certificates"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseCredential(DatabaseObject):
    """A credential, its secret values excluded (#3040)."""

    identity: DatabaseCatalogObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "credentials"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogObjectIdentity


@dataclass(frozen=True)
class DatabaseExternalFileFormat(DatabaseObject):
    """An external file format (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "external_file_formats"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseAudit(DatabaseObject):
    """An audit or audit specification (#3040)."""

    identity: DatabaseAuditIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "audits"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseAuditIdentity


@dataclass(frozen=True)
class DatabaseAttachedDatabase(DatabaseObject):
    """An attached database, its secret-bearing options excluded (#3040)."""

    identity: DatabaseServerObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "attached_databases"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseServerObjectIdentity


@dataclass(frozen=True)
class DatabaseSecret(DatabaseObject):
    """A secret's structure and scope, never its value (#3040)."""

    identity: DatabaseSecretIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "secrets"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseSecretIdentity


@dataclass(frozen=True)
class DatabaseTablespace(DatabaseObject):
    """A tablespace (#3040)."""

    identity: DatabaseServerObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "tablespaces"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseServerObjectIdentity


@dataclass(frozen=True)
class DatabaseSubscription(DatabaseObject):
    """A subscription, its connection string excluded (#3040)."""

    identity: DatabaseCatalogOnlyObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "subscriptions"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseCatalogOnlyObjectIdentity


@dataclass(frozen=True)
class DatabaseLogin(DatabaseObject):
    """A server login (#3040)."""

    identity: DatabaseServerObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "logins"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseServerObjectIdentity


@dataclass(frozen=True)
class DatabaseResourceGroup(DatabaseObject):
    """A resource group (#3040)."""

    identity: DatabaseServerObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "resource_groups"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseServerObjectIdentity


@dataclass(frozen=True)
class DatabasePlugin(DatabaseObject):
    """A plugin or component (#3040)."""

    identity: DatabaseServerObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "plugins"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseServerObjectIdentity


@dataclass(frozen=True)
class DatabaseSpatialReferenceSystem(DatabaseObject):
    """A user-defined spatial reference system (#3040)."""

    identity: DatabaseServerObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "spatial_reference_systems"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseServerObjectIdentity


@dataclass(frozen=True)
class DatabaseLogfileGroup(DatabaseObject):
    """A logfile group (#3040)."""

    identity: DatabaseServerObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "logfile_groups"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseServerObjectIdentity


@dataclass(frozen=True)
class DatabaseAgentJob(DatabaseObject):
    """A scheduled agent job (#3040)."""

    identity: DatabaseServerObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "agent_jobs"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseServerObjectIdentity


@dataclass(frozen=True)
class DatabaseAgentSchedule(DatabaseObject):
    """An agent schedule (#3040)."""

    identity: DatabaseServerObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "agent_schedules"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseServerObjectIdentity


@dataclass(frozen=True)
class DatabaseAgentProxy(DatabaseObject):
    """An agent proxy (#3040)."""

    identity: DatabaseServerObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "agent_proxies"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseServerObjectIdentity


@dataclass(frozen=True)
class DatabaseMailProfile(DatabaseObject):
    """A mail profile (#3040)."""

    identity: DatabaseServerObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "mail_profiles"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseServerObjectIdentity


@dataclass(frozen=True)
class DatabaseEndpoint(DatabaseObject):
    """A server endpoint (#3040)."""

    identity: DatabaseServerObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "endpoints"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseServerObjectIdentity


@dataclass(frozen=True)
class DatabaseResourcePool(DatabaseObject):
    """A resource pool (#3040)."""

    identity: DatabaseServerObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "resource_pools"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseServerObjectIdentity


# Project and location scoped (R6).


@dataclass(frozen=True)
class DatabaseExternalConnection(DatabaseObject):
    """A connection to an external data source, its secrets excluded (#3040)."""

    identity: DatabaseLocatedObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "external_connections"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseLocatedObjectIdentity


@dataclass(frozen=True)
class DatabaseScheduledQuery(DatabaseObject):
    """A scheduled query (#3040)."""

    identity: DatabaseLocatedObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "scheduled_queries"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseLocatedObjectIdentity


@dataclass(frozen=True)
class DatabaseDataTransfer(DatabaseObject):
    """A data transfer configuration (#3040)."""

    identity: DatabaseLocatedObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "data_transfers"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseLocatedObjectIdentity


@dataclass(frozen=True)
class DatabaseReservation(DatabaseObject):
    """A capacity reservation (#3040)."""

    identity: DatabaseLocatedObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "reservations"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseLocatedObjectIdentity


@dataclass(frozen=True)
class DatabaseReservationAssignment(DatabaseObject):
    """The assignment of a reservation to a resource (#3040)."""

    identity: DatabaseReservationAssignmentIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "reservation_assignments"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseReservationAssignmentIdentity


@dataclass(frozen=True)
class DatabaseCapacityCommitment(DatabaseObject):
    """A capacity commitment (#3040)."""

    identity: DatabaseLocatedObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "capacity_commitments"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseLocatedObjectIdentity


@dataclass(frozen=True)
class DatabaseBiEngineReservation(DatabaseObject):
    """An in-memory analysis engine reservation (#3040)."""

    identity: DatabaseLocatedObjectIdentity

    #: Its kind in the canonical vocabulary.
    KIND: ClassVar[str] = "bi_engine_reservations"
    #: Which identity it has (#1141).
    IDENTITY: ClassVar[type] = DatabaseLocatedObjectIdentity


@dataclass(frozen=True)
class DatabaseObjectListing:
    """One database's objects, each claimed by exactly one canonical type (backlog 723).

    A listing, not a model: it reads the provider's inventory once, has every
    entry claimed by exactly one database-object type, lets that type build the
    object, and carries the provider and database the objects were listed
    from. Raw inventory exists only long enough to find its owner; what this
    holds are canonical objects.
    """

    provider: str
    database: str
    objects: tuple[Any, ...] = ()

    @classmethod
    def read(
        cls, conn: Any, connection: str, database: str | None = None, adapter: Any = None,
    ) -> "DatabaseObjectListing":
        """List the database, every entry owned exactly once.

        ``connection`` is the governed name of the connection ``conn`` is a
        handle of, carried from the caller that holds it; with the catalog this
        listing resolves, every listed object is built with its whole identity
        (#1141). Neither is looked up or made up here.

        Raises:
            DatabaseError: When an entry is claimed by no type -- naming its
                kind -- or by more than one, or the inventory is malformed.
                An object Rey has no owner for is refused, never dropped: an
                export missing it would look complete.
        """
        adapter = adapter or _adapter()
        provider = adapter.provider(conn)
        rows = _inventory(adapter, conn, database, provider)
        catalog = _listed_catalog(rows, database, conn)
        objects: list[Any] = []
        for row in rows:
            owners = [owner for owner in _LISTED if _claims(owner, row)]
            kind = _row_kind(row)
            where = f"{kind}:{_row_schema(row)}.{_row_name(row)}"
            if not owners:
                raise DatabaseError(f"No database object owns the DDL of a '{kind}' ({where}).")
            if len(owners) > 1:
                named = ", ".join(owner.__name__ for owner in owners)
                raise DatabaseError(
                    f"'{kind}' {where} is claimed by {named}; exactly one database "
                    f"object owns each."
                )
            objects.append(owners[0]._from_inventory(row, connection, catalog))
        listed = next(
            (str(row.get("database")).strip() for row in rows
             if str(row.get("database") or "").strip()),
            "",
        )
        return cls(
            provider=provider,
            database=listed or database or _connection_database(conn),
            objects=tuple(objects),
        )

    @staticmethod
    def object_type(kind: str) -> type:
        """The one canonical database-object type whose ``KIND`` this is (backlog 1102).

        The same types a listing claims entries with: each states its own kind,
        and every kind is one type's. Nothing infers a kind from anything else.

        Raises:
            DatabaseError: When no listed type, or more than one, has this kind.
        """
        owners = [owner for owner in _LISTED if owner.KIND == str(kind or "")]
        if len(owners) != 1:
            raise DatabaseError(
                f"'{kind}' is the kind of {len(owners)} database object types; "
                "exactly one is required."
            )
        return owners[0]


#: Every type an inventory entry may belong to. Each claims its own entries
#: (``KIND``, and for constraints its own partition) and builds its own object.
_LISTED: tuple[type, ...] = (
    DatabaseSchema,
    DatabaseUserDefinedType,
    DatabaseSequence,
    DatabaseTable,
    DatabaseTemporaryTable,
    DatabasePrimaryKey,
    DatabaseForeignKey,
    DatabaseConstraint,
    DatabaseIndex,
    DatabaseView,
    DatabaseFunction,
    DatabaseProcedure,
    DatabaseTrigger,
    DatabaseMaterializedView,
    DatabaseRule,
    DatabasePolicy,
    DatabaseExtendedStatistics,
    DatabaseExtension,
    DatabaseCollation,
    DatabaseConversion,
    DatabaseTextSearchConfiguration,
    DatabaseTextSearchDictionary,
    DatabaseTextSearchParser,
    DatabaseTextSearchTemplate,
    DatabaseAggregate,
    DatabaseLanguage,
    DatabaseAccessMethod,
    DatabaseEventTrigger,
)


def supported_object_kinds() -> list[str]:
    """Every kind a listed object has, in listing order: the plural ``KIND`` of each type.

    The words a listed object's reference carries, so the words an object filter
    selects by: a kind outside them names no listed object.
    """
    return allowed_values(tuple(owner.KIND for owner in _LISTED))


def _inventory(
    adapter: Any, conn: Any, database: str | None, provider: str = "",
    kinds: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """The provider's inventory, refused where it is not one entry per named object.

    ``kinds`` asks only for the entries of those kinds, so a provider need not enumerate what
    the caller cannot use (#3040); a provider that answers more is still read exactly, as the
    claim of each type leaves only its own entries. None asks for every entry.
    """
    if kinds is None:
        rows = adapter.list_database_objects(conn, database)
    else:
        rows = adapter.list_database_objects(conn, database, kinds=tuple(kinds))
    provider = provider or adapter.provider(conn)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise DatabaseError(
            f"Provider '{provider}' list_database_objects() must return list[dict]."
        )
    for row in rows:
        if not _row_name(row):
            raise DatabaseError(f"Provider '{provider}' returned object with empty name.")
    return rows


#: A provider's single word for every constraint, partitioned into the canonical
#: kinds by the entry's own ``kind`` (backlog 1102); the rest stay constraints.
_CONSTRAINT_PARTITION_KINDS: dict[str, str] = {
    "primary_key": "primary_keys",
    "foreign_key": "foreign_keys",
}


def _row_kind(row: dict[str, Any]) -> str:
    """An inventory entry's canonical kind: its object type, a constraint by its partition."""
    kind = _kind_of(str(row.get("object_type") or ""))
    if kind != "constraints":
        return kind
    return _CONSTRAINT_PARTITION_KINDS.get(str(row.get("kind") or ""), kind)


def _claims(owner: type, row: dict[str, Any]) -> bool:
    """Whether ``owner`` claims this inventory entry: its kind, and its own partition."""
    if _row_kind(row) != owner.KIND:
        return False
    owns = getattr(owner, "_owns_constraint", None)
    return owns is None or owns(str(row.get("kind") or ""))


def _listed(
    owner: type, conn: Any, connection: str, database: str | None, adapter: Any,
    kinds: Iterable[str] | None = None,
) -> tuple[Any, ...]:
    """One type's objects, by the same claim and build the listing uses.

    ``connection`` is the governed name of the connection ``conn`` is a handle
    of, as its caller holds it; the catalog is the one the listing resolves. ``kinds`` is
    what the inventory is asked for (see ``_inventory``).
    """
    adapter = adapter or _adapter()
    owner._require_operation(conn, adapter, "inventory")
    rows = _inventory(adapter, conn, database, kinds=kinds)
    catalog = _listed_catalog(rows, database, conn)
    return tuple(
        owner._from_inventory(row, connection, catalog)
        for row in rows
        if _claims(owner, row)
    )


def _row_schema(row: dict[str, Any]) -> str:
    return str(row.get("schema") or "public").strip() or "public"


def _row_name(row: dict[str, Any]) -> str:
    return str(row.get("name") or "").strip()


def _row_identity(row: dict[str, Any], connection: str, catalog: str) -> DatabaseObjectIdentity:
    """The entry's identity, in the connection and catalog it was listed from (#1141)."""
    return DatabaseObjectIdentity(
        connection=connection, catalog=catalog, schema=_row_schema(row), name=_row_name(row),
    )


def _row_routine_identity(
    row: dict[str, Any], connection: str, catalog: str,
) -> DatabaseRoutineIdentity:
    """The routine entry's identity, in the connection and catalog it was listed from."""
    return DatabaseRoutineIdentity(
        connection=connection, catalog=catalog, schema=_row_schema(row), name=_row_name(row),
        signature=str(row.get("signature") or ""),
    )


def _row_table(row: dict[str, Any], connection: str, catalog: str) -> DatabaseObjectIdentity:
    """The table a child entry belongs to, in the connection and catalog it was listed from."""
    return DatabaseObjectIdentity(
        connection=connection, catalog=catalog, schema=_row_schema(row),
        name=str(row.get("table") or "").strip(),
    )


def _stated_dependencies(row: dict[str, Any]) -> tuple[DatabaseObjectReference, ...] | None:
    """What the entry says it depends on: None where it says nothing, else what it lists.

    An entry that lists none states that it has none; one that lists nothing at all states
    nothing, and its dependencies are not available. The two are not the same answer.
    """
    if row.get("dependencies") is None:
        return None
    return tuple(_dependency(dep) for dep in row["dependencies"])


def _dependency(dep: Any) -> DatabaseObjectReference:
    """One stated dependency as a reference; one it cannot state has no name."""
    unstated = DatabaseObjectReference(kind="", schema="", name="")
    if isinstance(dep, str):
        kind, colon, rest = dep.strip().partition(":")
        schema, dot, name = rest.partition(".")
        if not (colon and dot and name):
            return unstated
        return DatabaseObjectReference(kind=_kind_of(kind), schema=schema, name=name)
    if isinstance(dep, dict):
        name = str(dep.get("name") or "").strip()
        if not name:
            return unstated
        return DatabaseObjectReference(
            kind=_kind_of(str(dep.get("object_type") or "table")),
            schema=str(dep.get("schema") or "public").strip() or "public",
            name=name,
        )
    return unstated


def _listed_catalog(rows: Iterable[Mapping[str, Any]], database: str | None, conn: Any) -> str:
    """The catalog listed objects are identified in: the inventory's, else the caller's,
    else the one the handle names -- or none. Never the listing's display fallback."""
    listed = next(
        (str(row.get("database")).strip() for row in rows
         if str(row.get("database") or "").strip()),
        "",
    )
    return listed or str(database or "").strip() or _handle_database(conn)


def _handle_database(conn: Any) -> str:
    """The database the handle itself names, or empty when it names none."""
    candidate = (
        getattr(conn, "database", None)
        or getattr(getattr(conn, "info", None), "dbname", None)
        or getattr(getattr(conn, "info", None), "database", None)
    )
    return str(candidate).strip() if candidate else ""


def _connection_database(conn: Any) -> str:
    """The database a connection names, where the inventory named none."""
    return _handle_database(conn) or "database"


def _adapter() -> Any:
    """The connector, constructed where an operation is not handed one."""
    from rey_lib.db.db_adapter import DBAdapter  # noqa: PLC0415 -- the adapter imports widely

    return DBAdapter()


def schema_and_table(identity: DatabaseObjectIdentity) -> tuple[str, str]:
    """A table's identity as one ``(schema, table)`` pair (backlog 751).

    The identity keeps catalog and schema apart; a write to a table names them
    as one schema argument -- ``database.schema`` where a catalog is given --
    beside the table's own name. Unchanged from what writes have always sent.
    """
    catalog = str(getattr(identity, "catalog", "") or "")
    schema = str(getattr(identity, "schema", "") or "")
    return (f"{catalog}.{schema}" if catalog else schema, str(identity.name))


def _named(identity: DatabaseObjectIdentity) -> str:
    """The identity's parts, joined, for a message."""
    return ".".join(part for part in (identity.catalog, identity.schema, identity.name) if part)


def _qualified(adapter: Any, conn: Any, identity: DatabaseObjectIdentity) -> str:
    """The table as one DDL reference: each part quoted, catalog where it is given."""
    return ".".join(
        adapter.quote_identifier(conn, part)
        for part in (identity.catalog, identity.schema, identity.name) if part
    )


def _one_operation(method: Any) -> Any:
    """Run ``method`` as one operation on its connection's session (#3217)."""
    from contextlib import nullcontext  # noqa: PLC0415
    from functools import wraps  # noqa: PLC0415

    @wraps(method)
    def operation(adapter: Any, conn: Any, *args: Any, **kwargs: Any) -> Any:
        scope = getattr(conn, "execution", None)
        with scope() if scope is not None else nullcontext():
            return method(adapter, conn, *args, **kwargs)

    return operation


@_one_operation
def _atomic_call(
    adapter: Any, conn: Any, identity: DatabaseObjectIdentity, statements: str,
    undo: list[str],
) -> None:
    """Run one call that opens and commits its own transaction, or undo it (backlog 516).

    A failure inside leaves that transaction open and aborted; the provider's own ``undo``
    statements close it here so the table is as it was and the connection usable. The
    original failure is what is raised.
    """
    try:
        _run(adapter, conn, identity, statements)
    except DatabaseError:
        for statement in undo:
            try:
                DatabaseQuery(statement).run(conn, result_mode="no_return", adapter=adapter)
            except DatabaseError as undo_exc:
                _logger.debug("Nothing to undo for %s: %s", _named(identity), undo_exc)
        raise


def _committed_together(
    adapter: Any, conn: Any, identity: DatabaseObjectIdentity, statements: list[str],
) -> None:
    """Run statements in the connection's transaction: all committed, or all undone.

    For a provider whose connection is transactional (the provider's own
    ``commits_table_ddl``), where ``create`` already commits its own DDL the same way.
    """
    try:
        for statement in statements:
            _run(adapter, conn, identity, statement)
    except DatabaseError:
        conn.rollback()
        raise
    conn.commit()


def _beside(name: str, role: str) -> str:
    """A table name for a short-lived companion of ``name``, within every provider's limit.

    Deterministic, so a companion a failed run left behind is found again by
    the next one. Long names keep a readable prefix and a hash of the whole.
    """
    suffix = f"__rey_{role}"
    if len(name) + len(suffix) <= 63:
        return name + suffix
    return f"{name[:40]}{suffix}_{sha1(name.encode('utf-8')).hexdigest()[:8]}"


def _sql_text(value: str) -> str:
    """One value as a SQL text literal."""
    return "'" + str(value).replace("'", "''") + "'"


def _run(
    adapter: Any, conn: Any, identity: DatabaseObjectIdentity, statement: str,
) -> int | None:
    """Run one table statement through DatabaseQuery.run, naming the table where it fails.

    Executed on the caller's transaction, committing nothing (#1686). Returns
    the engine's own count as the provider reported it in the last result's
    ``row_count``; None where the provider reported none.
    """
    return _counted(_execute(adapter, conn, identity, statement))


def _execute(
    adapter: Any, conn: Any, identity: DatabaseObjectIdentity, statement: Any,
    params: Any = None, *, inserted_key: bool = False,
) -> tuple[Any, ...]:
    """Execute one table statement through DatabaseQuery.run, naming the table where it fails.

    The statement is executed as it was built -- text, or a provider builder's
    statement with its parameters (#1687) -- on the caller's transaction,
    committing nothing.
    """
    try:
        return DatabaseQuery(statement, params if params is not None else {}).run(
            conn, limit=1, inserted_key=inserted_key, adapter=adapter,
        )
    except DatabaseError as exc:
        raise DatabaseError(f"{_named(identity)}: {exc}") from exc


def _counted(results: tuple[Any, ...]) -> int | None:
    """The engine's own count, as the provider reported it in the last result."""
    return results[-1].row_count if results else None

# -- reading ----------------------------------------------------------------
# A schema read once into the objects that describe it (backlog 684): moved
# from the Console's database_schema_reader unchanged. Every provider question
# is asked through DBAdapter's existing metadata methods; nothing here names a
# provider. A relation, column or routine whose DDL cannot be produced is still
# that object -- losing the whole schema to one unwritable object is the wrong
# trade.


def _ordered(
    objects: Iterable[DatabaseTable | DatabaseView],
) -> tuple[DatabaseTable | DatabaseView, ...]:
    """Database objects, listed by name.

    The provider reports relations in whatever order its inspector walked them,
    which is not an order a reader can use: the Explorer listed 58 tables
    starting `edge, repository, realization_stage`. Routines already arrive
    sorted from the adapter, so this is what made two lists in the same tree
    obey different rules.

    Case-insensitive, because that is what alphabetical means to a reader. The
    raw name breaks a tie so two objects differing only in case keep a settled
    order rather than the one the provider happened to read them in.

    Relations only. A table's COLUMNS are deliberately left in reported order,
    which is ordinal order and carries meaning.

    Args:
        objects: The constructed relations, in the order they were read.

    Returns:
        The same objects, by name.
    """
    return tuple(sorted(
        objects,
        key=lambda one: (one.identity.name.casefold(), one.identity.name),
    ))


def _table(
    adapter: Any,
    handle: Any,
    connection: str,
    catalog: str,
    schema: str,
    read: dict[str, Any],
    database_name: str = "",
) -> DatabaseTable:
    """One table, from the schema read plus its own DDL.

    Its columns are the catalog's facts (backlog 724), asked through the
    connector's table_column_catalog -- the same facts the table's DDL is
    written from. Every read here is of ``database_name`` -- the one the
    schema read was of -- so the table is built from one database (backlog 727).
    """
    name = str(read.get("name") or "")
    catalog_columns = adapter.table_column_catalog(
        handle, schema, name, database_name=database_name,
    )
    columns = _columns(catalog_columns)
    identity = DatabaseObjectIdentity(
        connection=connection, catalog=catalog, schema=schema, name=name,
    )
    return DatabaseTable(
        identity=identity,
        columns=_described(
            adapter, handle, columns, set(_custom_identity_columns(catalog_columns)),
        ),
        primary_key=_primary_key(
            adapter, handle, identity, read.get("primary_key"), database_name,
        ),
        foreign_keys=tuple(
            _foreign_key(adapter, handle, identity, entry, database_name)
            for entry in read.get("foreign_keys") or []
        ),
        indexes=tuple(
            _index(adapter, handle, identity, entry, database_name)
            for entry in read.get("indexes") or []
        ),
        constraints=tuple(
            _constraint(adapter, handle, identity, entry, database_name)
            for entry in read.get("unique_constraints") or []
        ) + tuple(
            _check(adapter, handle, identity, entry, database_name)
            for entry in read.get("check_constraints") or []
        ),
        ddl=_table_ddl(
            adapter, handle, connection, catalog, schema, name, database_name, catalog_columns,
        ),
        initial_select=_initial_select(adapter, handle, catalog, schema, name, columns),
    )


def _view(
    adapter: Any,
    handle: Any,
    connection: str,
    catalog: str,
    schema: str,
    read: dict[str, Any],
) -> DatabaseView:
    """One view.

    Its columns are asked for separately: the bulk schema read describes a
    view by its definition, and a view's columns are a second question --
    answered by the catalog's facts, through the connector's
    table_column_catalog, as a table's are (backlog 724).
    """
    name = str(read.get("name") or "")
    columns = _described(
        adapter, handle, _columns(adapter.table_column_catalog(handle, schema, name)),
    )
    return DatabaseView(
        identity=DatabaseObjectIdentity(
            connection=connection, catalog=catalog, schema=schema, name=name,
        ),
        columns=columns,
        # The view's DDL is DatabaseView.read_ddl's alone (backlog 725): no
        # second definition from the structure read stands in for it.
        ddl=_view_ddl(adapter, handle, connection, catalog, schema, name),
        initial_select=_initial_select(adapter, handle, catalog, schema, name, columns),
    )


def _routines(
    adapter: Any,
    handle: Any,
    connection: str,
    catalog: str,
    schema: str,
    kind: str,
    build: Any,
) -> list[Any]:
    """Every routine of one kind, each with its own definition.

    A provider that answers about neither kind has none to carry, which is not
    a failure: a schema without routines and a provider without routine
    metadata look the same from here, and neither loses the schema.
    """
    lister = adapter.list_procedures if kind == "procedures" else adapter.list_functions
    try:
        listed = lister(handle, schema)
    except Exception:
        return []

    built: list[Any] = []
    for entry in listed or []:
        name = str(entry.get("name") or "")
        if not name:
            continue
        signature = str(entry.get("signature") or "")
        identity = DatabaseRoutineIdentity(
            connection=connection, catalog=catalog, schema=schema,
            name=name, signature=signature,
        )
        built.append(build(
            identity=identity,
            # A procedure or function reads its own DDL (backlog 695).
            ddl=_routine_object_ddl(build, adapter, handle, identity),
            # Carried as the provider wrote it. Absent is an ordinary answer,
            # and nothing here composes one in its place: a call assembled by
            # something that does not know the provider's rules can reach the
            # wrong routine rather than fail.
            invocation=str(entry.get("invocation") or ""),
            # Carried beside the call, as its provider reported them (747).
            parameters=_parameters(entry.get("parameters")),
            **_return_characteristics(build, entry),
        ))
    return built


def _read_routine(
    owner: type, kind: str, conn: Any, identity: DatabaseRoutineIdentity, adapter: Any,
) -> Any:
    """The one routine of ``owner``'s kind with exactly this identity (backlog 1102).

    Built by the same ``_routines`` a schema read uses, and matched on name AND
    signature, so an overload is addressed as itself rather than refused or guessed.

    Raises:
        DatabaseError: When no routine has this identity.
    """
    adapter = adapter or _adapter()
    for routine in _routines(
        adapter, conn, identity.connection, identity.catalog, identity.schema, kind, owner,
    ):
        if (routine.identity.name, routine.identity.signature) == (
            identity.name, identity.signature,
        ):
            return routine
    raise DatabaseError(
        f"{kind[:-1]} not found: {identity.schema}.{identity.name}({identity.signature})"
    )


def _return_characteristics(build: Any, entry: dict[str, Any]) -> dict[str, Any]:
    """A function's returns_rows as its provider stated it (822); a procedure has none."""
    if build is not DatabaseFunction:
        return {}
    returns_rows = entry.get("returns_rows")
    return {"returns_rows": None if returns_rows is None else bool(returns_rows)}


def _resolved_routine(owner: type, conn: Any, routine: str, adapter: Any, *,
                      logged: bool = True) -> Any:
    """The one routine of ``owner``'s kind that ``schema.name`` names (backlog 822).

    Read from the provider's listing -- the same source that fills the Database
    tree -- so the object that executes is the canonical one, with its
    parameters and return characteristics. A name without its schema, a name
    nothing answers to, and a name several overloads share are refused: the
    caller names no signature, so it could only guess.
    """
    from rey_lib.errors.error_utils import ConfigError  # noqa: PLC0415

    kind = "procedure" if owner is DatabaseProcedure else "function"
    schema, dot, name = str(routine or "").strip().partition(".")
    if not (dot and schema and name):
        if logged:
            _logger.debug("database_objects: refusing %s '%s': not schema-qualified",
                          kind, routine)
        raise ConfigError(
            f"database_objects: '{routine}' is not a schema-qualified routine name."
        )
    lister = adapter.list_procedures if owner is DatabaseProcedure else adapter.list_functions
    if logged:
        _logger.debug("database_objects: resolving %s %s.%s from the catalog",
                      kind, schema, name)
    matches = [entry for entry in (lister(conn, schema) or []) if entry.get("name") == name]
    if not matches:
        if logged:
            _logger.debug("database_objects: refusing %s %s.%s: not listed", kind, schema, name)
        raise ConfigError(f"database_objects: no {kind} {schema}.{name} exists.")
    if len(matches) > 1:
        if logged:
            _logger.debug("database_objects: refusing %s %s.%s: %d overloads",
                          kind, schema, name, len(matches))
        signatures = ", ".join(f"({m.get('signature') or ''})" for m in matches)
        raise ConfigError(
            f"database_objects: {kind} {schema}.{name} is overloaded -- {signatures} -- "
            "and nothing names which one."
        )
    entry = matches[0]
    return owner(
        identity=DatabaseRoutineIdentity(
            connection="", catalog=str(entry.get("catalog") or ""), schema=schema,
            name=name, signature=str(entry.get("signature") or ""),
        ),
        invocation=str(entry.get("invocation") or ""),
        parameters=_parameters(entry.get("parameters")),
        **_return_characteristics(owner, entry),
    )


def _procedure_shape() -> Any:
    """A procedure is CALLed, whatever its OUT parameters return."""
    from rey_lib.db.routine_call import InvocationShape  # noqa: PLC0415

    return InvocationShape.PROCEDURE


def _function_shape(function: "DatabaseFunction") -> Any:
    """How a function is invoked, from its own return characteristic (backlog 822)."""
    from rey_lib.db.routine_call import InvocationShape  # noqa: PLC0415
    from rey_lib.errors.error_utils import ConfigError  # noqa: PLC0415

    if function.returns_rows is None:
        _logger.debug("database_objects: refusing to invoke %s.%s: returns_rows unknown",
                      function.identity.schema, function.identity.name)
        raise ConfigError(
            f"database_objects: no source said whether {function.identity.schema}."
            f"{function.identity.name} returns rows, so it cannot be invoked."
        )
    return InvocationShape.ROW_FUNCTION if function.returns_rows else InvocationShape.SCALAR_FUNCTION


def _check_arguments(routine: Any, names: Iterable[str]) -> None:
    """The routine's one argument check (backlog 822); see ``check_arguments``."""
    from rey_lib.errors.error_utils import ConfigError  # noqa: PLC0415

    if routine.parameters is None:
        return
    qualified = f"{routine.identity.schema}.{routine.identity.name}"
    named = set(names)
    inputs = [p for p in routine.parameters if p.role in ("input", "input_output")]
    unknown = sorted(named - {p.name for p in inputs})
    if unknown:
        _logger.debug("database_objects: refusing a call to %s: %d unknown argument(s)",
                      qualified, len(unknown))
        raise ConfigError(
            f"database_objects: {qualified} has no input parameter {', '.join(unknown)}."
        )
    missing = [p.name for p in inputs if p.has_default is False and p.name not in named]
    if missing:
        _logger.debug("database_objects: refusing a call to %s: %d required input(s) absent",
                      qualified, len(missing))
        raise ConfigError(
            f"database_objects: {qualified} requires {', '.join(missing)}, "
            "which the call does not supply."
        )


def _called(routine: Any, conn: Any, arguments: dict[str, Any], shape: Any, adapter: Any, *,
            logged: bool = True) -> Any:
    """Check the arguments against the routine's parameters, then call it once (822).

    A required input is one the provider says has no default; an unknown
    default is not treated as required. ``logged`` False is a call its caller
    does not record (#1989): it emits no diagnostic record either.
    """
    from rey_lib.db.routine_call import InvocationShape, RoutineCall  # noqa: PLC0415

    _check_arguments(routine, arguments)
    qualified = f"{routine.identity.schema}.{routine.identity.name}"
    if logged:
        _logger.debug("database_objects: calling %s as %s", qualified, shape.value)
    # The routine's own declared types travel with the call, so a provider can
    # hand each value over in the form its parameter takes (an array as an array).
    declared = {p.name: p.type for p in (routine.parameters or ())}
    statement, params = adapter.call_routine(
        conn, RoutineCall(routine=qualified, shape=shape, arguments=dict(arguments),
                          parameter_types=declared),
    )
    try:
        # Executed through the canonical entry point (#1689): every row of a
        # row-returning function, the first row of anything else.
        results = DatabaseQuery(statement, params).run(
            conn, limit=None if shape is InvocationShape.ROW_FUNCTION else 1, adapter=adapter,
        )
    except DatabaseError as exc:
        raise DatabaseError(
            f"database_objects: {shape.value} call failed for '{qualified}': {exc}",
            cancelled=exc.cancelled,
        ) from exc
    return _routine_answer(shape, results)


def _routine_answer(shape: Any, results: tuple[Any, ...]) -> Any:
    """What a routine call answers, by its shape, as the provider always read it (#1689).

    A row-returning function's rows; a scalar function's value (None with no
    row); a procedure's OUT row (None when it returns none).
    """
    from rey_lib.db.routine_call import InvocationShape  # noqa: PLC0415

    rows = [dict(row) for row in results[0].rows] if results else []
    if shape is InvocationShape.ROW_FUNCTION:
        return rows
    if shape is InvocationShape.SCALAR_FUNCTION:
        return next(iter(rows[0].values())) if rows else None
    return rows[0] if rows else None


def _parameters(listed: Any) -> tuple[DatabaseParameter, ...] | None:
    """A routine's parameters as its provider listed them, in ordinal order.

    None when the provider listed none at all -- not reported is not "takes
    no parameters".
    """
    if listed is None:
        return None
    return tuple(
        DatabaseParameter(
            name=str(one.get("name") or ""),
            ordinal=int(one["ordinal"]),
            type=str(one.get("type") or ""),
            mode=str(one.get("mode") or "IN"),
            has_default=one.get("has_default"),
            default=one.get("default"),
        )
        for one in sorted(listed, key=lambda one: int(one["ordinal"]))
    )


def _described(
    adapter: Any,
    handle: Any,
    columns: tuple[DatabaseColumn, ...] | None,
    refused: set[str] | None = None,
) -> tuple[DatabaseColumn, ...] | None:
    """The columns, each carrying its own definition (backlog 721).

    The column writes it from its own facts. Where it cannot be produced it
    stays empty, the same answer every other object gives -- including a
    column in ``refused``, whose identity options its definition cannot
    state yet (backlog 911). Columns that are not available stay so (#3040).
    """
    if columns is None:
        return None
    described: list[DatabaseColumn] = []
    for column in columns:
        try:
            fragment = column.definition(handle, adapter)
        except Exception:
            fragment = ""
        if refused and column.name in refused:
            fragment = ""
        described.append(DatabaseColumn(
            name=column.name, type=column.type, nullable=column.nullable,
            default=column.default, ordinal=column.ordinal, ddl=fragment,
            identity=column.identity,
        ))
    return tuple(described)


def _columns(read: Any) -> tuple[DatabaseColumn, ...] | None:
    """The columns, in the order the provider reported them.

    That order is ordinal order and means something, so position is taken from
    it rather than from any field: the two readers this accepts do not agree on
    whether they report one. None where the provider stated no column list at all
    (#3040): not available is not "has no columns".
    """
    if read is None:
        return None
    return tuple(
        DatabaseColumn(
            name=str(entry.get("name") or ""),
            type=str(entry.get("type") or ""),
            nullable=bool(entry.get("nullable", True)),
            default=None if entry.get("default") is None else str(entry.get("default")),
            ordinal=position,
            identity=entry.get("identity"),
        )
        for position, entry in enumerate(read or [], start=1)
        if isinstance(entry, dict)
    )


def _custom_identity_columns(read: Any) -> list[str]:
    """The identity columns whose sequence options a bare identity clause would not recreate.

    Only where the catalog says so: a reader that states no
    ``identity_options_default`` (every provider but PostgreSQL) refuses
    nothing (backlog 911).
    """
    return [
        str(entry.get("name") or "")
        for entry in read or []
        if isinstance(entry, dict)
        and entry.get("identity") is not None
        and entry.get("identity_options_default") is False
    ]


def _primary_key(
    adapter: Any, handle: Any, table: DatabaseObjectIdentity, read: Any,
    database_name: str = "",
) -> DatabasePrimaryKey | None:
    """The primary key, or nothing when the relation has none.

    An empty constraint is not a key: the inspector answers with an empty
    mapping for a table without one.
    """
    if not isinstance(read, dict):
        return None
    columns = _names(read.get("constrained_columns"))
    if not columns:
        return None
    name = str(read.get("name") or "")
    return DatabasePrimaryKey(
        name=name, table=table, columns=columns,
        ddl=_child_object_ddl(DatabasePrimaryKey, adapter, handle, table, name, database_name),
    )


def _foreign_key(
    adapter: Any, handle: Any, table: DatabaseObjectIdentity, read: dict[str, Any],
    database_name: str = "",
) -> DatabaseForeignKey:
    """One foreign key, and what it points at."""
    name = str(read.get("name") or "")
    return DatabaseForeignKey(
        name=name, table=table,
        columns=_names(read.get("constrained_columns")),
        referenced_schema=str(read.get("referred_schema") or ""),
        referenced_table=str(read.get("referred_table") or ""),
        referenced_columns=_names(read.get("referred_columns")),
        ddl=_child_object_ddl(DatabaseForeignKey, adapter, handle, table, name, database_name),
    )


def _index(
    adapter: Any, handle: Any, table: DatabaseObjectIdentity, read: dict[str, Any],
    database_name: str = "",
) -> DatabaseIndex:
    """One index of ``table``, with the DDL it writes itself (backlog 695)."""
    name = str(read.get("name") or "")
    return DatabaseIndex(
        name=name, table=table,
        columns=_names(read.get("column_names")),
        unique=bool(read.get("unique", False)),
        ddl=_child_object_ddl(DatabaseIndex, adapter, handle, table, name, database_name),
    )


def _table_child(
    owner: type, conn: Any, table: DatabaseObjectIdentity, name: str, adapter: Any,
    children: Any,
) -> Any:
    """One child of ``table`` by name, as the table's own read builds it (backlog 1102).

    The table is read by DatabaseTable.read -- the one way its keys, indexes and
    constraints are constructed -- and the child carries the table it belongs to.

    Raises:
        DatabaseError: When the table is absent, or holds no such child.
    """
    for child in children(DatabaseTable.read(conn, table, adapter)):
        if child.name == name:
            return child
    raise DatabaseError(
        f"{owner.__name__} not found: {table.schema}.{table.name}.{name}"
    )


def _child_object_ddl(
    owner: Any, adapter: Any, handle: Any, table: DatabaseObjectIdentity, name: str,
    database_name: str = "",
) -> str:
    """One index's, key's or constraint's standalone DDL, as it writes it.

    Nothing where it has no name to be asked by, or cannot be produced.
    """
    if not name:
        return ""
    try:
        return owner.read_ddl(handle, table, name, adapter, database_name=database_name)
    except Exception:
        return ""


def _constraint(
    adapter: Any, handle: Any, table: DatabaseObjectIdentity, read: dict[str, Any],
    database_name: str = "",
) -> DatabaseConstraint:
    """One unique constraint, in the provider's own word for its kind."""
    name = str(read.get("name") or "")
    return DatabaseConstraint(
        name=name, table=table,
        columns=_names(read.get("column_names")),
        kind=DatabaseConstraint.UNIQUE,
        ddl=_child_object_ddl(DatabaseConstraint, adapter, handle, table, name, database_name),
    )


def _check(
    adapter: Any, handle: Any, table: DatabaseObjectIdentity, read: dict[str, Any],
    database_name: str = "",
) -> DatabaseConstraint:
    """One check constraint. It constrains an expression, not a column list."""
    name = str(read.get("name") or "")
    return DatabaseConstraint(
        name=name, table=table,
        kind="check",
        ddl=_child_object_ddl(DatabaseConstraint, adapter, handle, table, name, database_name),
    )


def _names(value: Any) -> tuple[str, ...]:
    """A column name list, with anything unnamed left out."""
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(name) for name in value if name)


def _initial_select(
    adapter: Any, handle: Any, catalog: str, schema: str, name: str,
    columns: tuple[DatabaseColumn, ...] | None,
) -> str:
    """The statement that opens this object.

    With no column to name -- none, or none available -- it opens on every column.

    Written from the columns read in the same pass, so opening it asks nothing
    further. Names are written as they were read -- except the relation itself,
    where its provider writes its own reference (backlog 1365).
    """
    qualified = _relation_reference(adapter, handle, catalog, schema, name)
    projection = [column.name for column in columns or () if column.name]
    return adapter.open_statement(handle, qualified, projection)


def _relation_reference(
    adapter: Any, handle: Any, catalog: str, schema: str, name: str,
) -> str:
    """How a statement names the relation: its provider's reference, or schema.name.

    Optional, asked first and asked optionally: a provider that writes no
    reference of its own -- or an adapter that cannot be asked -- keeps the name
    exactly as it was always written.
    """
    supports = getattr(adapter, "supports_provider_capability", None)
    if callable(supports) and supports(handle, "relation_reference"):
        return adapter.relation_reference(handle, catalog, schema, name)
    return f"{schema}.{name}" if schema else name


def _view_ddl(
    adapter: Any, handle: Any, connection: str, catalog: str, schema: str, name: str,
) -> str:
    """One view's DDL, as the view writes it, or nothing when it cannot be produced.

    A view whose DDL cannot be produced is still a view, as for every other
    object here.
    """
    identity = DatabaseObjectIdentity(
        connection=connection, catalog=catalog, schema=schema, name=name,
    )
    try:
        return DatabaseView.read_ddl(handle, identity, adapter)
    except Exception:
        return ""


def _schema_ddl(adapter: Any, handle: Any, identity: DatabaseSchemaIdentity) -> str:
    """One schema's own CREATE SCHEMA, or nothing where its provider states none (1102).

    A schema whose DDL cannot be produced is still a schema, as a view is.
    """
    try:
        return DatabaseSchema.read_ddl(handle, identity, adapter)
    except DatabaseError:
        return ""


def _found(read: Any, identity: DatabaseObjectIdentity) -> None:
    """Refuse a catalog read that found no such table, naming it."""
    if not read:
        raise DatabaseError(f"table not found: {identity.schema}.{identity.name}")


def _table_ddl(
    adapter: Any, handle: Any, connection: str, catalog: str, schema: str, name: str,
    database_name: str = "",
    catalog_columns: Any = None,
) -> str:
    """One table's DDL, as the table writes it, or nothing when it cannot be produced."""
    identity = DatabaseObjectIdentity(
        connection=connection, catalog=catalog, schema=schema, name=name,
    )
    try:
        return DatabaseTable.read_ddl(handle, identity, adapter, database_name=database_name,
                                        catalog_columns=catalog_columns)
    except Exception:
        return ""


def _routine_object_ddl(
    owner: Any, adapter: Any, handle: Any, identity: DatabaseRoutineIdentity,
) -> str:
    """One procedure's or function's DDL, as it writes it, or nothing when it cannot be produced."""
    try:
        return owner.read_ddl(handle, identity, adapter)
    except Exception:
        return ""


def _constraint_ddl(
    owner: str,
    owns: Any,
    conn: Any,
    table: DatabaseObjectIdentity,
    name: str,
    adapter: Any,
    *,
    database_name: str = "",
) -> str:
    """One key's or constraint's standalone DDL, written by ``owner``.

    What the statement is, and how it is spelled, is its provider's
    (``constraint_definition``): the clause its server supplies, or one composed from the
    catalog. A constraint of a kind ``owner`` does not own is refused, naming both.
    """
    adapter = adapter or _adapter()
    where = f"{table.schema}.{table.name}.{name}"
    catalog = adapter.constraint_catalog(
        conn, table.schema, table.name, name, database_name=database_name,
    )
    if not catalog:
        raise DatabaseError(f"constraint not found: {where}")
    kind = str(catalog["kind"])
    if not owns(kind):
        raise DatabaseError(f"constraint {where} is a {kind}; its DDL is not {owner}'s")
    definition = adapter.constraint_definition(conn, table.schema, table.name, name, catalog)
    if not definition.strip():
        raise DatabaseError(f"constraint not found: {where}")
    return definition
