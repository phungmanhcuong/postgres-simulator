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
import json
import re
import sqlite3
import uuid
from decimal import Decimal
from typing import Optional

import sqlglot
from sqlglot import exp

from . import (
    binary,
    errors,
    functions,
    lateral,
    modern,
    numerics,
    pgvector,
    settings,
    settings_data,
    sqljson,
    srf,
    versions,
)

INT, NUM, FLOAT, BOOL, TEXT, DATE, TS, TSTZ, INTERVAL = "int", "numeric", "float", "bool", "text", "date", "timestamp", \
    "timestamptz", "interval"
UUID, TIME, JSON, JSONB = "uuid", "time", "json", "jsonb"
BYTES = binary.BYTES
VECTOR, HALFVEC, SPARSEVEC, BIT = pgvector.VECTOR, pgvector.HALFVEC, pgvector.SPARSEVEC, pgvector.BIT
VECTOR_KINDS = (VECTOR, HALFVEC, SPARSEVEC)
JSON_FUNCTIONS = {"jsonb_set": JSONB, "jsonb_build_object": JSONB, "jsonb_build_array": JSONB, "jsonb_agg": JSONB,
                  "to_jsonb": JSONB, "json_build_object": JSON, "json_build_array": JSON, "json_agg": JSON, "to_json": JSON,
                  "row_to_json": JSON, "jsonb_typeof": "text", "json_typeof": "text", "jsonb_array_length": "int",
                  "json_array_length": "int", "pg_typeof": "text"}
CATEGORY = {INT: "number", NUM: "number", FLOAT: "number", TEXT: "string", BOOL: "boolean", DATE: "datetime", TS: "datetime",
            TSTZ: "datetime", INTERVAL: "interval", UUID: "uuid", TIME: "time", JSON: "json", JSONB: "json",
            VECTOR: "user", HALFVEC: "user", SPARSEVEC: "user", BIT: "bitstring", BYTES: "bytea"}
TYPENAME = {INT: "integer", NUM: "numeric", FLOAT: "double precision", TEXT: "text", BOOL: "boolean", DATE: "date",
            TS: "timestamp without time zone", TSTZ: "timestamp with time zone", INTERVAL: "interval", UUID: "uuid",
            TIME: "time without time zone", JSON: "json", JSONB: "jsonb", VECTOR: "vector", HALFVEC: "halfvec",
            SPARSEVEC: "sparsevec", BIT: "bit", BYTES: "bytea"}
KINDS = {"INT": INT, "INTEGER": INT, "BIGINT": INT, "SMALLINT": INT, "SERIAL": INT, "BIGSERIAL": INT, "SMALLSERIAL": INT,
         "TINYINT": INT, "DECIMAL": NUM, "NUMERIC": NUM, "FLOAT": FLOAT, "DOUBLE": FLOAT, "REAL": FLOAT, "BOOLEAN": BOOL,
         "TEXT": TEXT, "VARCHAR": TEXT, "CHAR": TEXT, "NCHAR": TEXT, "NVARCHAR": TEXT, "BPCHAR": TEXT, "DATE": DATE,
         "TIMESTAMP": TS, "DATETIME": TS, "TIMESTAMPTZ": TSTZ, "INTERVAL": INTERVAL, "UUID": UUID, "NAME": TEXT, "TIME": TIME, "JSON": JSON, "JSONB": JSONB,
         "VARBINARY": BYTES}
AFFINITY = {INT: "INTEGER", NUM: "NUMERIC", FLOAT: "REAL", BOOL: "INTEGER", TEXT: "TEXT", DATE: "TEXT", TS: "TEXT",
            TSTZ: "TEXT", UUID: "TEXT", TIME: "TEXT", JSON: "TEXT", JSONB: "TEXT", INTERVAL: "REAL", VECTOR: "TEXT",
            HALFVEC: "TEXT", SPARSEVEC: "TEXT", BIT: "TEXT", BYTES: "BLOB"}


class Column:
    def __init__(self, kind: str, scale: Optional[int] = None, length: Optional[int] = None, declared: str = "",
                 sqltype: str = ""):
        self.kind, self.scale, self.length, self.declared, self.sqltype = kind, scale, length, declared, sqltype
        self.notnull, self.default = False, None
        self.precision, self.wide = None, False        # numeric(p, s): p; whether it is kept as exact text
        self.dims, self.typenode = None, None          # pgvector: the dimensions of vector(n), the declared type


def vector_type(node) -> Optional[Column]:
    """vector(n), halfvec(n), sparsevec(n), bit(n), varbit(n): a Column, or None for other types."""
    if not isinstance(node, exp.DataType):
        return None
    label = (node.this.name if isinstance(node.this, exp.DataType.Type) else str(node.this)).upper()
    if label == "USERDEFINED" and node.args.get("kind") is not None:
        label = node.args["kind"].name.upper()
    if label not in ("VECTOR", "HALFVEC", "SPARSEVEC", "BIT", "VARBIT"):
        return None
    kind = BIT if label in ("BIT", "VARBIT") else label.lower()
    if len(node.expressions) > 1:
        raise errors.Error("invalid type modifier", "22023")
    args = [int(e.name) for e in node.expressions if re.fullmatch(r"-?\d+", e.name)]
    dims = args[0] if args else None
    if kind in VECTOR_KINDS and dims is not None:
        if dims < 1:
            raise errors.Error(f"dimensions for type {kind} must be at least 1", "22023")
        if dims > pgvector.MAX_DIM[kind]:
            raise errors.Error(f"dimensions for type {kind} cannot exceed {pgvector.MAX_DIM[kind]}", "22023")
    col = Column(kind, None, None, label, node.sql(dialect="postgres"))
    col.dims, col.typenode = dims, node.copy()
    col.varying = label == "VARBIT"
    return col


def datatype(node: exp.DataType) -> Column:
    found = vector_type(node)
    if found is not None:
        return found
    name = node.this.name if isinstance(node.this, exp.DataType.Type) else str(node.this)
    if node.this == exp.DataType.Type.ARRAY and node.expressions:              # int[], text[]: kept as JSON lists
        inner = datatype(node.expressions[0])
        return Column(f"array:{inner.kind}", inner.scale, None, "ARRAY", node.sql(dialect="postgres"))
    if name.upper() == "USERDEFINED" and node.args.get("kind") is not None:      # an enum type, checked by the engine
        label = node.args["kind"].name.lower()
        return Column(TEXT, None, None, "ENUM:" + label, label)
    kind = KINDS.get(name.upper())
    if kind is None:
        raise errors.NotSimulated(f"column type {node.sql(dialect='postgres')} is not simulated")
    args = [int(e.name) for e in node.expressions if e.name.isdigit()] if node.expressions else []
    scale = (args[1] if len(args) > 1 else 0) if kind == NUM and args else None
    length = args[0] if kind == TEXT and args and name.upper() in ("VARCHAR", "CHAR", "NCHAR", "NVARCHAR", "BPCHAR") else None
    plain = {"SERIAL": "INT", "BIGSERIAL": "BIGINT", "SMALLSERIAL": "SMALLINT"}.get(name.upper())
    col = Column(kind, scale, length, name.upper(), plain or node.sql(dialect="postgres"))
    if kind == NUM:
        col.precision, col.wide = args[0] if args else None, numerics.precise(node) or not args
    return col


def affinity(col: Column) -> str:
    """The type of the column in SQLite."""
    if col.wide:
        return 'TEXT COLLATE "pg_numeric"'
    return "REAL" if col.kind == NUM and col.scale is not None else AFFINITY.get(col.kind, "TEXT")


def bigint_of(s, typer) -> str:
    """'BIGINT' for a select item that is a count or a sum of integers (bigint in PostgreSQL), else ''."""
    inner = s.this if isinstance(s, exp.Alias) else s
    if isinstance(inner, exp.Count):
        return "BIGINT"
    if isinstance(inner, exp.Sum) and typer.of(inner)[0] == INT:
        return "BIGINT"
    if isinstance(inner, exp.Column):
        col = typer.column(inner)
        return col.declared if col is not None and col.declared in ("BIGINT", "BIGSERIAL") else ""
    return ""


def widest(known: list) -> tuple:
    """The common type of some typed expressions: numbers widen to numeric or double precision, dates to timestamp."""
    if not known:
        return None, None
    kinds = {k for k, _ in known}
    if kinds <= {INT, NUM, FLOAT}:
        if FLOAT in kinds:
            return FLOAT, None
        if NUM in kinds:
            scales = [s for k, s in known if k == NUM]
            if any(s is not None and s < 0 for s in scales):     # a quotient: its scale follows its size
                return NUM, -max(abs(s) for s in scales if s is not None)
            return NUM, (None if any(s is None for s in scales) else max(scales))
    if kinds <= {DATE, TS, TSTZ} and len(kinds) > 1:
        return (TSTZ if TSTZ in kinds else TS), None
    return known[0]


class Typer:
    """The PostgreSQL type (and the scale of a numeric) of an expression, for the common cases."""

    def __init__(self, schema: dict, sources: dict, prefer: Optional[list] = None):
        self.schema, self.sources = schema, sources       # sources: alias -> table name, or alias -> {column: Column}
        self.prefer = list(prefer or [])                  # the tables of the SELECT being looked at come first

    def vector_kind(self, e) -> Optional[tuple]:
        """The pgvector type of an operator, a function or an aggregate over pgvector values (None: not one)."""
        if isinstance(e, exp.Distance) or (isinstance(e, exp.Operator) and
                                           str(e.args.get("operator")).split(".")[-1] in pgvector.DISTANCE_OPS):
            return FLOAT, None
        if isinstance(e, (exp.Add, exp.Sub, exp.Mul, exp.DPipe)):
            kinds = [("unknown" if isinstance(x, exp.Literal) and x.is_string else self.of(x)[0])
                     for x in (e.this, e.expression)]
            if isinstance(e, exp.DPipe) and TEXT in kinds:
                return None
            if any(k in VECTOR_KINDS for k in kinds):
                found, _ = pgvector.resolve(kinds, (VECTOR, HALFVEC))
                return (found or next(k for k in kinds if k in VECTOR_KINDS)), None
            return None
        if isinstance(e, exp.BitString):
            return BIT, None
        if isinstance(e, (exp.BitwiseNot, exp.BitwiseAnd, exp.BitwiseOr, exp.BitwiseXor)):
            kinds = [self.of(e.this)[0]] + ([self.of(e.expression)[0]] if e.args.get("expression") is not None else [])
            return (BIT, None) if BIT in kinds else None
        if isinstance(e, (exp.Coalesce, exp.Case)):
            parts = [e.this] + list(e.expressions) if isinstance(e, exp.Coalesce) else \
                [i.args.get("true") for i in e.args.get("ifs") or []] + [e.args.get("default")]
            kinds = [("unknown" if isinstance(x, exp.Literal) and x.is_string else self.of(x)[0]) for x in parts
                     if x is not None]
            if any(k in VECTOR_KINDS for k in kinds):
                found, _ = pgvector.resolve(kinds, pgvector.KINDS)
                return (found or next(k for k in kinds if k in VECTOR_KINDS)), None
            return None
        if isinstance(e, exp.Anonymous) and e.name.lower() == "array_fill" and e.expressions:
            return f"array:{self.of(e.expressions[0])[0]}", None
        if isinstance(e, (exp.Avg, exp.Sum)):
            inner = e.this.expressions[0] if isinstance(e.this, exp.Distinct) and e.this.expressions else e.this
            k = self.of(inner)[0]
            return (k, None) if k in VECTOR_KINDS else None
        if isinstance(e, exp.Anonymous) and e.name.lower() in pgvector.FUNCTIONS:
            result = pgvector.FUNCTIONS[e.name.lower()][1]
            if result == "same":
                k = self.of(e.expressions[0])[0] if e.expressions else None
                if k not in VECTOR_KINDS:
                    k, _ = pgvector.resolve([k if k in VECTOR_KINDS else "unknown"], pgvector.FUNCTIONS[e.name.lower()][0])
                return (k or VECTOR), None
            return {"float": FLOAT, "int": INT}.get(result, result), None
        return None

    def column(self, node: exp.Column) -> Optional[Column]:
        table, name = node.table, node.name
        near = [self.sources[a] for a in self.prefer if a in self.sources]
        candidates = [self.sources[table]] if table and table in self.sources else near + list(self.sources.values())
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
        if "pgarray" in e.meta:
            return self.of(e.meta["pgarray"])
        found = self.vector_kind(e) or binary.kind_of(e, self.of)
        if found is not None:
            return found
        if isinstance(e, exp.JSONExtract):
            k = self.of(e.this)[0]
            return (k if k in (JSON, JSONB) else JSONB), None
        if isinstance(e, (exp.JSONExtractScalar, exp.JSONBExtractScalar)):
            return TEXT, None
        if isinstance(e, (exp.JSONBExtract, exp.JSONBObjectAgg)):
            return JSONB, None
        if isinstance(e, exp.JSONArrayAgg):
            return JSON, None
        if isinstance(e, (exp.ArrayContainsAll, exp.JSONBContainsTopKey, exp.ArrayContainedBy, exp.ArrayOverlaps)):
            return BOOL, None
        if isinstance(e, exp.Bracket):
            k, s = self.of(e.this)
            if isinstance(k, str) and k.startswith("array:") and not isinstance((e.expressions or [None])[0], exp.Slice):
                return (None if k[6:] == "None" else k[6:]), s
        if isinstance(e, (exp.ArrayAppend, exp.ArrayRemove, exp.ArrayConcat, exp.ArrayPrepend)):
            return self.of(e.this)
        if isinstance(e, exp.Anonymous) and e.name.lower() == "array_positions":
            return f"array:{INT}", None
        if isinstance(e, exp.ArrayPosition):
            return INT, None
        if isinstance(e, exp.ArrayToString):
            return TEXT, None
        if isinstance(e, exp.DPipe) and JSONB in (self.of(e.this)[0], self.of(e.expression)[0]):
            return JSONB, None
        if isinstance(e, exp.Sub) and self.of(e.this)[0] == JSONB:
            return JSONB, None
        if isinstance(e, exp.Anonymous) and e.name.lower() in JSON_FUNCTIONS:
            return JSON_FUNCTIONS[e.name.lower()], None
        if isinstance(e, exp.Trunc):
            k, _ = self.of(e.this)
            places = e.args.get("decimals")
            return (FLOAT, None) if k == FLOAT else (NUM, int(places.name) if isinstance(places, exp.Literal) else 0)
        if isinstance(e, exp.Distinct) and len(e.expressions) == 1:
            return self.of(e.expressions[0])
        if isinstance(e, (exp.Alias, exp.Paren, exp.Neg, exp.Filter, exp.Window, exp.Distinct, exp.Order, exp.Ordered)):
            return self.of(e.this)
        if isinstance(e, exp.Column):
            col = self.column(e)
            return (col.kind, col.scale) if col else (None, None)
        if isinstance(e, exp.Literal):
            if e.is_string:
                return TEXT, None
            text = e.name
            if "e" in text.lower():
                return NUM, max(0, -Decimal(text).as_tuple().exponent)
            if "." in text:
                return NUM, len(text.split(".")[1])
            return (NUM, 0) if int(text) >= 2 ** 63 else (INT, None)
        if isinstance(e, exp.Boolean):
            return BOOL, None
        if isinstance(e, exp.Null):
            return None, None
        if isinstance(e, (exp.Cast, exp.TryCast)):
            col = datatype(e.to)
            if col.kind == NUM and col.scale is None and not e.to.expressions:
                inner = e.this
                if isinstance(inner, exp.Literal) and inner.is_string and "." in inner.name:
                    return NUM, len(re.split(r"[eE]", inner.name.strip().split(".")[1])[0].replace("_", ""))
                k, s = self.of(inner)
                return NUM, (s if k == NUM else 0 if k == INT else None)
            return col.kind, col.scale
        if isinstance(e, (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.IntDiv)):
            (ka, sa), (kb, sb) = self.of(e.this), self.of(e.expression)
            if isinstance(e.expression, exp.Interval) or kb == INTERVAL:
                return (TS if ka in (DATE, TS, None) else ka), None     # TIME stays TIME
            if ka == DATE and kb == DATE and isinstance(e, exp.Sub):
                return INT, None
            if ka == DATE and kb == INT:
                return DATE, None
            if ka in (TS, TSTZ) and kb in (TS, TSTZ, DATE):
                return INTERVAL, None
            if ka == TIME and kb == TIME and isinstance(e, exp.Sub):
                return INTERVAL, None
            if FLOAT in (ka, kb):
                return FLOAT, None
            if NUM in (ka, kb):
                if not isinstance(e, exp.Div) and ((ka == NUM and sa is None) or (kb == NUM and sb is None)):
                    return NUM, None
                sa, sb = sa or 0, sb or 0
                if isinstance(e, exp.Div):
                    return NUM, -max(1, abs(sa), abs(sb))   # negative: the scale depends on the size of the quotient
                if (sa < 0 or sb < 0) and not isinstance(e, exp.Mul):
                    return NUM, -max(abs(sa), abs(sb))
                return NUM, (sa + sb if isinstance(e, exp.Mul) else max(sa, sb))
            if ka == INT and kb == INT:
                return INT, None
            return ka or kb, None
        if isinstance(e, exp.Pow):
            return (NUM, 16) if NUM in (self.of(e.this)[0], self.of(e.expression)[0]) else (FLOAT, None)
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
            return widest([o for o in options if o[0]])
        if isinstance(e, exp.Coalesce):
            options = [self.of(x) for x in [e.this] + list(e.expressions)]
            return widest([o for o in options if o[0]])
        if isinstance(e, exp.Case):
            results = [self.of(i.args.get("true")) for i in e.args.get("ifs") or []] + [self.of(e.args.get("default"))]
            return widest([o for o in results if o[0]])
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
        if type(e).__name__ in ("JustifyDays", "JustifyHours", "JustifyInterval"):
            return INTERVAL, None
        if isinstance(e, exp.Anonymous):
            name = e.name.lower()
            if name in ("age", "justify_days", "justify_hours", "justify_interval"):
                return INTERVAL, None
            if name == "ascii":
                return INT, None
            if name in ("trunc",):
                k, _ = self.of(e.expressions[0]) if e.expressions else (None, None)
                return (FLOAT, None) if k == FLOAT else (NUM, int(e.expressions[1].name) if len(e.expressions) > 1 else 0)
            if name in ("reverse", "replace", "lpad", "rpad", "btrim", "ltrim", "rtrim", "md5", "to_char", "format",
                        "pg_to_char_raw", "substr",
                        "concat_ws", "string_agg", "translate"):
                return TEXT, None
            if name in ("strpos", "char_length", "octet_length", "ascii", "bit_length", "nextval", "currval", "setval", "lastval",
                        "array_length", "cardinality"):
                return INT, None
            if name == "pg_get_serial_sequence":
                return TEXT, None
            if name == "gen_random_uuid":
                return UUID, None
            if name in ("bool_and", "bool_or", "every", "starts_with"):
                return BOOL, None
            if name in ("now", "current_timestamp"):
                return TSTZ, None
        if isinstance(e, (exp.CurrentDate,)):
            return DATE, None
        if isinstance(e, exp.Uuid):
            return UUID, None
        if isinstance(e, exp.CurrentSchema) or type(e).__name__ in ("CurrentDatabase", "CurrentCatalog"):
            return TEXT, None
        if isinstance(e, (exp.ArraySize, exp.Grouping)):
            return INT, None
        if isinstance(e, exp.AtTimeZone):
            return (TS if self.of(e.this)[0] == TSTZ else TSTZ), None
        if isinstance(e, exp.ArrayAgg):
            k, s = self.of(e.this)
            return f"array:{k}", s
        if isinstance(e, exp.Array):
            kinds = [self.of(i) for i in e.expressions]
            known = [k for k in kinds if k[0]]
            best = next((k for k in known if k[0] == NUM), known[0] if known else (None, None))
            return f"array:{best[0]}", best[1]
        if isinstance(e, exp.Subquery) and isinstance(e.this, exp.Select) and e.this.selects:
            return self.of(e.this.selects[0])
        return None, None


def colname(e) -> str:
    """The name PostgreSQL gives a result column."""
    if isinstance(e, exp.Alias):
        return e.alias
    if "pgname" in e.meta:
        return e.meta["pgname"]
    if isinstance(e, exp.Bracket):                 # tags[1] is named after the array
        return colname(e.this)
    if isinstance(e, exp.ArraySize) and e.args.get("expression") is None:
        return "cardinality"
    if isinstance(e, exp.Column):
        return e.name
    if isinstance(e, (exp.Cast, exp.TryCast)):
        base = e.this
        while isinstance(base, (exp.Cast, exp.TryCast, exp.Paren)):      # a cast of a cast: the outer type names it
            base = base.this
        inner = colname(base)
        if inner != "?column?" and isinstance(base, (exp.Column, exp.Func)) and not \
                (isinstance(base, exp.Anonymous) and base.name.startswith("pg_")):
            return inner
        if inner != "?column?" and isinstance(e.this, (exp.Column, exp.Cast, exp.Func)) and \
                not isinstance(e.this, (exp.Cast, exp.TryCast)):
            return inner
        if str(e.to.this.name).upper() == "USERDEFINED" and e.to.args.get("kind") is not None:
            return e.to.args["kind"].name.lower()
        if str(e.to.this.name).upper() == "ARRAY" and e.to.expressions:
            inner_type = str(e.to.expressions[0].this.name).upper()
            return {"INT": "int4", "BIGINT": "int8", "FLOAT": "float4", "DOUBLE": "float8", "DECIMAL": "numeric",
                    "TEXT": "text", "SMALLINT": "int2", "BOOLEAN": "bool"}.get(inner_type, "?column?")
        return {"INT": "int4", "INTEGER": "int4", "BIGINT": "int8", "DECIMAL": "numeric", "DOUBLE": "float8",
                "FLOAT": "float4", "BOOLEAN": "bool", "VARCHAR": "varchar", "TEXT": "text", "DATE": "date",
                "TIMESTAMP": "timestamp", "TIMESTAMPTZ": "timestamptz", "JSON": "json", "JSONB": "jsonb", "UUID": "uuid",
                "TIME": "time", "SMALLINT": "int2", "INTERVAL": "interval", "VECTOR": "vector",
                "BIT": "bit", "VARBINARY": "bytea"}.get(str(e.to.this.name).upper(), "?column?")
    if isinstance(e, exp.Paren):
        return colname(e.this)
    if isinstance(e, (exp.Filter, exp.Window)):
        return colname(e.this)
    if isinstance(e, exp.Anonymous):
        return "to_char" if e.name.lower() == "pg_to_char_raw" else e.name.lower()
    if isinstance(e, exp.Case) and isinstance(e.args.get("default"), exp.Column):
        return e.args["default"].name
    if isinstance(e, exp.Subquery) and isinstance(e.this, exp.Select) and len(e.this.selects) == 1:
        return colname(e.this.selects[0])
    names = {exp.Uuid: "gen_random_uuid", exp.ArrayAgg: "array_agg", exp.Array: "array", exp.ArraySize: "array_length", exp.ArrayAppend: "array_append",
             exp.ArrayRemove: "array_remove", exp.ArrayPosition: "array_position", exp.ArrayToString: "array_to_string",
             exp.ArrayConcat: "array_cat", exp.ArrayPrepend: "array_prepend",
             exp.Trunc: "trunc", exp.AtTimeZone: "timezone", exp.Grouping: "grouping", exp.JSONArrayAgg: "json_agg", exp.CurrentSchema: "current_schema", exp.CurrentVersion: "version",
             exp.JSONBObjectAgg: "jsonb_object_agg", exp.Count: "count", exp.Sum: "sum", exp.Avg: "avg", exp.Min: "min", exp.Max: "max", exp.Coalesce: "coalesce",
             exp.Upper: "upper", exp.Lower: "lower", exp.Length: "length", exp.Round: "round", exp.Abs: "abs",
             exp.Greatest: "greatest", exp.Least: "least", exp.GroupConcat: "string_agg", exp.TimeToStr: "to_char",
             exp.ToChar: "to_char", exp.Extract: "extract", exp.TimestampTrunc: "date_trunc", exp.DateTrunc: "date_trunc",
             exp.Substring: "substring", exp.Concat: "concat", exp.Case: "case", exp.Nullif: "nullif", exp.Exists: "exists",
             exp.RowNumber: "row_number", exp.Trim: "btrim", exp.Ceil: "ceil", exp.Floor: "floor", exp.Replace: "replace",
             exp.StrPosition: "position", exp.Left: "left", exp.Right: "right", exp.Initcap: "initcap", exp.Pow: "?column?",
             exp.LogicalAnd: "bool_and", exp.LogicalOr: "bool_or", exp.CurrentDate: "current_date", exp.Boolean: "bool",
             exp.SplitPart: "split_part", exp.Repeat: "repeat", exp.Pad: "lpad", exp.AnyValue: "any_value",
             exp.Encode: "encode", exp.Decode: "decode", exp.MD5: "md5",
             exp.BitLength: "bit_length"}
    if isinstance(e, exp.SHA2Digest):
        return "sha" + e.args["length"].name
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
    if isinstance(value, dict) or type(value).__name__ in ("Json", "Jsonb"):       # psycopg's Json wrappers, or a dict
        inner = getattr(value, "obj", getattr(value, "adapted", value))
        return "'" + json.dumps(inner).replace("'", "''") + "'"
    if isinstance(value, uuid.UUID):
        return "'" + str(value) + "'"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "'\\x" + bytes(value).hex() + "'::bytea"
    return "'" + str(value).replace("'", "''") + "'"


def bind(sql: str, params) -> str:
    if params is None:
        return sql
    if isinstance(params, dict):
        return re.sub(r"%\((\w+)\)s|%%", lambda m: "%" if m.group() == "%%" else literal(params[m.group(1)]), sql)
    values = list(params)
    if "%s" not in sql and re.search(r"\$\d+", sql):          # asyncpg's style: $1, $2, ...
        numbers = {int(n) for n in re.findall(r"\$(\d+)", sql)}
        if max(numbers) > len(values):
            raise errors.ProgrammingError(f"the query uses ${max(numbers)} but {len(values)} parameters were passed")
        return re.sub(r"\$(\d+)", lambda m: literal(values[int(m.group(1)) - 1]), sql)
    odd = re.search(r"%[^sbt]", sql.replace("%%", ""))
    if odd:                                     # psycopg refuses the query before sending it
        e = errors.ProgrammingError(f"only '%s', '%b', '%t' are allowed as placeholders, got '{odd.group()}'")
        e.client = True
        raise e
    count = len(re.findall(r"(?<!%)%s", sql.replace("%%", "")))
    if count != len(values):
        raise errors.ProgrammingError(f"the query has {count} placeholders but {len(values)} parameters were passed")
    it = iter(values)
    return re.sub(r"%s|%%", lambda m: "%" if m.group() == "%%" else literal(next(it)), sql)


class Database:
    """One in-memory database with PostgreSQL's transaction rules."""

    def __init__(self, version: str = "17"):
        self.version = int(version)       # the PostgreSQL major version whose behaviour is simulated (15, 16, 17)
        self.db = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA case_sensitive_like = ON")
        self.pending: Optional[errors.Error] = None
        functions.install(self.db, self._fail, self.version)
        pgvector.install(self.db, self._fail)
        # CREATE EXTENSION vector; SET values; SET LOCAL values (until the transaction ends): all transactional
        self.pgv = {"installed": False, "gucs": {}, "local": {}}
        self.pgv_loaded = False                            # pgvector's library is loaded in this session
        self.placeholders: set = set()                     # custom settings this session has seen
        self.schema: dict = {}          # table -> {column: Column}
        self.meta: dict = {}            # table -> {"pk": [...], "unique": {...}, "fks": [...]}
        self.saved = None
        self.sequences: dict = {}       # table or sequence name -> last value (never rolled back)
        self.seqdefs: dict = {}         # CREATE SEQUENCE name -> increment
        self.called: set = set()        # sequences that nextval was called on in this session
        self.lastval = None
        self.views: dict = {}           # name -> the SELECT of the view
        self._nnd_index = False         # the CREATE UNIQUE INDEX being run says NULLS NOT DISTINCT
        self._series_zones: list = []   # the time zones of generate_series(start, stop, step, zone) in the statement
        self.enums: dict = {}           # enum type -> its labels in order
        self.enum_tx = {"created": set(), "added": set()}       # in the open transaction
        self.view_columns: dict = {}    # name -> (column names, types)
        self.savepoints: list = []      # (name, internal name, snapshot)
        self.restarted: dict = {}       # sequences restarted by TRUNCATE in this transaction -> their value before
        self._sp = 0
        self._overriding = False
        self._raw = None
        self.state = "idle"             # idle | open | failed
        self.settings = settings.Settings(self.version)
        self.settings.in_transaction = lambda: self.state == "open"
        self.autocommit = False
        self._session_functions()

    def _session_functions(self):
        def guard(f):
            def wrapped(*args):
                try:
                    return f(*args)
                except errors.Error as e:
                    self._fail(e)
            return wrapped

        def currval(name):
            key = self._seq(name)
            if key not in self.called:
                raise errors.Error(f'currval of sequence "{name}" is not yet defined in this session', "55000")
            return self.__dict__.setdefault("current", {}).get(key, self.sequences[key])

        def setval(name, value, called=1):
            key = self._seq(name)
            self.sequences[key] = value if called else value - self.seqdefs.get(key, 1)
            if called and key in self.called:       # setval(.., true) moves currval; setval(.., false) does not
                self.__dict__.setdefault("current", {})[key] = value
            return value

        def lastval():
            if self.lastval is None:
                raise errors.Error("lastval is not yet defined in this session", "55000")
            return self.lastval

        def serial_sequence(table, column):
            if table not in self.schema:
                raise errors.UndefinedTable(f'relation "{table}" does not exist')
            return f"public.{table}_{column}_seq" if self.meta[table].get("serial") == column else None

        def current_setting(name, missing_ok=False):
            if name is not None and "." in name:
                key = name.lower()
                for store in (self.pgv["local"], self.pgv["gucs"]):
                    if key in store:
                        return str(store[key])
                if key in self.placeholders:              # set once, then ended with its transaction: empty
                    return ""
            return self.settings.current(name, bool(missing_ok))

        def set_config(name, value, is_local):
            return self.settings.set(name, None if value is None else "'" + str(value).replace("'", "''") + "'",
                                     bool(is_local), self.state == "open")

        f = self.db.create_function
        f("current_setting", 1, guard(current_setting))
        f("current_setting", 2, guard(current_setting))
        f("set_config", 3, guard(set_config))
        f("sqlite_version", 0, lambda: settings_data.VERSION_STRINGS[self.version])   # sqlglot writes version() so
        f("nextval", 1, guard(lambda name: self._nextval(self._seq(name))))
        f("currval", 1, guard(currval))
        f("setval", 2, guard(setval))
        f("setval", 3, guard(setval))
        f("lastval", 0, guard(lastval))
        f("pg_get_serial_sequence", 2, guard(serial_sequence))
        f("gen_random_uuid", 0, lambda: str(uuid.uuid4()))
        f("pg_enum", 2, guard(self._enum_value))
        f("current_schema", 0, lambda: "public")
        f("current_database", 0, lambda: "postgres")
        f("to_regclass", 1, lambda n: n if str(n).split(".")[-1] in self.schema or str(n).split(".")[-1] in self.views else None)

    def _seq(self, name) -> str:
        name = str(name).split(".")[-1].strip('"')
        if name in self.seqdefs:
            return name
        for table, m in self.meta.items():
            if m.get("serial") and f"{table}_{m['serial']}_seq" == name:
                return table
        raise errors.UndefinedTable(f'relation "{name}" does not exist')

    def _nextval(self, key: str) -> int:
        self.sequences[key] = self.sequences.get(key, 0) + self.seqdefs.get(key, 1)
        self.called.add(key)
        self.lastval, self.lastkey = self.sequences[key], key
        self.__dict__.setdefault("current", {})[key] = self.sequences[key]
        return self.sequences[key]

    def _snapshot(self):
        held = (dict(self.settings.values), dict(self.settings.custom),
                None if self.settings.local is None else (dict(self.settings.local[0]), dict(self.settings.local[1])))
        return copy.deepcopy((self.schema, self.meta, self.views, self.seqdefs, self.view_columns, self.enums, self.pgv,
                              held))

    def _restore(self, snapshot):
        (self.schema, self.meta, self.views, self.seqdefs, self.view_columns, self.enums, self.pgv, held) = \
            copy.deepcopy(snapshot)
        self.settings.values, self.settings.custom, self.settings.local = held   # ROLLBACK TO SAVEPOINT undoes SET

    def _fail(self, exc: errors.Error):
        self.pending = exc
        raise functions.Raised(str(exc))

    # -- transactions
    def begin(self, explicit: bool = False):
        if self.state == "idle" and (explicit or not self.autocommit):
            self.db.execute("BEGIN")
            self.saved = self._snapshot()
            self.state = "open"
            self.enum_tx = {"created": set(), "added": set()}

    def commit(self):
        if self.state == "failed":
            return self.rollback()
        if self.state == "open":
            self.db.execute("COMMIT")
        self.state, self.savepoints, self.restarted = "idle", [], {}
        self.pgv["local"] = {}
        self.settings.end(committed=True)

    def rollback(self):
        if self.state in ("open", "failed"):
            self.db.execute("ROLLBACK")
            self._restore(self.saved)
            self.sequences.update(self.restarted)
        self.state, self.savepoints, self.restarted = "idle", [], {}
        self.pgv["local"] = {}
        self.settings.end(committed=False)

    def _savepoint(self, verb: str, name: str) -> tuple:
        aborted = errors.InFailedSqlTransaction("current transaction is aborted, commands ignored until end of "
                                                "transaction block")
        if self.state == "idle" and self.autocommit:
            words = {"SAVEPOINT": "SAVEPOINT", "RELEASE": "RELEASE SAVEPOINT", "ROLLBACK": "ROLLBACK TO SAVEPOINT"}[verb]
            raise errors.Error(f"{words} can only be used in transaction blocks", "25P01")
        if self.state == "failed" and verb != "ROLLBACK":
            raise aborted
        self.begin()
        found = [i for i, s in enumerate(self.savepoints) if s[0] == name]
        if verb == "SAVEPOINT":
            self._sp += 1
            self.db.execute(f'SAVEPOINT "sp{self._sp}"')
            self.savepoints.append((name, f"sp{self._sp}", self._snapshot()))
            return None, [], -1
        if not found:
            raise errors.Error(f'savepoint "{name}" does not exist', "3B001")
        index = found[-1]
        if verb == "RELEASE":
            self.db.execute(f'RELEASE "{self.savepoints[index][1]}"')
            del self.savepoints[index:]
        else:
            self.db.execute(f'ROLLBACK TO "{self.savepoints[index][1]}"')
            self._restore(self.savepoints[index][2])
            del self.savepoints[index + 1:]
            self.state = "open"
        return None, [], -1

    # -- statements
    def execute(self, sql: str, params=None) -> tuple:
        """(columns or None, rows, rowcount)"""
        try:
            text = bind(sql, params)
            head = text.strip().rstrip(";").strip()
            m = re.fullmatch(r'(?is)(SAVEPOINT|RELEASE(?:\s+SAVEPOINT)?|ROLLBACK(?:\s+(?:WORK|TRANSACTION))?\s+TO(?:\s+SAVEPOINT)?)'
                             r'\s+"?(\w+)"?', head)
            if m:
                return self._savepoint(m.group(1).split()[0].upper(), m.group(2).lower())
            if re.fullmatch(r"(?is)(START\s+TRANSACTION|BEGIN(\s+(WORK|TRANSACTION))?)(\s+ISOLATION\s+LEVEL(\s+\w+){1,2}|\s+READ\s+\w+)*",
                            head):
                self.begin(explicit=True)
                return None, [], -1
            if re.fullmatch(r"(?is)(END|COMMIT)(\s+(WORK|TRANSACTION))?", head):
                self.commit()
                return None, [], -1
            if re.fullmatch(r"(?is)(ABORT|ROLLBACK)(\s+(WORK|TRANSACTION))?", head):
                self.rollback()
                return None, [], -1
            merged = re.match(r"(?is)\s*WITH\s+(\w+)\s*(\([^)]*\))?\s+AS\s*\(\s*MERGE\b", head)
            if merged and self.state != "failed":
                return self._merge_in_with(head, merged)
            handled = self._vector_statement(head)
            if handled is not None:
                return handled
            if self.pgv["installed"] and not self.pgv_loaded and pgvector.USES.search(text):
                self._vector_load()
            if self.pgv["installed"] and re.search(r"(?i)\b(vector|halfvec|sparsevec)\s*\(\s*\d+\s*,", text):
                if self.state == "failed":
                    raise errors.InFailedSqlTransaction("current transaction is aborted, commands ignored until end "
                                                        "of transaction block")
                self.begin()
                raise errors.Error("invalid type modifier", "22023")
            many = re.fullmatch(r"(?is)DROP\s+INDEX\s+(IF\s+EXISTS\s+)?(\w+(?:\s*,\s*\w+)+)\s*(CASCADE|RESTRICT)?", head)
            if many:                                    # DROP INDEX a, b: one index after the other
                for name in re.split(r"\s*,\s*", many.group(2)):
                    self.execute(f"DROP INDEX {many.group(1) or ''}{name}")
                return None, [], -1
            if not self.pgv["installed"] and re.search(r"(?i)::\s*(vector|halfvec|sparsevec)\b|\b(vector|halfvec|"
                                                       r"sparsevec)\s*\(\s*\d", text):
                if self.state == "failed":
                    raise errors.InFailedSqlTransaction("current transaction is aborted, commands ignored until end "
                                                        "of transaction block")
                self.begin()
                name = re.search(r"(?i)\b(vector|halfvec|sparsevec)\b", text).group(1).lower()
                raise errors.Error(f'type "{name}" does not exist', "42704")
            handled = self._setting_statement(head)
            if handled is not None:
                return handled
            shown = re.fullmatch(r"(?is)SHOW\s+(\w+)", head)
            if shown:
                if self.state == "failed":
                    raise errors.InFailedSqlTransaction("current transaction is aborted, commands ignored until end of "
                                                        "transaction block")
                self.begin()
                return [shown.group(1).lower()], [(versions.show(shown.group(1), self.version),)], 1
            if re.match(r"(?is)\s*EXPLAIN\b", head):
                if self.state == "failed":
                    raise errors.InFailedSqlTransaction("current transaction is aborted, commands ignored until end of "
                                                        "transaction block")
                self.begin()
                versions.explain(head, self.version)
            missing = None
            if self.state == "failed":            # the parser runs first: its errors come before 25P02
                versions.gate(text, self.version, sqljson.gate(text, self.version))
            if self.state != "failed":
                self.begin()                      # a refused statement still opens (and then fails) the transaction
                missing = versions.gate(text, self.version, sqljson.gate(text, self.version))
                text = versions.literals(text, self.version)
                text = sqljson.prepare(text, self.version)
                text = modern.prepare(text, self.version)
                text, self._series_zones = self._series_zone_args(text)
            text = pgvector.operators_as_calls(text)     # also in a failed transaction: the parser runs first
            self._nnd_index = False
            if self.state != "failed":
                m = re.fullmatch(r"(?is)ALTER\s+TYPE\s+(\w+)\s+ADD\s+VALUE\s+(IF\s+NOT\s+EXISTS\s+)?'((?:[^']|'')*)'"
                                 r"(?:\s+(BEFORE|AFTER)\s+'((?:[^']|'')*)')?", head)
                if m:
                    self.begin()
                    return self._alter_type(m.group(1).lower(), m.group(3).replace("''", "'"), bool(m.group(2)),
                                            m.group(4) or "", (m.group(5) or "").replace("''", "'"))
                m = re.fullmatch(r"(?is)ALTER\s+TABLE\s+(\w+)\s+ALTER\s+COLUMN\s+(\w+)\s+SET\s+EXPRESSION\s+AS\s+\((.*)\)", head)
                if m:
                    self.begin()
                    return self._set_expression(m.group(1).lower(), m.group(2).lower(), m.group(3))
                m = re.fullmatch(r"(?is)ALTER\s+TABLE\s+(\w+)\s+ADD\s+(?:CONSTRAINT\s+(\w+)\s+)?UNIQUE\s+USING\s+INDEX\s+(\w+)", head)
                if m:
                    self.begin()
                    return self._unique_using_index(m.group(1).lower(), m.group(3).lower(), (m.group(2) or "").lower())
                m = re.fullmatch(r"(?is)ALTER\s+TABLE\s+(\w+)\s+ADD\s+(?:CONSTRAINT\s+(\w+)\s+)?PRIMARY\s+KEY\s+USING\s+INDEX\s+(\w+)", head)
                if m:
                    self.begin()
                    return self._pk_using_index(m.group(1).lower(), m.group(3).lower(), (m.group(2) or "").lower())
                m = re.search(r"(?is)^\s*CREATE\s+UNIQUE\s+INDEX\b.*?(\s+NULLS\s+NOT\s+DISTINCT)\s*(WHERE\b.*)?;?\s*$", text)
                if m:
                    self._nnd_index = True
                    text = text[:m.start(1)] + text[m.end(1):]
            found = re.search(r"(?i)\bOVERRIDING\s+(SYSTEM|USER)\s+VALUE\b", text)
            self._overriding = found.group(1).upper() if found else False
            text = re.sub(r"(?i)\bto_char\s*\(", "pg_to_char_raw(", text)     # the format stays PostgreSQL's own
            if self._overriding:
                text = re.sub(r"(?i)\bOVERRIDING\s+(SYSTEM|USER)\s+VALUE\b", "", text)
            try:
                trees = [t for t in sqlglot.parse(text, read="postgres") if t is not None]
                trees = [srf.rewrite(t) for t in trees]         # JSON set-returning functions as json_each
            except sqlglot.errors.SqlglotError as e:
                if "number of provided arguments" in str(e):
                    raise errors.UndefinedFunction("function with these argument types does not exist") from None
                raise errors.SyntaxError(self._syntax(text, e)) from None
            for sub in [s for t_ in trees for s in t_.find_all(exp.Subquery, exp.Values)]:
                in_using = isinstance(sub.parent, exp.Delete) and sub.arg_key == "using"
                if (isinstance(sub.parent, (exp.From, exp.Join)) or in_using) and not sub.alias and self.version < 16:
                    raise errors.SyntaxError(("VALUES" if isinstance(sub, exp.Values) else "subquery") +
                                             " in FROM must have an alias")
            if self.state == "failed" and not isinstance(trees[0] if trees else None, (exp.Rollback, exp.Commit)):
                raise errors.InFailedSqlTransaction("current transaction is aborted, commands ignored until end of "
                                                    "transaction block")
            if len(trees) != 1:
                raise errors.SyntaxError("cannot run several statements in one call" if trees else "syntax error at end of input")
            tree = trees[0]
            for sub in list(tree.find_all(exp.Subquery, exp.Values)):    # a subquery in FROM needs a name before 16
                in_using = isinstance(sub.parent, exp.Delete) and sub.arg_key == "using"
                if (isinstance(sub.parent, (exp.From, exp.Join)) or in_using) and not sub.alias:
                    if self.version < 16:
                        raise errors.SyntaxError(("VALUES" if isinstance(sub, exp.Values) else "subquery") +
                                                 " in FROM must have an alias")
                    sub.set("alias", exp.TableAlias(this=exp.to_identifier("unnamed_subquery")))
            if missing is not None:                 # an unknown function, after the parser's own errors
                raise missing
            versions.gate_tree(tree, self.version)
            tree = modern.rewrite(tree, self.version, self._probe)
            tree = self._enum_casts(tree)
            self._defaults(tree)
            for ident in tree.find_all(exp.Identifier):       # PostgreSQL folds a name without quotes to lower case
                if not ident.args.get("quoted") and ident.name != ident.name.lower():
                    ident.set("this", ident.name.lower())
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
        except errors.Error as e:
            if self.state == "open" and not getattr(e, "client", False):   # a driver-side error leaves the server alone
                self.state = "failed"
            raise

    def _vector_load(self):
        """pgvector's library loads: values set before for its settings are checked now (a bad one is dropped)."""
        self.pgv_loaded = True
        for store in (self.pgv["gucs"], self.pgv["local"]):
            for name in [n for n in store if n in pgvector.GUCS]:
                try:
                    store[name] = pgvector.setting_value(name, store[name], True)
                except errors.Error:
                    del store[name]

    @staticmethod
    def _self_pk(tree, meta) -> list:
        """The primary key of the table being created, for REFERENCES to itself without columns."""
        if meta.get("pk"):
            return list(meta["pk"])
        for item in tree.this.expressions:
            if isinstance(item, exp.ColumnDef) and any(isinstance(c.kind, exp.PrimaryKeyColumnConstraint)
                                                       for c in item.args.get("constraints") or []):
                return [item.name]
            if isinstance(item, exp.Constraint) and item.expressions and isinstance(item.expressions[0], exp.PrimaryKey):
                return [c.name for c in item.expressions[0].expressions]      # CONSTRAINT name PRIMARY KEY (...)
            if isinstance(item, exp.PrimaryKey):
                return [c.name for c in item.expressions]
        raise errors.Error(f'there is no primary key for referenced table "{tree.this.this.name}"', "42830")

    def _setting_statement(self, head: str):
        """SET / SET LOCAL / SET TIME ZONE / RESET / SHOW of PostgreSQL's own settings (settings.py); None otherwise."""
        m_zone = re.fullmatch(r"(?is)SET\s+(?:(LOCAL|SESSION)\s+)?TIME\s+ZONE\s+(.+?)", head)
        m_set = re.fullmatch(r"(?is)SET\s+(?:(LOCAL|SESSION)\s+)?(\w+)\s*(?:=|\s+TO\s+|\s+TO)\s*(.+?)", head)
        m_reset = re.fullmatch(r"(?is)RESET\s+(\w+)", head)
        m_show = re.fullmatch(r"(?is)SHOW\s+(\w+)", re.sub(r"(?is)^SHOW\s+TIME\s+ZONE$", "SHOW TimeZone", head))
        if m_set and m_set.group(2).upper() in ("TRANSACTION", "SESSION", "CONSTRAINTS", "ROLE"):
            m_set = None
        if m_show and m_show.group(1).lower() in ("server_version", "server_version_num", "all"):
            m_show = None                       # versions.show answers these
        if not (m_zone or m_set or m_reset or m_show):
            return None
        if self.state == "failed":
            raise errors.InFailedSqlTransaction("current transaction is aborted, commands ignored until end of "
                                                "transaction block")
        self.begin()
        inside = self.state == "open"
        if m_show:
            column, value = self.settings.show(m_show.group(1))
            return [column], [(value,)], 1
        if m_reset:
            if m_reset.group(1).upper() == "ALL":
                self.settings.reset_all()
            else:
                self.settings.set(m_reset.group(1), None, False, inside)
            return None, [], -1
        if m_zone:
            value = m_zone.group(2).strip()
            raw = None if value.upper() in ("LOCAL", "DEFAULT") else value
            self.settings.set("TimeZone", raw, bool(m_zone.group(1) and m_zone.group(1).upper() == "LOCAL"), inside)
            return None, [], -1
        value = m_set.group(3).strip()
        self.settings.set(m_set.group(2), None if value.upper() == "DEFAULT" else value,
                          bool(m_set.group(1) and m_set.group(1).upper() == "LOCAL"), inside)
        return None, [], -1

    def _vector_statement(self, head: str):
        """CREATE/DROP EXTENSION vector, and SET/SHOW/RESET of custom (dotted) settings such as hnsw.ef_search.
        None when the statement is none of these."""
        name_re = r'"?([a-z_][\w$]*)"?\."?([a-z_][\w$]*)"?'
        m_set = re.fullmatch(rf"(?is)SET\s+(?:(LOCAL|SESSION)\s+)?{name_re}\s*(?:=|\s+TO\s+|\s+TO)\s*(.+?)", head)
        m_show = re.fullmatch(rf"(?is)SHOW\s+{name_re}", head)
        m_reset = re.fullmatch(rf"(?is)RESET\s+{name_re}", head)
        m_ext = re.fullmatch(r'(?is)CREATE\s+EXTENSION\s+(IF\s+NOT\s+EXISTS\s+)?"?(\w+)"?(\s+.*)?', head)
        m_drop = re.fullmatch(r'(?is)DROP\s+EXTENSION\s+(IF\s+EXISTS\s+)?"?(\w+)"?\s*(CASCADE|RESTRICT)?', head)
        if not (m_set or m_show or m_reset or m_ext or m_drop):
            return None
        if self.state == "failed":
            raise errors.InFailedSqlTransaction("current transaction is aborted, commands ignored until end of "
                                                "transaction block")
        self.begin()
        if m_ext:
            if m_ext.group(2).lower() != "vector":
                raise errors.Error(f'extension "{m_ext.group(2).lower()}" is not available', "0A000")
            if self.pgv["installed"]:
                if m_ext.group(1):
                    return None, [], -1
                raise errors.Error('extension "vector" already exists', "42710")
            self.pgv["installed"] = True
            return None, [], -1
        if m_drop:
            if m_drop.group(2).lower() != "vector" or not self.pgv["installed"]:
                if m_drop.group(1):
                    return None, [], -1
                raise errors.Error(f'extension "{m_drop.group(2).lower()}" does not exist', "42704")
            users = [(t, c) for t, cols in self.schema.items() for c, col in cols.items() if col.kind in VECTOR_KINDS]
            if users and (m_drop.group(3) or "").upper() != "CASCADE":
                raise errors.Error("cannot drop extension vector because other objects depend on it", "2BP01")
            for table, column in users:
                self._sqlite(f'ALTER TABLE "{table}" DROP COLUMN "{column}"')
                del self.schema[table][column]
            self.pgv["installed"] = False
            return None, [], -1
        m = m_set or m_show or m_reset
        name = f"{m.group(2 if m_set else 1).lower()}.{m.group(3 if m_set else 2).lower()}"
        if m_show:
            if name in self.pgv["local"]:
                return [name], [(self.pgv["local"][name],)], 1
            if name in self.pgv["gucs"]:
                return [name], [(self.pgv["gucs"][name],)], 1
            if name in pgvector.GUCS and self.pgv_loaded:
                return [name], [(pgvector.GUCS[name][3],)], 1
            if name in self.settings.custom:          # set with set_config()
                return [name], [(self.settings.custom[name],)], 1
            if name in self.placeholders:
                return [name], [("",)], 1
            raise errors.Error(f'unrecognized configuration parameter "{name}"', "42704")
        self.placeholders.add(name)
        if m_reset:
            self.pgv["gucs"].pop(name, None)
            self.pgv["local"].pop(name, None)
            return None, [], -1
        raw = m_set.group(4).strip()
        if raw.upper() == "DEFAULT":
            self.pgv["gucs"].pop(name, None)
            self.pgv["local"].pop(name, None)
            return None, [], -1
        value = raw[1:-1].replace("''", "'") if len(raw) > 1 and raw[0] == raw[-1] == "'" else raw
        value = pgvector.setting_value(name, value, self.pgv_loaded)
        if (m_set.group(1) or "").upper() == "LOCAL":
            if self.autocommit and self.state == "idle":
                return None, [], -1
            self.pgv["local"][name] = value
        else:
            self.pgv["gucs"][name] = value
            self.pgv["local"].pop(name, None)
        return None, [], -1

    def _defaults(self, tree):
        """DEFAULT in INSERT ... VALUES and UPDATE ... SET: the column's default, NULL without one; a generated
        column is left to compute itself (any other value for it is refused, 428C9)."""
        if isinstance(tree, exp.Insert) and isinstance(tree.expression, exp.Values):
            target = tree.this.this if isinstance(tree.this, exp.Schema) else tree.this
            if not isinstance(target, exp.Table) or target.name not in self.schema:
                return
            table = target.name
            cols = [i.name for i in tree.this.expressions] if isinstance(tree.this, exp.Schema) else list(self.schema[table])
            rows = tree.expression.expressions
            is_default = lambda x: isinstance(x, exp.Var) and x.name.upper() == "DEFAULT" or (  # noqa: E731
                isinstance(x, exp.Column) and not x.table and x.name.upper() == "DEFAULT")
            serial = self.meta[table].get("serial")
            if not any(is_default(x) for r in rows for i, x in enumerate(r.expressions)
                       if i >= len(cols) or cols[i] != serial):
                return
            made = self.meta[table].get("generated", {})
            drop = []
            for i, c in enumerate(cols):
                values = [r.expressions[i] for r in rows if i < len(r.expressions)]
                if c in made:
                    if all(is_default(v) for v in values):
                        drop.append(i)
                    else:
                        raise errors.Error(f'cannot insert a non-DEFAULT value into column "{c}"', "428C9")
                    continue
                col = self.schema[table].get(c)
                if self.meta[table].get("serial") == c:      # serial and identity: the engine's own DEFAULT handling
                    continue
                for r in rows:
                    if i < len(r.expressions) and is_default(r.expressions[i]):
                        default = col.default if col is not None else None
                        r.expressions[i].replace(sqlglot.parse_one(default, read="postgres") if default and
                                                 not default.startswith("nextval(") else exp.Null())
                        if default and default.startswith("nextval("):
                            r.expressions[i].replace(sqlglot.parse_one(default.replace("::regclass", ""), read="postgres"))
            if drop:
                if len(drop) == len(cols):
                    raise errors.NotSimulated("INSERT of nothing but generated columns is not simulated")
                if isinstance(tree.this, exp.Schema):
                    tree.this.set("expressions", [x for i, x in enumerate(tree.this.expressions) if i not in drop])
                else:
                    tree.set("this", exp.Schema(this=tree.this, expressions=[exp.to_identifier(c) for i, c in
                                                                             enumerate(cols) if i not in drop]))
                for r in rows:
                    r.set("expressions", [x for i, x in enumerate(r.expressions) if i not in drop])
        if isinstance(tree, exp.Update) and isinstance(tree.this, exp.Table) and tree.this.name in self.schema:
            table = tree.this.name
            made = self.meta[table].get("generated", {})
            kept = []
            for eq in tree.expressions:
                value = eq.expression
                default = isinstance(value, exp.Column) and not value.table and value.name.upper() == "DEFAULT"
                column = eq.this.name
                if column in made:
                    if not default:
                        raise errors.Error(f'column "{column}" can only be updated to DEFAULT', "428C9")
                    continue                                     # computed again by itself
                if default:
                    col = self.schema[table].get(column)
                    d = col.default if col is not None else None
                    eq.set("expression", sqlglot.parse_one(d.replace("::regclass", ""), read="postgres") if d else exp.Null())
                kept.append(eq)
            if not kept:
                first = next(c for c in self.schema[table] if c not in made)
                kept = [exp.EQ(this=exp.column(first), expression=exp.column(first))]
            tree.set("expressions", kept)

    def _enum_casts(self, tree):
        """'x'::mood checks the label; the value stays text, named and typed as the enum."""
        def change(node):
            if isinstance(node, exp.CosineDistance):          # pgvector's function, not sqlglot's
                return exp.Anonymous(this="cosine_distance", expressions=[node.this, node.expression])
            if isinstance(node, exp.Cast) and node.to.this == exp.DataType.Type.USERDEFINED and \
                    node.to.args.get("kind") is not None and vector_type(node.to) is None:
                name = node.to.args["kind"].name.lower()
                if name not in self.enums:
                    raise errors.Error(f'type "{name}" does not exist', "42704")
                out = exp.Anonymous(this="pg_enum", expressions=[node.this, exp.Literal.string(name)])
                ordered = exp.Collate(this=out, expression=exp.to_identifier(f"pg_enum_{name}", quoted=True))
                ordered.meta["pgtype"], ordered.meta["pgname"] = (TEXT, None), name
                return ordered
            return node
        return tree.transform(change)

    def _probe(self, sql: str) -> tuple:
        """(ok, error) of a statement on a new, empty database of the same version: pg_input_is_valid."""
        try:
            names, rows, _ = Database(str(self.version)).execute(sql)
            return True, None
        except errors.Error as e:
            if getattr(e, "client", False):           # refused by the driver, not by the server
                return True, None
            return False, e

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
                cascade = tree.args.get("cascade") or str(tree.args.get("option") or "").upper() == "CASCADE"
                if users and cascade:
                    for other in users:
                        self._sqlite(f'DELETE FROM "{other}"')
                        if str(tree.args.get("identity") or "").upper() == "RESTART" and self.meta[other].get("serial"):
                            self.restarted.setdefault(other, self.sequences.get(other, 0))
                            self.sequences[other] = 0           # the cascaded tables restart too
                elif users:
                    raise errors.FeatureNotSupported("cannot truncate a table referenced in a foreign key constraint")
                self._sqlite(f'DELETE FROM "{name}"')
                if str(tree.args.get("identity") or "").upper() == "RESTART":
                    self.restarted.setdefault(name, self.sequences.get(name, 0))     # TRUNCATE's restart is rolled back
                    self.sequences[name] = 0
            return None, [], -1
        if isinstance(tree, (exp.Select, exp.SetOperation, exp.Insert, exp.Update, exp.Delete, exp.With, exp.Subquery, exp.Values)):
            return self._dml(tree)
        if isinstance(tree, exp.Merge):
            return self._merge(tree)
        raise errors.NotSimulated(f"statement {type(tree).__name__} is not simulated")

    def _enum_column(self, column: str, col) -> str:
        """An enum column: text ordered by the labels' positions, and only labels of the type."""
        name = col.sqltype
        if name not in self.enums:
            raise errors.Error(f'type "{name}" does not exist', "42704")
        return f' COLLATE "pg_enum_{name}" CHECK ("{column}" IS NULL OR pg_enum("{column}", \'{name}\') IS NOT NULL)'

    def _vector_column(self, column: str, col) -> str:
        """A pgvector column: ordered as pgvector orders its values, and of the declared dimensions."""
        self._vector_needed()
        if col.kind == BIT:
            return ""
        out = f' COLLATE "pgv_{col.kind}"'
        if col.dims is not None:
            out += f' CHECK (pgv_typmod("{column}", \'{col.kind}\', {col.dims}))'
        return out

    def _enum_cmp(self, name: str, a: str, b: str) -> int:
        order = self.enums.get(name, [])
        ia = order.index(a) if a in order else len(order)
        ib = order.index(b) if b in order else len(order)
        return (ia > ib) - (ia < ib) or (a > b) - (a < b)

    def _enum_value(self, value, name):
        """A text as a label of the enum: 22P02 for another text; 55P04 for a label added in the open transaction
        (allowed from 17 when the type itself was made in it)."""
        if value is None:
            return None
        labels = self.enums.get(name)
        if labels is None:
            raise errors.Error(f'type "{name}" does not exist', "42704")
        if value not in labels:
            raise errors.InvalidTextRepresentation(f'invalid input value for enum {name}: "{value}"')
        if (name, value) in self.enum_tx["added"] and not (self.version >= 17 and name in self.enum_tx["created"]):
            raise errors.Error(f'unsafe use of new value "{value}" of enum type {name}', "55P04")
        return value

    def _alter_type(self, name: str, label: str, exists: bool, where: str, other: str) -> tuple:
        """ALTER TYPE ... ADD VALUE [IF NOT EXISTS] 'x' [BEFORE | AFTER 'y']."""
        if name not in self.enums:
            raise errors.Error(f'type "{name}" does not exist', "42704")
        labels = self.enums[name]
        if label in labels:
            if exists:
                return None, [], -1
            raise errors.Error(f'enum label "{label}" already exists', "42710")
        if where:
            if other not in labels:
                raise errors.InvalidParameterValue(f'"{other}" is not an existing enum label') if hasattr(
                    errors, "InvalidParameterValue") else errors.Error(f'"{other}" is not an existing enum label', "22023")
            labels.insert(labels.index(other) + (where.upper() == "AFTER"), label)
        else:
            labels.append(label)
        if self.state == "open":
            self.enum_tx["added"].add((name, label))
        return None, [], -1

    def _set_expression(self, table: str, column: str, expression: str) -> tuple:
        """ALTER TABLE ... ALTER COLUMN ... SET EXPRESSION AS (...) (17): the table is built again with the new
        expression, which computes the stored values anew."""
        self._need(table)
        meta = self.meta[table]
        if column not in self.schema[table]:
            raise errors.UndefinedColumn(f'column "{column}" of relation "{table}" does not exist')
        if column not in meta.get("generated", {}):
            raise errors.Error(f'column "{column}" of relation "{table}" is not a generated column', "55000")
        new = sqlglot.parse_one(expression, read="postgres")
        keep = []
        for owners, text in meta.get("ddl", []):
            if owners == [column]:
                text = re.sub(r"GENERATED ALWAYS AS \(.*\) STORED", lambda _m: "GENERATED ALWAYS AS (" + self._expr(
                    new, {table: self.schema[table]}) + ") STORED", text, flags=re.S)
            keep.append((owners, text))
        meta["generated"][column] = new.sql(dialect="postgres")
        made = meta["generated"]
        self._rebuild(table, keep, ", ".join(f'"{c}"' for c in self.schema[table] if c not in made))
        return None, [], -1

    def _unique_using_index(self, table: str, index: str, constraint: str) -> tuple:
        """ALTER TABLE ... ADD CONSTRAINT c UNIQUE USING INDEX i: the index becomes the constraint, renamed to c."""
        self._need(table)
        meta = self.meta[table]
        cols = next((k for k, v in meta.get("unique", {}).items() if v == index), None)
        if cols is None:
            raise errors.Error(f'index "{index}" does not exist', "42704")
        name = constraint or index
        if name != index:
            row = self.db.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?", (index,)).fetchone()
            self.db.execute(f'DROP INDEX "{index}"')
            self.db.execute(row[0].replace(f'"{index}"', f'"{name}"', 1))
            meta["nnd"] = [(c, name if label == index else label) for c, label in meta.get("nnd", [])]
            meta["nnd_indexes"] = [name if x == index else x for x in meta.get("nnd_indexes", [])]
        meta["unique"][cols] = name
        return None, [], -1

    def _pk_using_index(self, table: str, index: str, constraint: str) -> tuple:
        """ALTER TABLE ... ADD PRIMARY KEY USING INDEX: from 16 a NULLS NOT DISTINCT index is refused."""
        self._need(table)
        meta = self.meta[table]
        cols = next((list(k) for k, v in meta.get("unique", {}).items() if v == index), None)
        if cols is None:
            raise errors.Error(f'index "{index}" does not exist', "42704")
        if index in meta.get("nnd_indexes", []) and self.version >= 16:
            raise errors.Error("primary keys cannot use NULLS NOT DISTINCT indexes", "42P16")
        if meta["pk"]:
            raise errors.Error(f'multiple primary keys for table "{table}" are not allowed', "42P16")
        for c in cols:
            if self._sqlite(f'SELECT 1 FROM "{table}" WHERE "{c}" IS NULL LIMIT 1').fetchall():
                raise errors.Error(f'column "{c}" of relation "{table}" contains null values', "23502")
            self.schema[table][c].notnull = True
            for event in ("INSERT", "UPDATE"):            # the key's columns become NOT NULL
                self.db.execute(f'CREATE TRIGGER "pknn_{event.lower()}:{table}:{c}" BEFORE {event} ON "{table}" '
                                f'WHEN NEW."{c}" IS NULL BEGIN SELECT RAISE(ABORT, \'CHECK constraint failed: '
                                f'notnull:{table}:{c}\'); END')
        meta["pk"] = cols
        return None, [], -1

    def _merge(self, tree) -> tuple:
        """MERGE: one join on the rows as they are decides, for every source row (and, from 17, every target row
        without a source row), which WHEN clause acts and with which values; then each action runs as the engine's own
        UPDATE, INSERT or DELETE, in the order of the join."""
        target = tree.this
        if not isinstance(target, exp.Table):
            raise errors.NotSimulated("MERGE into this target is not simulated")
        name, alias = target.name, target.alias_or_name
        if name in self.views:
            if self.version < 17:
                raise errors.FeatureNotSupported(f'cannot execute MERGE on relation "{name}"')
            base = self.views[name]
            base = base if isinstance(base, exp.Expression) else sqlglot.parse_one(str(base), read="postgres")
            simple = isinstance(base, exp.Select) and not base.args.get("joins") and \
                isinstance(base.args.get("from_").this if base.args.get("from_") else None, exp.Table) and \
                all(isinstance(x, exp.Column) for x in base.selects)
            if not simple:
                raise errors.NotSimulated("MERGE into a view that is not a plain column list of one table is not simulated")
            name = base.args["from_"].this.name
            if base.args.get("where") is not None:          # only the rows the view shows can match
                cond = base.args["where"].this.copy()
                for c in cond.find_all(exp.Column):
                    c.set("table", exp.to_identifier(alias))
                view_filter = cond.sql(dialect="postgres")
        self._need(name)
        view_filter = locals().get("view_filter")
        source = tree.args["using"]
        src_alias = source.alias_or_name
        src_sql = source.sql(dialect="postgres")
        on_sql = tree.args["on"].sql(dialect="postgres")
        if view_filter:
            on_sql = f"({on_sql}) AND ({view_filter})"
        whens = list(tree.args["whens"].expressions)
        returning = tree.args.get("returning")
        rets = list(returning.expressions) if returning is not None else []

        def refs_source(e):
            return any(c.table == src_alias for c in e.find_all(exp.Column))

        def refs_target(e):
            return any(c.table == alias or (not c.table and c.name in self.schema[name]) for c in e.find_all(exp.Column))

        for r in rets:
            plain = r.unnest() if not isinstance(r, exp.Alias) else r.this
            if not (isinstance(plain, exp.Anonymous) and plain.name.lower() == "merge_action") and refs_source(r) and \
                    refs_target(r):
                raise errors.NotSimulated("a MERGE RETURNING expression over both the source and the target is not simulated")

        # the select list of the deciding join: per clause its condition, its SET values or its INSERT values
        extra, layout = [], []
        for i, w in enumerate(whens):
            cond = w.args.get("condition")
            extra.append(f"CASE WHEN {cond.sql(dialect='postgres')} THEN 1 ELSE 0 END" if cond is not None else "1")
            then = w.args["then"]
            values = []
            if isinstance(then, exp.Update):
                values = [eq.expression for eq in then.expressions]
            elif isinstance(then, exp.Insert) and then.args.get("expression") is not None:
                values = list(then.expression.expressions)
            layout.append((len(extra) - 1, len(extra), len(values)))
            extra += [v.sql(dialect="postgres") for v in values]
        src_rets = [i for i, r in enumerate(rets) if refs_source(r) and not refs_target(r)]
        extra += [rets[i].sql(dialect="postgres") if not isinstance(rets[i], exp.Alias) else rets[i].this.sql(dialect="postgres")
                  for i in src_rets]
        cols = ", ".join(f"{x}" for x in extra)
        self.schema[name]["rowid"] = Column(INT)
        try:
            _, joined, _ = self.execute(f'SELECT "{alias}".rowid, {cols} FROM {src_sql} LEFT JOIN "{name}" AS "{alias}" ON {on_sql}')
            by_source = self._merge_by_source(name, alias, src_sql, on_sql, whens, extra, layout, view_filter) if any(
                w.args.get("source") for w in whens) else []
            seen = {}
            plan = []
            for row in joined:
                rowid = row[0]
                kind = "matched" if rowid is not None else "not_matched"
                for i, w in enumerate(whens):
                    if bool(w.args.get("matched")) != (kind == "matched") or w.args.get("source"):
                        continue
                    flag_at, start, count = layout[i]
                    if row[1 + flag_at]:
                        then = w.args["then"]
                        if not (isinstance(then, exp.Var) and then.name.upper() == "DO NOTHING"):
                            if rowid is not None:
                                if rowid in seen:
                                    raise errors.Error("MERGE command cannot affect row a second time", "21000")
                                seen[rowid] = True
                            plan.append((then, rowid, row[1 + start:1 + start + count], row[len(row) - len(src_rets):]))
                        break
            for row in by_source:
                plan.append(row)
            out_rows, count = [], 0
            for then, rowid, values, src_values in plan:
                count += 1
                action = "DELETE" if isinstance(then, exp.Var) else ("UPDATE" if isinstance(then, exp.Update) else "INSERT")
                ret_sql = ""
                tgt_rets = [i for i in range(len(rets)) if i not in src_rets]
                if rets:
                    parts = []
                    for i in tgt_rets:
                        r = rets[i]
                        inner = r.this if isinstance(r, exp.Alias) else r
                        parts.append("NULL" if isinstance(inner, exp.Anonymous) and inner.name.lower() == "merge_action"
                                     else r.sql(dialect="postgres"))
                    ret_sql = " RETURNING " + ", ".join(parts) if parts else " RETURNING 1"
                if action == "DELETE":
                    names, rows, _ = self.execute(f'DELETE FROM "{name}" AS "{alias}" WHERE "{alias}".rowid = %s{ret_sql}', [rowid])
                elif action == "UPDATE":
                    sets = ", ".join(f"{eq.this.sql(dialect='postgres')} = %s" for eq in then.expressions)
                    names, rows, _ = self.execute(f'UPDATE "{name}" AS "{alias}" SET {sets} WHERE "{alias}".rowid = %s{ret_sql}',
                                                  list(values) + [rowid])
                else:
                    columns = then.this
                    if isinstance(columns, exp.Tuple) and columns.expressions and columns.expressions[0].name.upper() == "DEFAULT":
                        names, rows, _ = self.execute(f'INSERT INTO "{name}" AS "{alias}" DEFAULT VALUES{ret_sql}')
                    else:
                        listed = f" ({', '.join(c.sql(dialect='postgres') for c in columns.expressions)})" if columns else ""
                        marks = ", ".join("%s" for _ in values)
                        names, rows, _ = self.execute(f'INSERT INTO "{name}" AS "{alias}"{listed} VALUES ({marks}){ret_sql}',
                                                      list(values))
                if rets:
                    for got in rows:
                        line, k = [], 0
                        for i, r in enumerate(rets):
                            inner = r.this if isinstance(r, exp.Alias) else r
                            if i in src_rets:
                                line.append(src_values[src_rets.index(i)])
                            elif isinstance(inner, exp.Anonymous) and inner.name.lower() == "merge_action":
                                line.append(action)
                                k += 1
                            else:
                                line.append(got[k])
                                k += 1
                        out_rows.append(tuple(line))
        finally:
            self.schema[name].pop("rowid", None)
        if not rets:
            return None, [], count
        return [colname(r) for r in rets], out_rows, len(out_rows)

    def _merge_in_with(self, head: str, merged) -> tuple:
        """WITH m AS (MERGE ... RETURNING ...) SELECT ... FROM m: the MERGE runs, then its rows stand in for m."""
        words = versions.outside(head)
        start = merged.end() - len("MERGE") - 1
        while words[start] != "(":
            start -= 1
        depth, end = 0, None
        for i in range(start, len(words)):
            if words[i] == "(":
                depth += 1
            elif words[i] == ")":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        inner = head[start + 1:end]
        rest = head[end + 1:].lstrip()
        if rest.startswith(","):
            raise errors.NotSimulated("a MERGE in WITH beside other WITH queries is not simulated")
        self.begin()
        names, rows, _ = self.execute(inner)
        if names is None:
            raise errors.SyntaxError("WITH query \"" + merged.group(1) + "\" does not have a RETURNING clause")
        listed = merged.group(2) or "(" + ", ".join(f'"{n}"' for n in names) + ")"
        if rows:
            values = ", ".join("(" + ", ".join(bind("%s", [v]) for v in row) + ")" for row in rows)
            cte = f"{merged.group(1)}{listed} AS (VALUES {values})"
        else:
            cte = f"{merged.group(1)}{listed} AS (SELECT " + ", ".join("NULL" for _ in names) + " WHERE false)"
        return self.execute(f"WITH {cte} {rest}")

    def _merge_by_source(self, name, alias, src_sql, on_sql, whens, extra, layout, view_filter=None) -> list:
        """WHEN NOT MATCHED BY SOURCE: the target rows that no source row joins; their clauses see no source."""
        picked = [(i, w) for i, w in enumerate(whens) if w.args.get("source")]
        cols = []
        for i, w in picked:
            flag_at, start, count = layout[i]
            cols += [extra[flag_at]] + extra[start:start + count]
        _, rows, _ = self.execute(f'SELECT "{alias}".rowid{"".join(", " + c for c in cols)} FROM "{name}" AS "{alias}" '
                                  f'WHERE NOT EXISTS (SELECT 1 FROM {src_sql} WHERE {on_sql})' +
                                  (f" AND ({view_filter})" if view_filter else ""))
        plan = []
        for row in rows:
            k = 1
            for i, w in picked:
                _, start, count = layout[i]
                flag, values = row[k], row[k + 1:k + 1 + count]
                k += 1 + count
                if flag:
                    then = w.args["then"]
                    if not (isinstance(then, exp.Var) and then.name.upper() == "DO NOTHING"):
                        plan.append((then, row[0], values, ()))
                    break
        return plan

    def _need(self, name: str):
        if name not in self.schema:
            raise errors.UndefinedTable(f'relation "{name}" does not exist')

    # -- DDL
    def _create(self, tree: exp.Create) -> tuple:
        kind = (tree.args.get("kind") or "").upper()
        if kind == "TYPE" and isinstance(tree.args.get("expression"), exp.DataType) and \
                tree.args["expression"].is_type("enum"):
            name = tree.this.name.lower()
            if name in self.enums or name in self.schema:
                raise errors.Error(f'type "{name}" already exists', "42710")
            labels = [x.name for x in tree.args["expression"].expressions]
            if len(set(labels)) != len(labels):
                raise errors.Error(f'enum label "{next(x for x in labels if labels.count(x) > 1)}" used more than once',
                                   "42710")
            self.enums[name] = labels
            self.db.create_collation(f"pg_enum_{name}", lambda a, b, n=name: self._enum_cmp(n, a, b))
            if self.state == "open":
                self.enum_tx["created"].add(name)
            return None, [], -1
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
            using = params.args.get("using") if params is not None else None
            if using is not None and using.name.lower() in pgvector.OPCLASSES:
                described = []
                for item in listed:
                    inner = item.this if isinstance(item, exp.Ordered) else item
                    opclass = inner.expression.name.lower() if isinstance(inner, exp.Opclass) else None
                    column = inner.this if isinstance(inner, exp.Opclass) else inner
                    while isinstance(column, exp.Paren):
                        column = column.this
                    if isinstance(column, exp.Column):
                        col = self.schema[table].get(column.name)
                        kind, dims = (col.kind, col.dims) if col is not None else (None, None)
                    else:                                  # an expression: its type, and a cast's dimensions
                        kind = Typer(self.schema, {table: table}).of(column)[0]
                        cast = vector_type(column.to) if isinstance(column, exp.Cast) else None
                        dims = cast.dims if cast is not None else None
                    described.append((kind, dims, opclass, TYPENAME.get(kind, str(kind))))
                options = {p.this.name: p.args["value"].name for p in params.args.get("with_storage") or []
                           if isinstance(p, exp.Property)}
                pgvector.check_index(using.name, described, options, bool(tree.args.get("unique")))
            unique = "UNIQUE " if tree.args.get("unique") else ""
            name = index.name
            if not name:                                 # PostgreSQL numbers a default name that is taken
                base = f"{table}_{'_'.join(cols) or 'expr'}_idx"
                taken = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
                name, n = base, 0
                while name in taken:
                    n += 1
                    name = f"{base}{n}"
            partial = " WHERE " + self._expr(where.this, {table: table}) if where is not None else ""
            nnd = self._nnd_index and unique
            listed = ", ".join((f"ifnull(\"{c}\", X'00')" if nnd else f'"{c}"') for c in cols)
            self._sqlite(f'CREATE {unique}INDEX {"IF NOT EXISTS " if tree.args.get("exists") else ""}"{name}" ON "{table}" '
                         f'({listed}){partial}')
            if nnd:                                  # NULLS NOT DISTINCT: NULL equals NULL in this index
                self.meta[table].setdefault("nnd", []).append((tuple(cols), name))
                self.meta[table].setdefault("nnd_indexes", []).append(name)
            if unique:
                self.meta[table]["unique"][tuple(cols)] = name
                self.meta[table].setdefault("index_names", []).append(name)
            return None, [], -1
        if kind == "VIEW" and isinstance(tree.this, (exp.Table, exp.Schema)) and tree.args.get("expression") is not None:
            listed = [c.name for c in tree.this.expressions] if isinstance(tree.this, exp.Schema) else []
            name = (tree.this.this if isinstance(tree.this, exp.Schema) else tree.this).name
            if name in self.schema or (name in self.views and not tree.args.get("replace")):
                raise errors.DuplicateTable(f'relation "{name}" already exists')
            query = tree.args["expression"].copy()
            first = query
            while isinstance(first, (exp.SetOperation, exp.Subquery)):
                first = first.this
            if isinstance(first, exp.Select):                     # SELECT * means the columns of today
                fixed = []
                sources = self._sources(query)
                for s in first.selects:
                    star = isinstance(s, exp.Star) or (isinstance(s, exp.Column) and isinstance(s.this, exp.Star))
                    if not star:
                        fixed.append(s)
                        continue
                    for alias in ([s.table] if isinstance(s, exp.Column) and s.table else self._scope(first)):
                        source = sources.get(alias)
                        if not isinstance(source, str):
                            raise errors.NotSimulated("a view with * over a subquery is not simulated")
                        fixed += [exp.column(c, table=alias) for c in self.schema[source]]
                first.set("expressions", [exp.alias_(s.this if isinstance(s, exp.Alias) else s, listed[i]) if i < len(listed) else s
                                          for i, s in enumerate(fixed)])
            self._raw = None
            self._dml(query.copy())                               # the query must be valid now
            names, kinds = (self._raw[0], self._raw[1]) if self._raw else ([], [])
            old = self.view_columns.get(name)
            if old is not None:
                for i, (old_name, old_kind) in enumerate(zip(*old)):
                    if i >= len(names):
                        raise errors.Error("cannot drop columns from view", "42P16")
                    if names[i] != old_name:
                        raise errors.Error(f'cannot change name of view column "{old_name}" to "{names[i]}"', "42P16")
                    if kinds[i][0] != old_kind[0] or isinstance(first.selects[i].unalias(), exp.Cast):
                        was = self.views[name]
                        while isinstance(was, (exp.SetOperation, exp.Subquery)):
                            was = was.this
                        if kinds[i][0] != old_kind[0] or first.selects[i].unalias().sql() != was.selects[i].unalias().sql():
                            raise errors.Error(f'cannot change data type of view column "{old_name}"', "42P16")
            self.views[name], self.view_columns[name] = query, (names, kinds)
            return None, [], -1
        if kind == "SEQUENCE" and isinstance(tree.this, exp.Table):
            name = tree.this.name
            if name in self.seqdefs or name in self.schema or name in self.views:
                if tree.args.get("exists"):
                    return None, [], -1
                raise errors.DuplicateTable(f'relation "{name}" already exists')
            props = tree.find(exp.SequenceProperties)
            number = lambda key, default: int(props.args[key].sql()) if props is not None and props.args.get(key) is not None else default  # noqa: E731
            step = number("increment", 1)
            self.seqdefs[name] = step
            self.sequences[name] = number("start", 1 if step > 0 else -1) - step
            self.called.discard(name)
            return None, [], -1
        if kind != "TABLE" or not isinstance(tree.this, exp.Schema):
            raise errors.NotSimulated(f"CREATE {kind or 'statement'} of this form is not simulated")
        name = tree.this.this.name
        self._creating = (name, tree)            # for a foreign key to the table itself
        if name in self.views or name in self.seqdefs:
            raise errors.DuplicateTable(f'relation "{name}" already exists')
        if name in self.schema:
            if tree.args.get("exists"):
                return None, [], -1
            raise errors.DuplicateTable(f'relation "{name}" already exists')
        cols, parts, checks, meta = {}, [], [], {"pk": [], "unique": {}, "fks": []}
        owners = []                                           # for each part: the column it defines, or the element it is
        for item in tree.this.expressions:
            before = len(parts)
            if isinstance(item, exp.ColumnDef):
                col = datatype(item.kind)
                cols[item.name] = col
                text = f'"{item.name}" {affinity(col)}'
                cons = item.args.get("constraints") or []
                if text.endswith(" INTEGER") and any(isinstance(c.kind, exp.DefaultColumnConstraint) for c in cons) and \
                        any(isinstance(c.kind, exp.PrimaryKeyColumnConstraint) for c in cons):
                    text = text[:-len("INTEGER")] + "INT"     # not a rowid alias: SQLite would ignore the DEFAULT
                if col.declared.startswith("ENUM:"):
                    text += self._enum_column(item.name, col)
                elif col.kind in VECTOR_KINDS or col.kind == BIT:
                    text += self._vector_column(item.name, col)
                elif col.kind == TEXT:
                    text += " COLLATE pg_locale"
                serial = col.declared in ("SERIAL", "BIGSERIAL", "SMALLSERIAL")
                if serial:
                    meta["serial"] = item.name
                for c in item.args.get("constraints") or []:
                    k = c.kind
                    if isinstance(k, exp.DefaultColumnConstraint):
                        col.default = str(k.this).lower() if isinstance(k.this, exp.Boolean) else k.this.sql(dialect="postgres")
                    if isinstance(k, (exp.PrimaryKeyColumnConstraint, exp.GeneratedAsIdentityColumnConstraint)) or (
                            isinstance(k, exp.NotNullColumnConstraint) and not k.args.get("allow_null")):
                        col.notnull = True
                    if isinstance(k, exp.PrimaryKeyColumnConstraint):
                        meta["pk"] = [item.name]
                        text += " PRIMARY KEY NOT NULL"
                    elif isinstance(k, exp.NotNullColumnConstraint):
                        text += " NOT NULL" if not k.args.get("allow_null") else ""
                    elif isinstance(k, exp.UniqueColumnConstraint):
                        meta["unique"][(item.name,)] = f"{name}_{item.name}_key"
                        if k.args.get("nulls"):          # NULLS NOT DISTINCT: an index where NULL equals NULL
                            meta.setdefault("nnd", []).append(((item.name,), f"{name}_{item.name}_key"))
                        else:
                            text += " UNIQUE"
                    elif isinstance(k, exp.DefaultColumnConstraint):
                        text += " DEFAULT (" + self._default_expr(k.this, col) + ")"
                    elif isinstance(k, exp.GeneratedAsIdentityColumnConstraint):
                        serial = True
                        meta["serial"] = item.name
                        meta["identity"] = "always" if k.this else "default"
                    elif isinstance(k, exp.CheckColumnConstraint):
                        text += f' CONSTRAINT "{name}_{item.name}_check" CHECK (' + self._expr(k.this, {name: cols}) + ")"
                    elif isinstance(k, exp.ComputedColumnConstraint):        # GENERATED ALWAYS AS (...) STORED
                        meta.setdefault("generated", {})[item.name] = k.this.sql(dialect="postgres")
                        text += " GENERATED ALWAYS AS (" + self._expr(k.this, {name: cols}) + ") STORED"
                    elif isinstance(k, exp.Reference):
                        target = k.find(exp.Table).name
                        if target != name:                     # a table may reference itself (recorded)
                            self._need(target)
                        meta["fks"].append(target)
                        ref_cols = [i.name for i in k.this.expressions] if isinstance(k.this, exp.Schema) else \
                            self._self_pk(tree, meta) if target == name else self.meta[target]["pk"]
                        text += f' REFERENCES "{target}" ("{ref_cols[0]}")' + self._fk_actions(k)
                    else:
                        raise errors.NotSimulated(f"column constraint {c.sql(dialect='postgres')} is not simulated")
                if serial:
                    col.notnull = True
                    if "identity" not in meta:
                        col.default = f"nextval('{name}_{item.name}_seq'::regclass)"
                if serial and "NOT NULL" not in text:
                    text += " NOT NULL"
                q = f'"{item.name}"'
                del q
                parts.insert(len(cols) - 1, text + self._column_checks(item.name, col, item.kind))
                owners.insert(len(cols) - 1, {item.name})
            elif isinstance(item, exp.PrimaryKey):
                meta["pk"] = [c.name for c in item.expressions]
                parts.append("PRIMARY KEY (" + ", ".join(f'"{c}"' for c in meta["pk"]) + ")")
            elif isinstance(item, exp.UniqueColumnConstraint):
                names = [c.name for c in item.this.expressions]
                meta["unique"][tuple(names)] = f"{name}_{'_'.join(names)}_key"
                if item.args.get("nulls"):                       # NULLS NOT DISTINCT
                    meta.setdefault("nnd", []).append((tuple(names), f"{name}_{'_'.join(names)}_key"))
                else:
                    parts.append("UNIQUE (" + ", ".join(f'"{c}"' for c in names) + ")")
            elif isinstance(item, exp.Constraint):
                made = self._table_constraint(item, name, cols, meta)
                if made:
                    parts.append(made)
            elif isinstance(item, exp.ForeignKey):
                parts.append(self._foreign_key(item, meta))
            elif isinstance(item, exp.CheckColumnConstraint):
                parts.append("CHECK (" + self._expr(item.this, {name: cols}) + ")")
            else:
                raise errors.NotSimulated(f"table element {item.sql(dialect='postgres')} is not simulated")
            if len(parts) > before and len(owners) < len(parts):
                owners.append(item)
        self._sqlite(f'CREATE TABLE "{name}" (' + ", ".join(parts + checks) + ")")
        for cols_, label in meta.get("nnd", []):
            self._sqlite(f'CREATE UNIQUE INDEX "{label}" ON "{name}" (' + ", ".join(f"ifnull(\"{c}\", X'00')" for c in cols_) + ")")
        meta["ddl"] = [(sorted(o if isinstance(o, set) else {i.name for i in o.find_all(exp.Identifier)} & set(cols)), text)
                       for o, text in zip(owners, parts)]
        for key in meta["pk"]:
            if key in cols:
                cols[key].notnull = True
        self.schema[name], self.meta[name] = cols, meta
        self._round_triggers(name)
        return None, [], -1

    def _default_expr(self, value, col: Column) -> str:
        """A DEFAULT as SQLite SQL; an untyped string for a bytea column is its bytes."""
        if col.kind == BYTES and isinstance(value, exp.Literal) and value.is_string:
            return f"X'{binary.parse(value.name).hex()}'"
        return self._expr(value, {})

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
            if col.wide:
                return out + (f' CONSTRAINT "range:numeric:{name}" CHECK ({q} IS NULL OR '
                              f'pg_exact_fit({q}, {digits[0]}, {scale}) IS NOT NULL)')
            out += (f' CONSTRAINT "range:numeric:{name}" CHECK ({q} IS NULL OR typeof({q}) = \'text\' OR '
                    f'abs(pg_round({q}, {scale})) < {limit})')
        return out

    def _rebuild_without(self, table: str, column: str):
        """DROP COLUMN of a column that a key or a constraint uses: PostgreSQL drops those with it; the engine below
        refuses, so the table is built again without them."""
        meta = self.meta[table]
        keep = [(o, x) for o, x in meta.get("ddl", []) if column not in o]
        if not keep or not meta.get("ddl"):
            raise errors.NotSimulated(f'dropping column "{column}" is not simulated for this table')
        if column in meta["pk"] and any(table in m.get("fks", []) for other, m in self.meta.items() if other != table):
            raise errors.Error(f"cannot drop column {column} of table {table} because other objects depend on it", "2BP01")
        made = meta.get("generated", {})
        cols = ", ".join(f'"{c}"' for c in self.schema[table] if c != column and c not in made)
        self._rebuild(table, keep, cols)

    def _rebuild(self, table: str, keep: list, cols: str, source: Optional[str] = None):
        """Build the table again from its column texts, copying the rows of `cols` (or the rows of the SELECT
        `source`, in the order of `cols`) and its indexes."""
        meta = self.meta[table]
        indexes = [r[0] for r in self.db.execute("SELECT sql FROM sqlite_master WHERE tbl_name = ? AND type = 'index' "
                                                  "AND sql IS NOT NULL", (table,)).fetchall()]
        self.db.execute('SAVEPOINT "pg_rebuild"')
        try:
            self.db.execute("PRAGMA defer_foreign_keys = ON")
            self._sqlite('CREATE TABLE "pg_rebuild" (' + ", ".join(x for _, x in keep) + ")")
            self._sqlite(f'INSERT INTO "pg_rebuild" ({cols}) ' + (source or f'SELECT {cols} FROM "{table}"'))
            # DROP TABLE deletes the rows first, which would run ON DELETE CASCADE / SET NULL of the keys that point
            # here (also of the copy, for a key to the table itself): meanwhile those keys point to another name
            pointing = [r for r in self.db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table' AND "
                                                   "instr(sql, ?)", (f'REFERENCES "{table}"',)).fetchall() if r[0] != table]
            for name, text in pointing:
                self._table_text(name, text.replace(f'REFERENCES "{table}"', 'REFERENCES "pg_away"'))
            self._sqlite(f'DROP TABLE "{table}"')
            self._sqlite(f'ALTER TABLE "pg_rebuild" RENAME TO "{table}"')
            for name in [table if name == "pg_rebuild" else name for name, _ in pointing]:
                (text,) = self.db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
                self._table_text(name, text.replace('REFERENCES "pg_away"', f'REFERENCES "{table}"'))
            for sql in indexes:
                self._sqlite(sql)
        except Exception:
            self.db.execute('ROLLBACK TO "pg_rebuild"')
            self.db.execute('RELEASE "pg_rebuild"')
            raise
        self.db.execute('RELEASE "pg_rebuild"')
        meta["ddl"] = keep

    def _round_triggers(self, table: str):
        """NUMERIC(p,s) columns store values rounded to their scale: SQLite has no such type, two triggers do it."""
        for when in ("ins", "upd"):
            self.db.execute(f'DROP TRIGGER IF EXISTS "round_{when}:{table}"')
        made = self.meta.get(table, {}).get("generated", {})
        sets = ", ".join([f'"{n}" = pg_exact_fit("{n}", {c.precision}, {c.scale})' if c.wide and c.precision else
                          f'"{n}" = pg_exact("{n}", NULL)' if c.wide else
                          f'"{n}" = pg_round("{n}", {c.scale})' for n, c in self.schema.get(table, {}).items()
                          if c.kind == NUM and (c.wide or c.scale is not None) and n not in made] +
                         [f'"{n}" = substr("{n}", 1, {c.length})' for n, c in self.schema.get(table, {}).items()
                          if c.kind == TEXT and c.length is not None and n not in made] +
                         [f'"{n}" = pg_to_interval("{n}")' for n, c in self.schema.get(table, {}).items()
                          if c.kind == INTERVAL and n not in made])            # an interval is kept as its seconds       # spaces beyond varchar(n) are cut off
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
        creating = getattr(self, "_creating", None)        # (name, tree) of the CREATE TABLE being run
        own = creating is not None and target == creating[0]
        if not own:                                        # a table may reference itself (recorded)
            self._need(target)
        meta["fks"].append(target)
        cols = ", ".join(f'"{c.name}"' for c in item.expressions)
        ref_cols = [i.name for i in ref.this.expressions] if isinstance(ref.this, exp.Schema) else \
            self._self_pk(creating[1], meta) if own else self.meta[target]["pk"]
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
            if inner.args.get("nulls"):                   # NULLS NOT DISTINCT: an index where NULL equals NULL
                meta.setdefault("nnd", []).append((tuple(names), label))
                return ""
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
        if kind == "TYPE":
            name = name.lower()
            if name not in self.enums:
                if tree.args.get("exists"):
                    return None, [], -1
                raise errors.Error(f'type "{name}" does not exist', "42704")
            users = [t for t, cols in self.schema.items() if any(c.declared == "ENUM:" + name for c in cols.values())]
            if users:
                raise errors.Error(f"cannot drop type {name} because other objects depend on it", "2BP01")
            del self.enums[name]
            return None, [], -1
        if kind in ("VIEW", "SEQUENCE"):
            store = self.views if kind == "VIEW" else self.seqdefs
            if name not in store:
                if tree.args.get("exists"):
                    return None, [], -1
                raise errors.UndefinedTable(f'{kind.lower()} "{name}" does not exist')
            if kind == "VIEW":
                users = [v for v, q in self.views.items() if v != name and any(x.name == name for x in q.find_all(exp.Table))]
                if users and not tree.args.get("cascade"):
                    raise errors.Error(f"cannot drop view {name} because other objects depend on it", "2BP01")
                for v in users:
                    self.views.pop(v, None)
                    self.view_columns.pop(v, None)
                self.view_columns.pop(name, None)
            del store[name]
            if kind == "SEQUENCE" and getattr(self, "lastkey", None) == name:
                self.lastval = None
            return None, [], -1
        if kind == "TABLE":
            if name not in self.schema:
                if tree.args.get("exists"):
                    return None, [], -1
                raise errors.UndefinedTable(f'table "{name}" does not exist')
            users = [t for t, m in self.meta.items() if t != name and name in m.get("fks", [])]
            views = [v for v, q in self.views.items() if any(x.name == name for x in q.find_all(exp.Table))]
            if (users or views) and not tree.args.get("cascade"):
                raise errors.Error(f"cannot drop table {name} because other objects depend on it", "2BP01")
            for v in views:
                del self.views[v]
                self.view_columns.pop(v, None)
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
                text = (f'ALTER TABLE "{table}" ADD COLUMN "{action.name}" '
                        f'{affinity(col)}')
                if col.declared.startswith("ENUM:"):
                    text += self._enum_column(action.name, col)
                elif col.kind in VECTOR_KINDS or col.kind == BIT:
                    text += self._vector_column(action.name, col)
                elif col.kind == TEXT:
                    text += " COLLATE pg_locale"
                for c in action.args.get("constraints") or []:
                    if isinstance(c.kind, exp.DefaultColumnConstraint) and (col.kind in VECTOR_KINDS or col.kind == BIT) \
                            and not list(c.kind.this.find_all(exp.Column)):
                        value = self._sqlite("SELECT " + self._expr(c.kind.this, {})).fetchone()[0]   # once, as a constant
                        text += " DEFAULT " + ("NULL" if value is None else "'" + str(value).replace("'", "''") + "'")
                        col.default = c.kind.this.sql(dialect="postgres")
                    elif isinstance(c.kind, exp.DefaultColumnConstraint):
                        text += " DEFAULT (" + self._default_expr(c.kind.this, col) + ")"
                        col.default = str(c.kind.this).lower() if isinstance(c.kind.this, exp.Boolean) else c.kind.this.sql(dialect="postgres")
                    elif isinstance(c.kind, exp.NotNullColumnConstraint):
                        text += " NOT NULL"
                        col.notnull = True
                    elif isinstance(c.kind, exp.CheckColumnConstraint):
                        text += f' CONSTRAINT "{table}_{action.name}_check" CHECK (' + self._expr(
                            c.kind.this, {table: {**self.schema[table], action.name: col}}) + ")"
                    else:
                        raise errors.NotSimulated("ALTER TABLE ADD COLUMN with this constraint is not simulated")
                if "NOT NULL" in text and "DEFAULT" not in text and self.db.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone():
                    raise errors.NotNullViolation(f'column "{action.name}" of relation "{table}" contains null values')
                checks = self._column_checks(action.name, col, action.kind)
                if " NOT NULL" in text and checks:
                    # SQLite cannot add NOT NULL together with a CHECK to a table with rows: NOT NULL becomes a CHECK too
                    text = text.replace(" NOT NULL", "", 1) + \
                        f' CONSTRAINT "notnull:{table}:{action.name}" CHECK ("{action.name}" IS NOT NULL)'
                self._sqlite(text + checks)
                self.meta[table].setdefault("ddl", []).append(
                    ([action.name], text.split(" ADD COLUMN ", 1)[-1] + self._column_checks(action.name, col, action.kind)))
                self.schema[table][action.name] = col
                self._round_triggers(table)
            elif isinstance(action, exp.Drop) and (action.args.get("kind") or "").upper() == "COLUMN":
                name = (action.this or (action.args.get("tables") or [None])[0]).name
                if name not in self.schema[table]:
                    if action.args.get("exists"):
                        continue
                    raise errors.UndefinedColumn(f'column "{name}" of relation "{table}" does not exist')
                for v, q in self.views.items():
                    if any(x.name == table for x in q.find_all(exp.Table)) and any(c.name == name for c in q.find_all(exp.Column)):
                        raise errors.Error(f"cannot drop column {name} of table {table} because other objects depend on it",
                                           "2BP01")
                for when in ("ins", "upd"):
                    self.db.execute(f'DROP TRIGGER IF EXISTS "round_{when}:{table}"')
                for row in self.db.execute("SELECT name, sql FROM sqlite_master WHERE tbl_name = ? AND type = 'index' "
                                           "AND sql IS NOT NULL", (table,)).fetchall():
                    if f'"{name}"' in row[1]:           # PostgreSQL drops the indexes of a dropped column with it
                        self.db.execute(f'DROP INDEX "{row[0]}"')
                try:
                    self._sqlite(f'ALTER TABLE "{table}" DROP COLUMN "{name}"')
                    self.meta[table]["ddl"] = [(o, x) for o, x in self.meta[table].get("ddl", []) if name not in o]
                except errors.Error:
                    self._rebuild_without(table, name)
                del self.schema[table][name]
                if name in self.meta[table]["pk"]:
                    self.meta[table]["pk"] = []
                self.meta[table]["unique"] = {k: v for k, v in self.meta[table]["unique"].items() if name not in k}
                self._round_triggers(table)
            elif isinstance(action, exp.RenameColumn):
                old, new = action.this.name, action.args["to"].name
                if old not in self.schema[table]:
                    raise errors.UndefinedColumn(f'column "{old}" does not exist')
                self._sqlite(f'ALTER TABLE "{table}" RENAME COLUMN "{old}" TO "{new}"')
                self.schema[table] = {(new if k == old else k): v for k, v in self.schema[table].items()}
                for view, query in self.views.items():      # views follow the column; their output names stay
                    names = {t_.alias_or_name for t_ in query.find_all(exp.Table) if t_.name == table}
                    if not names:
                        continue
                    for c in list(query.find_all(exp.Column)):
                        if c.name == old and (not c.table or c.table in names):
                            renamed = exp.Column(this=exp.to_identifier(new), table=c.args.get("table"))
                            if isinstance(c.parent, exp.Select) and c.arg_key == "expressions":
                                c.replace(exp.alias_(renamed, old))
                            else:
                                c.replace(renamed)
            elif isinstance(action, exp.AlterColumn) and (action.args.get("dtype") is not None or "default" in action.args
                                                          or action.args.get("drop") or "allow_null" in action.args):
                self._alter_column(table, action)
            elif isinstance(action, exp.AddConstraint) and len(action.expressions) == 1 and \
                    isinstance(action.expressions[0], exp.Constraint) and len(action.expressions[0].expressions) == 1 \
                    and isinstance(action.expressions[0].expressions[0], exp.CheckColumnConstraint):
                self._add_check(table, action.expressions[0].name, action.expressions[0].expressions[0].this)
            elif isinstance(action, exp.AddConstraint) and all(self._added_key(x) is not None for x in action.expressions):
                for x in action.expressions:
                    self._add_foreign_key(table, x.name if isinstance(x, exp.Constraint) else "", self._added_key(x),
                                          checked=not tree.args.get("not_valid"))
            elif isinstance(action, exp.Drop) and (action.args.get("kind") or "").upper() == "CONSTRAINT" and \
                    self._drop_foreign_key(table, (action.this or (action.args.get("tables") or [None])[0]).name):
                pass
            else:
                raise errors.NotSimulated(f"ALTER TABLE {action.sql(dialect='postgres')[:60]} is not simulated")
        return None, [], -1

    @staticmethod
    def _added_key(x) -> Optional[exp.ForeignKey]:
        """The foreign key of an ADD [CONSTRAINT name] FOREIGN KEY, or None for another constraint."""
        inner = x.expressions[0] if isinstance(x, exp.Constraint) and len(x.expressions) == 1 else x
        return inner if isinstance(inner, exp.ForeignKey) else None

    def _add_foreign_key(self, table: str, label: str, key: exp.ForeignKey, checked: bool = True):
        """ALTER TABLE ... ADD [CONSTRAINT name] FOREIGN KEY: the rows there are checked (not with NOT VALID), then
        every later write."""
        meta = self.meta[table]
        columns = [c.name for c in key.expressions]
        reference = key.args["reference"]
        target = reference.find(exp.Table).name
        self._need(target)
        for c in columns:
            if c not in self.schema[table]:
                raise errors.UndefinedColumn(f'column "{c}" referenced in foreign key constraint does not exist')
        wanted = [i.name for i in reference.this.expressions] if isinstance(reference.this, exp.Schema) else \
            self.meta[target]["pk"]
        for c in wanted:
            if c not in self.schema[target]:
                raise errors.UndefinedColumn(f'column "{c}" referenced in foreign key constraint does not exist')
        if not wanted:
            raise errors.Error(f'there is no primary key for referenced table "{target}"', "42704")
        if len(wanted) != len(columns):
            raise errors.InvalidForeignKey("number of referencing and referenced columns for foreign key disagree")
        keys = [set(self.meta[target]["pk"])] + [
            {c[2] for c in self.db.execute(f'PRAGMA index_info("{row[1]}")')}
            for row in self.db.execute(f'PRAGMA index_list("{target}")').fetchall() if row[2] and not row[4]]
        if set(wanted) not in keys:
            raise errors.InvalidForeignKey(f'there is no unique constraint matching given keys for referenced table "{target}"')
        taken = {name for _, text in meta["ddl"] for name in re.findall(r'CONSTRAINT "([^"]+)"', text)}
        if label in taken:
            raise errors.Error(f'constraint "{label}" for relation "{table}" already exists', "42710")
        if not label:
            base = label = f"{table}_{'_'.join(columns)}_fkey"
            n = 0
            while label in taken or self._fk_text(table, label) is not None:
                n += 1
                label = f"{base}{n}"
        self._creating = None                              # the key belongs to a finished table
        text = f'CONSTRAINT "{label}" ' + self._foreign_key(key, meta)
        (sql,) = self.db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
        self._table_text(table, sql[:sql.rindex(")")] + ", " + text + ")")
        if checked and self.db.execute(f'PRAGMA foreign_key_check("{table}")').fetchone():
            raise errors.ForeignKeyViolation(f'insert or update on table "{table}" violates foreign key constraint "{label}"')
        meta["ddl"].append((sorted(columns), text))

    def _table_text(self, table: str, sql: str):
        """Give a table another CREATE TABLE text with the same columns, without copying its rows: SQLite's own way
        (sqlite.org/lang_altertable.html, 7) to change constraints that do not change what is stored."""
        self.db.execute("PRAGMA writable_schema = ON")
        try:
            self.db.execute("UPDATE sqlite_master SET sql = ? WHERE type = 'table' AND name = ?", (sql, table))
            self.db.execute('CREATE TABLE "pg_touch" (x)')     # marks the schema as changed, so a rollback reads it again
            self.db.execute('DROP TABLE "pg_touch"')
        finally:
            self.db.execute("PRAGMA writable_schema = RESET")  # reads the new text

    def _fk_text(self, table: str, label: str) -> Optional[tuple]:
        """(index in meta["ddl"], the text of the foreign key) of the constraint with this name, or None."""
        for i, (owners, text) in enumerate(self.meta[table].get("ddl", [])):
            if text.startswith(f'CONSTRAINT "{label}" FOREIGN KEY'):
                return i, text
            unnamed = re.match(r"FOREIGN KEY \(([^)]*)\)", text)
            if unnamed and "_".join([table, *re.findall(r'"([^"]+)"', unnamed.group(1)), "fkey"]) == label:
                return i, text
            inline = re.search(r' REFERENCES "[^"]+" \("[^"]+"\)( (ON (DELETE|UPDATE) (CASCADE|SET NULL|SET DEFAULT|RESTRICT|'
                               r"NO ACTION)|(NOT )?DEFERRABLE|INITIALLY (DEFERRED|IMMEDIATE)))*", text, re.I)
            if inline and text.startswith('"') and f"{table}_{owners[0]}_fkey" == label:
                return i, inline.group()
        return None

    def _drop_foreign_key(self, table: str, label: str) -> bool:
        """ALTER TABLE ... DROP CONSTRAINT of a foreign key; False when the table has no foreign key of that name."""
        found = self._fk_text(table, label)
        if found is None:
            return False
        i, text = found
        meta = self.meta[table]
        owners, whole = meta["ddl"][i]
        (sql,) = self.db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
        gone = text if text != whole else ", " + text
        if sql.count(gone) != 1:
            raise errors.NotSimulated(f"dropping the constraint {label} is not simulated for this table")
        self._table_text(table, sql.replace(gone, ""))
        if text == whole:
            del meta["ddl"][i]
        else:
            meta["ddl"][i] = (owners, whole.replace(text, ""))
        target = re.search(r'REFERENCES "([^"]+)"', text).group(1)
        meta["fks"].remove(target)
        return True

    def _alter_column(self, table: str, action):
        """ALTER COLUMN ... TYPE [USING], SET/DROP DEFAULT, SET/DROP NOT NULL: the table is built again with the
        column's new text, its values converted while they are copied."""
        name = action.this.name
        if name not in self.schema[table]:
            raise errors.UndefinedColumn(f'column "{name}" of relation "{table}" does not exist')
        old = self.schema[table][name]
        meta = self.meta[table]
        ddl = meta.get("ddl") or []
        at = next((i for i, (o, x) in enumerate(ddl) if list(o) == [name] and x.startswith(f'"{name}"')), None)
        if at is None:
            raise errors.NotSimulated(f"ALTER COLUMN of {table}.{name} is not simulated")
        col, value = old, exp.column(name)
        if action.args.get("dtype") is not None:
            col = datatype(action.args["dtype"])
            col.notnull, col.default = old.notnull, old.default
            using = action.args.get("using")
            if not using and old.kind == SPARSEVEC and col.kind.startswith("array:"):
                raise errors.DatatypeMismatch(f'column "{name}" cannot be cast automatically to type '
                                              f'{action.args["dtype"].sql(dialect="postgres").lower()}')
            value = using.copy() if using else exp.Cast(this=exp.column(name), to=action.args["dtype"].copy())
        elif "allow_null" in action.args:
            if action.args.get("allow_null") is False:
                if self.db.execute(f'SELECT 1 FROM "{table}" WHERE "{name}" IS NULL LIMIT 1').fetchone():
                    raise errors.NotNullViolation(f'column "{name}" of relation "{table}" contains null values')
                old.notnull = True
            else:
                old.notnull = False
        elif action.args.get("drop"):
            old.default = None
        else:
            default = action.args["default"]
            if (old.kind in VECTOR_KINDS) and isinstance(default, exp.Literal) and default.is_string:
                default = exp.Literal.string(pgvector.convert(default.name, "text", old.kind, None))
            old.default = default.sql(dialect="postgres")
        text = f'"{name}" {affinity(col)}'
        if col.declared.startswith("ENUM:"):
            text += self._enum_column(name, col)
        elif col.kind in VECTOR_KINDS or col.kind == BIT:
            text += self._vector_column(name, col)
        elif col.kind == TEXT:
            text += " COLLATE pg_locale"
        if col.notnull:
            text += " NOT NULL"
        if col.default:
            text += " DEFAULT (" + self._default_expr(sqlglot.parse_one(col.default, read="postgres"), col) + ")"
        text += self._column_checks(name, col, action.args.get("dtype") or exp.DataType.build("text"))
        keep = list(ddl)
        keep[at] = ([name], text)
        made = meta.get("generated", {})
        names = [c for c in self.schema[table] if c not in made]
        picks = [value.copy() if c == name else exp.column(c) for c in names]
        source = self._to_sqlite(exp.select(*picks).from_(exp.to_table(table)), {table: table})
        self._rebuild(table, keep, ", ".join(f'"{c}"' for c in names), source)
        self.schema[table][name] = col
        self._round_triggers(table)

    def _add_check(self, table: str, name: str, cond):
        """ALTER TABLE ... ADD CONSTRAINT name CHECK (cond): the rows there are checked first; later writes are checked
        by triggers (SQLite cannot add a CHECK to a table)."""
        probe = exp.select("1").from_(exp.to_table(table)).where(exp.Not(this=exp.Paren(this=cond.copy()))).limit(1)
        if self._sqlite(self._to_sqlite(probe, {table: table})).fetchone():
            raise errors.CheckViolation(f'check constraint "{name}" of relation "{table}" is violated by some row')
        guarded = cond.copy()
        for c in guarded.find_all(exp.Column):
            c.set("table", exp.to_identifier("new"))
        test = self._expr(guarded, {"new": table})
        for when in ("INSERT", "UPDATE"):
            self._sqlite(f'CREATE TRIGGER "check:{name}:{when}" BEFORE {when} ON "{table}" WHEN NOT ({test}) '
                         f"BEGIN SELECT RAISE(ABORT, 'CHECK constraint failed: {name}'); END")

    # -- queries
    def _unnest(self, tree):
        """unnest(array) [WITH ORDINALITY] [AS u(value [, ordinality])], in FROM or a LATERAL join: SQLite's json_each
        over the array (arrays are JSON text in the engine); the value is json_each's value, the ordinality its key
        plus one, and both keep the names PostgreSQL gives them."""
        for node in list(tree.find_all(exp.Unnest)):
            holder = node.parent
            lateral = isinstance(holder, exp.Lateral)
            if not (lateral or isinstance(holder, (exp.From, exp.Join))) or len(node.expressions) != 1:
                continue
            alias = holder.args.get("alias") if lateral else node.args.get("alias")
            cols = [c.name for c in (alias.args.get("columns") or [])] if alias is not None else []
            name = alias.name if alias is not None and alias.name else "unnest"
            offset = node.args.get("offset")
            value = cols[0] if cols else name
            ordinal = offset.name if isinstance(offset, exp.Identifier) else (cols[1] if len(cols) > 1 else
                                                                                 ("ordinality" if offset else None))
            array = node.expressions[0]
            kind = Typer(self.schema, self._sources(tree)).of(array)[0] or ""
            element = kind[6:] if isinstance(kind, str) and kind.startswith("array:") else None
            table = exp.Table(this=exp.Anonymous(this="json_each", expressions=[array.copy()]),
                              alias=exp.TableAlias(this=exp.to_identifier(name)))
            table.meta["pgcols"] = {"value": Column(element if element not in (None, "None") else TEXT),
                                    "key": Column(INT)}
            (holder if lateral else node).replace(table)
            for c in list(tree.find_all(exp.Column)):
                if c.table not in ("", name) or c.name not in (value, ordinal):
                    continue
                if c.table == "" and any(c.name in self.schema.get(s, {}) for s in self._sources(tree).values()
                                         if isinstance(s, str)):
                    continue                                # a column of a table, not of the unnest
                if c.name == value:
                    made = exp.column("value", table=name)
                else:
                    made = exp.Paren(this=exp.Add(this=exp.column("key", table=name), expression=exp.Literal.number(1)))
                    made.meta["pgtype"] = (INT, None)
                if isinstance(c.parent, exp.Select) and c.arg_key == "expressions":
                    c.replace(exp.alias_(made, c.name))
                else:
                    c.replace(made)
            for sel in tree.find_all(exp.Select):          # SELECT * over an unnest: its own columns, not json_each's
                if any(isinstance(s, exp.Star) for s in sel.expressions) and not sel.args.get("joins") and \
                        isinstance((sel.args.get("from_") or exp.From()).this, exp.Table) and \
                        sel.args["from_"].this.alias == name:
                    picks = [exp.alias_(exp.column("value", table=name), value)]
                    if ordinal:
                        picks.append(exp.alias_(exp.Paren(this=exp.Add(this=exp.column("key", table=name),
                                                                       expression=exp.Literal.number(1))), ordinal))
                    sel.set("expressions", picks)
        return tree

    def _sources(self, tree) -> dict:
        sources = {}
        for t in tree.find_all(exp.Table):
            if t.name in self.schema:
                sources[t.alias or t.name] = t.name
            elif "pgcols" in t.meta:                    # unnest(...) as json_each: its columns and their types
                sources[t.alias] = t.meta["pgcols"]
        return sources

    def _expr(self, e, sources: dict) -> str:
        """One expression as SQLite SQL."""
        wrapper = exp.select(e.copy())
        return self._to_sqlite(wrapper, sources)[len("SELECT "):]

    @staticmethod
    def _windowed(select):
        """A SELECT with DISTINCT ON or FETCH ... WITH TIES inside another statement, as a query over a numbered
        (or ranked) inner SELECT; None for any other SELECT."""
        distinct = select.args.get("distinct")
        on = distinct.args.get("on") if distinct is not None else None
        limit = select.args.get("limit")
        ties = isinstance(limit, exp.Fetch) and (limit.args.get("limit_options") is not None and
                                                 limit.args["limit_options"].args.get("with_ties"))
        if on is None and not ties:
            return None
        names = [colname(s) for s in select.expressions]
        aliases = {s.alias: s.this for s in select.expressions if isinstance(s, exp.Alias)}
        order = select.args.get("order")
        keys = [exp.Ordered(this=(aliases.get(o.this.name, o.this) if isinstance(o.this, exp.Column) and not o.this.table
                                  else o.this).copy(), desc=o.args.get("desc"), nulls_first=o.args.get("nulls_first"))
                for o in (order.expressions if order is not None else [])]
        inner = select.copy()
        for key in ("distinct", "order", "limit", "offset"):
            inner.set(key, None)
        inner.set("expressions", [exp.alias_((s.this if isinstance(s, exp.Alias) else s).copy(), n)
                                  for s, n in zip(select.expressions, names)])
        window = {"order": exp.Order(expressions=[k.copy() for k in keys])} if keys else {}
        if on is not None:
            parts = list(on.expressions) if isinstance(on, exp.Tuple) else [on]
            parts = [aliases.get(p.name, p) if isinstance(p, exp.Column) and not p.table else p for p in parts]
            inner.append("expressions", exp.alias_(exp.Window(this=exp.RowNumber(), partition_by=[p.copy() for p in parts],
                                                              **window), "pg_rn"))
            test = exp.EQ(this=exp.column("pg_rn"), expression=exp.Literal.number(1))
        else:
            inner.append("expressions", exp.alias_(exp.Window(this=exp.Rank(), **window), "pg_rk"))
            test = exp.LTE(this=exp.column("pg_rk"), expression=limit.args["count"].copy())
        for i, k in enumerate(keys):                  # the sort keys travel as hidden columns
            inner.append("expressions", exp.alias_(k.this.copy(), f"pg_o{i}"))
        outer = exp.select(*[exp.column(n) for n in names]).from_(
            exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier("pg_w")))).where(test)
        if keys:
            outer.set("order", exp.Order(expressions=[exp.Ordered(this=exp.column(f"pg_o{i}"), desc=k.args.get("desc"),
                                                                   nulls_first=k.args.get("nulls_first"))
                                                      for i, k in enumerate(keys)]))
        if not ties and limit is not None:
            outer.set("limit", limit.copy())
        if select.args.get("offset") is not None:
            outer.set("offset", select.args["offset"].copy())
        return outer

    def _to_sqlite(self, tree, sources: Optional[dict] = None) -> str:
        tree = tree.copy()
        for sel in list(tree.find_all(exp.Select)):
            if sel is not tree:
                made = self._windowed(sel)
                if made is not None:
                    sel.replace(made)
        for cte in tree.find_all(exp.CTE):
            pass
        typer = Typer(self.schema, sources if sources is not None else self._sources(tree))

        def call(name: str, *args):
            return exp.Anonymous(this=name, expressions=list(args))

        def text_of(kind):
            return exp.Literal.string(kind or "")

        def width(e) -> int:
            """Bits of an integer expression: 15, 31 or 63."""
            while isinstance(e, (exp.Paren, exp.Neg)):
                e = e.this
            if "pgbits" in e.meta:
                return e.meta["pgbits"]
            if isinstance(e, exp.Column):
                col = typer.column(e)
                return {"SMALLINT": 15, "SMALLSERIAL": 15, "BIGINT": 63, "BIGSERIAL": 63}.get(col.declared if col else "", 31) \
                    if col is not None and col.declared else 63
            if isinstance(e, exp.Literal) and not e.is_string and e.name.isdigit():
                return 31 if int(e.name) < 2 ** 31 else 63
            if isinstance(e, exp.Anonymous) and e.name in ("pg_to_smallint", "pg_to_int", "pg_to_bigint"):
                return {"pg_to_smallint": 15, "pg_to_int": 31, "pg_to_bigint": 63}[e.name]
            return 63

        def typed(e):
            while isinstance(e, exp.Order):
                e = e.this
            k, s = typer.of(e)
            return call("pg_to_jsonb", e, text_of(str(k)), exp.Literal.number(s if isinstance(s, int) and s >= 0 else -1))

        def aggregate_order(inner):
            """value, a text that says DISTINCT and the direction of every ORDER BY key, and the keys."""
            spec, keys = "", []
            if isinstance(inner, exp.Order):
                for o in inner.expressions:
                    desc, first = bool(o.args.get("desc")), o.args.get("nulls_first")
                    first = desc if first is None else bool(first)
                    spec += ("D" if first else "d") if desc else ("A" if first else "a")
                    keys.append(o.this)
                inner = inner.this
            if isinstance(inner, exp.Distinct):
                spec = "!" + spec
                inner = inner.expressions[0]
            return inner, exp.Literal.string(spec), keys

        def as_json(e):
            return call("pg_jsonb", e) if isinstance(e, exp.Literal) and e.is_string else e

        def ordering(e):
            if isinstance(e, exp.Order):
                first = e.expressions[0]
                return first.this, exp.Literal.number(-1 if first.args.get("desc") else 1)
            return exp.Null(), exp.Literal.number(0)

        def rewrite_json(node):
            if isinstance(node, (exp.JSONExtract, exp.JSONExtractScalar)):
                path, out = node.expression, node.this
                keys = [exp.Literal.string(p.this) if isinstance(p, exp.JSONPathKey) else exp.Literal.number(p.this)
                        for p in path.expressions[1:]] if isinstance(path, exp.JSONPath) else [path]
                for i, key in enumerate(keys):
                    last = isinstance(node, exp.JSONExtractScalar) and i == len(keys) - 1
                    out = call("pg_json_get", out, key, exp.Literal.number(1 if last else 0))
                return out
            if isinstance(node, (exp.JSONBExtract, exp.JSONBExtractScalar)):
                return call("pg_json_path", node.this, node.expression,
                            exp.Literal.number(1 if isinstance(node, exp.JSONBExtractScalar) else 0))
            if isinstance(node, exp.ArrayContainsAll) and typer.of(node.this)[0] in (JSON, JSONB):
                return call("pg_jsonb_contains", as_json(node.this), as_json(node.expression))
            if isinstance(node, exp.JSONBContainsTopKey):
                return call("pg_jsonb_exists", node.this, node.expression)
            if isinstance(node, exp.DPipe) and JSONB in (typer.of(node.this)[0], typer.of(node.expression)[0]):
                return call("pg_jsonb_concat", as_json(node.this), as_json(node.expression))
            if isinstance(node, exp.Sub) and typer.of(node.this)[0] == JSONB:
                return call("pg_jsonb_delete", node.this, node.expression)
            if isinstance(node, exp.JSONArrayAgg):
                return call("pg_json_agg", typed(node.this), *ordering(node.this))
            if isinstance(node, exp.JSONBObjectAgg):
                return call("pg_json_object_agg", node.this, typed(node.expression), *ordering(node.expression))
            if isinstance(node, exp.Anonymous) and node.name.lower() == "pg_sj_serialize" and len(node.expressions) == 2:
                kind = typer.of(node.expressions[1])[0]
                return call("pg_sj_serialize", node.expressions[0], node.expressions[1], exp.Literal.string(str(kind)))
            if isinstance(node, exp.Anonymous) and node.name.lower() in JSON_FUNCTIONS:
                name, args = node.name.lower(), list(node.expressions)
                if name == "jsonb_set":
                    return call("pg_jsonb_set", args[0], args[1], as_json(args[2]), *args[3:])
                if name in ("jsonb_build_object", "json_build_object"):
                    return call("pg_json_build_object", *[a if i % 2 == 0 else typed(a) for i, a in enumerate(args)])
                if name in ("jsonb_build_array", "json_build_array"):
                    return call("pg_json_build_array", *[typed(a) for a in args])
                if name in ("to_jsonb", "to_json"):
                    return typed(args[0])
                if name in ("jsonb_agg", "json_agg"):
                    return call("pg_json_agg", typed(args[0]), *ordering(args[0]))
                if name in ("jsonb_typeof", "json_typeof"):
                    return call("pg_json_typeof", args[0])
                if name in ("jsonb_array_length", "json_array_length"):
                    return call("pg_json_array_length", args[0])
                if name == "pg_typeof":
                    kind = typer.of(args[0])[0]
                    return exp.Literal.string(TYPENAME.get(kind, "unknown"))
                if name == "row_to_json":
                    alias = args[0].name if isinstance(args[0], exp.Column) else ""
                    source = typer.sources.get(alias)
                    cols = self.schema.get(source, {}) if isinstance(source, str) else (source or {})
                    if not cols:
                        raise errors.NotSimulated("row_to_json of this argument is not simulated")
                    parts = []
                    for cname, col in cols.items():
                        scale = col.scale if isinstance(col.scale, int) and col.scale >= 0 else -1
                        parts += [exp.Literal.string(cname), call("pg_to_jsonb", exp.column(cname, table=alias),
                                                                  text_of(str(col.kind)), exp.Literal.number(scale))]
                    return call("pg_json_build_object", *parts)
            return None

        def is_array(x):
            k = typer.of(x)[0]
            return isinstance(k, str) and k.startswith("array:")

        def rewrite_array(node):
            """Subscripts, @> <@ &&, = ANY(array) and the array functions over arrays kept as JSON lists."""
            if isinstance(node, exp.Bracket) and is_array(node.this) and len(node.expressions) == 1 \
                    and not isinstance(node.expressions[0], exp.Slice):
                index = node.expressions[0]
                if isinstance(index, exp.Literal) and not index.is_string and node.args.get("source_offset") is None:
                    # sqlglot before 30.41 made a literal 0-based; since then it keeps the number and sets source_offset
                    index = exp.Literal.number(int(index.name) + 1)
                return call("pg_array_get", node.this, index)
            pairs = {exp.ArrayContainsAll: ("pg_array_contains", False), exp.ArrayContainedBy: ("pg_array_contains", True),
                     exp.ArrayOverlaps: ("pg_array_overlaps", False)}
            if type(node) in pairs and (is_array(node.this) or is_array(node.expression)):
                name, flip = pairs[type(node)]
                return call(name, *((node.expression, node.this) if flip else (node.this, node.expression)))
            if isinstance(node, exp.EQ) and isinstance(node.expression, exp.Any) and is_array(node.expression.this):
                return call("pg_array_any", node.this, node.expression.this)
            right = node.expression if isinstance(node, exp.NEQ) else None
            if isinstance(right, exp.Anonymous) and right.name.upper() == "ALL" and len(right.expressions) == 1 \
                    and is_array(right.expressions[0]):                   # x <> ALL(array column)
                return call("pg_array_all_ne", node.this, right.expressions[0])
            if isinstance(right, exp.All) and is_array(right.this):
                return call("pg_array_all_ne", node.this, right.this)
            if isinstance(node, exp.Ordered) and is_array(node.this):       # arrays sort element by element
                node.set("this", call("pg_array_sortkey", node.this))   # (then NULLS ordering below, as for any key)
            if isinstance(node, exp.ArrayPrepend):
                return call("pg_array_prepend", node.this, node.expression)
            if isinstance(node, exp.Anonymous) and node.name.lower() == "array_positions" and len(node.expressions) == 2:
                return call("pg_array_positions", *node.expressions)
            simple = {exp.ArrayAppend: "pg_array_append", exp.ArrayRemove: "pg_array_remove",
                      exp.ArrayPosition: "pg_array_position", exp.ArrayConcat: "pg_array_concat"}
            if type(node) in simple:
                rest = node.expressions if isinstance(node, exp.ArrayConcat) else [node.expression]
                return call(simple[type(node)], node.this, *rest)
            if isinstance(node, exp.ArrayToString):
                boolean = typer.of(node.this)[0] == f"array:{BOOL}"      # SQLite keeps booleans as 1 and 0
                return call("pg_array_to_string_bool" if boolean else "pg_array_to_string", node.this, node.expression,
                            *([node.args["null"]] if node.args.get("null") is not None else []))
            if isinstance(node, exp.ArraySize) and node.args.get("expression") is None:    # cardinality(a)
                return call("pg_cardinality", node.this)
            return None

        wide = numerics.Wide(typer, width)

        def rewrite(node):
            done = binary.rewrite(node, typer.of, call, TYPENAME) or numerics.rewrite(node, wide, call)
            if done is not None:
                return done
            done = rewrite_array(node)
            if done is not None:
                return done
            done = self._vector_rewrite(node, typer, call)
            if done is not None:
                return done
            done = rewrite_json(node)
            if done is not None:
                return done
            if isinstance(node, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
                for side, other in (("this", "expression"), ("expression", "this")):
                    col = typer.column(node.args[side]) if isinstance(node.args[side], exp.Column) else None
                    lit = node.args[other]
                    if col is not None and col.declared.startswith("ENUM:") and isinstance(lit, exp.Literal) and \
                            lit.is_string:                    # the text becomes a label of the enum, checked
                        node.set(other, call("pg_enum", lit.copy(), exp.Literal.string(col.declared[5:])))
            if isinstance(node, exp.In) and isinstance(node.this, exp.Column):
                col = typer.column(node.this)
                if col is not None and col.declared.startswith("ENUM:"):
                    node.set("expressions", [call("pg_enum", x.copy(), exp.Literal.string(col.declared[5:]))
                                             if isinstance(x, exp.Literal) and x.is_string else x for x in node.expressions])
            if isinstance(node, exp.Anonymous) and node.name.lower() == "pg_to_base_typed":
                arg, base = node.expressions
                bits = width(arg) if typer.of(arg)[0] == INT else 31
                label = node.meta.get("pgname") or ("to_bin" if base.name == "2" else "to_oct")
                if bits == 15:
                    raise errors.Error(f"function {label}(smallint) is not unique", "42725")
                out = call("pg_to_base", arg, base, exp.Literal.number(64 if bits == 63 else 32))
                out.meta.update(node.meta)
                return out
            if isinstance(node, (exp.Neg, exp.Abs)) and typer.of(node.this)[0] == INT and width(node.this) < 63 and \
                    not isinstance(node.this.unnest(), exp.Literal):
                # -(-32768)::smallint and abs() of it do not fit the type
                checked = call("pg_int_range", node.copy(), exp.Literal.number(width(node.this)))
                checked.meta["pgbits"] = width(node.this)
                return checked
            if isinstance(node, exp.Is) and isinstance(node.this, exp.Tuple) and isinstance(node.expression, exp.Null):
                # a row IS NULL when every field is; IS NOT NULL when none is (so both can be false)
                parts = [exp.Is(this=x.copy(), expression=exp.Null(), negate=bool(node.args.get("negate")))
                         for x in node.this.expressions]
                both = parts[0]
                for x in parts[1:]:
                    both = exp.And(this=both, expression=x)
                return exp.Paren(this=both)
            if isinstance(node, exp.Div):
                (ka, _), (kb, _) = typer.of(node.this), typer.of(node.expression)
                kind = "int" if ka == INT and kb == INT else "float" if FLOAT in (ka, kb) else "num"
                divisor = node.expression.unnest()
                if isinstance(divisor, exp.Literal) and divisor.is_number and float(divisor.this) == 0 and \
                        isinstance(node.this.unnest(), exp.Literal) and _folded(node):
                    raise errors.DivisionByZero("division by zero")      # constants are folded before any row is read
                quotient = call("pg_div", node.this, node.expression, exp.Literal.string(kind))
                if kind == "int":                                         # INT_MIN / -1 does not fit
                    return call("pg_int_range", quotient, exp.Literal.number(max(width(node.this), width(node.expression))))
                return quotient
            if isinstance(node, (exp.Min, exp.Max)) and typer.of(node.this)[0] == UUID:
                raise errors.UndefinedFunction(f"function {'min' if isinstance(node, exp.Min) else 'max'}(uuid) does not "
                                               "exist")
            if isinstance(node, exp.Nullif) and isinstance(node.expression, exp.Cast) and \
                    typer.of(node.this)[0] == INT and typer.of(node.expression)[0] == TEXT:
                raise errors.UndefinedFunction("operator does not exist: integer = text")
            if isinstance(node, (exp.Add, exp.Sub)) and typer.of(node)[0] == NUM and \
                    isinstance(typer.of(node)[1], int) and typer.of(node)[1] < 0:
                exact = self._exact_sum(node, call)
                if exact is not None:
                    return exact
            if isinstance(node, exp.Mod):
                return call("pg_mod", node.this, node.expression)
            if isinstance(node, (exp.Add, exp.Sub, exp.Mul)) and typer.of(node.this)[0] == INT and typer.of(node.expression)[0] == INT:
                bits = max(width(node.this), width(node.expression))
                if bits < 63 or True:
                    checked = call("pg_int_range", node.copy(), exp.Literal.number(bits))
                    checked.meta["pgbits"] = bits
                    return checked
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
                    if isinstance(side, exp.Anonymous) and side.name.startswith("pg_json") and mine == TEXT \
                            and isinstance(other, exp.Literal) and not other.is_string:
                        raise errors.UndefinedFunction("operator does not exist: text = integer")
                    if isinstance(side, exp.Column) and mine == BOOL and theirs in (INT, NUM, FLOAT):
                        raise errors.UndefinedFunction("operator does not exist: boolean = " + TYPENAME[theirs])
                    if isinstance(side, exp.Column) and mine == TEXT and theirs in (INT, NUM, FLOAT) and not isinstance(other, exp.Literal):
                        raise errors.UndefinedFunction("operator does not exist: text = integer")
                    if isinstance(side, exp.Column) and mine == TEXT and isinstance(other, exp.Literal) and not other.is_string:
                        raise errors.UndefinedFunction("operator does not exist: text = integer")
                    if isinstance(side, exp.Literal) and side.is_string and theirs in (INT, NUM, FLOAT):
                        node.set(key, call("pg_to_int" if theirs == INT else "pg_to_numeric", side))
                    elif mine == DATE and theirs in (TS, TSTZ):
                        node.set(key, call("pg_to_timestamp", side))
            if isinstance(node, (exp.Add, exp.Sub)):
                (ka, _), (kb, _) = typer.of(node.this), typer.of(node.expression)
                if ka == INTERVAL and (kb == INTERVAL or isinstance(node.expression, exp.Interval)):
                    other = node.expression
                    if isinstance(other, exp.Interval):          # interval arithmetic in seconds
                        spec = other.this.name + (" " + other.args["unit"].name if other.args.get("unit") else "")
                        other = exp.Literal.number(modern.interval_seconds(spec))
                    return call("pg_interval_arith", node.this, other, exp.Literal.number(1 if isinstance(node, exp.Add) else -1))
                if ka in (TS, TSTZ) and kb in (TS, TSTZ, DATE) and isinstance(node, exp.Sub):
                    return call("pg_ts_diff", node.this, node.expression)
                if ka == TIME and kb == TIME and isinstance(node, exp.Sub):          # TIME - TIME is an interval
                    return call("pg_time_diff", node.this, node.expression)
                if ka == TIME and isinstance(node.expression, exp.Interval):          # the clock wraps at midnight
                    unit = node.expression.args.get("unit")
                    spec = node.expression.this.name + (" " + unit.name if unit else "")
                    return call("pg_time_add" if isinstance(node, exp.Add) else "pg_time_sub", node.this,
                                exp.Literal.string(spec))
                if isinstance(node.expression, exp.Interval):
                    unit = node.expression.args.get("unit")
                    spec = node.expression.this.name + (" " + unit.name if unit else "")
                    return call("pg_add_interval" if isinstance(node, exp.Add) else "pg_sub_interval", node.this,
                                exp.Literal.string(spec))
                if ka in (DATE, TS, TSTZ) and kb == INTERVAL and not isinstance(node.expression, exp.Interval):
                    return call("pg_add_seconds", node.this, node.expression, exp.Literal.number(1 if isinstance(node, exp.Add) else -1))
                if ka == DATE and kb == INT:
                    amount = node.expression if isinstance(node, exp.Add) else exp.Neg(this=node.expression)
                    return call("pg_date_add", node.this, amount)
                if ka == DATE and kb == DATE and isinstance(node, exp.Sub):
                    return call("pg_date_diff", node.this, node.expression)
            if isinstance(node, exp.Uuid):
                return call("gen_random_uuid")
            if isinstance(node, exp.CurrentSchema):
                return exp.Literal.string("public")
            if type(node).__name__ in ("CurrentDatabase", "CurrentCatalog"):
                return exp.Literal.string("postgres")
            if isinstance(node, exp.ArrayAgg):
                value, spec, keys = aggregate_order(node.this)
                return call("pg_array_agg", value, spec, *keys)
            if isinstance(node, exp.Array):
                holder = node.parent
                while isinstance(holder, exp.Paren):
                    holder = holder.parent
                if not isinstance(holder, (exp.Any, exp.All)) and not (
                        isinstance(holder, exp.Anonymous) and holder.name.upper() in ("ALL", "ANY", "SOME")):
                    return call("pg_array", *node.expressions)
            if isinstance(node, exp.Anonymous) and node.name.lower() in ("array_length", "cardinality"):
                return call("pg_array_length", node.expressions[0])
            if isinstance(node, exp.ArraySize):
                return call("pg_array_length", node.this)
            if isinstance(node, exp.AtTimeZone):
                return call("pg_at_time_zone", node.this, node.args["zone"], text_of(typer.of(node.this)[0]))
            if isinstance(node, (exp.EQ, exp.NEQ, exp.LT, exp.GT, exp.LTE, exp.GTE)):
                sides = (node.this, node.expression)
                if all(typer.of(x)[0] in (NUM, INT) for x in sides) and any(typer.of(x)[0] == NUM for x in sides):
                    for key, x in (("this", node.this), ("expression", node.expression)):
                        if isinstance(x, (exp.Add, exp.Sub, exp.Mul, exp.Paren, exp.Anonymous)) and typer.of(x)[0] == NUM:
                            node.set(key, call("pg_num15", x))
            if isinstance(node, exp.Anonymous) and node.name.upper() == "ROW":
                return exp.Tuple(expressions=list(node.expressions))
            if isinstance(node, exp.In) and isinstance(node.this, exp.Tuple) and node.expressions \
                    and all(isinstance(x, exp.Tuple) for x in node.expressions):
                tests = [exp.EQ(this=node.this.copy(), expression=x) for x in node.expressions]
                both = tests[0]
                for extra in tests[1:]:
                    both = exp.Or(this=both, expression=extra)
                return exp.Paren(this=both)
            if isinstance(node, (exp.EQ, exp.NEQ, exp.LT, exp.GT, exp.LTE, exp.GTE)):
                for side, other in (("this", "expression"), ("expression", "this")):
                    a, b = node.args.get(side), node.args.get(other)
                    if isinstance(a, exp.Column) and typer.of(a)[0] == UUID and isinstance(b, exp.Literal) and b.is_string:
                        node.set(other, call("pg_uuid", b))
            if isinstance(node, exp.NEQ) and (isinstance(node.expression, exp.All) or (
                    isinstance(node.expression, exp.Anonymous) and node.expression.name.upper() == "ALL")):
                inner = node.expression.this if isinstance(node.expression, exp.All) else node.expression.expressions[0]
                while isinstance(inner, exp.Paren):
                    inner = inner.this
                if isinstance(inner, exp.Array):
                    return exp.Not(this=exp.In(this=node.this, expressions=list(inner.expressions)))
            if isinstance(node, exp.Subquery) and not node.alias and isinstance(node.this, exp.Select) \
                    and len(node.this.selects) == 1 and node.parent is not None and not isinstance(
                        node.parent, (exp.From, exp.Join, exp.In, exp.Exists, exp.SetOperation, exp.CTE, exp.Insert, exp.With,
                                      exp.Subquery, exp.Any, exp.All, exp.Create, exp.Table, exp.Lateral, exp.Values)):
                inner = node.this
                first = inner.selects[0]
                limit = inner.args.get("limit")
                one_row = (limit is not None and limit.expression.name == "1") or (
                    inner.args.get("group") is None and first.find(exp.AggFunc) is not None)
                if not one_row and not isinstance(first, exp.Star):
                    inner.set("expressions", [exp.alias_(first.this if isinstance(first, exp.Alias) else first, "_v")])
                    holder = exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier("_q")))
                    return exp.Subquery(this=exp.Select(expressions=[call("pg_scalar", exp.column("_v"))],
                                                        from_=exp.From(this=holder)))
            if isinstance(node, (exp.Cast, exp.TryCast)):
                col = datatype(node.to)
                source, _ = typer.of(node.this)
                if col.kind == UUID:
                    return call("pg_uuid", node.this)
                if col.kind == TIME:
                    return call("pg_to_time", node.this)
                if col.kind == INTERVAL:                      # intervals are kept as seconds
                    return call("pg_to_interval", node.this)
                if col.kind.startswith("array:"):
                    return call("pg_to_array", node.this)
                if col.kind in (JSON, JSONB):
                    return call("pg_jsonb" if col.kind == JSONB else "pg_json", node.this)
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
                    return call("pg_to_timestamptz" if col.kind == TSTZ else "pg_to_timestamp", node.this)
                inner = node.this
                if col.kind == TEXT and isinstance(inner, exp.Anonymous) and inner.name.lower() == "pg_to_numeric" and \
                        inner.expressions and isinstance(inner.expressions[0], exp.Literal) and inner.expressions[0].is_string \
                        and re.fullmatch(r"\s*[+-]?\d+\.\d+\s*", inner.expressions[0].name) and not node.to.expressions:
                    return exp.Literal.string(inner.expressions[0].name.strip())   # '1.000'::numeric::text keeps its scale
                if col.kind == TEXT:
                    as_text = call("pg_to_text", node.this, text_of(source))
                    if col.length is not None:              # a cast to varchar(n) cuts the value off without an error
                        return exp.Substring(this=as_text, start=exp.Literal.number(1), length=exp.Literal.number(col.length))
                    return as_text
            if isinstance(node, exp.Extract):
                return call("pg_extract", exp.Literal.string(node.name), node.expression)
            if isinstance(node, exp.Anonymous) and node.name.lower() == "pg_to_char_raw" and len(node.expressions) == 2:
                return call("pg_to_char", node.expressions[0], node.expressions[1], text_of(str(typer.of(node.expressions[0])[0])))
            if isinstance(node, exp.Anonymous) and node.name.lower() == "substr" and len(node.expressions) in (2, 3):
                return call("pg_substring", *node.expressions, *([exp.Null()] if len(node.expressions) == 2 else []))
            if isinstance(node, exp.Avg) and isinstance(node.this, exp.Column) and typer.of(node.this)[0] == INT \
                    and not isinstance(node.parent, (exp.Window, exp.Filter)) and not node.find(exp.Distinct):
                return call("pg_avg_int", node.this)         # the exact quotient, not SQLite's float
            if isinstance(node, exp.Sum) and isinstance(node.this, exp.Column) and typer.of(node.this)[0] == INT \
                    and width(node.this) == 63 and not isinstance(node.parent, (exp.Window, exp.Filter)):
                return call("pg_sum_big", node.this)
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
            if isinstance(node, (exp.Left, exp.Right)):     # keywords in SQLite 3.40
                return call("pg_left" if isinstance(node, exp.Left) else "pg_right", node.this, node.expression)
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
            if isinstance(node, exp.Offset) and isinstance(node.expression, exp.Null):
                return exp.Offset(expression=exp.Literal.number(0))
            if isinstance(node, exp.Limit) and isinstance(node.expression, exp.Neg):
                raise errors.Error("LIMIT must not be negative", "2201W")
            if isinstance(node, (exp.LT, exp.GT, exp.LTE, exp.GTE)) and typer.of(node.this)[0] == TEXT \
                    and typer.of(node.expression)[0] == TEXT and not node.find(exp.Column):
                node.set("expression", exp.Collate(this=node.expression, expression=exp.to_identifier("pg_locale")))
            if isinstance(node, exp.GroupConcat):
                value, spec, keys = aggregate_order(node.this)
                return call("pg_string_agg", value, node.args.get("separator") or exp.Literal.string(","), spec, *keys)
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
            named = conflict.args.get("constraint")
            if named is not None:
                keys = None
                for table, m in self.meta.items():
                    if named.name == f"{table}_pkey":
                        keys = m.get("pk")
                    for cols, label in m.get("unique", {}).items():
                        keys = list(cols) if label == named.name and label not in m.get("index_names", []) else keys
                if not keys:
                    raise errors.Error(f'constraint "{named.name}" for table does not exist', "42704") from None
                conflict.set("constraint", None)
                conflict.set("conflict_keys", [exp.to_identifier(k) for k in keys])

        def walk(node):
            """Children first, so that a rewritten node can sit inside another one; the PostgreSQL type of every node
            is taken before its children change and travels with whatever replaces it."""
            if not isinstance(node, exp.Expression):
                return node
            is_value = (isinstance(node, (exp.Condition, exp.Func)) and not isinstance(node, (exp.Query,))) or \
                (isinstance(node, exp.Subquery) and isinstance(node.parent, (exp.Add, exp.Sub, exp.Mul, exp.DPipe,
                                                                             exp.Anonymous, exp.Distance, exp.Operator)))
            outer = typer.prefer
            if isinstance(node, exp.Select):
                typer.prefer = self._scope(node) + outer
            kind = typer.of(node) if is_value else None
            if (is_value or isinstance(node, (exp.Alias, exp.Subquery, exp.Ordered))) and wide.of(node):
                node.meta["pgwide"] = True
            for key, child in list(node.args.items()):
                if isinstance(child, list):
                    node.set(key, [walk(c) for c in child])
                elif isinstance(child, exp.Expression):
                    node.set(key, walk(child))
            held = node.meta.get("pgwide")
            if isinstance(node, exp.SetOperation) and not isinstance(node.parent, exp.SetOperation):
                numerics.same_form(node, call, typer)
            new = rewrite(node)
            typer.prefer = outer
            if held:
                new.meta["pgwide"] = True
            if kind is not None and kind != (None, None):
                new.meta["pgtype"] = kind
            return new

        tree = walk(tree)
        try:
            return tree.sql(dialect="sqlite")
        except sqlglot.errors.SqlglotError as e:
            raise errors.NotSimulated(f"cannot express this statement for the engine: {str(e)[:100]}") from None

    def _vector_rewrite(self, node, typer, call):
        """pgvector: casts to and from its types, its operators, functions and aggregates as engine functions; None
        when the node is none of these."""
        def kind_of(e):
            if "pgtype" in e.meta and e.meta["pgtype"][0] == BIT:
                return BIT
            if isinstance(e, exp.Literal) and e.is_string:
                return "unknown"
            if isinstance(e, exp.Null):
                return "null"
            return typer.of(e)[0]

        def name_of(k):
            return {"unknown": "unknown", "null": "unknown", None: "unknown"}.get(k, TYPENAME.get(k, str(k)))

        def collated(out, kind):
            if kind in VECTOR_KINDS:
                out = exp.Collate(this=out, expression=exp.to_identifier(f"pgv_{kind}", quoted=True))
            out.meta["pgtype"] = (kind, None)
            return out

        def as_type(e, have, want):
            """An argument of type have, cast implicitly to want."""
            if have in VECTOR_KINDS and have != want:
                return call("pgv_cast", e, exp.Literal.string(have), exp.Literal.string(want), exp.Literal.number(-1))
            return e

        if isinstance(node, exp.Array) and len(node.expressions) == 1 and \
                isinstance(node.expressions[0], (exp.Select, exp.Subquery)):
            inner = node.expressions[0]                   # ARRAY(SELECT ...): the rows in order, as one array
            inner = inner.this if isinstance(inner, exp.Subquery) else inner
            first = inner.selects[0]
            inner = inner.copy()
            inner.set("expressions", [exp.alias_(first.this if isinstance(first, exp.Alias) else first, "_e")])
            gathered = exp.Select(expressions=[call("json_group_array", exp.column("_e"))],
                                  from_=exp.From(this=exp.Subquery(this=inner, alias=exp.TableAlias(
                                      this=exp.to_identifier("_arr")))))
            out = call("coalesce", exp.Subquery(this=gathered), exp.Literal.string("[]"))
            out.meta["pgtype"] = (f"array:{typer.of(first)[0]}", None)
            return out
        if isinstance(node, exp.BitString):              # B'1010': a bit string of that length, not a number
            out = exp.Literal.string(node.name)
            out.meta["pgtype"] = (BIT, None)
            return out
        if isinstance(node, (exp.Add, exp.Sub, exp.Mul)) and all(isinstance(x, exp.Literal) and x.is_string
                                                                 for x in (node.this, node.expression)):
            symbol = {exp.Add: "+", exp.Sub: "-", exp.Mul: "*"}[type(node)]
            raise errors.Error(f"operator is not unique: unknown {symbol} unknown", "42725")
        if isinstance(node, (exp.Cast, exp.TryCast)):
            target = vector_type(node.to)
            source = kind_of(node.this)
            if target is not None:
                self._vector_needed()
                if target.kind == BIT:
                    if source not in ("unknown", "null", TEXT, None, BIT):
                        raise errors.Error(f"cannot cast type {name_of(source)} to bit", "42846")
                    varying = getattr(target, "varying", False)
                    length = target.dims if target.dims is not None else (-1 if varying else 1)   # bit is bit(1)
                    out = call("pgv_bit", node.this, exp.Literal.number(length),
                               exp.Literal.number((1 if varying else 0) + (2 if source == BIT else 0)))
                    out.meta["pgtype"] = (BIT, None)
                    return out
                if source in ("unknown", "null", TEXT, None) or source in VECTOR_KINDS or \
                        str(source).startswith("array:"):
                    src = "untyped" if source is None else "text" if source in ("unknown", "null", TEXT) else str(source)
                    return collated(call("pgv_cast", node.this, exp.Literal.string(src), exp.Literal.string(target.kind),
                                         exp.Literal.number(-1 if target.dims is None else target.dims)), target.kind)
                raise errors.Error(f"cannot cast type {name_of(source)} to {target.kind}", "42846")
            if source in VECTOR_KINDS:
                col = datatype(node.to)
                if col.kind.startswith("array:"):
                    element = node.to.expressions[0] if node.to.expressions else None
                    if source == SPARSEVEC or element is None or element.this != exp.DataType.Type.FLOAT:
                        raise errors.Error(f"cannot cast type {source} to {node.to.sql(dialect='postgres').lower()}",
                                           "42846")
                    return call("pgv_to_array", node.this, exp.Literal.string(source))
                if col.kind == TEXT:
                    return call("pgv_text", node.this)
                raise errors.Error(f"cannot cast type {source} to {TYPENAME.get(col.kind, col.kind)}", "42846")
            return None
        op = None
        if isinstance(node, exp.Distance):
            op = "<->"
        elif isinstance(node, exp.Operator) and str(node.args.get("operator")).split(".")[-1] in pgvector.DISTANCE_OPS:
            op = str(node.args.get("operator")).split(".")[-1]
        elif isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.DPipe)):
            ka, kb = kind_of(node.this), kind_of(node.expression)
            if isinstance(node, exp.DPipe) and TEXT in (ka, kb):
                return None                                # text || vector: text concatenation
            if ka in VECTOR_KINDS or kb in VECTOR_KINDS:
                op = {exp.Add: "+", exp.Sub: "-", exp.Mul: "*", exp.DPipe: "||"}[type(node)]
        if op is not None:
            ka, kb = kind_of(node.this), kind_of(node.expression)
            if op in ("<->",) and not ({ka, kb} & set(VECTOR_KINDS)) and not {ka, kb} <= set(pgvector.UNTYPED):
                return None                                # a distance between other types (geometry)
            kind, why = pgvector.resolve([ka, kb], pgvector.OPERATOR_TYPES[op])
            if why == "ambiguous":
                raise errors.Error(f"operator is not unique: {name_of(ka)} {op} {name_of(kb)}", "42725")
            if kind is None:
                raise errors.UndefinedFunction(f"operator does not exist: {name_of(ka)} {op} {name_of(kb)}")
            out = call("pgv_op", exp.Literal.string(op), as_type(node.this, ka, kind),
                       as_type(node.expression, kb, kind), exp.Literal.string(kind))
            result = FLOAT if op in pgvector.DISTANCE_OPS else kind
            out.meta["pgtype"] = (result, None)
            return collated(out, result) if result in VECTOR_KINDS else out
        if isinstance(node, exp.Sum) and isinstance(node.this, exp.Order) and kind_of(node.this) in VECTOR_KINDS:
            k = kind_of(node.this)
            spec = "".join(("D" if (o.args.get("nulls_first") if o.args.get("nulls_first") is not None
                                    else True) else "d") if o.args.get("desc") else
                           ("A" if o.args.get("nulls_first") else "a") for o in node.this.expressions)
            out = call("pgv_sum_ordered", node.this.this, exp.Literal.string(k), exp.Literal.string(spec),
                       *[o.this for o in node.this.expressions])
            out.meta["pgtype"] = (k, None)
            return out
        if isinstance(node, (exp.Coalesce, exp.Case)):
            branches = ([("this", None)] + [("expressions", i) for i in range(len(node.expressions))]
                        if isinstance(node, exp.Coalesce) else
                        [(i, "true") for i in range(len(node.args.get("ifs") or []))] + [("default", None)])
            def get(ref):
                key, idx = ref
                if isinstance(node, exp.Coalesce):
                    return node.this if key == "this" else node.expressions[idx]
                return node.args["ifs"][key].args.get("true") if idx == "true" else node.args.get("default")
            def put(ref, value):
                key, idx = ref
                if isinstance(node, exp.Coalesce):
                    if key == "this":
                        node.set("this", value)
                    else:
                        node.expressions[idx].replace(value)
                elif idx == "true":
                    node.args["ifs"][key].set("true", value)
                else:
                    node.set("default", value)
            parts = [(ref, get(ref)) for ref in branches if get(ref) is not None]
            kinds = [kind_of(x) for _, x in parts]
            if any(k in VECTOR_KINDS for k in kinds):
                target, _ = pgvector.resolve(kinds, pgvector.KINDS)
                if target is not None:
                    for (ref, x), k in zip(parts, kinds):
                        if k in VECTOR_KINDS and k != target:
                            put(ref, as_type(x.copy(), k, target))
                    node.meta["pgtype"] = (target, None)
            return None
        if isinstance(node, exp.SetOperation):
            leaves, stack = [], [node]
            while stack:
                x = stack.pop()
                x = x.this if isinstance(x, exp.Subquery) else x
                if isinstance(x, exp.SetOperation):
                    stack += [x.this, x.expression]
                elif isinstance(x, exp.Select):
                    leaves.append(x)
            width = min((len(s.expressions) for s in leaves), default=0)
            for i in range(width):
                items = [s.expressions[i] for s in leaves]
                kinds = [kind_of(it.this if isinstance(it, exp.Alias) else it) for it in items]
                if len({k for k in kinds if k in VECTOR_KINDS}) < 2:
                    continue
                target, _ = pgvector.resolve(kinds, pgvector.KINDS)
                if target is None:
                    continue
                for it, k in zip(items, kinds):
                    if k in VECTOR_KINDS and k != target:
                        inner = it.this if isinstance(it, exp.Alias) else it
                        made = collated(as_type(inner.copy(), k, target), target)
                        if isinstance(it, exp.Alias):
                            it.set("this", made)
                        else:
                            it.replace(exp.alias_(made, colname(it)))
            return None
        if isinstance(node, (exp.Avg, exp.Sum)) and isinstance(node.this, exp.Distinct) and \
                len(node.this.expressions) == 1 and kind_of(node.this.expressions[0]) in (VECTOR, HALFVEC):
            k = kind_of(node.this.expressions[0])
            name = f"pgv_{'avg' if isinstance(node, exp.Avg) else 'sum'}_{k}"
            out = call(name, exp.Distinct(expressions=[node.this.expressions[0]]))
            out.meta["pgtype"] = (k, None)
            return out
        if isinstance(node, (exp.Min, exp.Max)) and kind_of(node.this) in VECTOR_KINDS:
            raise errors.UndefinedFunction(f"function {'min' if isinstance(node, exp.Min) else 'max'}"
                                           f"({kind_of(node.this)}) does not exist")
        if isinstance(node, (exp.BitwiseNot, exp.BitwiseAnd, exp.BitwiseOr, exp.BitwiseXor)):
            sides = [node.this] + ([node.expression] if not isinstance(node, exp.BitwiseNot) else [])
            kinds = [kind_of(x) for x in sides]
            if BIT in kinds:
                symbol = {exp.BitwiseNot: "~", exp.BitwiseAnd: "&", exp.BitwiseOr: "|", exp.BitwiseXor: "#"}[type(node)]
                out = call("pgv_bitop", exp.Literal.string(symbol), sides[0], sides[1] if len(sides) > 1 else exp.Null())
                out.meta["pgtype"] = (BIT, None)
                return out
            return None
        if isinstance(node, (exp.Avg, exp.Sum)):
            k = kind_of(node.this)
            if k in VECTOR_KINDS:
                if k == SPARSEVEC:
                    raise errors.UndefinedFunction(f"function {'avg' if isinstance(node, exp.Avg) else 'sum'}"
                                                   "(sparsevec) does not exist")
                out = call("pgv_avg" if isinstance(node, exp.Avg) else "pgv_sum", node.this, exp.Literal.string(k))
                out.meta["pgtype"] = (k, None)            # no COLLATE here: a FILTER clause follows the call
                return out
            return None
        if isinstance(node, exp.Anonymous) and node.name.lower() in pgvector.FUNCTIONS:
            name = node.name.lower()
            allowed, result = pgvector.FUNCTIONS[name]
            args = list(node.expressions)
            two = name in ("l2_distance", "inner_product", "cosine_distance", "l1_distance", "hamming_distance",
                           "jaccard_distance")
            vec_args = args[:2] if two else args[:1]
            kinds = [kind_of(a) for a in vec_args]
            kind, why = pgvector.resolve(kinds, allowed)
            shown = ", ".join([name_of(k) for k in kinds] + ["integer"] * (len(args) - len(vec_args)))
            if why == "ambiguous":
                raise errors.Error(f"function {name}({shown}) is not unique", "42725")
            if kind is None:
                raise errors.UndefinedFunction(f"function {name}({shown}) does not exist")
            self._vector_needed()
            args = [as_type(a, k, kind) for a, k in zip(vec_args, kinds)] + args[len(vec_args):]
            out = call("pgv_fn", exp.Literal.string(name), exp.Literal.string(kind), *args)
            res = {"float": FLOAT, "int": INT, "same": kind}.get(result, result)
            out.meta["pgtype"] = (res, None)
            return collated(out, res) if res in VECTOR_KINDS else out
        if isinstance(node, exp.Anonymous) and node.name.lower() == "array_fill":
            out = call("pgv_array_fill", *node.expressions)
            out.meta["pgtype"] = typer.of(node)
            return out
        return None

    @staticmethod
    def _exact_sum(node, call):
        """A sum or difference with a numeric quotient in it, in exact decimals as PostgreSQL adds (each quotient
        rounded to its own scale first): text marked '=', ordered and compared as a number. None: no quotient."""
        def exact(e):
            """(the operand with its numeric quotients made exact, whether it had any)"""
            found = False
            for q in list(e.find_all(exp.Anonymous)):
                if q.name == "pg_div" and len(q.expressions) == 3 and q.expressions[2].name == "num":
                    s = (q.meta.get("pgtype") or (None, -1))[1]
                    made = call("pg_div_exact", q.expressions[0], q.expressions[1],
                                exp.Literal.number(s if isinstance(s, int) and s < 0 else -1))
                    if q is e:
                        e = made
                    else:
                        q.replace(made)
                    found = True
                elif q.name in ("pg_num_add", "pg_div_exact"):
                    found = True
            return e, found
        (left, a), (right, b) = exact(node.this.copy()), exact(node.expression.copy())
        if not (a or b):
            return None
        out = call("pg_num_add", left, right, exp.Literal.number(1 if isinstance(node, exp.Add) else -1))
        out.meta["pgtype"] = node.meta.get("pgtype") or (NUM, -1)
        made = exp.Collate(this=out, expression=exp.to_identifier("pg_numeric", quoted=True))
        made.meta["pgtype"] = out.meta["pgtype"]
        return made

    def _vector_needed(self):
        if not self.pgv["installed"]:
            raise errors.Error('type "vector" does not exist', "42704")

    def _sqlite(self, text: str):
        self.pending = None
        try:
            return self.db.execute(text)
        except sqlite3.Error as e:
            raise self._translate(e) from None

    def _translate(self, e: sqlite3.Error) -> errors.Error:
        generated = re.search(r'cannot (INSERT into|UPDATE) generated column "(\w+)"', str(e))
        if generated:
            column = generated.group(2)
            return errors.Error(f'cannot insert a non-DEFAULT value into column "{column}"' if generated.group(1) != "UPDATE"
                                else f'column "{column}" can only be updated to DEFAULT', "428C9")
        if self.pending is not None:
            exc, self.pending = self.pending, None
            return exc
        msg = str(e)
        m = re.match(r"no such index: (\w+)", msg)
        if m:
            return errors.Error(f'index "{m.group(1)}" does not exist', "42704")
        m = re.match(r"UNIQUE constraint failed: index '([^']+)'", msg)          # NULLS NOT DISTINCT
        if m:
            return errors.UniqueViolation(f'duplicate key value violates unique constraint "{m.group(1)}"')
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
            if label.startswith("notnull:"):              # NOT NULL added by ALTER TABLE, kept as a CHECK
                _, table_, column_ = label.split(":", 2)
                return errors.NotNullViolation(f'null value in column "{column_}" of relation "{table_}" violates '
                                               "not-null constraint")
            if label.startswith("varchar:"):
                return errors.StringDataRightTruncation(f"value too long for type character varying({label.split(':')[1]})")
            if label.startswith("range:"):
                kind = label.split(":")[1]
                return errors.NumericValueOutOfRange("numeric field overflow" if kind == "numeric" else f"{kind} out of range")
            return errors.CheckViolation(f'new row for relation violates check constraint "{label}"')
        if "CHECK constraint failed" in msg:
            return errors.CheckViolation("check constraint of relation is violated by some row")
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
        m = re.match(r"table \S+ has (\d+) columns but (\d+) values were supplied", msg)
        if m:
            return errors.SyntaxError("INSERT has more expressions than target columns")
        if "ESCAPE expression must be a single character" in msg:
            return errors.Error("invalid escape string", "22025")
        if "do not have the same number of result columns" in msg:
            return errors.SyntaxError("each UNION query must have the same number of columns")
        if "misuse of window function" in msg:
            return errors.Error("window functions are not allowed here", "42P20")
        if "ORDER BY term does not match any column in the result set" in msg:
            return errors.FeatureNotSupported("invalid UNION/INTERSECT/EXCEPT ORDER BY clause")
        if "ON CONFLICT clause does not match" in msg:
            return errors.Error("there is no unique or exclusion constraint matching the ON CONFLICT specification", "42P10")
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
            if t.name and t.name not in self.schema and t.name not in self.views \
                    and not any(t.name == c.alias for c in tree.find_all(exp.CTE)):
                if not t.args.get("db") and not isinstance(t.this, exp.Func):
                    raise errors.UndefinedTable(f'relation "{t.name}" does not exist')
        tree = self._unnest(tree)
        tree = _unlateral(lateral.rewrite(tree, self.schema), self.schema)
        tree = _array_quantifiers(tree)
        if tree.find(exp.Lateral) is not None:
            raise errors.NotSimulated("LATERAL is not simulated")
        for j in tree.find_all(exp.Join):        # PostgreSQL runs a FULL JOIN only on equality conditions
            on = j.args.get("on")
            parts = [on.unnest()] if on is not None else []
            while any(isinstance(c, exp.And) for c in parts):
                parts = [x.unnest() for c in parts for x in ((c.left, c.right) if isinstance(c, exp.And) else (c,))]
            if str(j.side or "").upper() == "FULL" and on is not None and not any(isinstance(c, exp.EQ) for c in parts):
                raise errors.FeatureNotSupported("FULL JOIN is only supported with merge-joinable or hash-joinable join "
                                                 "conditions")
        temporary, again = self._writable_ctes(tree)
        try:
            result = self._dml_main(tree)
            raw = self._raw
            for statement in again:                           # now for real: the rest of the statement saw the old rows
                self._dml(statement)
            self._raw = raw
            return result
        finally:
            for name in temporary:
                self.db.execute(f'DROP TABLE IF EXISTS "{name}"')
                self.schema.pop(name, None)

    def _writable_ctes(self, tree) -> tuple:
        """INSERT, UPDATE and DELETE inside WITH. In PostgreSQL every part of the statement reads the rows as they
        were before it. So each writer runs once to learn what it returns and is undone; the rest of the statement
        runs on the old rows; then the writers run for real, reading other written tables from a copy of the old rows."""
        made, again = [], []
        w = tree.args.get("with_")
        writers = [c for c in (w.expressions if w is not None else []) if isinstance(c.this, (exp.Insert, exp.Update, exp.Delete))]
        if not writers:
            return made, again

        def target_of(statement):
            node = statement.this.this if isinstance(statement.this, exp.Schema) else statement.this
            return node if isinstance(node, exp.Table) else None

        sequences = dict(self.sequences)
        try:
            for cte in writers:
                if cte.alias in self.schema:
                    raise errors.NotSimulated(f'a data-modifying WITH query named like the table "{cte.alias}" is not simulated')
                self.db.execute('SAVEPOINT "pg_with"')
                try:
                    self._raw = None
                    self._dml(cte.this.copy())
                    raw = self._raw
                finally:
                    self.db.execute('ROLLBACK TO "pg_with"')
                    self.db.execute('RELEASE "pg_with"')
                again.append(cte.this.copy())
                name = cte.alias
                cte.pop()
                if raw is None:
                    continue
                names, kinds, rows = raw
                written_to = target_of(cte_writer) if (cte_writer := again[-1]) is not None else None
                source_cols = self.schema.get(written_to.name, {}) if written_to is not None else {}
                enums = {n: source_cols[n].sqltype for n in names
                         if n in source_cols and source_cols[n].declared.startswith("ENUM:")}
                self.db.execute(f'CREATE TEMP TABLE "{name}" (' + ", ".join(
                    f'"{n}"' + (f' COLLATE "pg_enum_{enums[n]}"' if n in enums else "") for n in names) + ")")
                self.db.executemany(f'INSERT INTO "{name}" VALUES (' + ", ".join("?" for _ in names) + ")", rows)
                self.schema[name] = {n: Column(k, s) for n, (k, s) in zip(names, kinds)}
                for i, n in enumerate(names):
                    self.schema[name][n].wide = kinds[i][0] == NUM and any(str(row[i]).startswith("=") for row in rows)
                for n in enums:
                    self.schema[name][n] = Column(TEXT, None, None, "ENUM:" + enums[n], enums[n])
                made.append(name)
            written = {target_of(s).name for s in again if target_of(s) is not None}
            if isinstance(tree, (exp.Insert, exp.Update, exp.Delete)) and target_of(tree) is not None:
                written.add(target_of(tree).name)
            for table in sorted(written):                     # the old rows of every table the statement writes
                if table in self.schema:
                    snap = f"pg_old:{table}"
                    self.db.execute(f'CREATE TEMP TABLE "{snap}" AS SELECT * FROM "{table}"')
                    self.schema[snap] = self.schema[table]
                    made.append(snap)
            for statement in again:
                own = target_of(statement)
                for ref in list(statement.find_all(exp.Table)):
                    if ref is not own and f"pg_old:{ref.name}" in self.schema:
                        ref.replace(exp.Table(this=exp.to_identifier(f"pg_old:{ref.name}", quoted=True),
                                              alias=exp.TableAlias(this=exp.to_identifier(ref.alias or ref.name))))
        except Exception:
            for name in made:
                self.db.execute(f'DROP TABLE IF EXISTS "{name}"')
                self.schema.pop(name, None)
            raise
        finally:
            self.sequences = sequences
        if not w.expressions:
            tree.set("with_", None)
        return made, again

    def _catalog(self, which: str) -> str:
        """information_schema.tables / columns / views as a table of the moment."""
        name = f"pg_catalog:{which}"
        hidden = ("pg_catalog:", "pg_old:")
        tables = [t for t in self.schema if not t.startswith(hidden) and t in self.meta]
        text, number = Column(TEXT), Column(INT)
        if which == "tables":
            layout = {"table_catalog": text, "table_schema": text, "table_name": text, "table_type": text}
            rows = [("postgres", "public", t, "BASE TABLE") for t in tables] + [("postgres", "public", v, "VIEW") for v in self.views]
        elif which == "views":
            layout = {"table_catalog": text, "table_schema": text, "table_name": text, "view_definition": text}
            rows = [("postgres", "public", v, q.sql(dialect="postgres")) for v, q in self.views.items()]
        else:
            layout = {"table_catalog": text, "table_schema": text, "table_name": text, "column_name": text,
                      "ordinal_position": number, "column_default": text, "is_nullable": text, "data_type": text,
                      "character_maximum_length": number, "numeric_precision": number, "numeric_scale": number,
                      "udt_name": text}
            named = {"INT": ("integer", "int4"), "INTEGER": ("integer", "int4"), "SERIAL": ("integer", "int4"),
                     "BIGINT": ("bigint", "int8"), "BIGSERIAL": ("bigint", "int8"), "SMALLINT": ("smallint", "int2"),
                     "SMALLSERIAL": ("smallint", "int2"), "VARCHAR": ("character varying", "varchar"), "DOUBLE": ("double precision", "float8"),
                     "FLOAT": ("real", "float4"), "REAL": ("real", "float4"), "BOOLEAN": ("boolean", "bool"),
                     "TIMESTAMP": ("timestamp without time zone", "timestamp"), "TIMESTAMPTZ": ("timestamp with time zone", "timestamptz"),
                     "TIME": ("time without time zone", "time"), "DECIMAL": ("numeric", "numeric")}
            sizes = {"integer": (32, 0), "bigint": (64, 0), "smallint": (16, 0), "double precision": (53, None), "real": (24, None)}
            rows = []
            for t in tables:
                for at, (cname, col) in enumerate(self.schema[t].items(), 1):
                    kind, udt = named.get(col.declared, (TYPENAME.get(col.kind, "text"), str(col.kind)))
                    precision, scale = sizes.get(kind, (None, None))
                    digits = [int(x) for x in re.findall(r"\d+", col.sqltype)]
                    if kind == "numeric" and digits:
                        precision, scale = digits[0], (digits[1] if len(digits) > 1 else 0)
                    rows.append(("postgres", "public", t, cname, at, col.default, "NO" if col.notnull else "YES", kind,
                                 col.length, precision, scale, udt))
            for v, (names, kinds) in self.view_columns.items():
                rows += [("postgres", "public", v, n, at, None, "YES", TYPENAME.get(k[0], "text"), None, None, None, str(k[0]))
                         for at, (n, k) in enumerate(zip(names, kinds), 1)]
        self.db.execute(f'DROP TABLE IF EXISTS "{name}"')
        self.db.execute(f'CREATE TEMP TABLE "{name}" (' + ", ".join(f'"{c}"' for c in layout) + ")")
        self.db.executemany(f'INSERT INTO "{name}" VALUES (' + ", ".join("?" for _ in layout) + ")", rows)
        self.schema[name] = layout
        return name

    def _normalize(self, tree):
        """Forms that the engine below does not have, written with forms it has."""
        for t in list(tree.find_all(exp.Table)):
            if t.db.lower() == "information_schema":
                if t.name.lower() not in ("tables", "columns", "views"):
                    raise errors.NotSimulated(f"information_schema.{t.name} is not simulated")
                t.replace(exp.Table(this=exp.to_identifier(self._catalog(t.name.lower()), quoted=True),
                                    alias=exp.TableAlias(this=exp.to_identifier(t.alias or t.name))))
        for _ in range(20):                                   # a view is the query it stands for
            hits = [t for t in tree.find_all(exp.Table) if t.name in self.views and t.name not in self.schema]
            if not hits:
                break
            for t in hits:
                if isinstance(t.parent, (exp.Insert, exp.Update, exp.Delete, exp.Schema)):
                    raise errors.NotSimulated("writing through a view is not simulated")
                t.replace(exp.Subquery(this=self.views[t.name].copy(),
                                       alias=exp.TableAlias(this=exp.to_identifier(t.alias or t.name))))
        for v in list(tree.find_all(exp.Values)):             # (VALUES ...) AS v(a, b)
            alias = v.args.get("alias")
            if alias is None or isinstance(v.parent, exp.Insert):
                continue
            names = [c.name for c in alias.columns]
            width = len(v.expressions[0].expressions)
            if any(len(r.expressions) != width for r in v.expressions):
                raise errors.SyntaxError("VALUES lists must all be the same length")
            if len(names) > width:
                raise errors.Error(f'table "{alias.name}" has {width} columns available but {len(names)} columns specified', "42P10")
            names += [f"column{i + 1}" for i in range(len(names), width)]
            query = None
            for r, row in enumerate(v.expressions):
                one = exp.Select(expressions=[exp.alias_(c.copy(), n) if r == 0 else c.copy()
                                              for c, n in zip(row.expressions, names)])
                query = one if query is None else exp.Union(this=query, expression=one, distinct=False)
            v.replace(exp.Subquery(this=query, alias=exp.TableAlias(this=exp.to_identifier(alias.name))))
        for g in list(tree.find_all(exp.ExplodingGenerateSeries, exp.GenerateSeries)):
            start, end, step = g.args["start"], g.args["end"], g.args.get("step")
            dated = None
            if any(x is not None and (x.find(exp.Interval, exp.Column) is not None or any(
                    datatype(c.to).kind != INT for c in x.find_all(exp.Cast))) for x in (start, end, step)):
                if any(x is not None and x.find(exp.Column) is not None for x in (start, end, step)) or step is None:
                    raise errors.NotSimulated("generate_series over columns is not simulated")
                dated = self._date_series(start, end, step)
            holder, column, name = g.parent, "generate_series", "generate_series"
            if isinstance(holder, exp.Table):
                alias = holder.args.get("alias")
                if alias is not None:
                    name = alias.name
                    column = alias.columns[0].name if alias.columns else alias.name
            elif isinstance(holder, exp.Alias) and isinstance(holder.parent, exp.Select) and not holder.parent.args.get("from_"):
                column = holder.alias
            elif not (isinstance(holder, exp.Select) and not holder.args.get("from_")):
                raise errors.NotSimulated("generate_series in this position is not simulated")
            a, b, s = start.sql(dialect="postgres"), end.sql(dialect="postgres"), step.sql(dialect="postgres") if step else "1"
            if dated is not None:
                kind, values = dated
                if values:
                    body = " UNION ALL ".join(f"SELECT CAST({exp.Literal.string(v).sql()} AS {kind})" + (f" AS {column}" if i == 0 else "")
                                              for i, v in enumerate(values))
                else:
                    body = f"SELECT CAST(NULL AS {kind}) AS {column} WHERE false"
                series = exp.Subquery(this=sqlglot.parse_one(body, read="postgres"),
                                      alias=exp.TableAlias(this=exp.to_identifier(name)))
                if isinstance(holder, exp.Table):
                    holder.replace(series)
                else:
                    select = holder if isinstance(holder, exp.Select) else holder.parent
                    (g if isinstance(holder, exp.Select) else holder).replace(exp.column(column))
                    select.set("from_", exp.From(this=series))
                continue
            series = sqlglot.parse_one(
                f"WITH RECURSIVE _gs AS (SELECT {a} AS n, {b} AS e, {s} AS st WHERE pg_series_step({s}) IS NOT NULL AND "
                f"(({s} > 0 AND {a} <= {b}) OR ({s} < 0 AND {a} >= {b})) UNION ALL SELECT n + st, e, st FROM _gs WHERE "
                f"(st > 0 AND n + st <= e) OR (st < 0 AND n + st >= e)) SELECT n AS {column} FROM _gs", read="postgres")
            series = exp.Subquery(this=series, alias=exp.TableAlias(this=exp.to_identifier(name)))
            if isinstance(holder, exp.Table):
                holder.replace(series)
            else:
                select = holder if isinstance(holder, exp.Select) else holder.parent
                (g if isinstance(holder, exp.Select) else holder).replace(exp.column(column))
                select.set("from_", exp.From(this=series))
        return tree

    @staticmethod
    def _series_zone_args(text: str) -> tuple:
        """generate_series(a, b, step, 'zone') (16): the parser drops the zone, so it is taken out here, in order."""
        words, zones = versions.outside(text), []
        out, pos = [], 0
        for m in re.finditer(r"\bgenerate_series\s*\(", words, re.I):
            start = m.end() - 1
            if versions.arguments(words, start) != 4:
                continue
            depth, last_comma, end = 0, None, None
            for i in range(start, len(words)):
                ch = words[i]
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        end = i
                        break
                elif ch == "," and depth == 1:
                    last_comma = i
            zone = text[last_comma + 1:end].strip()
            if not (zone.startswith("'") and zone.endswith("'")):
                raise errors.NotSimulated("generate_series with a computed time zone is not simulated")
            zones.append(zone[1:-1].replace("''", "'"))
            out.append(text[pos:last_comma])
            pos = end
        return "".join(out) + text[pos:], zones

    def _date_series(self, start, end, step) -> tuple:
        """generate_series over constant dates or timestamps with an interval step: (type, values as text)."""
        names, row, _ = Database(str(self.version)).execute(
            f"SELECT {start.sql(dialect='postgres')}, {end.sql(dialect='postgres')}")
        first, last = row[0]
        inner = step
        while isinstance(inner, (exp.Cast, exp.Paren)):
            inner = inner.this
        if isinstance(inner, exp.Interval):
            text = inner.this.name + (" " + inner.args["unit"].name if inner.args.get("unit") is not None else "")
        elif isinstance(inner, exp.Literal) and inner.is_string:
            text = inner.name
        else:
            raise errors.NotSimulated("generate_series with a computed step is not simulated")
        months, days, seconds = modern.interval_parts(text)
        if not (months or days or seconds):
            raise errors.InvalidParameterValue("step size cannot equal zero") if hasattr(errors, "InvalidParameterValue") \
                else errors.Error("step size cannot equal zero", "22023")
        zoned = isinstance(first, datetime.datetime) and first.tzinfo is not None
        kind = "TIMESTAMPTZ" if zoned else "TIMESTAMP"
        if isinstance(first, datetime.date) and not isinstance(first, datetime.datetime):
            first = datetime.datetime.combine(first, datetime.time())
        if isinstance(last, datetime.date) and not isinstance(last, datetime.datetime):
            last = datetime.datetime.combine(last, datetime.time())
        zone = self._series_zones.pop(0) if self._series_zones and zoned else None
        if zone:                                   # months and days move the wall clock of that zone
            first = first.astimezone(modern.zone_info(zone))
        last = last.replace(tzinfo=None) if not zoned else last.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        first_wall = first.replace(tzinfo=None)
        forward = (months, days, seconds) > (0, 0, 0)
        out, n = [], 0
        while True:
            total = first_wall.year * 12 + first_wall.month - 1 + n * months
            year, month = divmod(total, 12)
            lastday = [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28, 31, 30, 31, 30, 31, 31,
                       30, 31, 30, 31][month]
            wall = first_wall.replace(year=year, month=month + 1, day=min(first_wall.day, lastday)) + \
                datetime.timedelta(days=n * days)
            if zone:
                wall = wall.replace(tzinfo=modern.zone_info(zone)).astimezone(datetime.timezone.utc).replace(tzinfo=None)
            elif zoned:
                wall = wall - (first.utcoffset() or datetime.timedelta(0))
            when = wall + datetime.timedelta(seconds=n * seconds)
            if (forward and when > last) or (not forward and when < last):
                break
            out.append(when.isoformat(sep=" ") + ("+00" if zoned else ""))
            n += 1
            if n > 1_000_000:
                raise errors.NotSimulated("generate_series of more than a million rows is not simulated")
        return kind, out

    def _check_types(self, tree, sources: dict):
        """Type errors that PostgreSQL reports before it runs the statement."""
        typer = Typer(self.schema, sources)

        def unknown(e) -> bool:                               # an untyped string literal or NULL takes the other type
            while isinstance(e, exp.Paren):
                e = e.this
            return e is None or isinstance(e, exp.Null) or (isinstance(e, exp.Literal) and e.is_string)

        def match(items: list, what: str, scopes: Optional[list] = None):
            known = []
            for n, i in enumerate(items):
                if scopes is not None:
                    typer.prefer = scopes[n]
                if not unknown(i):
                    known.append((i, typer.of(i)[0]))
            known = [(i, k) for i, k in known if k in CATEGORY]
            for (_, ka), (_, kb) in zip(known, known[1:]):
                if CATEGORY[ka] != CATEGORY[kb]:
                    raise errors.DatatypeMismatch(f"{what} types {TYPENAME[ka]} and {TYPENAME[kb]} cannot be matched")
            if known and CATEGORY[known[0][1]] == "number":
                for i in items:
                    if isinstance(i, exp.Literal) and i.is_string:
                        text = i.name.strip()
                        if not re.fullmatch(r"[+-]?\d+" if known[0][1] == INT else r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", text):
                            raise errors.InvalidTextRepresentation(
                                f'invalid input syntax for type {TYPENAME[known[0][1]]}: "{i.name}"')
                        i.replace(exp.Literal.number(text))

        for case in list(tree.find_all(exp.Case)):
            results = [i.args.get("true") for i in case.args.get("ifs") or []]
            match(([case.args["default"]] if case.args.get("default") is not None else []) + results, "CASE")
        for c in list(tree.find_all(exp.Coalesce)):
            match([c.this] + list(c.expressions), "COALESCE")
        for c in list(tree.find_all(exp.Greatest, exp.Least)):
            match([c.this] + list(c.expressions), type(c).__name__.upper())
        for op in list(tree.find_all(exp.SetOperation)):
            if isinstance(op.parent, exp.SetOperation):
                continue                                          # the outermost of a chain looks at all its branches
            leaves = [s for s in op.find_all(exp.Select)
                      if all(isinstance(a, (exp.SetOperation, exp.Subquery)) for a in self._chain(s, op))]
            if leaves and all(len(s.selects) == len(leaves[0].selects) for s in leaves) \
                    and not any(isinstance(x, exp.Star) for s in leaves for x in s.selects):
                for i in range(len(leaves[0].selects)):
                    saved = typer.prefer
                    items = []
                    for s in leaves:
                        item = s.selects[i]
                        items.append(item.this if isinstance(item, exp.Alias) and isinstance(item.this, exp.Literal) else item)
                    match(items, type(op).__name__.upper(), [self._scope(s) for s in leaves])
                    typer.prefer = saved

        def boolean(cond, what: str):
            kind = typer.of(cond)[0] if isinstance(cond, (exp.Column, exp.Literal, exp.Cast)) and not unknown(cond) else None
            if kind in CATEGORY and kind != BOOL:
                raise errors.DatatypeMismatch(f"argument of {what} must be type boolean, not type {TYPENAME[kind]}")
            if isinstance(cond, exp.Literal) and cond.is_string:      # an untyped string is read as a boolean
                word = cond.name.strip().lower()
                if word not in ("t", "true", "y", "yes", "on", "1", "f", "false", "n", "no", "off", "0"):
                    raise errors.InvalidTextRepresentation(f'invalid input syntax for type boolean: "{cond.name}"')
                cond.replace(exp.Boolean(this=word in ("t", "true", "y", "yes", "on", "1")))

        for n in list(tree.find_all(exp.Not)):
            boolean(n.this, "NOT")
        for case in list(tree.find_all(exp.Case)):
            if case.this is None:
                for branch in case.args.get("ifs") or []:
                    boolean(branch.this, "CASE/WHEN")
        for select in tree.find_all(exp.Select):
            distinct, order = select.args.get("distinct"), select.args.get("order")
            if distinct is not None and distinct.args.get("on") is None and order is not None:
                shown = {(s.this if isinstance(s, exp.Alias) else s).sql() for s in select.selects} | \
                    {s.alias for s in select.selects if isinstance(s, exp.Alias)}
                for o in order.expressions:
                    if not (isinstance(o.this, exp.Literal) or o.this.sql() in shown or any(isinstance(s, exp.Star) for s in select.selects)):
                        raise errors.Error("for SELECT DISTINCT, ORDER BY expressions must appear in select list", "42P10")
        for where in list(tree.find_all(exp.Where)):
            boolean(where.this, "WHERE")

    def _update_from_returning(self, target, table: str, sources: dict, outputs):
        """UPDATE ... FROM s ... RETURNING s.col: the engine below can only return columns of the updated table, so the
        columns of the other tables are read first, per row that will be updated."""
        own = target.this.alias_or_name
        others = [target.args["from_"].this] + [j.this for j in target.args.get("joins") or []]
        names = {o.alias_or_name for o in others}
        items = list(target.args["returning"].expressions)
        foreign, mixed, far_cols = [], [], {}
        for i, item in enumerate(items):
            cols = list(item.find_all(exp.Column))
            far = [c for c in cols if c.table in names or (not c.table and c.name not in self.schema[table])]
            if far and len(far) != len(cols):          # computed after the update from the values read before it
                mixed.append(i)
                for c in far:
                    far_cols.setdefault(c.sql(), c)
            elif far:
                foreign.append(i)
        if not foreign and not mixed:
            return None
        far_list = list(far_cols.values())
        look = exp.Select(expressions=[exp.column("rowid", table=own)] + [items[i].copy() for i in foreign] +
                          [c.copy() for c in far_list], from_=exp.From(this=target.this.copy()))
        for o in others:
            look = look.join(o.copy(), join_type="cross")
        if target.args.get("where") is not None:
            look.set("where", target.args["where"].copy())
        before = {}
        for row in self._sqlite(self._to_sqlite(look, sources)).fetchall():
            before.setdefault(row[0], row[1:])
        update = target.copy()
        plain = []
        for i in range(len(items)):
            if i not in foreign and i not in mixed:
                item = items[i].copy()
                for c in item.find_all(exp.Column):
                    if c.table == own:                   # SQLite's RETURNING knows the table, not its alias
                        c.set("table", None)
                plain.append(item)
        update.set("returning", exp.Returning(expressions=[exp.column("rowid")] + plain))
        cur = self._sqlite(self._to_sqlite(update, sources))
        try:
            changed = cur.fetchall()
        except sqlite3.Error as e:
            raise self._translate(e) from None
        later = {}
        if mixed and changed:
            typer = Typer(self.schema, sources)
            held = {f"f{k}": (typer.column(c) or Column(TEXT)) for k, c in enumerate(far_list)}
            self._sqlite('CREATE TEMP TABLE "pg_ret" (rid, ' + ", ".join(f'"f{k}"' for k in range(len(far_list))) + ")")
            try:
                for row in changed:
                    values = list(before.get(row[0], [None] * (len(foreign) + len(far_list))))[len(foreign):]
                    self.db.execute('INSERT INTO "pg_ret" VALUES (' + ", ".join("?" * (len(far_list) + 1)) + ")",
                                    [row[0]] + values)
                exprs = []
                for i in mixed:
                    expr = items[i].copy()
                    for c in list(expr.find_all(exp.Column)):
                        if c.sql() in far_cols:
                            k = list(far_cols).index(c.sql())
                            c.replace(exp.column(f"f{k}", table="pg_ret"))
                    exprs.append(expr)
                after = exp.Select(expressions=[exp.column("rowid", table=own)] + exprs,
                                   from_=exp.From(this=target.this.copy())).join(
                    exp.to_table("pg_ret"), on=exp.EQ(this=exp.column("rowid", table=own),
                                                      expression=exp.column("rid", table="pg_ret")))
                for row in self._sqlite(self._to_sqlite(after, {**sources, own: table, "pg_ret": held})).fetchall():
                    later[row[0]] = list(row[1:])
            finally:
                self.db.execute('DROP TABLE temp."pg_ret"')
        raw = []
        for row in changed:
            mine = list(row[1:])
            theirs = list(before.get(row[0], [None] * (len(foreign) + len(far_list))))[:len(foreign)]
            computed = list(later.get(row[0], [None] * len(mixed)))
            raw.append(tuple(theirs.pop(0) if i in foreign else computed.pop(0) if i in mixed else mine.pop(0)
                             for i in range(len(items))))
        names_, kinds = outputs
        self._raw = (names_, kinds, raw)
        return names_, [tuple(convert(v, k, s) for v, (k, s) in zip(r, kinds)) for r in raw], len(raw)

    def _delete_using_returning(self, target, sources: dict):
        """DELETE ... USING ... RETURNING: RETURNING gives the old rows, so it is read (with the USING tables' values)
        before the rows are deleted by their rowid."""
        table = target.this.name
        self._need(table)
        own = target.this.alias_or_name
        items = list(target.args["returning"].expressions)
        look = exp.Select(expressions=[exp.column("rowid", table=own)] + [i.copy() for i in items],
                          from_=exp.From(this=target.this.copy()))
        for o in target.args["using"]:
            look = look.join(o.copy(), join_type="cross")
        if target.args.get("where") is not None:
            look.set("where", target.args["where"].copy())
        outputs = self._outputs(items, {table: table, **sources})
        rows = {}
        for row in self._sqlite(self._to_sqlite(look, sources)).fetchall():
            rows.setdefault(row[0], row[1:])
        if rows:
            self._sqlite(f'DELETE FROM "{table}" WHERE rowid IN (' + ", ".join(str(r) for r in rows) + ")")
        names_, kinds = outputs
        raw = list(rows.values())
        self._raw = (names_, kinds, raw)
        return names_, [tuple(convert(v, k, s) for v, (k, s) in zip(r, kinds)) for r in raw], len(raw)

    @staticmethod
    def _chain(node, top) -> list:
        """The nodes between a node and one of its ancestors."""
        out, at = [], node.parent
        while at is not None and at is not top:
            out.append(at)
            at = at.parent
        return out

    def _tail(self, target, sources: dict) -> str:
        """ORDER BY, LIMIT and OFFSET of a statement as text for the engine."""
        probe = exp.select("*").from_("pg_body_here")
        for key in ("order", "limit", "offset"):
            if target.args.get(key) is not None:
                probe.set(key, target.args[key].copy())
        return self._to_sqlite(probe, sources).split("pg_body_here", 1)[1].lstrip('"')

    def _compose(self, tree, target, sources: dict, outputs) -> str:
        group = target.args.get("group") if isinstance(target, exp.Select) else None
        rollup = [x for x in (group.expressions if group is not None else []) if isinstance(x, (exp.Rollup, exp.Cube, exp.GroupingSets))]
        if rollup:
            if len(rollup) != 1 or tree is not target:
                raise errors.NotSimulated("two of ROLLUP, CUBE and GROUPING SETS in one GROUP BY, or with WITH, is not simulated")
            spec = rollup[0]
            plain = [x for x in group.expressions if x is not spec]
            if isinstance(spec, exp.GroupingSets):
                sets = [list(s.expressions) if isinstance(s, exp.Tuple) else [s.this if isinstance(s, exp.Paren) else s]
                        for s in spec.expressions]
                keys = []
                for s in sets:
                    keys += [k for k in s if k.sql() not in {x.sql() for x in keys}]
            elif isinstance(spec, exp.Cube):
                keys = list(spec.expressions)
                sets = [[k for n, k in enumerate(keys) if not mask >> (len(keys) - 1 - n) & 1] for mask in range(2 ** len(keys))]
            else:
                keys = list(spec.expressions)
                sets = [keys[:i] for i in range(len(keys) + 1)]   # one grouping per prefix of the list
                if len(keys) > 1:                             # among equal sort keys: the order PostgreSQL 16 was seen to give
                    sets = sets[::-1]
            sets = [plain + s for s in sets]
            keys = plain + keys
            for call_ in target.find_all(exp.Grouping):
                if any(arg.sql() not in {k.sql() for k in keys} for arg in call_.expressions):
                    raise errors.GroupingError("arguments to GROUPING must be grouping expressions of the associated query level")
            branches = []
            for kept in sets:
                b = target.copy()
                for key in ("order", "limit", "offset"):
                    b.set(key, None)
                b.set("group", exp.Group(expressions=[k.copy() for k in kept]) if kept else None)
                names = {k.sql() for k in kept}
                gone = {k.sql() for k in keys} - names
                for call_ in list(b.find_all(exp.Grouping)):  # GROUPING(a, b): one bit per argument that is rolled up
                    bits = 0
                    for arg in call_.expressions:
                        bits = bits * 2 + (0 if arg.sql() in names else 1)
                    call_.replace(exp.Literal.number(bits))
                for part in list(b.selects) + ([b.args["having"]] if b.args.get("having") is not None else []):
                    for c in list(part.find_all(exp.Column)):
                        if c.sql() in gone and c.find_ancestor(exp.AggFunc, exp.Filter) is None:  # FILTER sees the rows
                            c.replace(exp.alias_(exp.Null(), c.name) if isinstance(c.parent, exp.Select) else exp.Null())
                branches.append(self._to_sqlite(b, sources))
            return "SELECT * FROM (" + " UNION ALL ".join(branches) + ")" + self._tail(target, sources)
        distinct = target.args.get("distinct") if isinstance(target, exp.Select) else None
        if distinct is not None and distinct.args.get("on") is not None and tree is target \
                and not any(isinstance(s, exp.Star) or s.find(exp.Star) is not None for s in target.selects):
            on = distinct.args["on"]
            on = list(on.expressions) if isinstance(on, exp.Tuple) else [on]
            order = target.args.get("order")
            ordered = list(order.expressions) if order is not None else []
            aliases = {s.alias: s.this for s in target.selects if isinstance(s, exp.Alias)}
            lead = {(aliases.get(o.this.name, o.this) if isinstance(o.this, exp.Column) else o.this).sql() for o in ordered[:len(on)]}
            if ordered and lead != {(aliases.get(o.name, o) if isinstance(o, exp.Column) else o).sql() for o in on}:
                raise errors.Error("SELECT DISTINCT ON expressions must match initial ORDER BY expressions", "42P10")
            b = target.copy()
            for key in ("distinct", "order", "limit", "offset"):
                b.set(key, None)
            plain = [exp.Ordered(this=(aliases.get(o.this.name, o.this) if isinstance(o.this, exp.Column) and not o.this.table
                                       else o.this).copy(), desc=o.args.get("desc"), nulls_first=o.args.get("nulls_first"))
                     for o in ordered]
            b.set("expressions", [exp.alias_((s.this if isinstance(s, exp.Alias) else s).copy(), f"pg_c{i}")
                                  for i, s in enumerate(target.selects)])
            window = {"order": exp.Order(expressions=[o.copy() for o in plain])} if plain else {}
            b.append("expressions", exp.alias_(exp.Window(this=exp.RowNumber(), partition_by=[o.copy() for o in on], **window), "pg_rn"))
            b.append("expressions", exp.alias_(exp.Window(this=exp.RowNumber(), **{k: v.copy() for k, v in window.items()}), "pg_pos"))
            cols = ", ".join(f"pg_c{i}" for i in range(len(target.selects)))
            rest = exp.Select()
            for key in ("limit", "offset"):
                if target.args.get(key) is not None:
                    rest.set(key, target.args[key].copy())
            return (f"SELECT {cols} FROM ({self._to_sqlite(b, sources)}) WHERE pg_rn = 1 ORDER BY pg_pos"
                    + self._tail(rest, sources))
        if isinstance(target, (exp.Except, exp.Intersect)) and target.args.get("distinct") is False:
            if tree is not target:
                raise errors.NotSimulated("EXCEPT ALL / INTERSECT ALL together with WITH is not simulated")
            names = outputs[0]
            if len(set(names)) != len(names) or "?column?" in names:
                names = [f"c{i}" for i in range(len(names))]
            cols = ", ".join(f'"{n}"' for n in names)
            sides = []
            for side in (target.this, target.expression):
                while isinstance(side, exp.Subquery):
                    side = side.this
                sides.append(self._to_sqlite(side, sources))
            op = "EXCEPT" if isinstance(target, exp.Except) else "INTERSECT"
            numbered = f"SELECT {cols}, row_number() OVER (PARTITION BY {cols}) AS pg_rn FROM"
            return (f"SELECT * FROM (WITH pg_a({cols}) AS ({sides[0]}), pg_b({cols}) AS ({sides[1]}) SELECT {cols} FROM "
                    f"({numbered} pg_a {op} {numbered} pg_b))" + self._tail(target, sources))
        return self._to_sqlite(tree, sources)

    def _dml_main(self, tree) -> tuple:
        tree = self._normalize(tree)
        sources = self._sources(tree)
        outputs = None
        target = tree.this if isinstance(tree, exp.With) else tree
        if isinstance(target, exp.Delete) and target.args.get("using") and target.args.get("returning") is not None \
                and tree is target:
            return self._delete_using_returning(target, sources)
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
            self._coerce_assignments(target, sources)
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
                        cols[colname(s)] = Column(k, sc, None, bigint_of(s, typer)) if k else Column(TEXT)
                        cols[colname(s)].wide = numerics.Wide(typer).of(s)
                        if not k:
                            cols[colname(s)].kind = None
                    ctes[cte.alias] = cols
            for sub in reversed(list(tree.find_all(exp.Subquery))):       # the innermost first
                body = sub.this
                while isinstance(body, (exp.SetOperation, exp.Subquery)):
                    body = body.this
                if sub.alias and isinstance(body, exp.Select):
                    typer = Typer(self.schema, {**sources, **ctes})
                    cols = {}
                    for s in body.selects:
                        if isinstance(s, exp.Star):
                            for alias in self._scope(body):
                                source = {**sources, **ctes}.get(alias)
                                cols.update(self.schema.get(source, {}) if isinstance(source, str) else (source or {}))
                        else:
                            cols[colname(s)] = Column(*typer.of(s), None, bigint_of(s, typer))
                            cols[colname(s)].wide = numerics.Wide(typer).of(s)
                    if isinstance(sub.this, exp.SetOperation):
                        names = list(cols)
                        for leaf in sub.this.find_all(exp.Select):
                            if leaf is body or len(leaf.selects) != len(names) or leaf.find_ancestor(exp.Subquery) is not sub:
                                continue
                            for n, s in zip(names, leaf.selects):
                                both = [o for o in ((cols[n].kind, cols[n].scale), typer.of(s)) if o[0]]
                                held = cols[n].wide or numerics.Wide(typer).of(s)
                                cols[n] = Column(*widest(both))
                                cols[n].wide = held and cols[n].kind == NUM
                    ctes[sub.alias] = cols
            for t in tree.find_all(exp.Table):
                if t.name in ctes and t.alias:
                    ctes[t.alias] = ctes[t.name]
            sources = {**sources, **ctes}
            outputs = self._outputs(select.selects, sources, self._scope(select))
            branches = [b for b in target.find_all(exp.Select) if isinstance(b.parent, exp.SetOperation)
                        or (isinstance(b.parent, exp.Subquery) and isinstance(b.parent.parent, exp.SetOperation))] \
                if isinstance(target, exp.SetOperation) else []
            for branch in branches:                 # a set operation has the widest type of its branches
                _, kinds = self._outputs(branch.selects, sources, self._scope(branch))
                if len(kinds) != len(outputs[1]):
                    continue
                merged = []
                for n, ((ka, sa), (kb, sb)) in enumerate(zip(outputs[1], kinds)):
                    mine, other = (select.selects[n], branch.selects[n]) if len(select.selects) == len(branch.selects) == len(kinds) \
                        else (None, None)
                    literal_side = any(isinstance(x, exp.Literal) and x.is_string for x in (mine, other))
                    if ka in CATEGORY and kb in CATEGORY and CATEGORY[ka] != CATEGORY[kb] and not literal_side:
                        op = type(branch.parent if isinstance(branch.parent, exp.SetOperation) else branch.parent.parent).__name__
                        raise errors.DatatypeMismatch(f"{op.upper()} types {TYPENAME[ka]} and {TYPENAME[kb]} cannot be matched")
                    merged.append(widest([o for o in ((ka, sa), (kb, sb)) if o[0]]))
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
                if isinstance(target, exp.Update) and target.args.get("from_") is not None and tree is target:
                    done = self._update_from_returning(target, table, sources, outputs)
                    if done is not None:
                        return done
        self._check_types(tree, sources)
        if outputs is not None and target.args.get("returning") is not None and isinstance(target, (exp.Delete, exp.Update, exp.Insert)):
            table_node = target.this.this if isinstance(target.this, exp.Schema) else target.this
            own = {table_node.alias_or_name, table_node.name} if isinstance(table_node, exp.Table) else set()
            for col in target.args["returning"].find_all(exp.Column):    # SQLite's RETURNING takes no table prefix
                if col.table in own:
                    col.set("table", None)
        sql = self._compose(tree, target, sources, outputs)
        cur = self._sqlite(sql)
        try:
            raw = cur.fetchall() if outputs is not None else []
        except sqlite3.Error as e:
            raise self._translate(e) from None
        if outputs is None:
            return None, [], cur.rowcount
        names, kinds = outputs
        if isinstance(target, (exp.Insert, exp.Update, exp.Delete)):    # RETURNING in SQLite 3.40: 5.0 comes as 5
            own = self.schema[table]
            whole = {i for i, n in enumerate(names) if n in own and own[n].kind == NUM == kinds[i][0] and affinity(own[n]) == "REAL"}
            raw = [tuple(float(v) if i in whole and type(v) is int else v for i, v in enumerate(row)) for row in raw]
        self._raw = (names, kinds, raw)
        rows = [tuple(convert(v, k, s) for v, (k, s) in zip(row, kinds)) for row in raw]
        if isinstance(target, exp.Select) and not isinstance(tree, (exp.Insert, exp.Update, exp.Delete)):
            return names, rows, len(rows)
        return names, rows, len(rows)

    @staticmethod
    def _scope(select) -> list:
        """The names of the tables of a SELECT's own FROM, in order."""
        items = [select.args["from_"].this] if select.args.get("from_") is not None else []
        items += [j.this for j in select.args.get("joins") or []]
        return [i.alias_or_name for i in items]

    def _check_grouping(self, select: exp.Select):
        group = select.args.get("group")
        if group is not None and group.find(exp.Rollup, exp.Cube, exp.GroupingSets) is not None:
            return
        if select.find(exp.Grouping) is not None:
            raise errors.GroupingError("arguments to GROUPING must be grouping expressions of the associated query level")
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
        inputs = {c for t_ in sources.values() if isinstance(t_, str) for c in self.schema.get(t_, {})}
        for i, s in enumerate(select.selects, 1):
            # a GROUP BY name is an input column first, an output alias only when no input column has it
            if i in positions or s.unalias().sql() in texts or (isinstance(s, exp.Alias) and s.alias in keys
                                                                 and s.alias not in inputs):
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

    def _coerce_selected(self, stmt, select, cols: dict, sources: Optional[dict]):
        """INSERT ... SELECT: an exact numeric that goes into a column of another number type is cast to it."""
        names = [c.name for c in stmt.this.expressions] if isinstance(stmt.this, exp.Schema) else list(cols)
        wide = numerics.Wide(Typer(self.schema, sources or {}, self._scope(select)))
        for name, item in zip(names, list(select.selects)):
            col = cols.get(name)
            if col is not None and col.kind in (INT, NUM, FLOAT) and not col.wide and wide.of(item):
                to = exp.DataType.build(col.sqltype, dialect="postgres")
                item.replace(exp.alias_(exp.Cast(this=item.unalias().copy(), to=to), colname(item)))

    def _coerce_assignments(self, stmt, sources: Optional[dict] = None):
        """A value written into a column is converted to the column's type as PostgreSQL does for an untyped string
        ('42' into an integer, '2024-02-30' into a date is an error); a number is not a boolean."""
        table = stmt.this.this.name if isinstance(stmt.this, exp.Schema) else stmt.this.name
        cols = self.schema.get(table)
        if cols is None:
            return
        pairs = []
        if isinstance(stmt, exp.Insert):
            values = stmt.args.get("expression")
            if isinstance(values, exp.Select) and not values.find(exp.Star):
                self._coerce_selected(stmt, values, cols, sources)
            if not isinstance(values, exp.Values):
                return
            width = max((len(r.expressions) if isinstance(r, exp.Tuple) else 1) for r in values.expressions)
            if not isinstance(stmt.this, exp.Schema) and 0 < width < len(cols):       # fewer values: the first columns
                stmt.set("this", exp.Schema(this=stmt.this, expressions=[exp.to_identifier(c) for c in list(cols)[:width]]))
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
            if col is not None and col.kind in (INT, NUM, FLOAT) and not col.wide and not isinstance(cell, exp.Literal) and \
                    numerics.Wide(Typer(self.schema, sources or {table: table})).of(cell):
                cell.replace(exp.Cast(this=cell.copy(), to=exp.DataType.build(col.sqltype, dialect="postgres")))
                continue
            if col is not None and col.kind in VECTOR_KINDS and not (isinstance(cell, exp.Literal) and cell.is_string) \
                    and Typer(self.schema, {table: table}).of(cell)[0] == TEXT:
                raise errors.DatatypeMismatch(f'column "{name}" is of type {col.kind} but expression is of type text')
            if col is not None and col.kind in VECTOR_KINDS and col.typenode is not None and \
                    not isinstance(cell, exp.Literal):
                have = Typer(self.schema, {table: table}).of(cell)[0]
                if (have in VECTOR_KINDS and have != col.kind) or str(have).startswith("array:"):   # assignment cast
                    cell.replace(exp.Cast(this=cell.copy(), to=col.typenode.copy()))
                    continue
            if col is None or not isinstance(cell, (exp.Literal, exp.Boolean)):
                continue
            if isinstance(cell, exp.Literal) and not cell.is_string:
                cell.meta["pgwide"] = col.wide                  # its digits are kept as written
                if col.kind == BOOL:
                    raise errors.DatatypeMismatch(f'column "{name}" is of type boolean but expression is of type integer')
                digits = [int(x) for x in re.findall(r"\d+", col.sqltype)]
                if col.kind == NUM and digits:
                    scale = digits[1] if len(digits) > 1 else 0
                    with decimal.localcontext() as ctx:
                        ctx.prec = numerics.PRECISION
                        value = Decimal(cell.name).quantize(Decimal(1).scaleb(-scale), rounding=decimal.ROUND_HALF_UP)
                    if abs(value) >= 10 ** (digits[0] - scale):
                        raise errors.NumericValueOutOfRange("numeric field overflow")
                bits = {"SMALLINT": 15, "SMALLSERIAL": 15, "INT": 31, "INTEGER": 31, "SERIAL": 31, "BIGINT": 63,
                        "BIGSERIAL": 63}.get(col.declared)
                if bits and "." not in cell.name and "e" not in cell.name.lower() and int(cell.name) >= 2 ** bits:
                    raise errors.NumericValueOutOfRange({15: "smallint", 31: "integer", 63: "bigint"}[bits] + " out of range")
                continue
            if isinstance(cell, exp.Boolean):
                if col.kind in (INT, NUM, FLOAT):
                    raise errors.DatatypeMismatch(f'column "{name}" is of type {col.sqltype.lower()} but expression is of '
                                                  "type boolean")
                continue
            if col.kind.startswith("array:") and col.sqltype and isinstance(cell, exp.Literal) and cell.is_string and \
                    cell.name.strip().startswith("{"):
                cell.replace(exp.Cast(this=cell.copy(), to=exp.DataType.build(col.sqltype, dialect="postgres")))
                continue
            if col.kind in (INT, NUM, FLOAT, BOOL, DATE, TS, TSTZ, UUID, TIME, JSON, JSONB, BYTES) and col.sqltype:
                cell.replace(exp.Cast(this=cell.copy(), to=exp.DataType.build(col.sqltype, dialect="postgres")))
            elif (col.kind in VECTOR_KINDS or col.kind == BIT) and col.typenode is not None and \
                    isinstance(cell, exp.Literal) and cell.is_string:
                cell.replace(exp.Cast(this=cell.copy(), to=col.typenode.copy()))

    def _next_serial(self, insert, table: str):
        """A SERIAL column takes the next value of its sequence for every row that does not give one; the sequence
        moves also when the insert fails afterwards, and explicit values do not move it."""
        serial = self.meta[table].get("serial")
        always = self.meta[table].get("identity") == "always"
        if isinstance(insert, exp.Update) and serial and always:
            if any(isinstance(s, exp.EQ) and s.this.name == serial for s in insert.expressions):
                raise errors.Error(f'column "{serial}" can only be updated to DEFAULT', "428C9")
        if not isinstance(insert, exp.Insert) or not serial:
            return
        values = insert.args.get("expression")
        if not isinstance(values, exp.Values):
            return
        listed = [c.name for c in insert.this.expressions] if isinstance(insert.this, exp.Schema) else list(self.schema[table])
        if serial in listed:
            at = listed.index(serial)
            for row in values.expressions:
                cells = row.expressions if isinstance(row, exp.Tuple) else [row]
                if at >= len(cells):
                    continue
                if (isinstance(cells[at], exp.Var) and cells[at].name.upper() == "DEFAULT") or self._overriding == "USER":
                    cells[at].replace(exp.Literal.number(self._nextval(table)))
                elif always and not self._overriding:
                    raise errors.Error(f'cannot insert a non-DEFAULT value into column "{serial}"', "428C9")
            return
        if not isinstance(insert.this, exp.Schema):
            return
        insert.this.append("expressions", exp.to_identifier(serial))
        for row in values.expressions:
            row.append("expressions", exp.Literal.number(self._nextval(table)))

    def _outputs(self, selects: list, sources: dict, scope: Optional[list] = None) -> tuple:
        typer = Typer(self.schema, sources, scope)
        names, kinds = [], []
        for s in selects:
            if isinstance(s, exp.Star) or (isinstance(s, exp.Column) and isinstance(s.this, exp.Star)):
                wanted = [s.table] if isinstance(s, exp.Column) and s.table else (scope if scope else list(sources))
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


def _array_quantifiers(tree):
    """x op ANY(ARRAY[a, b]) is (x op a) OR (x op b); ALL is the same with AND (PostgreSQL's NULL rules come with it);
    over an empty array ANY is false and ALL is true."""
    def quantified(node):
        q = node.expression
        if isinstance(q, exp.Any):
            kind, inner = "ANY", q.this
        elif isinstance(q, exp.Anonymous) and q.name.upper() in ("ANY", "ALL") and len(q.expressions) == 1:
            kind, inner = q.name.upper(), q.expressions[0]
        elif isinstance(q, exp.All):
            kind, inner = "ALL", q.this
        else:
            return None
        while isinstance(inner, (exp.Paren, exp.Cast)):
            inner = inner.this
        if not isinstance(inner, exp.Array):
            return None
        return kind, list(inner.expressions)

    def change(node):
        if isinstance(node, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
            found = quantified(node)
            if found is not None:
                kind, items = found
                if not items:
                    return exp.Boolean(this=kind == "ALL")
                parts = [type(node)(this=node.this.copy(), expression=x.copy()) for x in items]
                joined = parts[0]
                for x in parts[1:]:
                    joined = (exp.Or if kind == "ANY" else exp.And)(this=joined, expression=x)
                return exp.Paren(this=joined)
        return node

    return tree.transform(change)


def _unlateral(tree, schema: dict):
    """JOIN LATERAL (SELECT .. FROM t WHERE t.k = outer.x [AND ..] ORDER BY .. LIMIT n) a ON ..: the top n rows per key,
    as a join on the subquery numbered per key (ROW_NUMBER). Other LATERAL forms are left as they are."""
    for lat in list(tree.find_all(exp.Lateral)):
        join = lat.parent
        sub = lat.this
        inner = sub.this if isinstance(sub, exp.Subquery) else sub
        if not isinstance(join, exp.Join) or not isinstance(inner, exp.Select) or inner.args.get("group") is not None \
                or lateral.aggregates(inner) or inner.args.get("distinct") is not None \
                or inner.args.get("offset") is not None or any(e.find(exp.Window) for e in inner.expressions):
            continue                                        # one row number per key does not give these
        mine = {s.alias_or_name for s in inner.find_all(exp.Table)} | {s.name for s in inner.find_all(exp.Table)}
        where = inner.args.get("where")
        if where is None:
            continue
        conds = [where.this]
        while any(isinstance(c, exp.And) for c in conds):
            conds = [x for c in conds for x in ((c.left, c.right) if isinstance(c, exp.And) else (c,))]
        link, rest = None, []
        for c in conds:
            c = c.unnest()
            if link is None and isinstance(c, exp.EQ):
                sides = [c.this, c.expression]
                outer = [s for s in sides if isinstance(s, exp.Column) and s.table and s.table not in mine]
                own = [s for s in sides if isinstance(s, exp.Column) and s not in outer]
                if len(outer) == 1 and len(own) == 1:
                    link = (own[0], outer[0])
                    continue
            rest.append(c)
        if link is None or any(isinstance(col, exp.Column) and col.table and col.table not in mine
                               for r in rest for col in r.find_all(exp.Column)):
            continue
        alias = lat.args.get("alias") or (sub.args.get("alias") if isinstance(sub, exp.Subquery) else None)
        stars = any(e.find(exp.Star) for e in inner.expressions)
        if isinstance(join.parent, exp.Select) and any(e.is_star for e in join.parent.expressions) and (
                stars or alias is None or not lateral.expand_stars(join.parent, alias.name,
                                                                   dict.fromkeys(colname(e) for e in inner.expressions), schema)):
            continue
        own, outer = link
        reach = [c for part in list(inner.expressions) + ([inner.args["order"]] if inner.args.get("order") else [])
                 for c in part.find_all(exp.Column) if c.table == outer.table]
        if reach:                                     # outer columns used in the select list or the order
            home = None
            for src in [tree.args.get("from_").this if tree.args.get("from_") else None] + \
                    [j.this for j in tree.args.get("joins") or []]:
                if isinstance(src, exp.Table) and src.alias_or_name == outer.table:
                    home = src
            if home is None:
                continue
            inner = inner.copy()
            inner = inner.join(exp.Table(this=exp.to_identifier(home.name), alias=exp.TableAlias(
                this=exp.to_identifier("pg_lo"))), on=exp.EQ(this=own.copy(), expression=exp.column(outer.name, table="pg_lo")))
            for c in inner.find_all(exp.Column):
                if c.table == outer.table:
                    c.set("table", exp.to_identifier("pg_lo"))
        limit = inner.args.get("limit")
        order = inner.args.get("order")
        numbered = inner.copy()
        numbered.set("limit", None)
        numbered.set("order", None)
        numbered.set("where", None)
        for r in rest:
            numbered = numbered.where(r.copy())
        order = order.copy() if order is not None else None
        if order is not None:                         # a window cannot see the select's aliases: their expressions
            named = {s.alias: s.this for s in inner.expressions if isinstance(s, exp.Alias)}
            for key in order.expressions:
                if isinstance(key.this, exp.Column) and not key.this.table and key.this.name in named:
                    key.set("this", named[key.this.name].copy())
        rank = exp.Window(this=exp.RowNumber(), partition_by=[own.copy()], order=order)
        numbered.set("expressions", list(numbered.expressions) + [exp.alias_(own.copy(), "_lk"), exp.alias_(rank, "_rn")])
        name = alias.name if alias is not None else "_lat"
        on = exp.EQ(this=exp.column("_lk", table=name), expression=outer.copy())
        if limit is not None:
            on = exp.And(this=on, expression=exp.LTE(this=exp.column("_rn", table=name), expression=limit.expression.copy()))
        if join.args.get("on") is not None and not (isinstance(join.args["on"], exp.Boolean) and join.args["on"].this):
            on = exp.And(this=on, expression=join.args["on"].copy())
        join.set("this", exp.Subquery(this=numbered, alias=exp.TableAlias(this=exp.to_identifier(name))))
        join.set("on", on)
        if str(join.args.get("kind") or "").upper() == "CROSS":
            join.set("kind", None)
    return tree


def _folded(node) -> bool:
    """Whether PostgreSQL's planner evaluates this constant: not in a CASE, and not in a COALESCE argument that comes
    after a constant that is not NULL (the planner drops those before folding them)."""
    child, parent = node, node.parent
    while parent is not None:
        if isinstance(parent, (exp.Case, exp.If)):
            return False
        if isinstance(parent, exp.Coalesce):
            args = [parent.this] + list(parent.expressions)
            at = next((i for i, a in enumerate(args) if a is child), None)
            if at and any(isinstance(a.unnest(), exp.Literal) for a in args[:at]):
                return False
        child, parent = parent, parent.parent
    return True


def quotient_scale(d: Decimal, scale) -> int:
    """The scale PostgreSQL gives a numeric quotient: at least 16 significant digits (fewer decimals as the value
    grows), at least the scale of its operands (scale: -1 for integers, -s for operands of scale s)."""
    size = abs(d)
    digits = 16 if size >= 1 else 20 if size >= Decimal("0.0001") or size == 0 else 24
    if size >= 10000:
        weight = (len(str(int(size))) - 1) // 4
        digits = max(16 - 4 * weight, 0)
    return digits if scale == -1 else max(digits, -scale)


def convert(v, kind, scale):
    if v is not None and isinstance(kind, str) and kind[6:] in VECTOR_KINDS and kind.startswith("array:"):
        # psycopg has no loader for vector[]: it returns PostgreSQL's text of the array
        items = json.loads(v) if isinstance(v, str) else v
        return "{" + ",".join("NULL" if x is None else '"' + str(x).replace("\\", "\\\\").replace('"', '\\"') + '"'
                              for x in items) + "}"
    if v is not None and isinstance(kind, str) and kind.startswith("array:"):
        inner = kind[6:]
        return [convert(x, None if inner == "None" else inner, scale) for x in json.loads(v)]
    if v is not None and kind == UUID:
        return uuid.UUID(str(v))
    if v is not None and kind == TIME:
        if str(v).startswith("24:00:00"):     # valid in PostgreSQL; psycopg cannot read it back, on any Python
            e = errors.DataError(f"can't parse time '{v}': hour must be in 0..23")
            e.client = True
            raise e
        try:
            return datetime.time.fromisoformat(versions.iso(v))
        except ValueError:
            if str(v).startswith("24:00:00"):     # valid in PostgreSQL; psycopg cannot read it back (recorded)
                e = errors.DataError(f"can't parse time '{v}': hour must be in 0..23")
                e.client = True
                raise e from None
            raise errors.DatetimeFieldOverflow(f'date/time field value out of range: "{v}"') from None
    if v is not None and kind in (JSON, JSONB):
        return json.loads(v)
    """A SQLite value as the Python value a PostgreSQL driver returns for the column's type."""
    if v is None:
        return None
    if kind == BOOL:
        return bool(v)
    if kind == INT:
        return int(Decimal(repr(v)).quantize(Decimal(1), rounding=decimal.ROUND_HALF_UP)) if isinstance(v, float) else int(v)
    if kind == NUM:
        if isinstance(v, str) and v.startswith("="):      # an exact result (pg_num_add): its digits are final
            return Decimal(v[1:])
        d = Decimal(str(v)) if not isinstance(v, float) else Decimal(format(v, ".15g"))
        if scale is not None and scale < 0:
            # a quotient or an average: PostgreSQL keeps at least 16 significant digits, so the scale grows as the
            # value gets smaller; the float SQLite computed is turned back into the exact fraction first
            if isinstance(v, float):
                from fractions import Fraction
                frac = next((f for f in (Fraction(v).limit_denominator(10 ** k) for k in range(1, 8))
                             if float(f) == v), Fraction(v).limit_denominator(10 ** 7))   # the simplest exact fraction
                if abs(float(frac) - v) <= 1e-12 * max(1.0, abs(v)):
                    with decimal.localcontext() as ctx:
                        ctx.prec = 60
                        d = Decimal(frac.numerator) / Decimal(frac.denominator)
            size = abs(d)
            digits = 16 if size >= 1 else 20 if size >= Decimal("0.0001") or size == 0 else 24
            if size >= 10000:                         # 16 significant digits less 4 per base-10000 digit of the value
                weight = (len(str(int(size))) - 1) // 4
                digits = max(16 - 4 * weight, 0)
            scale = digits if scale == -1 else max(digits, -scale)     # -1: a quotient of integers (no scale of its own)
            return d.quantize(Decimal(1).scaleb(-scale), rounding=decimal.ROUND_HALF_UP)
        if scale is not None and isinstance(v, int) and not isinstance(v, bool):
            return d                                  # an integer among numerics (a CASE or UNION branch, a constant 0)
        if scale is not None:
            with decimal.localcontext() as ctx:
                ctx.prec = numerics.PRECISION
                return d.quantize(Decimal(1).scaleb(-scale), rounding=decimal.ROUND_HALF_UP)
        return d.quantize(Decimal(1)) if d == d.to_integral_value() and isinstance(v, int) else d
    if kind == FLOAT:
        return float(v)
    if kind == BYTES:                  # an untyped string in a UNION or COALESCE is still its text
        return binary.parse(v)
    if kind in (DATE, TS, TSTZ) and str(v) in ("infinity", "-infinity"):   # psycopg has no infinite dates
        name = "date" if kind == DATE else "timestamp"
        e = errors.DataError(f"{name} too large (after year 10K): '{v}'" if v == "infinity" else
                             f"{name} too small (before year 1): '{v}'")
        e.client = True
        raise e
    if kind == DATE:
        return datetime.date.fromisoformat(str(v)[:10])
    if kind in (TS, TSTZ):
        text = str(v).replace("T", " ")
        dt = datetime.datetime.fromisoformat(versions.iso(text)) if len(text) > 10 else datetime.datetime.combine(
            datetime.date.fromisoformat(text), datetime.time())
        return dt.replace(tzinfo=datetime.timezone.utc) if kind == TSTZ else dt
    if kind == FLOAT and v == "NaN":
        return float("nan")
    if kind == INTERVAL:
        if isinstance(v, str):            # an interval literal that reached the output as its text
            v = modern.interval_seconds(v)
        if v in (float("inf"), float("-inf")):
            return datetime.timedelta(0)  # what psycopg gives for an infinite interval
        return datetime.timedelta(seconds=float(v))
    return v
