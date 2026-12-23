"""Read capability adapters over the canonical DatabaseSchema owner.

Used by runtime composition; no database or task is resolved
here, and no query is executed on a caller-selected connection.
"""
from typing import Any
from rey_lib.db.database_objects import DatabaseSchema, DatabaseSchemaIdentity


def schema_operations(conn: Any, connection: str, adapter: Any = None) -> dict[str, Any]:
    def connection_handle():
        return conn() if callable(conn) else conn

    def schemas(arguments: dict[str, Any], tool: Any) -> list[str]:
        return [one.schema for one in DatabaseSchema.list(
            connection_handle(), connection, adapter=adapter)]

    def schema(arguments: dict[str, Any], tool: Any) -> dict[str, Any]:
        named = DatabaseSchemaIdentity(
            connection=connection, catalog='', schema=str(arguments['schema']))
        read = DatabaseSchema.read(connection_handle(), named, adapter)
        def columns(owner):
            # not available is answered as such, never as an empty list
            if owner.columns is None:
                return None
            return [{'name': c.name, 'type': c.type, 'nullable': c.nullable} for c in owner.columns]
        return {'schema': read.schema,
                'tables': [{'name': t.identity.name, 'columns': columns(t)} for t in read.tables],
                'views': [{'name': v.identity.name, 'columns': columns(v)} for v in read.views]}
    return {'database.schemas': schemas, 'database.schema': schema}
