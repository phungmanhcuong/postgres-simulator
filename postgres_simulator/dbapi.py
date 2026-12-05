"""The DB-API 2.0 face of the simulator, shaped like psycopg2's connection and cursor."""
from __future__ import annotations

from . import errors
from .engine import Database

# PostgreSQL's type OIDs, as drivers report them in cursor.description
OIDS = {"int": 23, "numeric": 1700, "float": 701, "bool": 16, "text": 25, "date": 1082, "timestamp": 1114,
        "timestamptz": 1184, "interval": 1186, "uuid": 2950, "time": 1083}


def dict_row(cursor):
    """Row factory in the style of psycopg 3: `conn.cursor(row_factory=dict_row)` returns rows as dicts."""
    names = [d[0] for d in cursor.description or []]
    return lambda values: dict(zip(names, values))


VERSIONS = ("15", "16", "17")          # the PostgreSQL versions simulated; the newest is the default


def connect(dsn: str = "", version: str = VERSIONS[-1], **kwargs) -> "Connection":
    """A new, empty database that behaves like PostgreSQL `version` (15, 16 or 17). Connection arguments of a real
    driver (host, user, dbname, ...) are accepted and ignored."""
    version = str(version).split(".")[0]
    if version not in VERSIONS:
        raise errors.NotSimulated(f"PostgreSQL {version} is not simulated: choose one of {', '.join(VERSIONS)}")
    return Connection(version)


class Connection:
    Error, DatabaseError, IntegrityError, ProgrammingError = errors.Error, errors.DatabaseError, errors.IntegrityError, \
        errors.ProgrammingError

    def __init__(self, version: str = VERSIONS[-1]):
        self._db = Database(version)
        self.version = version
        self.closed = False

    @property
    def autocommit(self) -> bool:
        return self._db.autocommit

    @autocommit.setter
    def autocommit(self, value: bool):
        if self._db.state != "idle":
            raise errors.ProgrammingError("autocommit cannot be changed inside a transaction")
        self._db.autocommit = bool(value)

    def cursor(self, *args, cursor_factory=None, row_factory=None, **kwargs) -> "Cursor":
        """`row_factory=dict_row` (psycopg 3 style) or a psycopg2 `cursor_factory` named RealDictCursor / DictCursor
        gives rows as dicts; anything else gives tuples."""
        self._check()
        wanted = getattr(cursor_factory, "__name__", "") in ("RealDictCursor", "DictCursor", "RealDictRow") \
            or getattr(row_factory, "__name__", "") == "dict_row"
        return Cursor(self, dicts=wanted)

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

    def __init__(self, connection: Connection, dicts: bool = False):
        self.connection = connection
        self._dicts = dicts
        self.description, self.rowcount = None, -1
        self._rows, self._at = [], 0
        self.closed = False

    def execute(self, sql: str, params=None):
        self.connection._check()
        self.description, self._rows, self._at, self.rowcount = None, [], 0, -1
        names, rows, count = self.connection._db.execute(sql, params)
        if names is not None:
            kinds = (self.connection._db._raw or (None, []))[1]
            kinds = list(kinds) + [(None, None)] * (len(names) - len(kinds))
            self.description = [(n, OIDS.get(k[0], 1009 if str(k[0]).startswith("array:") else 705 if k[0] is None else 25),
                                 None, None, None, None, None) for n, k in zip(names, kinds)]
            self._rows = [dict(zip(names, r)) for r in rows] if self._dicts else rows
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
