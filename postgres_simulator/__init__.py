"""postgres-simulator: a PostgreSQL-shaped DB-API connection that needs no server.

    import postgres_simulator

    conn = postgres_simulator.connect()
    cur = conn.cursor()
    cur.execute("CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT NOT NULL UNIQUE)")
    cur.execute("INSERT INTO users (email) VALUES (%s) RETURNING id", ["ann@example.com"])
    print(cur.fetchone())
"""
from . import errors
from .dbapi import Connection, Cursor, connect, dict_row
from .errors import (
                     DatabaseError,
                     DataError,
                     Error,
                     IntegrityError,
                     InterfaceError,
                     InternalError,
                     NotSimulated,
                     NotSupportedError,
                     OperationalError,
                     ProgrammingError,
)

apilevel = "2.0"
threadsafety = 1
paramstyle = "pyformat"
__version__ = "0.5.0"
__all__ = ["connect", "Connection", "Cursor", "dict_row", "errors", "Error", "InterfaceError", "DatabaseError", "DataError",
           "OperationalError", "IntegrityError", "InternalError", "ProgrammingError", "NotSupportedError", "NotSimulated"]
