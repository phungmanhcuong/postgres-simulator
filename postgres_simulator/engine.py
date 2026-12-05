"""PostgreSQL behind a DB-API connection, computed by SQLite.

A statement is parsed as PostgreSQL (sqlglot), rewritten where SQLite would answer differently (division, casts,
dates, NULL ordering, text comparison), run on an in-memory SQLite database, and its rows are converted to the Python
types a PostgreSQL driver returns. Errors carry PostgreSQL's SQLSTATE. Behaviour follows recordings of real
PostgreSQL 16 (tests/fixtures/real).
"""
from __future__ import annotations

import copy
import datetime
import decimal
import re
import sqlite3
from decimal import Decimal
from typing import Optional

import sqlglot
from sqlglot import exp

from . import errors, functions

INT, NUM, FLOAT, BOOL, TEXT, DATE, TS, TSTZ, INTERVAL = "int", "numeric", "float", "bool", "text", "date", "timestamp", \
    "timestamptz", "interval"
KINDS = {"INT": INT, "INTEGER": INT, "BIGINT": INT, "SMALLINT": INT, "SERIAL": INT, "BIGSERIAL": INT, "SMALLSERIAL": INT,
         "TINYINT": INT, "DECIMAL": NUM, "NUMERIC": NUM, "FLOAT": FLOAT, "DOUBLE": FLOAT, "REAL": FLOAT, "BOOLEAN": BOOL,
         "TEXT": TEXT, "VARCHAR": TEXT, "CHAR": TEXT, "NCHAR": TEXT, "NVARCHAR": TEXT, "BPCHAR": TEXT, "DATE": DATE,
         "TIMESTAMP": TS, "DATETIME": TS, "TIMESTAMPTZ": TSTZ, "INTERVAL": INTERVAL, "UUID": TEXT, "NAME": TEXT}
AFFINITY = {INT: "INTEGER", NUM: "NUMERIC", FLOAT: "REAL", BOOL: "INTEGER", TEXT: "TEXT", DATE: "TEXT", TS: "TEXT",
            TSTZ: "TEXT"}


class Column:
    def __init__(self, kind: str, scale: Optional[int] = None, length: Optional[int] = None, declared: str = "",
                 sqltype: str = ""):
        self.kind, self.scale, self.length, self.declared, self.sqltype = kind, scale, length, declared, sqltype


def datatype(node: exp.DataType) -> Column:
    name = node.this.name if isinstance(node.this, exp.DataType.Type) else str(node.this)
    kind = KINDS.get(name.upper())
    if kind is None:
        raise errors.NotSimulated(f"column type {node.sql(dialect='postgres')} is not simulated")
    args = [int(e.name) for e in node.expressions if e.name.isdigit()] if node.expressions else []
    scale = (args[1] if len(args) > 1 else 0) if kind == NUM and args else None
    length = args[0] if kind == TEXT and args and name.upper() in ("VARCHAR", "CHAR", "NCHAR", "NVARCHAR", "BPCHAR") else None
    plain = {"SERIAL": "INT", "BIGSERIAL": "BIGINT", "SMALLSERIAL": "SMALLINT"}.get(name.upper())
    return Column(kind, scale, length, name.upper(), plain or node.sql(dialect="postgres"))


class Typer:
    """The PostgreSQL type (and the scale of a numeric) of an expression, for the common cases."""

    def __init__(self, schema: dict, sources: dict):
        self.schema, self.sources = schema, sources       # sources: alias -> table name, or alias -> {column: Column}

    def column(self, node: exp.Column) -> Optional[Column]:
        table, name = node.table, node.name
        candidates = [self.sources[table]] if table and table in self.sources else list(self.sources.values())
        for source in candidates:
            cols = self.schema.get(source, {}) if isinstance(source, str) else source
            if name in cols:
                return cols[name]
        return None

    def of(self, e) -> tuple:
        """(kind or None, scale or None)"""
        if e is None:
            return None, None
        if "pgtype" in e.meta:
            return e.meta["pgtype"]
        if isinstance(e, exp.Trunc):
            k, _ = self.of(e.this)
            places = e.args.get("decimals")
            return (FLOAT, None) if k == FLOAT else (NUM, int(places.name) if isinstance(places, exp.Literal) else 0)
        if isinstance(e, (exp.Alias, exp.Paren, exp.Neg, exp.Filter, exp.Window, exp.Distinct, exp.Order, exp.Ordered)):
            return self.of(e.this)
        if isinstance(e, exp.Column):
            col = self.column(e)
            return (col.kind, col.scale) if col else (None, None)
        if isinstance(e, exp.Literal):
            if e.is_string:
                return TEXT, None
            text = e.name
            return (NUM, len(text.split(".")[1])) if "." in text else (INT, None)
        if isinstance(e, exp.Boolean):
            return BOOL, None
        if isinstance(e, exp.Null):
            return None, None
        if isinstance(e, (exp.Cast, exp.TryCast)):
            col = datatype(e.to)
            if col.kind == NUM and col.scale is None and not e.to.expressions:
                inner = e.this
                if isinstance(inner, exp.Literal) and inner.is_string and "." in inner.name:
                    return NUM, len(inner.name.strip().split(".")[1])
                k, s = self.of(inner)
                return NUM, (s if k == NUM else 0 if k == INT else None)
            return col.kind, col.scale
        if isinstance(e, (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.IntDiv)):
            (ka, sa), (kb, sb) = self.of(e.this), self.of(e.expression)
            if isinstance(e.expression, exp.Interval) or kb == INTERVAL:
                return (TS if ka in (DATE, TS, None) else ka), None
            if ka == DATE and kb == DATE and isinstance(e, exp.Sub):
                return INT, None
            if ka == DATE and kb == INT:
                return DATE, None
            if ka in (TS, TSTZ) and kb in (TS, TSTZ, DATE):
                return INTERVAL, None
            if FLOAT in (ka, kb):
                return FLOAT, None
            if NUM in (ka, kb):
                sa, sb = sa or 0, sb or 0
                if isinstance(e, exp.Div):
                    return NUM, -max(1, sa, sb)        # negative: the scale depends on the size of the quotient
                return NUM, (sa + sb if isinstance(e, exp.Mul) else max(sa, sb))
            if ka == INT and kb == INT:
                return INT, None
            return ka or kb, None
        if isinstance(e, exp.Pow):
            return FLOAT, None
        if isinstance(e, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.And, exp.Or, exp.Not, exp.Like, exp.ILike,
                          exp.In, exp.Between, exp.Is, exp.Exists, exp.RegexpLike, exp.RegexpILike, exp.NullSafeEQ,
                          exp.NullSafeNEQ, exp.LogicalAnd, exp.LogicalOr, exp.SimilarTo)):
            return BOOL, None
        if isinstance(e, exp.Count) or isinstance(e, (exp.Length, exp.StrPosition, exp.RowNumber, exp.Rank, exp.DenseRank)):
            return INT, None
        if isinstance(e, exp.Sum):
            k, s = self.of(e.this)
            col = self.column(e.this) if isinstance(e.this, exp.Column) else None
            inner = e.this
            while isinstance(inner, (exp.Paren, exp.Distinct)):
                inner = inner.this
            if k == INT and ((col is not None and col.declared in ("BIGINT", "BIGSERIAL")) or isinstance(inner, (exp.Sum, exp.Count))):
                return NUM, 0                      # sum(bigint) is numeric; a sum or a count is a bigint
            return (INT, None) if k == INT else (k, s)
        if isinstance(e, exp.Avg):
            k, s = self.of(e.this)
            return (FLOAT, None) if k == FLOAT else (NUM, -max(1, s or 0))
        if isinstance(e, (exp.Min, exp.Max, exp.Abs, exp.Greatest, exp.Least, exp.Nullif, exp.AnyValue, exp.First, exp.Lag,
                          exp.Lead)):
            options = [self.of(x) for x in [e.this] + list(e.expressions)]
            known = [o for o in options if o[0]]
            return known[0] if known else (None, None)
        if isinstance(e, exp.Coalesce):
            options = [self.of(x) for x in [e.this] + list(e.expressions)]
            known = [o for o in options if o[0]]
            if any(k == NUM for k, _ in known):
                return NUM, next(s for k, s in known if k == NUM)
            return known[0] if known else (None, None)
        if isinstance(e, exp.Case):
            results = [self.of(i.args.get("true")) for i in e.args.get("ifs") or []] + [self.of(e.args.get("default"))]
            known = [o for o in results if o[0]]
            return known[0] if known else (None, None)
        if isinstance(e, exp.If):
            return self.of(e.args.get("true"))
        if isinstance(e, exp.Round):
            k, s = self.of(e.this)
            if k == FLOAT:
                return FLOAT, None
            places = e.args.get("decimals")
            return NUM, (int(places.name) if isinstance(places, exp.Literal) else 0)
        if isinstance(e, (exp.Ceil, exp.Floor)):
            k, _ = self.of(e.this)
            return (FLOAT, None) if k == FLOAT else (NUM, 0)
        if isinstance(e, exp.Extract):
            source, _ = self.of(e.expression)
            return NUM, (6 if e.name.lower() in ("second", "epoch") and source != DATE else 0)
        if isinstance(e, (exp.TimestampTrunc, exp.DateTrunc)):
            k, _ = self.of(e.this)
            return (TSTZ if k in (DATE, TSTZ) else TS), None
        if isinstance(e, (exp.DPipe, exp.Concat, exp.Upper, exp.Lower, exp.Substring, exp.Trim, exp.TimeToStr, exp.GroupConcat,
                          exp.Initcap, exp.Left, exp.Right, exp.Pad, exp.Repeat, exp.SplitPart, exp.ToChar, exp.Replace)):
            return TEXT, None
        if isinstance(e, exp.Anonymous):
            name = e.name.lower()
            if name in ("age",):
                return INTERVAL, None
            if name in ("trunc",):
                k, _ = self.of(e.expressions[0]) if e.expressions else (None, None)
                return (FLOAT, None) if k == FLOAT else (NUM, int(e.expressions[1].name) if len(e.expressions) > 1 else 0)
            if name in ("reverse", "replace", "lpad", "rpad", "btrim", "ltrim", "rtrim", "md5", "to_char", "format",
                        "concat_ws", "string_agg", "translate"):
                return TEXT, None
            if name in ("strpos", "char_length", "octet_length", "ascii"):
                return INT, None
            if name in ("bool_and", "bool_or", "every", "starts_with"):
                return BOOL, None
            if name in ("now", "current_timestamp"):
                return TSTZ, None
        if isinstance(e, (exp.CurrentDate,)):
            return DATE, None
        if isinstance(e, exp.Subquery) and isinstance(e.this, exp.Select) and e.this.selects:
            return self.of(e.this.selects[0])
        return None, None


def colname(e) -> str:
    """The name PostgreSQL gives a result column."""
    if isinstance(e, exp.Alias):
        return e.alias
    if isinstance(e, exp.Column):
        return e.name
    if isinstance(e, (exp.Cast, exp.TryCast)):
        inner = colname(e.this)
        if inner != "?column?" and isinstance(e.this, (exp.Column, exp.Cast)):
            return inner
        return {"INT": "int4", "INTEGER": "int4", "BIGINT": "int8", "DECIMAL": "numeric", "DOUBLE": "float8",
                "FLOAT": "float4", "BOOLEAN": "bool", "VARCHAR": "varchar", "TEXT": "text", "DATE": "date",
                "TIMESTAMP": "timestamp", "TIMESTAMPTZ": "timestamptz"}.get(str(e.to.this.name).upper(), "?column?")
    if isinstance(e, exp.Paren):
        return colname(e.this)
    if isinstance(e, (exp.Filter, exp.Window)):
        return colname(e.this)
    if isinstance(e, exp.Anonymous):
        return e.name.lower()
    names = {exp.Count: "count", exp.Sum: "sum", exp.Avg: "avg", exp.Min: "min", exp.Max: "max", exp.Coalesce: "coalesce",
             exp.Upper: "upper", exp.Lower: "lower", exp.Length: "length", exp.Round: "round", exp.Abs: "abs",
             exp.Greatest: "greatest", exp.Least: "least", exp.GroupConcat: "string_agg", exp.TimeToStr: "to_char",
             exp.ToChar: "to_char", exp.Extract: "extract", exp.TimestampTrunc: "date_trunc", exp.DateTrunc: "date_trunc",
             exp.Substring: "substring", exp.Concat: "concat", exp.Case: "case", exp.Nullif: "nullif", exp.Exists: "exists",
             exp.RowNumber: "row_number", exp.Trim: "btrim", exp.Ceil: "ceil", exp.Floor: "floor", exp.Replace: "replace",
             exp.StrPosition: "position", exp.Left: "left", exp.Right: "right", exp.Initcap: "initcap", exp.Pow: "?column?",
             exp.LogicalAnd: "bool_and", exp.LogicalOr: "bool_or", exp.CurrentDate: "current_date", exp.Boolean: "bool",
             exp.SplitPart: "split_part", exp.Repeat: "repeat", exp.Pad: "lpad"}
    for cls, name in names.items():
        if isinstance(e, cls):
            if cls is exp.Pad:
                return "lpad" if e.args.get("is_left") else "rpad"
            return name
    return "?column?"


def literal(value) -> str:
    """A Python value as a PostgreSQL literal, the way psycopg2 writes parameters into a statement."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, Decimal)):
        return str(value)
    if isinstance(value, float):
        return repr(value) + "::float8"
    if isinstance(value, datetime.datetime):
        return "'" + value.isoformat(sep=" ") + "'::timestamp"
    if isinstance(value, datetime.date):
        return "'" + value.isoformat() + "'::date"
    if isinstance(value, (list, tuple)):
        return "ARRAY[" + ", ".join(literal(v) for v in value) + "]"
    if isinstance(value, (bytes, bytearray)):
        raise errors.NotSimulated("binary parameters are not simulated")
    return "'" + str(value).replace("'", "''") + "'"


def bind(sql: str, params) -> str:
    if params is None:
        return sql
    if isinstance(params, dict):
        return re.sub(r"%\((\w+)\)s|%%", lambda m: "%" if m.group() == "%%" else literal(params[m.group(1)]), sql)
    values = list(params)
    count = len(re.findall(r"(?<!%)%s", sql.replace("%%", "")))
    if count != len(values):
        raise errors.ProgrammingError(f"the query has {count} placeholders but {len(values)} parameters were passed")
    it = iter(values)
    return re.sub(r"%s|%%", lambda m: "%" if m.group() == "%%" else literal(next(it)), sql)


class Database:
    """One in-memory database with PostgreSQL's transaction rules."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA case_sensitive_like = ON")
        self.pending: Optional[errors.Error] = None
        functions.install(self.db, self._fail)
        self.schema: dict = {}          # table -> {column: Column}
        self.meta: dict = {}            # table -> {"pk": [...], "unique": {...}, "fks": [...]}
        self.saved = None
        self.sequences: dict = {}       # table -> last value of its SERIAL sequence (never rolled back)
        self.state = "idle"             # idle | open | failed
        self.autocommit = False

    def _fail(self, exc: errors.Error):
        self.pending = exc
        raise functions.Raised(str(exc))

    # -- transactions
    def begin(self):
        if self.state == "idle" and not self.autocommit:
            self.db.execute("BEGIN")
            self.saved = (copy.deepcopy(self.schema), copy.deepcopy(self.meta))
            self.state = "open"

    def commit(self):
        if self.state == "failed":
            return self.rollback()
        if self.state == "open":
            self.db.execute("COMMIT")
        self.state = "idle"

    def rollback(self):
        if self.state in ("open", "failed"):
            self.db.execute("ROLLBACK")
            self.schema, self.meta = self.saved
        self.state = "idle"

    # -- statements
    def execute(self, sql: str, params=None) -> tuple:
        """(columns or None, rows, rowcount)"""
        try:
            text = bind(sql, params)
            try:
                trees = [t for t in sqlglot.parse(text, read="postgres") if t is not None]
            except sqlglot.errors.SqlglotError as e:
                raise errors.SyntaxError(self._syntax(text, e)) from None
            if self.state == "failed" and not isinstance(trees[0] if trees else None, (exp.Rollback, exp.Commit)):
                raise errors.InFailedSqlTransaction("current transaction is aborted, commands ignored until end of "
                                                    "transaction block")
            if len(trees) != 1:
                raise errors.SyntaxError("cannot run several statements in one call" if trees else "syntax error at end of input")
            tree = trees[0]
            if isinstance(tree, (exp.Command, exp.Alias, exp.Column)) and not isinstance(tree, exp.Transaction):
                raise errors.SyntaxError(f'syntax error at or near "{text.split()[0]}"')
            if isinstance(tree, exp.Transaction):
                self.begin()
                return None, [], -1
            if isinstance(tree, exp.Commit):
                self.commit()
                return None, [], -1
            if isinstance(tree, exp.Rollback):
                self.rollback()
                return None, [], -1
            self.begin()
            return self._run(tree)
        except errors.Error:
            if self.state == "open":
                self.state = "failed"
            raise

    @staticmethod
    def _syntax(text: str, e: Exception) -> str:
        m = re.search(r"Invalid expression / Unexpected token|Expecting|Required keyword", str(e))
        first = text.split()[0] if text.split() else ""
        return f'syntax error at or near "{first}"' if m else f"syntax error: {str(e).splitlines()[0][:120]}"

    def _run(self, tree) -> tuple:
        if isinstance(tree, exp.Create):
            return self._create(tree)
        if isinstance(tree, exp.Drop):
            return self._drop(tree)
        if isinstance(tree, exp.Alter):
            return self._alter(tree)
        if isinstance(tree, exp.TruncateTable):
            for t in tree.expressions:
                name = t.name
                self._need(name)
                users = [other for other, m in self.meta.items() if other != name and name in m.get("fks", [])]
                if users and tree.args.get("cascade"):
                    for other in users:
                        self._sqlite(f'DELETE FROM "{other}"')
                elif users:
                    raise errors.FeatureNotSupported("cannot truncate a table referenced in a foreign key constraint")
                self._sqlite(f'DELETE FROM "{name}"')
            return None, [], -1
        if isinstance(tree, (exp.Select, exp.SetOperation, exp.Insert, exp.Update, exp.Delete, exp.With, exp.Subquery, exp.Values)):
            return self._dml(tree)
        raise errors.NotSimulated(f"statement {type(tree).__name__} is not simulated")

    def _need(self, name: str):
        if name not in self.schema:
            raise errors.UndefinedTable(f'relation "{name}" does not exist')

    # -- DDL
    def _create(self, tree: exp.Create) -> tuple:
        kind = (tree.args.get("kind") or "").upper()
        if kind == "INDEX":
            index = tree.this
            table = index.args["table"].name
            self._need(table)
            params = index.args.get("params")
            listed = (params.args.get("columns") if params is not None else None) or []
            where = params.args.get("where") if params is not None else None
            cols = [c.name for item in listed for c in item.find_all(exp.Column)] or \
                [c.name for c in index.find_all(exp.Column) if where is None or c.find_ancestor(exp.Where) is None]
            for c in cols:
                if c not in self.schema[table]:
                    raise errors.UndefinedColumn(f'column "{c}" does not exist')
            unique = "UNIQUE " if tree.args.get("unique") else ""
            name = index.name or f"{table}_{'_'.join(cols)}_idx"
            partial = " WHERE " + self._expr(where.this, {table: table}) if where is not None else ""
            self._sqlite(f'CREATE {unique}INDEX {"IF NOT EXISTS " if tree.args.get("exists") else ""}"{name}" ON "{table}" '
                         f'({", ".join(chr(34) + c + chr(34) for c in cols)}){partial}')
            if unique:
                self.meta[table]["unique"][tuple(cols)] = name
            return None, [], -1
        if kind != "TABLE" or not isinstance(tree.this, exp.Schema):
            raise errors.NotSimulated(f"CREATE {kind or 'statement'} of this form is not simulated")
        name = tree.this.this.name
        if name in self.schema:
            if tree.args.get("exists"):
                return None, [], -1
            raise errors.DuplicateTable(f'relation "{name}" already exists')
        cols, parts, checks, meta = {}, [], [], {"pk": [], "unique": {}, "fks": []}
        for item in tree.this.expressions:
            if isinstance(item, exp.ColumnDef):
                col = datatype(item.kind)
                cols[item.name] = col
                text = f'"{item.name}" {AFFINITY[col.kind]}'
                if col.kind == TEXT:
                    text += " COLLATE pg_locale"
                serial = col.declared in ("SERIAL", "BIGSERIAL", "SMALLSERIAL")
                if serial:
                    meta["serial"] = item.name
                for c in item.args.get("constraints") or []:
                    k = c.kind
                    if isinstance(k, exp.PrimaryKeyColumnConstraint):
                        meta["pk"] = [item.name]
                        text += " PRIMARY KEY NOT NULL"
                    elif isinstance(k, exp.NotNullColumnConstraint):
                        text += " NOT NULL" if not k.args.get("allow_null") else ""
                    elif isinstance(k, exp.UniqueColumnConstraint):
                        meta["unique"][(item.name,)] = f"{name}_{item.name}_key"
                        text += " UNIQUE"
                    elif isinstance(k, exp.DefaultColumnConstraint):
                        text += " DEFAULT (" + self._expr(k.this, {}) + ")"
                    elif isinstance(k, exp.CheckColumnConstraint):
                        text += f' CONSTRAINT "{name}_{item.name}_check" CHECK (' + self._expr(k.this, {name: cols}) + ")"
                    elif isinstance(k, exp.Reference):
                        target = k.find(exp.Table).name
                        self._need(target)
                        meta["fks"].append(target)
                        ref_cols = [i.name for i in k.this.expressions] if isinstance(k.this, exp.Schema) else self.meta[target]["pk"]
                        text += f' REFERENCES "{target}" ("{ref_cols[0]}")' + self._fk_actions(k)
                    else:
                        raise errors.NotSimulated(f"column constraint {c.sql(dialect='postgres')} is not simulated")
                if serial and "NOT NULL" not in text:
                    text += " NOT NULL"
                q = f'"{item.name}"'
                del q
                parts.insert(len(cols) - 1, text + self._column_checks(item.name, col, item.kind))
            elif isinstance(item, exp.PrimaryKey):
                meta["pk"] = [c.name for c in item.expressions]
                parts.append("PRIMARY KEY (" + ", ".join(f'"{c}"' for c in meta["pk"]) + ")")
            elif isinstance(item, exp.UniqueColumnConstraint):
                names = [c.name for c in item.this.expressions]
                meta["unique"][tuple(names)] = f"{name}_{'_'.join(names)}_key"
                parts.append("UNIQUE (" + ", ".join(f'"{c}"' for c in names) + ")")
            elif isinstance(item, exp.Constraint):
                parts.append(self._table_constraint(item, name, cols, meta))
            elif isinstance(item, exp.ForeignKey):
                parts.append(self._foreign_key(item, meta))
            elif isinstance(item, exp.CheckColumnConstraint):
                parts.append("CHECK (" + self._expr(item.this, {name: cols}) + ")")
            else:
                raise errors.NotSimulated(f"table element {item.sql(dialect='postgres')} is not simulated")
        for pk in meta["pk"]:
            if pk in cols and len(meta["pk"]) > 1:
                pass
        self._sqlite(f'CREATE TABLE "{name}" (' + ", ".join(parts + checks) + ")")
        self.schema[name], self.meta[name] = cols, meta
        self._round_triggers(name)
        return None, [], -1

    @staticmethod
    def _column_checks(name: str, col: Column, kind) -> str:
        """The limits of the column's type as CHECK constraints of the column itself (so that it can be dropped)."""
        q, out = f'"{name}"', ""
        if col.length is not None:
            out += f' CONSTRAINT "varchar:{col.length}:{name}" CHECK (length(rtrim({q}, \' \')) <= {col.length})'
        bits = {"SMALLINT": 15, "SMALLSERIAL": 15, "INT": 31, "INTEGER": 31, "SERIAL": 31, "BIGINT": 63, "BIGSERIAL": 63}.get(col.declared)
        if bits:
            label = {15: "smallint", 31: "integer", 63: "bigint"}[bits]
            out += (f' CONSTRAINT "range:{label}:{name}" CHECK ({q} IS NULL OR typeof({q}) = \'text\' OR '
                    f'({q} >= -{2 ** bits} AND {q} < {2 ** bits}))')
        if col.kind == NUM and kind.expressions:
            digits = [int(x.name) for x in kind.expressions if x.name.isdigit()]
            scale = digits[1] if len(digits) > 1 else 0
            limit = 10 ** (digits[0] - scale)
            out += (f' CONSTRAINT "range:numeric:{name}" CHECK ({q} IS NULL OR typeof({q}) = \'text\' OR '
                    f'abs(pg_round({q}, {scale})) < {limit})')
        return out

    def _round_triggers(self, table: str):
        """NUMERIC(p,s) columns store values rounded to their scale: SQLite has no such type, two triggers do it."""
        for when in ("ins", "upd"):
            self.db.execute(f'DROP TRIGGER IF EXISTS "round_{when}:{table}"')
        sets = ", ".join(f'"{n}" = pg_round("{n}", {c.scale})' for n, c in self.schema.get(table, {}).items()
                         if c.kind == NUM and c.scale is not None)
        if not sets:
            return
        for when, event in (("ins", "INSERT"), ("upd", "UPDATE")):
            self.db.execute(f'CREATE TRIGGER "round_{when}:{table}" AFTER {event} ON "{table}" BEGIN '
                            f'UPDATE "{table}" SET {sets} WHERE rowid = NEW.rowid; END')

    @staticmethod
    def _fk_actions(k) -> str:
        out = ""
        for opt in k.args.get("options") or []:
            out += " " + str(opt)
        return out

    def _foreign_key(self, item: exp.ForeignKey, meta: dict) -> str:
        ref = item.args["reference"]
        target = ref.find(exp.Table).name
        self._need(target)
        meta["fks"].append(target)
        cols = ", ".join(f'"{c.name}"' for c in item.expressions)
        ref_cols = [i.name for i in ref.this.expressions] if isinstance(ref.this, exp.Schema) else self.meta[target]["pk"]
        return f'FOREIGN KEY ({cols}) REFERENCES "{target}" (' + ", ".join(f'"{c}"' for c in ref_cols) + ")" + \
            self._fk_actions(ref) + "".join(" " + str(o) for o in item.args.get("options") or [])

    def _table_constraint(self, item: exp.Constraint, table: str, cols: dict, meta: dict) -> str:
        inner = item.expressions[0]
        label = item.name
        if isinstance(inner, exp.CheckColumnConstraint):
            return f'CONSTRAINT "{label}" CHECK (' + self._expr(inner.this, {table: cols}) + ")"
        if isinstance(inner, exp.UniqueColumnConstraint):
            names = [c.name for c in inner.this.expressions]
            meta["unique"][tuple(names)] = label
            return f'CONSTRAINT "{label}" UNIQUE (' + ", ".join(f'"{c}"' for c in names) + ")"
        if isinstance(inner, exp.PrimaryKey):
            meta["pk"] = [c.name for c in inner.expressions]
            return f'CONSTRAINT "{label}" PRIMARY KEY (' + ", ".join(f'"{c}"' for c in meta["pk"]) + ")"
        if isinstance(inner, exp.ForeignKey):
            return f'CONSTRAINT "{label}" ' + self._foreign_key(inner, meta)
        raise errors.NotSimulated(f"constraint {item.sql(dialect='postgres')} is not simulated")

    def _drop(self, tree: exp.Drop) -> tuple:
        kind = (tree.args.get("kind") or "").upper()
        name = (tree.this or (tree.args.get("tables") or [None])[0]).name
        if kind == "TABLE":
            if name not in self.schema:
                if tree.args.get("exists"):
                    return None, [], -1
                raise errors.UndefinedTable(f'table "{name}" does not exist')
            users = [t for t, m in self.meta.items() if t != name and name in m.get("fks", [])]
            if users and not tree.args.get("cascade"):
                raise errors.Error(f"cannot drop table {name} because other objects depend on it", "2BP01")
            self._sqlite("PRAGMA foreign_keys = OFF") if self.state == "idle" else None
            self._sqlite(f'DROP TABLE "{name}"')
            del self.schema[name], self.meta[name]
            return None, [], -1
        if kind == "INDEX":
            self._sqlite(f'DROP INDEX {"IF EXISTS " if tree.args.get("exists") else ""}"{name}"')
            return None, [], -1
        raise errors.NotSimulated(f"DROP {kind} is not simulated")

    def _alter(self, tree: exp.Alter) -> tuple:
        table = tree.this.name
        self._need(table)
        for action in tree.args.get("actions") or []:
            if isinstance(action, exp.ColumnDef):
                if action.name in self.schema[table]:
                    raise errors.DuplicateColumn(f'column "{action.name}" of relation "{table}" already exists')
                col = datatype(action.kind)
                text = f'ALTER TABLE "{table}" ADD COLUMN "{action.name}" {AFFINITY[col.kind]}'
                if col.kind == TEXT:
                    text += " COLLATE pg_locale"
                for c in action.args.get("constraints") or []:
                    if isinstance(c.kind, exp.DefaultColumnConstraint):
                        text += " DEFAULT (" + self._expr(c.kind.this, {}) + ")"
                    elif isinstance(c.kind, exp.NotNullColumnConstraint):
                        text += " NOT NULL"
                    else:
                        raise errors.NotSimulated("ALTER TABLE ADD COLUMN with this constraint is not simulated")
                if "NOT NULL" in text and "DEFAULT" not in text and self.db.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone():
                    raise errors.NotNullViolation(f'column "{action.name}" of relation "{table}" contains null values')
                self._sqlite(text + self._column_checks(action.name, col, action.kind))
                self.schema[table][action.name] = col
                self._round_triggers(table)
            elif isinstance(action, exp.Drop) and (action.args.get("kind") or "").upper() == "COLUMN":
                name = (action.this or (action.args.get("tables") or [None])[0]).name
                if name not in self.schema[table]:
                    if action.args.get("exists"):
                        continue
                    raise errors.UndefinedColumn(f'column "{name}" of relation "{table}" does not exist')
                for when in ("ins", "upd"):
                    self.db.execute(f'DROP TRIGGER IF EXISTS "round_{when}:{table}"')
                for row in self.db.execute("SELECT name, sql FROM sqlite_master WHERE tbl_name = ? AND type = 'index' "
                                           "AND sql IS NOT NULL", (table,)).fetchall():
                    if f'"{name}"' in row[1]:           # PostgreSQL drops the indexes of a dropped column with it
                        self.db.execute(f'DROP INDEX "{row[0]}"')
                self._sqlite(f'ALTER TABLE "{table}" DROP COLUMN "{name}"')
                del self.schema[table][name]
                self.meta[table]["unique"] = {k: v for k, v in self.meta[table]["unique"].items() if name not in k}
                self._round_triggers(table)
            elif isinstance(action, exp.RenameColumn):
                old, new = action.this.name, action.args["to"].name
                if old not in self.schema[table]:
                    raise errors.UndefinedColumn(f'column "{old}" does not exist')
                self._sqlite(f'ALTER TABLE "{table}" RENAME COLUMN "{old}" TO "{new}"')
                self.schema[table] = {(new if k == old else k): v for k, v in self.schema[table].items()}
            else:
                raise errors.NotSimulated(f"ALTER TABLE {action.sql(dialect='postgres')[:60]} is not simulated")
        return None, [], -1

    # -- queries
    def _sources(self, tree) -> dict:
        sources = {}
        for t in tree.find_all(exp.Table):
            if t.name in self.schema:
                sources[t.alias or t.name] = t.name
        return sources

    def _expr(self, e, sources: dict) -> str:
        """One expression as SQLite SQL."""
        wrapper = exp.select(e.copy())
        return self._to_sqlite(wrapper, sources)[len("SELECT "):]

    def _to_sqlite(self, tree, sources: Optional[dict] = None) -> str:
        tree = tree.copy()
        for cte in tree.find_all(exp.CTE):
            pass
        typer = Typer(self.schema, sources if sources is not None else self._sources(tree))

        def call(name: str, *args):
            return exp.Anonymous(this=name, expressions=list(args))

        def text_of(kind):
            return exp.Literal.string(kind or "")

        def rewrite(node):
            if isinstance(node, exp.Div):
                (ka, _), (kb, _) = typer.of(node.this), typer.of(node.expression)
                kind = "int" if ka == INT and kb == INT else "float" if FLOAT in (ka, kb) else "num"
                return call("pg_div", node.this, node.expression, exp.Literal.string(kind))
            if isinstance(node, exp.Mod):
                return call("pg_mod", node.this, node.expression)
            if isinstance(node, (exp.Add, exp.Sub, exp.Mul)):
                for side, other in ((node.this, node.expression), (node.expression, node.this)):
                    if isinstance(side, exp.Column) and typer.of(side)[0] == TEXT and typer.of(other)[0] in (INT, NUM, FLOAT):
                        symbol = {exp.Add: "+", exp.Sub: "-", exp.Mul: "*"}[type(node)]
                        kinds = [("text" if typer.of(x)[0] == TEXT else "integer" if typer.of(x)[0] == INT else "numeric")
                                 for x in (node.this, node.expression)]
                        raise errors.UndefinedFunction(f"operator does not exist: {kinds[0]} {symbol} {kinds[1]}")
            if isinstance(node, exp.EQ) and isinstance(node.expression, exp.Any):
                inner = node.expression.this
                while isinstance(inner, exp.Paren):
                    inner = inner.this
                if isinstance(inner, exp.Array):
                    return exp.In(this=node.this, expressions=list(inner.expressions))
            if isinstance(node, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)) and not isinstance(node.parent, (exp.Update, exp.OnConflict)):
                (ka, _), (kb, _) = typer.of(node.this), typer.of(node.expression)
                for key, mine, theirs, other in (("this", ka, kb, node.expression), ("expression", kb, ka, node.this)):
                    side = node.args[key]
                    if isinstance(side, exp.Column) and mine == TEXT and theirs in (INT, NUM, FLOAT) and not isinstance(other, exp.Literal):
                        raise errors.UndefinedFunction("operator does not exist: text = integer")
                    if isinstance(side, exp.Column) and mine == TEXT and isinstance(other, exp.Literal) and not other.is_string:
                        raise errors.UndefinedFunction("operator does not exist: text = integer")
                    if isinstance(side, exp.Literal) and side.is_string and theirs in (INT, NUM, FLOAT):
                        node.set(key, call("pg_to_int" if theirs == INT else "pg_to_numeric", side))
                    elif mine == DATE and theirs in (TS, TSTZ):
                        node.set(key, call("pg_to_timestamp", side))
                return node
            if isinstance(node, (exp.Add, exp.Sub)):
                (ka, _), (kb, _) = typer.of(node.this), typer.of(node.expression)
                if ka in (TS, TSTZ) and kb in (TS, TSTZ, DATE) and isinstance(node, exp.Sub):
                    return call("pg_ts_diff", node.this, node.expression)
                if isinstance(node.expression, exp.Interval):
                    unit = node.expression.args.get("unit")
                    spec = node.expression.this.name + (" " + unit.name if unit else "")
                    return call("pg_add_interval" if isinstance(node, exp.Add) else "pg_sub_interval", node.this,
                                exp.Literal.string(spec))
                if ka == DATE and kb == INT:
                    amount = node.expression if isinstance(node, exp.Add) else exp.Neg(this=node.expression)
                    return call("pg_date_add", node.this, amount)
                if ka == DATE and kb == DATE and isinstance(node, exp.Sub):
                    return call("pg_date_diff", node.this, node.expression)
            if isinstance(node, (exp.Cast, exp.TryCast)):
                col = datatype(node.to)
                source, _ = typer.of(node.this)
                if col.kind == INT:
                    name = {"BIGINT": "pg_to_bigint", "SMALLINT": "pg_to_smallint"}.get(col.declared, "pg_to_int")
                    return call(name + ("_n" if source == NUM and name == "pg_to_int" else ""), node.this)
                if col.kind == NUM:
                    inner = call("pg_to_numeric", node.this)
                    return call("pg_round", inner, exp.Literal.number(col.scale)) if node.to.expressions else inner
                if col.kind == FLOAT:
                    return call("pg_to_float", node.this)
                if col.kind == BOOL:
                    return call("pg_to_bool", node.this)
                if col.kind == DATE:
                    return call("pg_to_date", node.this)
                if col.kind in (TS, TSTZ):
                    return call("pg_to_timestamp", node.this)
                if col.kind == TEXT:
                    as_text = call("pg_to_text", node.this, text_of(source))
                    if col.length is not None:              # a cast to varchar(n) cuts the value off without an error
                        return exp.Substring(this=as_text, start=exp.Literal.number(1), length=exp.Literal.number(col.length))
                    return as_text
            if isinstance(node, exp.Extract):
                return call("pg_extract", exp.Literal.string(node.name), node.expression)
            if isinstance(node, (exp.TimestampTrunc, exp.DateTrunc)):
                unit = node.args.get("unit")
                return call("pg_date_trunc", exp.Literal.string(unit.name if unit is not None else "day"), node.this)
            if isinstance(node, exp.TimeToStr):
                return call("pg_strftime", node.this, node.args["format"])
            if isinstance(node, exp.Round):
                k, _ = typer.of(node.this)
                args = [node.this] + ([node.args["decimals"]] if node.args.get("decimals") is not None else [])
                if k == FLOAT:
                    if len(args) > 1:
                        raise errors.UndefinedFunction("function round(double precision, integer) does not exist")
                    return call("pg_round_even", node.this)
                return call("pg_round", *args)
            if isinstance(node, exp.Ceil):
                return call("pg_ceil", node.this)
            if isinstance(node, exp.Floor):
                return call("pg_floor", node.this)
            if isinstance(node, exp.Greatest):
                return call("pg_greatest", node.this, *node.expressions)
            if isinstance(node, exp.Least):
                return call("pg_least", node.this, *node.expressions)
            if isinstance(node, exp.ConcatWs):
                return call("pg_concat_ws", *node.expressions)
            if isinstance(node, exp.Concat):
                return call("pg_concat", *node.expressions)
            if isinstance(node, exp.Substring) and node.args.get("start") is not None and "pgtype" not in node.meta.get("made", ""):
                return call("pg_substring", node.this, node.args["start"],
                            node.args.get("length") if node.args.get("length") is not None else exp.Null())
            if isinstance(node, (exp.Like, exp.ILike)) and not isinstance(node.parent, exp.Escape):
                node.set("expression", call("pg_like_pattern", node.expression))
                return exp.Escape(this=node, expression=exp.Literal.string("\\"))     # PostgreSQL's default escape
            if isinstance(node, exp.Escape) and isinstance(node.expression, exp.Literal) and node.expression.name == "":
                return node.this
            if isinstance(node, exp.Limit) and isinstance(node.expression, exp.Null):
                return exp.Limit(expression=exp.Literal.number(-1))
            if isinstance(node, exp.Offset) and isinstance(node.expression, exp.Neg):
                raise errors.Error("OFFSET must not be negative", "2201X")
            if isinstance(node, exp.GroupConcat):
                inner, sep = node.this, node.args.get("separator") or exp.Literal.string(",")
                ordered = isinstance(inner, exp.Order)
                value = inner.this if ordered else inner
                key, way = exp.Null(), 0
                if ordered:
                    first = inner.expressions[0]
                    key, way = first.this, (-1 if first.args.get("desc") else 1)
                return call("pg_string_agg", value, sep, key, exp.Literal.number(way))
            if isinstance(node, exp.LogicalAnd):
                return call("pg_bool_and", node.this)
            if isinstance(node, exp.LogicalOr):
                return call("pg_bool_or", node.this)
            if isinstance(node, exp.RegexpILike):
                return call("pg_iregexp", node.expression, node.this)
            if isinstance(node, exp.Anonymous):
                name = node.name.lower()
                if name == "age" and len(node.expressions) == 2:
                    return call("pg_age", *node.expressions)
                if name == "trunc":
                    return call("pg_trunc", *node.expressions)
            if isinstance(node, exp.Trunc):
                return call("pg_trunc", node.this, *([node.args["decimals"]] if node.args.get("decimals") is not None else []))
            if isinstance(node, exp.EQ) and isinstance(node.expression, exp.Any):
                inner = node.expression.this
                while isinstance(inner, exp.Paren):
                    inner = inner.this
                if isinstance(inner, exp.Array):
                    return exp.In(this=node.this, expressions=list(inner.expressions))
            if isinstance(node, exp.Ordered) and node.args.get("nulls_first") is None and not isinstance(node.parent, exp.OnConflict):
                node.set("nulls_first", bool(node.args.get("desc")))      # PostgreSQL: NULLs are the largest values
            return node

        for conflict in tree.find_all(exp.OnConflict):
            conflict.set("conflict_keys", [k.this if isinstance(k, exp.Ordered) else k
                                           for k in conflict.args.get("conflict_keys") or []])

        def walk(node):
            """Children first, so that a rewritten node can sit inside another one; the PostgreSQL type of every node
            is taken before its children change and travels with whatever replaces it."""
            if not isinstance(node, exp.Expression):
                return node
            is_value = isinstance(node, (exp.Condition, exp.Func)) and not isinstance(node, (exp.Query,))
            kind = typer.of(node) if is_value else None
            for key, child in list(node.args.items()):
                if isinstance(child, list):
                    node.set(key, [walk(c) for c in child])
                elif isinstance(child, exp.Expression):
                    node.set(key, walk(child))
            new = rewrite(node)
            if kind is not None and kind != (None, None):
                new.meta["pgtype"] = kind
            return new

        tree = walk(tree)
        try:
            return tree.sql(dialect="sqlite")
        except sqlglot.errors.SqlglotError as e:
            raise errors.NotSimulated(f"cannot express this statement for the engine: {str(e)[:100]}") from None

    def _sqlite(self, text: str):
        self.pending = None
        try:
            return self.db.execute(text)
        except sqlite3.Error as e:
            raise self._translate(e) from None

    def _translate(self, e: sqlite3.Error) -> errors.Error:
        if self.pending is not None:
            exc, self.pending = self.pending, None
            return exc
        msg = str(e)
        m = re.match(r"UNIQUE constraint failed: (\w+)\.(.+)", msg)
        if m:
            table, cols = m.group(1), tuple(c.split(".")[-1] for c in m.group(2).split(", "))
            meta = self.meta.get(table, {})
            name = f"{table}_pkey" if list(cols) == meta.get("pk") else meta.get("unique", {}).get(cols, f"{table}_{'_'.join(cols)}_key")
            return errors.UniqueViolation(f'duplicate key value violates unique constraint "{name}"')
        m = re.match(r"NOT NULL constraint failed: (\w+)\.(\w+)", msg)
        if m:
            return errors.NotNullViolation(f'null value in column "{m.group(2)}" of relation "{m.group(1)}" violates '
                                           "not-null constraint")
        m = re.match(r"CHECK constraint failed: (.+)", msg)
        if m:
            label = m.group(1)
            if label.startswith("varchar:"):
                return errors.StringDataRightTruncation(f"value too long for type character varying({label.split(':')[1]})")
            if label.startswith("range:"):
                kind = label.split(":")[1]
                return errors.NumericValueOutOfRange("numeric field overflow" if kind == "numeric" else f"{kind} out of range")
            return errors.CheckViolation(f'new row for relation violates check constraint "{label}"')
        if "FOREIGN KEY constraint failed" in msg:
            return errors.ForeignKeyViolation("insert or update on table violates foreign key constraint")
        m = re.match(r"no such table: (?:main\.)?(\w+)", msg)
        if m:
            return errors.UndefinedTable(f'relation "{m.group(1)}" does not exist')
        m = re.match(r"no such column: (.+)", msg) or re.match(r"table \w+ has no column named (.+)", msg)
        if m:
            return errors.UndefinedColumn(f'column "{m.group(1).split(".")[-1]}" does not exist')
        m = re.match(r"no such function: (\w+)", msg)
        if m:
            return errors.UndefinedFunction(f"function {m.group(1).lower()} does not exist")
        if "ambiguous column name" in msg:
            return errors.AmbiguousColumn(f'column reference "{msg.split(": ")[-1]}" is ambiguous')
        if "syntax error" in msg or "incomplete input" in msg:
            return errors.SyntaxError("syntax error " + msg.split(":")[0])
        if "datatype mismatch" in msg:
            return errors.DatatypeMismatch(msg)
        if "misuse of aggregate" in msg:
            return errors.GroupingError("aggregate functions are not allowed in WHERE")
        if "Cannot add a NOT NULL column" in msg:
            return errors.NotNullViolation("column of relation contains null values")
        if "user-defined function raised exception" in msg:
            return errors.DataError(msg, "22000")
        return errors.InternalError(msg, "XX000")

    def _dml(self, tree) -> tuple:
        for t in tree.find_all(exp.Table):
            if t.name and t.name not in self.schema and not any(t.name == c.alias for c in tree.find_all(exp.CTE)):
                if not t.args.get("db") and not isinstance(t.this, exp.Func):
                    raise errors.UndefinedTable(f'relation "{t.name}" does not exist')
        if tree.find(exp.Lateral) is not None:
            raise errors.NotSimulated("LATERAL is not simulated")
        sources = self._sources(tree)
        outputs = None
        target = tree.this if isinstance(tree, exp.With) else tree
        if isinstance(target, exp.Delete) and target.args.get("using"):
            # DELETE ... USING other WHERE cond: delete the rows for which a row of the other tables satisfies cond
            others = target.args["using"]
            where = target.args.get("where")
            inner = exp.select("1").from_(others[0])
            for extra in others[1:]:
                inner = inner.join(extra, join_type="cross")
            if where is not None:
                inner = inner.where(where.this)
            target.set("using", None)
            target.set("where", exp.Where(this=exp.Exists(this=inner)))
        if isinstance(target, (exp.Insert, exp.Update)):
            self._coerce_assignments(target)
        if isinstance(target, (exp.Select, exp.SetOperation, exp.Subquery)):
            select = target
            while isinstance(select, (exp.SetOperation, exp.Subquery)):
                select = select.this
            for one in tree.find_all(exp.Select):
                self._check_grouping(one)
            ctes = {}
            for cte in tree.find_all(exp.CTE):
                inner = cte.this
                while isinstance(inner, (exp.SetOperation, exp.Subquery)):
                    inner = inner.this
                if isinstance(inner, (exp.Insert, exp.Update, exp.Delete)):
                    raise errors.NotSimulated("a data-modifying statement in WITH is not simulated")
                if isinstance(inner, exp.Select):
                    typer = Typer(self.schema, {**sources, **ctes})
                    cols = {}
                    for s in inner.selects:
                        k, sc = typer.of(s)
                        cols[colname(s)] = Column(k, sc) if k else Column(TEXT)
                        if not k:
                            cols[colname(s)].kind = None
                    ctes[cte.alias] = cols
            for sub in tree.find_all(exp.Subquery):
                if sub.alias and isinstance(sub.this, exp.Select):
                    typer = Typer(self.schema, {**sources, **ctes})
                    ctes[sub.alias] = {colname(s): Column(*typer.of(s)) for s in sub.this.selects}
            for t in tree.find_all(exp.Table):
                if t.name in ctes and t.alias:
                    ctes[t.alias] = ctes[t.name]
            sources = {**sources, **ctes}
            outputs = self._outputs(select.selects, sources)
            branches = [b for b in target.find_all(exp.Select) if isinstance(b.parent, exp.SetOperation)
                        or (isinstance(b.parent, exp.Subquery) and isinstance(b.parent.parent, exp.SetOperation))] \
                if isinstance(target, exp.SetOperation) else []
            for branch in branches:                 # a set operation has the widest type of its branches
                _, kinds = self._outputs(branch.selects, sources)
                if len(kinds) != len(outputs[1]):
                    continue
                merged = []
                for (ka, sa), (kb, sb) in zip(outputs[1], kinds):
                    if NUM in (ka, kb) and {ka, kb} <= {NUM, INT, None}:
                        scales = [s for k, s in ((ka, sa), (kb, sb)) if k == NUM and s is not None and s >= 0]
                        merged.append((NUM, max(scales) if scales else None))
                    else:
                        merged.append((ka or kb, sa if ka else sb))
                outputs = (outputs[0], merged)
            for one in tree.find_all(exp.Select):
                order = one.args.get("order")
                aliases = {s.alias for s in one.selects if isinstance(s, exp.Alias)}
                names = {c for t in self._sources(one).values() if isinstance(t, str) for c in self.schema.get(t, {})}
                for item in (order.expressions if order is not None else []):
                    inner_expr = item.this
                    if isinstance(inner_expr, (exp.Column, exp.Literal)):
                        continue
                    for col in inner_expr.find_all(exp.Column):
                        if col.name in aliases and col.name not in names and not col.table:
                            raise errors.UndefinedColumn(f'column "{col.name}" does not exist')
        elif isinstance(target, (exp.Insert, exp.Update, exp.Delete)):
            table = target.this.this.name if isinstance(target.this, exp.Schema) else target.this.name
            self._need(table)
            if isinstance(target, exp.Insert) and isinstance(target.this, exp.Schema):
                for c in target.this.expressions:
                    if c.name not in self.schema[table]:
                        raise errors.UndefinedColumn(f'column "{c.name}" of relation "{table}" does not exist')
            self._next_serial(target, table)
            returning = target.args.get("returning")
            if returning is not None:
                outputs = self._outputs(returning.expressions, {table: table, **sources})
        sql = self._to_sqlite(tree, sources)
        cur = self._sqlite(sql)
        try:
            raw = cur.fetchall() if outputs is not None else []
        except sqlite3.Error as e:
            raise self._translate(e) from None
        if outputs is None:
            return None, [], cur.rowcount
        names, kinds = outputs
        rows = [tuple(convert(v, k, s) for v, (k, s) in zip(row, kinds)) for row in raw]
        if isinstance(target, exp.Select) and not isinstance(tree, (exp.Insert, exp.Update, exp.Delete)):
            return names, rows, len(rows)
        return names, rows, len(rows)

    def _check_grouping(self, select: exp.Select):
        """PostgreSQL refuses a column that is neither grouped nor inside an aggregate (unless the primary key of its
        table is grouped) and an aggregate in WHERE; SQLite would pick a value."""
        where = select.args.get("where")
        if where is not None and any(a.find_ancestor(exp.Select) is select for a in where.find_all(exp.AggFunc)):
            raise errors.GroupingError("aggregate functions are not allowed in WHERE")
        group = select.args.get("group")
        aggregated = any(a.find_ancestor(exp.Select) is select and not a.find_ancestor(exp.Window)
                         for s in select.selects for a in s.find_all(exp.AggFunc))
        if group is None and not aggregated:
            return
        keys = {g.name for g in (group.expressions if group is not None else []) if isinstance(g, exp.Column)}
        positions = {int(g.name) for g in (group.expressions if group is not None else [])
                     if isinstance(g, exp.Literal) and not g.is_string}
        texts = {g.sql() for g in (group.expressions if group is not None else [])}
        sources = self._sources(select)
        grouped_pk = any(self.meta.get(t, {}).get("pk") and set(self.meta[t]["pk"]) <= keys for t in sources.values()
                         if isinstance(t, str))
        aliases = {s.alias for s in select.selects if isinstance(s, exp.Alias)}
        for i, s in enumerate(select.selects, 1):
            if i in positions or s.unalias().sql() in texts or (isinstance(s, exp.Alias) and s.alias in keys):
                continue
            for col in s.find_all(exp.Column):
                if col.find_ancestor(exp.AggFunc, exp.Subquery, exp.Filter) is not None or col.name in keys or grouped_pk:
                    continue
                if any(col.find_ancestor(type(g)) is not None and col.find_ancestor(type(g)).sql() == g.sql()
                       for g in (group.expressions if group is not None else []) if not isinstance(g, (exp.Column, exp.Literal))):
                    continue
                table = next((t for t in sources.values() if isinstance(t, str) and col.name in self.schema.get(t, {})), None)
                if table is None:
                    continue
                raise errors.GroupingError(f'column "{table}.{col.name}" must appear in the GROUP BY clause or be used in '
                                           "an aggregate function")
        having = select.args.get("having")
        if having is not None:
            for col in having.find_all(exp.Column):
                if col.name in aliases and not any(col.name in self.schema.get(t, {}) for t in sources.values() if isinstance(t, str)):
                    raise errors.UndefinedColumn(f'column "{col.name}" does not exist')

    def _coerce_assignments(self, stmt):
        """A value written into a column is converted to the column's type as PostgreSQL does for an untyped string
        ('42' into an integer, '2024-02-30' into a date is an error); a number is not a boolean."""
        table = stmt.this.this.name if isinstance(stmt.this, exp.Schema) else stmt.this.name
        cols = self.schema.get(table)
        if cols is None:
            return
        pairs = []
        if isinstance(stmt, exp.Insert):
            values = stmt.args.get("expression")
            if not isinstance(values, exp.Values):
                return
            names = [c.name for c in stmt.this.expressions] if isinstance(stmt.this, exp.Schema) else list(cols)
            for row in values.expressions:
                cells = row.expressions if isinstance(row, exp.Tuple) else [row]
                pairs += [(n, cell) for n, cell in zip(names, cells)]
            conflict = stmt.args.get("conflict")
            if conflict is not None:
                keys = [k.name for k in conflict.args.get("conflict_keys") or []]
                action = conflict.args.get("action")
                if keys and all(k in names for k in keys) and "UPDATE" in str(action).upper():
                    seen = set()
                    for row in values.expressions:
                        cells = row.expressions if isinstance(row, exp.Tuple) else [row]
                        key = tuple(cells[names.index(k)].sql() for k in keys)
                        if all(isinstance(cells[names.index(k)], exp.Literal) for k in keys):
                            if key in seen:
                                raise errors.Error("ON CONFLICT DO UPDATE command cannot affect row a second time", "21000")
                            seen.add(key)
        else:
            pairs = [(s.this.name, s.expression) for s in stmt.expressions if isinstance(s, exp.EQ)]
        for name, cell in pairs:
            col = cols.get(name)
            if col is None or not isinstance(cell, (exp.Literal, exp.Boolean)):
                continue
            if isinstance(cell, exp.Literal) and not cell.is_string:
                if col.kind == BOOL:
                    raise errors.DatatypeMismatch(f'column "{name}" is of type boolean but expression is of type integer')
                continue
            if isinstance(cell, exp.Boolean):
                if col.kind in (INT, NUM, FLOAT):
                    raise errors.DatatypeMismatch(f'column "{name}" is of type {col.sqltype.lower()} but expression is of '
                                                  "type boolean")
                continue
            if col.kind in (INT, NUM, FLOAT, BOOL, DATE, TS, TSTZ) and col.sqltype:
                cell.replace(exp.Cast(this=cell.copy(), to=exp.DataType.build(col.sqltype, dialect="postgres")))

    def _next_serial(self, insert, table: str):
        """A SERIAL column takes the next value of its sequence for every row that does not give one; the sequence
        moves also when the insert fails afterwards, and explicit values do not move it."""
        serial = self.meta[table].get("serial")
        if not isinstance(insert, exp.Insert) or not serial or not isinstance(insert.this, exp.Schema):
            return
        values = insert.args.get("expression")
        if serial in [c.name for c in insert.this.expressions] or not isinstance(values, exp.Values):
            return
        insert.this.append("expressions", exp.to_identifier(serial))
        for row in values.expressions:
            self.sequences[table] = self.sequences.get(table, 0) + 1
            row.append("expressions", exp.Literal.number(self.sequences[table]))

    def _outputs(self, selects: list, sources: dict) -> tuple:
        typer = Typer(self.schema, sources)
        names, kinds = [], []
        for s in selects:
            if isinstance(s, exp.Star) or (isinstance(s, exp.Column) and isinstance(s.this, exp.Star)):
                wanted = [s.table] if isinstance(s, exp.Column) and s.table else list(sources)
                for alias in wanted:
                    source = sources.get(alias)
                    cols = self.schema.get(source, {}) if isinstance(source, str) else (source or {})
                    for name, col in cols.items():
                        names.append(name)
                        kinds.append((col.kind, col.scale))
                continue
            names.append(colname(s))
            kinds.append(typer.of(s))
        return names, kinds


def convert(v, kind, scale):
    """A SQLite value as the Python value a PostgreSQL driver returns for the column's type."""
    if v is None:
        return None
    if kind == BOOL:
        return bool(v)
    if kind == INT:
        return int(Decimal(repr(v)).quantize(Decimal(1), rounding=decimal.ROUND_HALF_UP)) if isinstance(v, float) else int(v)
    if kind == NUM:
        d = Decimal(str(v)) if not isinstance(v, float) else Decimal(repr(v))
        if scale is not None and scale < 0:
            # a quotient or an average: PostgreSQL keeps at least 16 significant digits, so the scale grows as the
            # value gets smaller; the float SQLite computed is turned back into the exact fraction first
            if isinstance(v, float):
                from fractions import Fraction
                frac = Fraction(v).limit_denominator(10 ** 7)
                if abs(float(frac) - v) <= 1e-12 * max(1.0, abs(v)):
                    with decimal.localcontext() as ctx:
                        ctx.prec = 60
                        d = Decimal(frac.numerator) / Decimal(frac.denominator)
            size = abs(d)
            digits = 16 if size >= 1 else 20 if size >= Decimal("0.0001") or size == 0 else 24
            if size >= 10000:
                digits = 12 if size < 10 ** 8 else 8
            scale = max(digits, -scale) if size != 0 or True else -scale
            return d.quantize(Decimal(1).scaleb(-scale), rounding=decimal.ROUND_HALF_UP)
        if scale is not None:
            return d.quantize(Decimal(1).scaleb(-scale), rounding=decimal.ROUND_HALF_UP)
        return d.quantize(Decimal(1)) if d == d.to_integral_value() and isinstance(v, int) else d
    if kind == FLOAT:
        return float(v)
    if kind == DATE:
        return datetime.date.fromisoformat(str(v)[:10])
    if kind in (TS, TSTZ):
        text = str(v).replace("T", " ")
        dt = datetime.datetime.fromisoformat(text) if len(text) > 10 else datetime.datetime.combine(
            datetime.date.fromisoformat(text), datetime.time())
        return dt.replace(tzinfo=datetime.timezone.utc) if kind == TSTZ else dt
    if kind == INTERVAL:
        return datetime.timedelta(seconds=float(v))
    return v
