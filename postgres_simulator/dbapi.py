"""The DB-API 2.0 face of the simulator, shaped like psycopg2's connection and cursor."""
from __future__ import annotations

from . import errors
from .engine import Database


def connect(dsn: str = "", **kwargs) -> "Connection":
    """A new, empty database. Connection arguments of a real driver (host, user, dbname, ...) are accepted and ignored."""
    return Connection()


class Connection:
    Error, DatabaseError, IntegrityError, ProgrammingError = errors.Error, errors.DatabaseError, errors.IntegrityError, \
        errors.ProgrammingError

    def __init__(self):
        self._db = Database()
        self.closed = False

    @property
    def autocommit(self) -> bool:
        return self._db.autocommit

    @autocommit.setter
    def autocommit(self, value: bool):
        if self._db.state != "idle":
            raise errors.ProgrammingError("autocommit cannot be changed inside a transaction")
        self._db.autocommit = bool(value)

    def cursor(self, *args, **kwargs) -> "Cursor":
        self._check()
        return Cursor(self)

    def execute(self, sql: str, params=None) -> "Cursor":
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def commit(self):
        self._check()
        self._db.commit()

    def rollback(self):
        self._check()
        self._db.rollback()

    def close(self):
        if not self.closed:
            self._db.db.close()
            self.closed = True

    def _check(self):
        if self.closed:
            raise errors.InterfaceError("connection already closed")

    def __enter__(self):
        return self

    def __exit__(self, kind, value, tb):
        if kind is None:
            self.commit()
        else:
            self.rollback()


class Cursor:
    arraysize = 1

    def __init__(self, connection: Connection):
        self.connection = connection
        self.description, self.rowcount = None, -1
        self._rows, self._at = [], 0
        self.closed = False

    def execute(self, sql: str, params=None):
        self.connection._check()
        self.description, self._rows, self._at, self.rowcount = None, [], 0, -1
        names, rows, count = self.connection._db.execute(sql, params)
        if names is not None:
            self.description = [(n, None, None, None, None, None, None) for n in names]
            self._rows = rows
        self.rowcount = count
        return self

    def executemany(self, sql: str, seq):
        total = 0
        for params in seq:
            self.execute(sql, params)
            total += max(self.rowcount, 0)
        self.rowcount = total

    def _need_rows(self):
        if self.description is None:
            raise errors.ProgrammingError("no results to fetch")

    def fetchone(self):
        self._need_rows()
        if self._at >= len(self._rows):
            return None
        self._at += 1
        return self._rows[self._at - 1]

    def fetchmany(self, size=None):
        self._need_rows()
        size = size or self.arraysize
        out = self._rows[self._at:self._at + size]
        self._at += len(out)
        return out

    def fetchall(self):
        self._need_rows()
        out = self._rows[self._at:]
        self._at = len(self._rows)
        return out

    def __iter__(self):
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
