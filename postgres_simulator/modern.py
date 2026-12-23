"""SQL added in PostgreSQL 16 and 17 (SQL/JSON constructors, IS JSON, JSON_VALUE / JSON_QUERY / JSON_EXISTS,
JSON_TABLE, and new functions), rewritten into what the engine already runs. versions.gate refuses them first on a
version that does not have them, so here they are always allowed."""
import datetime
import json
import math
import random
import re
import uuid as uuidlib
from decimal import Decimal, InvalidOperation

from sqlglot import exp

from . import errors, versions
from .versions import outside


def _call(name, *args, kind=None, pgname=None):
    node = exp.Anonymous(this=name, expressions=list(args))
    if kind:
        node.meta["pgtype"] = (kind, None)
    if pgname:
        node.meta["pgname"] = pgname
    return node


def _lit(v):
    return exp.null() if v is None else exp.Literal.string(str(v))


# -- text before parsing: the forms the parser does not read
def _overlay(text: str) -> str:
    """overlay(a PLACING b FROM n [FOR m]) as pg_overlay(a, b, n[, m]): the SQL form, read with its keywords."""
    while True:
        words = outside(text)
        m = re.search(r"(?i)\boverlay\s*\(", words)
        if not m:
            return text
        depth, i, cuts = 1, m.end(), {}
        while i < len(words) and depth:
            ch = words[i]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif depth == 1:
                for kw in ("PLACING", "FROM", "FOR"):
                    if words[i:i + len(kw)].upper() == kw and not words[i - 1].isalnum() and \
                            not (i + len(kw) < len(words) and (words[i + len(kw)].isalnum() or words[i + len(kw)] == "_")):
                        cuts.setdefault(kw, i)
            i += 1
        end = i - 1
        if "PLACING" not in cuts or "FROM" not in cuts:
            return text
        a = text[m.end():cuts["PLACING"]]
        b = text[cuts["PLACING"] + 7:cuts["FROM"]]
        n = text[cuts["FROM"] + 4:cuts.get("FOR", end)]
        args = [a, b, n] + ([text[cuts["FOR"] + 3:end]] if "FOR" in cuts else [])
        text = text[:m.start()] + "pg_overlay(" + ", ".join(x.strip() for x in args) + ")" + text[end + 1:]


def _time_precision(text: str) -> str:
    """TIME(p) 'hh:mm:ss.ffff': the literal rounded to p fractional digits (half up), as PostgreSQL stores it."""
    from decimal import ROUND_HALF_UP, Decimal

    def fix(m):
        p, value = int(m.group(1)), m.group(2)
        hms = re.fullmatch(r"(\d{1,2}):(\d{2}):(\d{2}(?:\.\d+)?)", value.strip())
        if not hms:
            return m.group(0)
        total = int(hms.group(1)) * 3600 + int(hms.group(2)) * 60 + Decimal(hms.group(3))
        total = total.quantize(Decimal(1).scaleb(-p), rounding=ROUND_HALF_UP)
        h, rest = divmod(total, 3600)
        mi, s = divmod(rest, 60)
        sec = f"{s:0{3 + p if p else 2}.{p}f}" if p else f"{int(s):02d}"
        return f"TIME '{int(h):02d}:{int(mi):02d}:{sec}'"
    return re.sub(r"(?i)\bTIME\s*\(\s*(\d)\s*\)\s*'([^']*)'", fix, text)


def prepare(text: str, version: int) -> str:
    text = _overlay(text)
    text = _time_precision(text)
    words = outside(text)                       # 1.000::numeric keeps its scale: the literal is read as text
    for m in reversed(list(re.finditer(r"(?<![\w.'])(\d+\.\d+)(\s*::\s*(?:numeric|decimal)\b(?!\s*\())", words, re.I))):
        text = text[:m.start(1)] + "'" + m.group(1) + "'" + text[m.end(1):]
    words = outside(text)

    def edit(pattern, replace):
        nonlocal text, words
        out, pos = [], 0
        for m in re.finditer(pattern, words, re.I | re.S):
            out.append(text[pos:m.start()] + replace(m))
            pos = m.end()
        text = "".join(out) + text[pos:]
        words = outside(text)

    edit(r"\bIS\s+(NOT\s+)?JSON(\s+(?:VALUE|ARRAY|OBJECT|SCALAR))?\s+WITH\s+UNIQUE\s+KEYS\b",
         lambda m: m.group(0)[:-len("KEYS")].rstrip())
    edit(r"\bIS\s+(NOT\s+)?JSON(\s+(?:VALUE|ARRAY|OBJECT|SCALAR))?\s+WITHOUT\s+UNIQUE(\s+KEYS)?\b",
         lambda m: m.group(0)[:m.group(0).upper().index("WITHOUT")].rstrip())
    edit(r"\bto_timestamp\s*\((?=[^()]*(?:\([^()]*\)[^()]*)*,)", lambda m: "pg_to_timestamp_fmt(")
    edit(r"\(\s*pg_input_error_info\s*\(([^()]*)\)\s*\)\s*\.\s*(\w+)",
         lambda m: f"pg_input_error_field({text[m.start(1):m.end(1)]}, '{m.group(2).lower()}')")
    if version >= 16:
        text = re.sub(r"'\+infinity'", "'infinity'", text)
    else:
        # 15 takes 'epoch' or 'infinity' among other fields and keeps only that word
        text = re.sub(r"(?i)'([^']*\b(epoch|infinity)\b[^']*)'(\s*::\s*(timestamp|timestamptz|date))",
                      lambda m: f"'{m.group(2).lower()}'{m.group(3)}" if m.group(1).strip().lower() not in ("epoch", "infinity", "+infinity", "-infinity")
                      else m.group(0), text)
    return text


# -- JSON paths, lax mode: $, .key, ."key", .*, [n], [*], [last]
def path_items(doc, path: str) -> list:
    p = path.strip()
    strict = False
    m = re.match(r"(?i)(strict|lax)\s+", p)
    if m:
        strict, p = m.group(1).lower() == "strict", p[m.end():]
    if not p.startswith("$"):
        raise errors.Error(f'syntax error at or near "{p[:1]}" of jsonpath input', "42601")
    items, i = [doc], 1
    while i < len(p):
        c = p[i]
        if c == ".":
            m = re.match(r'\.(?:"((?:[^"\\]|\\.)*)"|(\*)|([A-Za-z_$][\w$]*))', p[i:])
            if not m:
                raise errors.Error("syntax error in jsonpath", "42601")
            key, star = m.group(1) if m.group(1) is not None else m.group(3), m.group(2)
            nxt = []
            for o in items:
                for x in (o if isinstance(o, list) and not strict else [o]):
                    if isinstance(x, dict):
                        nxt += list(x.values()) if star else ([x[key]] if key in x else [])
                    elif strict:
                        raise errors.Error("jsonpath member accessor can only be applied to an object", "2203A")
            items, i = nxt, i + m.end()
        elif c == "[":
            j = p.index("]", i)
            inside = p[i + 1:j].strip()
            nxt = []
            for o in items:
                arr = o if isinstance(o, list) else ([o] if not strict else None)
                if arr is None:
                    raise errors.Error("jsonpath array accessor can only be applied to an array", "22039")
                if inside == "*":
                    nxt += arr
                    continue
                for part in inside.split(","):
                    part = part.strip().replace("last", str(len(arr) - 1))
                    lo, _, hi = part.partition(" to ")
                    try:
                        a = int(eval_index(lo))
                        b = int(eval_index(hi)) if hi else a
                    except ValueError:
                        raise errors.Error("syntax error in jsonpath", "42601") from None
                    nxt += [arr[k] for k in range(a, b + 1) if 0 <= k < len(arr)]
            items, i = nxt, j + 1
        elif c.isspace():
            i += 1
        else:
            raise errors.NotSimulated(f"this JSON path is not simulated: {path}")
    return items


def eval_index(text: str) -> int:
    t = text.strip()
    m = re.fullmatch(r"(-?\d+)\s*([+-])\s*(\d+)", t)
    if m:
        return int(m.group(1)) + (1 if m.group(2) == "+" else -1) * int(m.group(3))
    return int(t)


def _loads(text):
    try:
        return json.loads(text, parse_float=Decimal)
    except (ValueError, TypeError):
        raise errors.InvalidTextRepresentation("invalid input syntax for type json") from None


def _dumps(o):
    from .jsonb import dumps
    return dumps(o)


def _scalar_text(o):
    if o is None:
        return None
    if o is True or o is False:
        return "true" if o else "false"
    if isinstance(o, Decimal):
        return format(o, "f")
    return str(o)


_INT_RANGE = {"int": 2 ** 31, "smallint": 2 ** 15, "bigint": 2 ** 63}


def _convert(text, kind):
    """JSON_VALUE's RETURNING: the item's text as the type; ValueError when it is not one."""
    if text is None:
        return None
    if kind in _INT_RANGE:
        n = int(text.strip())
        if not -_INT_RANGE[kind] <= n < _INT_RANGE[kind]:
            raise ValueError("out of range")
        return n
    if kind == "bool":
        low = text.strip().lower()
        if low in ("true", "t", "yes", "y", "on", "1"):
            return 1
        if low in ("false", "f", "no", "n", "off", "0"):
            return 0
        raise ValueError("not a boolean")
    if kind in ("numeric", "float"):
        try:
            d = Decimal(text.strip())
        except InvalidOperation:
            raise ValueError("not a number") from None
        return float(d) if kind == "float" else format(d, "f")
    return text


def install(fn, version=17):
    from . import sqljson
    sqljson.install(fn, version)
    def absent(text):
        if text is None:
            return None
        o = _loads(text)
        if isinstance(o, list):
            o = [x for x in o if x is not None]
        elif isinstance(o, dict):
            o = {k: v for k, v in o.items() if v is not None}
        return json.dumps(o, separators=(", ", ": "), default=str)

    def is_json(text, kind, unique):
        if text is None:
            return None
        pairs_seen = []

        def hook(pairs):
            keys = [k for k, _ in pairs]
            pairs_seen.append(len(keys) != len(set(keys)))
            return dict(pairs)
        try:
            o = json.loads(str(text), object_pairs_hook=hook, parse_float=Decimal)
        except ValueError:
            return 0
        if unique and any(pairs_seen):
            return 0
        kind = (kind or "VALUE").upper()
        if kind == "OBJECT":
            return int(isinstance(o, dict))
        if kind == "ARRAY":
            return int(isinstance(o, list))
        if kind == "SCALAR":
            return int(not isinstance(o, (dict, list)))
        return 1

    def json_value(doc, path, kind, err_mode, err_default, empty_mode, empty_default):
        if doc is None or path is None:
            return None
        try:
            items = path_items(_loads(doc), path)
            if not items:
                if empty_mode == "error":
                    raise errors.Error("no SQL/JSON item found for specified path", "2203F")
                return empty_default if empty_mode == "default" else None
            if len(items) > 1 or isinstance(items[0], (dict, list)):
                raise errors.Error("JSON path expression in JSON_VALUE should return single scalar item", "2203F")
            try:
                return _convert(_scalar_text(items[0]), kind)
            except ValueError:
                raise errors.InvalidTextRepresentation(
                    f'invalid input syntax for type {kind}: "{_scalar_text(items[0])}"') from None
        except errors.Error:
            if err_mode == "error":
                raise
            return err_default if err_mode == "default" else None

    def json_query(doc, path, wrap, err_mode):
        if doc is None or path is None:
            return None
        try:
            items = path_items(_loads(doc), path)
            if wrap:
                return _dumps(items) if items else None
            if not items:
                return None
            if len(items) > 1:
                raise errors.Error("JSON path expression in JSON_QUERY should return single item without wrapper",
                                   "22034")
            return _dumps(items[0])
        except errors.Error:
            if err_mode == "error":
                raise
            return None

    def json_exists(doc, path):
        if doc is None or path is None:
            return None
        try:
            return int(bool(path_items(_loads(doc), path)))
        except errors.Error:
            return 0

    def random_between(a, b):
        if a is None or b is None:
            return None
        if a > b:
            raise errors.Error("lower bound must be less than or equal to upper bound", "22023")
        if isinstance(a, int) and isinstance(b, int):
            return random.randint(a, b)
        return random.uniform(float(a), float(b))

    def to_base(v, base, bits):
        if v is None:
            return None
        n = int(v) & ((1 << bits) - 1)
        return format(n, "b" if base == 2 else "o")

    def shuffle(arr):
        if arr is None:
            return None
        items = json.loads(arr)
        random.shuffle(items)
        return json.dumps(items)

    def sample(arr, n):
        if arr is None or n is None:
            return None
        items = json.loads(arr)
        if not 0 <= n <= len(items):
            raise errors.Error("sample size must be between 0 and " + str(len(items)), "22023")
        return json.dumps(random.sample(items, n))

    def uuid_version(u):
        if u is None:
            return None
        v = uuidlib.UUID(str(u))
        return v.version if v.variant == uuidlib.RFC_4122 else None

    def uuid_timestamp(u):
        if u is None:
            return None
        v = uuidlib.UUID(str(u))
        if v.variant != uuidlib.RFC_4122 or v.version != 1:
            return None
        when = datetime.datetime(1582, 10, 15) + datetime.timedelta(microseconds=v.time // 10)
        return when.strftime("%Y-%m-%d %H:%M:%S") + (f".{when.microsecond:06d}".rstrip("0") if when.microsecond else "")

    def size_bytes(text, version):
        if text is None:
            return None
        m = re.fullmatch(r"\s*([+-]?\d+(?:\.\d+)?)\s*(\w*)\s*", str(text))
        units = {"": 1, "kb": 1024, "mb": 1024 ** 2, "gb": 1024 ** 3, "tb": 1024 ** 4, "pb": 1024 ** 5}
        if version >= 16:
            units["b"] = 1
        if not m or m.group(2).lower() not in units:
            raise errors.Error(f'invalid size: "{text}"', "22023")
        return int(Decimal(m.group(1)) * units[m.group(2).lower()])

    def zoned_add(ts, interval, zone, sign):
        """date_add / date_subtract: months and days move the wall clock of `zone`, the rest moves the instant."""
        if ts is None or interval is None or zone is None:
            return None
        if isinstance(interval, (int, float)):           # an interval column: kept as seconds; whole days are days
            whole, rest = divmod(float(interval), 86400)
            months, days, seconds = 0, int(whole), rest
        else:
            months, days, seconds = interval_parts(interval)
        utc = datetime.datetime.fromisoformat(versions.iso(ts)).replace(tzinfo=datetime.timezone.utc)
        local = utc.astimezone(zone_info(zone))
        total = local.year * 12 + local.month - 1 + sign * months
        year, month = divmod(total, 12)
        last = [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31,
                30, 31][month]
        wall = local.replace(tzinfo=None, year=year, month=month + 1, day=min(local.day, last)) + \
            datetime.timedelta(days=sign * days)
        moved = wall.replace(tzinfo=zone_info(zone)).astimezone(datetime.timezone.utc) + \
            datetime.timedelta(seconds=sign * seconds)
        moved = moved.replace(tzinfo=None)
        return moved.strftime("%Y-%m-%d %H:%M:%S") + (f".{moved.microsecond:06d}".rstrip("0") if moved.microsecond else "")

    fn("pg_json_absent", 1, absent)
    fn("pg_is_json", 3, is_json)
    fn("pg_json_value", 7, json_value)
    fn("pg_json_query", 4, json_query)
    fn("pg_json_exists", 2, json_exists)
    fn("pg_erf", 1, lambda x: None if x is None else "NaN" if x == "NaN" else math.erf(float(x)))
    fn("pg_erfc", 1, lambda x: None if x is None else "NaN" if x == "NaN" else math.erfc(float(x)))

    def interval_arith(a, b, sign):
        if a is None or b is None:
            return None
        out = float(a) + sign * float(b)
        if math.isnan(out):                             # infinity minus infinity
            raise errors.Error("interval out of range", "22008")
        return out
    fn("pg_interval_arith", 3, interval_arith)
    fn("pg_random_normal", 2, lambda m, s: None if m is None or s is None else random.gauss(m, s), deterministic=False)
    fn("pg_random_between", 2, random_between, deterministic=False)
    fn("pg_to_base", 3, to_base)
    fn("pg_array_shuffle", 1, shuffle, deterministic=False)
    fn("pg_array_sample", 2, sample, deterministic=False)
    fn("pg_uuid_version", 1, uuid_version)
    fn("pg_uuid_timestamp", 1, uuid_timestamp)
    fn("pg_size_bytes", 2, size_bytes)

    def to_array(v):
        if v is None:
            return None
        text = str(v).strip()
        if text.startswith("["):
            return text
        if text.startswith("{") and text.endswith("}"):
            body = text[1:-1].strip()
            if not body:
                return "[]"
            items = []
            for part in re.findall(r'"((?:[^"\\]|\\.)*)"|([^,]+)', body):
                quoted, plain = part
                value = quoted if quoted or plain == "" else plain.strip()
                items.append(None if not quoted and value.upper() == "NULL" else value)
            return json.dumps([_number_or_text(x) for x in items])
        raise errors.Error(f'malformed array literal: "{v}"', "22P02")
    fn("pg_to_array", 1, to_array)
    def to_interval(v):
        if v is None or isinstance(v, (int, float)):
            return v
        if version < 17 and re.fullmatch(r"\s*[+-]?infinity\s*", str(v), re.I):
            raise errors.InvalidDatetimeFormat(f'invalid input syntax for type interval: "{v}"')
        return interval_seconds(v)
    fn("pg_to_interval", 1, to_interval)

    def add_seconds(ts, seconds, sign):
        if ts is None or seconds is None:
            return None
        if str(ts) in ("infinity", "-infinity"):
            return str(ts)
        if seconds in (float("inf"), float("-inf")):
            return "infinity" if sign * seconds > 0 else "-infinity"
        when = datetime.datetime.fromisoformat(versions.iso(ts)) + datetime.timedelta(seconds=sign * float(seconds))
        return when.strftime("%Y-%m-%d %H:%M:%S") + (f".{when.microsecond:06d}".rstrip("0") if when.microsecond else "")
    fn("pg_add_seconds", 3, add_seconds)
    fn("pg_zoned_add", 4, zoned_add)
    fn("pg_to_timestamp_fmt", 2, lambda v, f: to_timestamp_fmt(v, f, version))


# -- the parsed statement
def _modes(cond):
    """(mode, default) of ON ERROR and ON EMPTY from sqlglot's OnCondition: null, error or default."""
    out = {}
    for part in ("error", "empty"):
        v = cond.args.get(part) if cond is not None else None
        if v is None:
            out[part] = ("null", None)
        elif isinstance(v, str):
            out[part] = ("error", None) if v.upper().startswith("ERROR") else ("null", None)
        else:
            out[part] = ("default", v)
    return out


def _kind_of(datatype) -> str:
    if datatype is None or datatype is False:
        return "text"
    name = datatype.this.name.upper() if hasattr(datatype.this, "name") else str(datatype.this).upper()
    return {"INT": "int", "INTEGER": "int", "SMALLINT": "smallint", "BIGINT": "bigint", "BOOLEAN": "bool",
            "DECIMAL": "numeric", "NUMERIC": "numeric", "DOUBLE": "float", "FLOAT": "float", "REAL": "float"}.get(name, "text")


def _pgkind(kind: str) -> str:
    return {"int": "int", "smallint": "int", "bigint": "int", "bool": "bool", "numeric": "numeric",
            "float": "float"}.get(kind, "text")


def _constant(node):
    """The text of a constant JSON document (a string literal, maybe cast), else None."""
    while isinstance(node, (exp.Cast, exp.Paren)):
        node = node.this
    return node.name if isinstance(node, exp.Literal) and node.is_string else None


def rewrite(tree, version: int, probe):
    """Rewrite the 16/17 forms into the engine's own; `probe(sql)` runs a statement on a new database and returns
    (ok, error) for pg_input_is_valid."""
    def change(node):
        done = _sqljson_node(node, version, probe)
        if done is not None:
            return done
        if isinstance(node, exp.JSONObject):
            args = []
            for kv in node.expressions:
                args += [kv.this, kv.expression]
            built = _call("json_build_object", *args, pgname="json_object")
            if str(node.args.get("null_handling") or "").upper().startswith("ABSENT"):
                return _call("pg_json_absent", built, kind="json", pgname="json_object")
            return built
        if isinstance(node, exp.JSONObjectAgg):
            kv = node.expressions[0]
            agg = exp.JSONBObjectAgg(this=kv.this, expression=kv.expression)
            agg.meta["pgtype"], agg.meta["pgname"] = ("json", None), "json_objectagg"
            return agg
        if isinstance(node, exp.Anonymous):
            name = node.name.lower()
            args = list(node.expressions)
            if name in ("json_array", "json_array_keep"):
                built = _call("json_build_array", *args, pgname="json_array")
                return built if name == "json_array_keep" else _call("pg_json_absent", built, kind="json", pgname="json_array")
            if name == "json_arrayagg":
                inner = args[0].this if isinstance(args[0], exp.Order) else args[0]
                agg = _call("json_agg", *args, pgname="json_arrayagg")
                filt = exp.Filter(this=agg, expression=exp.Where(this=exp.Not(this=exp.Is(this=inner.copy(), expression=exp.Null()))))
                filt.meta["pgname"] = "json_arrayagg"
                return filt
            if name == "json" and len(args) == 1:
                cast = exp.Cast(this=args[0], to=exp.DataType.build("JSON"))
                cast.meta["pgname"] = "json"
                return cast
            if name in ("json_query", "json_query_wrap"):
                return _call("pg_json_query", args[0], args[1], exp.Literal.number(int(name == "json_query_wrap")),
                             _lit("null"), kind="jsonb", pgname="json_query")
            if name == "json_exists":
                return _call("pg_json_exists", args[0], args[1], kind="bool", pgname="json_exists")
            if name == "json_scalar":
                node2 = _call("to_json", args[0], pgname="json_scalar")
                return node2
            if name == "json_serialize":
                cast = exp.Cast(this=args[0], to=exp.DataType.build("TEXT"))
                cast.meta["pgname"] = "json_serialize"
                return cast
            if name in ("erf", "erfc"):
                return _call("pg_" + name, args[0], kind="float", pgname=name)
            if name == "random_normal":
                mean = args[0] if args else exp.Literal.number(0)
                sd = args[1] if len(args) > 1 else exp.Literal.number(1)
                return _call("pg_random_normal", mean, sd, kind="float", pgname=name)
            if name in ("to_bin", "to_oct"):                 # the width of the argument's type is known later
                return _call("pg_to_base_typed", args[0], exp.Literal.number(2 if name == "to_bin" else 8),
                             kind="text", pgname=name)
            if name == "array_shuffle":
                node2 = _call("pg_array_shuffle", args[0], pgname=name)
                node2.meta["pgarray"] = args[0]
                return node2
            if name == "array_sample":
                node2 = _call("pg_array_sample", args[0], args[1], pgname=name)
                node2.meta["pgarray"] = args[0]
                return node2
            if name == "uuid_extract_version":
                return _call("pg_uuid_version", args[0], kind="int", pgname=name)
            if name == "uuid_extract_timestamp":
                return _call("pg_uuid_timestamp", args[0], kind="timestamptz", pgname=name)
            if name == "unicode_version":
                return exp.Alias(this=exp.Literal.string("15.1"), alias="unicode_version") if \
                    isinstance(node.parent, exp.Select) else exp.Literal.string("15.1")
            if name == "pg_size_bytes":
                return _call("pg_size_bytes", args[0], exp.Literal.number(version), kind="int", pgname=name)
            if name == "pg_input_is_valid" and len(args) == 2:
                value, typename = _constant(args[0]), _constant(args[1])
                if value is None or typename is None:
                    raise errors.NotSimulated("pg_input_is_valid of a non-constant is not simulated")
                ok, _ = probe(f"SELECT {exp.Literal.string(value).sql()}::{typename}")
                out = exp.Boolean(this=ok)
                out.meta["pgname"] = name
                return out
            if name == "pg_input_error_field" and len(args) == 3:
                value, typename = _constant(args[0]), _constant(args[1])
                if value is None or typename is None:
                    raise errors.NotSimulated("pg_input_error_info of a non-constant is not simulated")
                ok, err = probe(f"SELECT {exp.Literal.string(value).sql()}::{typename}")
                field = args[2].name
                found = None if ok else {"message": str(err), "sql_error_code": err.sqlstate}.get(field)
                out = exp.Literal.string(found) if found is not None else exp.null()
                out = exp.Cast(this=out, to=exp.DataType.build("TEXT"))
                out.meta["pgname"] = field
                return out
            if name == "date_subtract" and len(args) in (2, 3):
                return _zoned(args[0], args[1], args[2] if len(args) == 3 else exp.Literal.string("UTC"), exp.Sub, name)
        if isinstance(node, exp.DateAdd) and node.args.get("unit") is None and version >= 16:   # the session's zone
            return _zoned(node.this, node.expression, exp.Literal.string("UTC"), exp.Add, "date_add")
        if isinstance(node, exp.DateAdd) and isinstance(node.args.get("unit"), exp.Var) and \
                node.args["unit"].name.upper() not in ("DAY", "MONTH", "YEAR", "HOUR", "MINUTE", "SECOND", "WEEK"):
            return _zoned(node.this, node.expression, exp.Literal.string(node.args["unit"].name), exp.Add, "date_add")
        if isinstance(node, exp.Anonymous) and node.name.lower() == "pg_to_timestamp_fmt":
            return _call("pg_to_timestamp_fmt", *node.expressions, kind="timestamptz", pgname="to_timestamp")
        both_intervals = isinstance(node.parent, (exp.Add, exp.Sub)) and all(
            isinstance(x, exp.Interval) or (isinstance(x, exp.Cast) and x.to.is_type("interval"))
            for x in (node.parent.this, node.parent.expression))
        if isinstance(node, exp.Interval) and isinstance(node.this, exp.Literal) and (both_intervals or (
                not isinstance(node.parent, (exp.Add, exp.Sub, exp.GenerateSeries, exp.ExplodingGenerateSeries,
                                             exp.DateAdd)) and not (isinstance(node.parent, exp.Anonymous) and
                                                                    node.parent.name.lower().startswith("date_")))):
            spec = node.this.name + (" " + node.args["unit"].name if node.args.get("unit") is not None else "")
            if re.fullmatch(r"\s*[+-]?infinity\s*", spec, re.I) and version < 17:
                raise errors.InvalidDatetimeFormat(f'invalid input syntax for type interval: "{spec.strip()}"')
            seconds = interval_seconds(spec)                 # INTERVAL '...' on its own is its seconds
            out = exp.Literal.number(seconds if abs(seconds) != float("inf") else ("-9e999" if seconds < 0 else "9e999"))
            out.meta["pgtype"], out.meta["pgname"] = ("interval", None), "interval"
            return out
        if isinstance(node, exp.Cast) and node.to.is_type("interval") and isinstance(node.this, exp.Literal) and \
                node.this.is_string:
            if isinstance(node.parent, (exp.Add, exp.Sub, exp.GenerateSeries, exp.ExplodingGenerateSeries, exp.DateAdd)):
                # date arithmetic and series read the interval's text
                return exp.Interval(this=exp.Literal.string(node.this.name))
            seconds = interval_seconds(node.this.name)                      # elsewhere an interval is its seconds
            out = exp.Literal.number(seconds if abs(seconds) != float("inf") else ("-9e999" if seconds < 0 else "9e999"))
            out.meta["pgtype"], out.meta["pgname"] = ("interval", None), "interval"
            return out
        if isinstance(node, exp.Rand) and node.args.get("lower") is not None:
            return _call("pg_random_between", node.this, node.args["lower"], pgname="random",
                         kind=None)
        if isinstance(node, exp.Is) and isinstance(node.expression, exp.JSON):
            j = node.expression
            kind = j.this if isinstance(j.this, str) else None
            out = _call("pg_is_json", node.this, _lit(kind), exp.Literal.number(int(bool(j.args.get("unique")))),
                        kind="bool", pgname="?column?")
            return out
        if isinstance(node, exp.JSONValue):
            modes = _modes(node.args.get("on_condition"))
            kind = _kind_of(node.args.get("returning"))
            (emode, edefault), (ymode, ydefault) = modes["error"], modes["empty"]
            return _call("pg_json_value", node.this, node.args["path"], _lit(kind), _lit(emode), edefault or exp.null(),
                         _lit(ymode), ydefault or exp.null(), kind=_pgkind(kind), pgname="json_value")
        if isinstance(node, exp.Column) and not node.table and node.name.upper() == "SYSTEM_USER" and \
                not node.args.get("this").args.get("quoted"):
            out = exp.Literal.string("scram-sha-256:postgres")
            return exp.Alias(this=out, alias="system_user") if isinstance(node.parent, exp.Select) else out
        if isinstance(node, exp.Table) and isinstance(node.this, exp.JSONTable):
            return _json_table(node)
        if isinstance(node, exp.Table) and isinstance(node.this, exp.Anonymous) and node.this.name.lower() == "pg_input_error_info":
            args = node.this.expressions
            value, typename = _constant(args[0]), _constant(args[1])
            if value is None or typename is None:
                raise errors.NotSimulated("pg_input_error_info of a non-constant is not simulated")
            ok, err = probe(f"SELECT {exp.Literal.string(value).sql()}::{typename}")
            row = [None, None, None, None] if ok else [str(err), None, None, err.sqlstate]
            alias = node.alias or "pg_input_error_info"
            values = ", ".join("CAST(NULL AS TEXT)" if v is None else f"CAST({exp.Literal.string(v).sql()} AS TEXT)" for v in row)
            import sqlglot
            sub = sqlglot.parse_one(f"SELECT * FROM (SELECT v.message, v.detail, v.hint, v.sql_error_code FROM (VALUES "
                                    f"({values})) AS v(message, detail, hint, sql_error_code)) AS {alias}",
                                    read="postgres").args["from_"].this
            return sub
        return node

    tree = tree.transform(change)
    for _ in range(8):                  # calls inside the calls made above, which the walk does not enter
        changed = False
        for node in list(tree.find_all(exp.Column, exp.Anonymous, exp.JSONBPathExists, exp.MatchAgainst)):
            if isinstance(node, exp.Anonymous) and node.meta.get("pgname"):
                continue
            if isinstance(node, exp.Column) and not (node.name == "_sj_first" and node.table == "_sj_q"):
                continue
            done = _sqljson_node(node, version, probe)
            if done is not None and done is not node:
                node.replace(done)
                changed = True
        if not changed:
            break
    return tree


def _zoned(ts, interval, zone, op, name):
    """date_add / date_subtract with a time zone; the interval must be written out (a literal)."""
    inner = interval
    while isinstance(inner, (exp.Cast, exp.Paren)):
        inner = inner.this
    if isinstance(inner, exp.Interval):
        text = inner.this.name + (" " + inner.args["unit"].name if inner.args.get("unit") is not None else "")
    elif isinstance(inner, exp.Literal) and inner.is_string:
        text = inner.name
    else:
        return _call("pg_zoned_add", ts, interval, zone, exp.Literal.number(1 if op is exp.Add else -1),
                     kind="timestamptz", pgname=name)
    return _call("pg_zoned_add", ts, exp.Literal.string(text), zone, exp.Literal.number(1 if op is exp.Add else -1),
                 kind="timestamptz", pgname=name)


def _json_table(node):
    """JSON_TABLE over a constant document becomes a VALUES list with the column types."""
    import sqlglot
    jt = node.this
    doc = _constant(jt.this)
    if doc is None:
        raise errors.NotSimulated("JSON_TABLE over a column is not simulated")
    path = jt.args.get("path")
    path = path.name if path is not None else "$"
    rows = path_items(_loads(doc), path)
    cols = jt.args["schema"].expressions
    names, kinds, data = [], [], []
    for c in cols:
        if c.args.get("nested_schema") is not None:
            raise errors.NotSimulated("NESTED PATH in JSON_TABLE is not simulated")
        names.append(c.name)
        kinds.append("INT" if c.args.get("ordinality") else (c.args["kind"].sql(dialect="postgres") if c.args.get("kind") else "TEXT"))
    for n, item in enumerate(rows, 1):
        row = []
        for c, kind in zip(cols, kinds):
            if c.args.get("ordinality"):
                row.append(str(n))
                continue
            p = c.args.get("path")
            found = path_items(item, p.name if p is not None else "$." + c.name)
            if len(found) != 1:
                row.append("NULL")
                continue
            v = found[0]
            if c.args.get("format_json") or isinstance(v, (dict, list)) and kind.upper() in ("JSON", "JSONB"):
                text = _dumps(v)
            elif isinstance(v, (dict, list)):
                row.append("NULL")
                continue
            else:
                text = _scalar_text(v)
            row.append("NULL" if text is None else f"CAST({exp.Literal.string(text).sql()} AS {kind})")
        data.append("(" + ", ".join(row) + ")")
    alias = node.alias or "json_table"
    collist = ", ".join(f'"{n}"' for n in names)
    if data:
        body = f"SELECT {', '.join('v.' + chr(34) + n + chr(34) for n in names)} FROM (VALUES {', '.join(data)}) AS v({collist})"
    else:
        body = "SELECT " + ", ".join(f'CAST(NULL AS {k}) AS "{n}"' for n, k in zip(names, kinds)) + " WHERE false"
    return sqlglot.parse_one(f"SELECT * FROM ({body}) AS {alias}", read="postgres").args["from_"].this


def interval_seconds(text: str) -> float:
    """Seconds of an interval's text as psycopg reads it back (a month is 30 days, a year 365.25 days)."""
    t = str(text).strip().lower()
    total = 0.0
    units = {"year": 365.25 * 86400, "yr": 365.25 * 86400, "y": 365.25 * 86400, "month": 30 * 86400, "mon": 30 * 86400,
             "week": 7 * 86400, "w": 7 * 86400, "day": 86400, "d": 86400, "hour": 3600, "hr": 3600, "h": 3600,
             "minute": 60, "min": 60, "m": 60, "second": 1, "sec": 1, "s": 1, "millisecond": 0.001, "ms": 0.001,
             "microsecond": 1e-6, "us": 1e-6}
    for num, unit in re.findall(r"([+-]?\d+(?:\.\d+)?)\s*([a-z]+)", t):
        u = unit if unit in units else unit.rstrip("s")
        if u not in units:
            raise errors.InvalidDatetimeFormat(f'invalid input syntax for type interval: "{text}"')
        total += float(num) * units[u]
    m = re.search(r"([+-])?(\d+):(\d{2})(?::(\d{2}(?:\.\d+)?))?", t)
    if m:
        part = int(m.group(2)) * 3600 + int(m.group(3)) * 60 + float(m.group(4) or 0)
        total += -part if m.group(1) == "-" else part
    if re.search(r"\bago\b", t):
        total = -total
    if re.fullmatch(r"\+?infinity|-infinity", t.strip()):
        return float("-inf") if t.startswith("-") else float("inf")
    return total


def interval_parts(text: str) -> tuple:
    """(months, days, seconds) of an interval's text."""
    t = str(text).strip().lower()
    months, days, seconds = 0, 0, 0.0
    for num, unit in re.findall(r"([+-]?\d+(?:\.\d+)?)\s*([a-z]+)", t):
        n, u = float(num), unit.rstrip("s") if unit not in ("s", "ms", "us") else unit
        if u in ("year", "yr", "y"):
            months += int(n * 12)
        elif u in ("month", "mon"):
            months += int(n)
        elif u in ("week", "w"):
            days += int(n * 7)
        elif u in ("day", "d"):
            days += int(n)
        else:
            seconds += n * {"hour": 3600, "hr": 3600, "h": 3600, "minute": 60, "min": 60, "m": 60, "second": 1, "sec": 1,
                            "s": 1, "millisecond": 0.001, "ms": 0.001}.get(u, 0)
    m = re.search(r"([+-])?(\d+):(\d{2})(?::(\d{2}(?:\.\d+)?))?", t)
    if m:
        part = int(m.group(2)) * 3600 + int(m.group(3)) * 60 + float(m.group(4) or 0)
        seconds += -part if m.group(1) == "-" else part
    if re.search(r"\bago\b", t):
        months, days, seconds = -months, -days, -seconds
    return months, days, seconds


_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def to_timestamp_fmt(value, fmt, version):
    """to_timestamp(text, format) for the common patterns; OF and TZ are read from 17 on."""
    if value is None or fmt is None:
        return None
    tokens = re.findall(r"YYYY|HH24|HH12|HH|MI|SS|MS|US|TZH|TZM|OF|TZ|tz|Month|MONTH|month|Mon|MON|mon|MM|DD|AM|PM|"
                        r"am|pm|A\.M\.|P\.M\.|\s+|.", fmt)
    tokens = ["TZ" if t == "tz" else t for t in tokens]
    if version < 17 and any(t in ("OF", "TZ") for t in tokens):
        bad = next(t for t in tokens if t in ("OF", "TZ"))
        raise errors.Error(f'formatting field "{bad}" is only supported in to_char', "0A000")
    text, pos = str(value), 0
    parts = {"year": 1, "month": 1, "day": 1, "hour": 0, "minute": 0, "second": 0, "micro": 0, "offset": 0, "pm": None}

    def number(width=None, signed=False):
        nonlocal pos
        while pos < len(text) and text[pos] == " ":
            pos += 1
        m = re.compile(r"[+-]?\d+" if signed else r"\d+").match(text, pos)
        if not m:
            raise errors.InvalidDatetimeFormat(f'invalid value "{text[pos:pos + 4]}" for "{tok}"')
        digits = m.group(0)
        if width and len(digits.lstrip("+-")) > width:
            digits = digits[:width + (1 if digits[0] in "+-" else 0)]
        pos += len(digits)
        return digits

    for tok in tokens:
        if tok.isspace():
            while pos < len(text) and text[pos].isspace():
                pos += 1
            continue
        if tok == "YYYY":
            parts["year"] = int(number(4))
        elif tok == "MM":
            parts["month"] = int(number(2))
        elif tok == "DD":
            parts["day"] = int(number(2))
        elif tok in ("HH24", "HH12", "HH"):
            parts["hour"] = int(number(2))
        elif tok == "MI":
            parts["minute"] = int(number(2))
        elif tok == "SS":
            parts["second"] = int(number(2))
        elif tok == "MS":
            parts["micro"] = int(number(3).ljust(3, "0")) * 1000
        elif tok == "US":
            parts["micro"] = int(number(6).ljust(6, "0"))
        elif tok == "TZ":
            while pos < len(text) and text[pos] == " ":
                pos += 1
            m = re.compile(r"[A-Za-z]+|[+-]\d{1,2}(?::?\d{2})?").match(text, pos)
            if not m:
                raise errors.InvalidDatetimeFormat(f'invalid value "{text[pos:pos + 3]}" for "TZ"')
            pos = m.end()
            word = m.group(0)
            if word[0] in "+-":
                sign = -1 if word[0] == "-" else 1
                digits = word[1:].replace(":", "")
                parts["offset"] += sign * (int(digits[:2]) * 60 + int(digits[2:4] or 0))
            else:
                if word.upper() not in _ZONES:
                    raise errors.InvalidParameterValue(f'time zone "{word}" not recognized') if hasattr(
                        errors, "InvalidParameterValue") else errors.Error(f'time zone "{word}" not recognized', "22023")
                parts["offset"] += _ZONES[word.upper()]
        elif tok in ("TZH", "OF"):
            while pos < len(text) and text[pos] == " ":
                pos += 1
            m = re.compile(r"([+-])(\d{1,2})(?::?(\d{2}))?" if tok == "OF" else r"([+-]?)(\d{1,2})").match(text, pos)
            if not m:
                raise errors.InvalidDatetimeFormat(f'invalid value "{text[pos:pos + 3]}" for "{tok}"')
            pos = m.end()
            sign = -1 if m.group(1) == "-" else 1
            parts["offset"] += sign * (int(m.group(2)) * 60 + (int(m.group(3) or 0) if tok == "OF" else 0))
            parts["sign"] = sign
        elif tok == "TZM":
            parts["offset"] += parts.get("sign", 1) * int(number(2))
        elif tok in ("Mon", "MON", "mon", "Month", "MONTH", "month"):
            m = re.compile(r"[A-Za-z]+").match(text, pos)
            name = (m.group(0) if m else "")[:3].lower()
            if name not in _MONTHS:
                raise errors.InvalidDatetimeFormat(f'invalid value "{text[pos:pos + 3]}" for "{tok}"')
            parts["month"] = _MONTHS.index(name) + 1
            pos = m.end()
        elif tok.upper().replace(".", "") in ("AM", "PM"):
            m = re.compile(r"(?i)[ap]\.?m\.?").match(text, pos)
            if m:
                parts["pm"] = m.group(0)[0].lower() == "p"
                pos = m.end()
        else:
            if pos < len(text) and text[pos] == tok:
                pos += 1
            elif pos < len(text):
                pos += 1
    hour = parts["hour"]
    if parts["pm"] is not None:
        hour = hour % 12 + (12 if parts["pm"] else 0)
    try:
        when = datetime.datetime(parts["year"], parts["month"], parts["day"], hour, parts["minute"], parts["second"],
                                 parts["micro"])
    except ValueError:
        raise errors.DatetimeFieldOverflow(f'date/time field value out of range: "{value}"') from None
    when -= datetime.timedelta(minutes=parts["offset"])
    return when.strftime("%Y-%m-%d %H:%M:%S") + (f".{when.microsecond:06d}".rstrip("0") if when.microsecond else "")


_KIND_NAMES = {"json": "json", "jsonb": "jsonb", "text": "text", "bytea": "text"}


def _returning(opts: dict, default: str):
    from .sqljson import returning_kind
    return returning_kind(opts, default)


def _sqljson_node(node, version, probe):
    """The pg_sj_* calls written by sqljson.prepare, the jsonpath operators and functions."""
    import sqlglot

    from . import sqljson
    if isinstance(node, exp.JSONBPathExists):
        return _call("pg_jp_exists", node.this, node.expression, exp.Literal.string("{}"), exp.Literal.number(1),
                     kind="bool", pgname="?column?")
    if isinstance(node, exp.MatchAgainst) and len(node.expressions) == 1:
        return _call("pg_jp_match", node.expressions[0], node.this, exp.Literal.string("{}"), exp.Literal.number(1),
                     kind="bool", pgname="?column?")
    if isinstance(node, exp.Table) and isinstance(node.this, exp.Anonymous) and node.this.name.lower() == "pg_sj_table":
        return _sj_table(node, version, probe)
    if isinstance(node, exp.Column) and node.name == "_sj_first" and node.table == "_sj_q":
        holder = node.find_ancestor(exp.Select)
        source = holder.args["from_"].this if holder is not None and holder.args.get("from_") else None
        inner = source.this if isinstance(source, exp.Subquery) else None
        while isinstance(inner, exp.Subquery):
            inner = inner.this
        first = inner.selects[0] if isinstance(inner, exp.Select) and inner.selects else None
        if first is None:
            raise errors.NotSimulated("JSON_ARRAY over this query is not simulated")
        if not first.alias_or_name or first.alias_or_name == "*":
            first.replace(exp.alias_(first.copy(), "_sj_c"))
            return exp.column("_sj_c", table="_sj_q")
        return exp.column(first.alias_or_name, table="_sj_q")
    if isinstance(node, exp.Anonymous) and node.name.lower() == "pg_json_object_legacy" and not node.meta.get("pgname"):
        return _call("pg_json_object_legacy", *node.expressions, kind="json", pgname="json_object")
    if not isinstance(node, exp.Anonymous):
        return None
    name = node.name.lower()
    args = list(node.expressions)
    if name in ("jsonb_path_exists", "jsonb_path_match", "jsonb_path_query_array", "jsonb_path_query_first"):
        how = {"jsonb_path_exists": "exists", "jsonb_path_match": "match", "jsonb_path_query_array": "array",
               "jsonb_path_query_first": "first"}[name]
        variables = args[2] if len(args) > 2 else exp.Literal.string("{}")
        silent = args[3] if len(args) > 3 else exp.Literal.number(0)
        if isinstance(silent, exp.Boolean):
            silent = exp.Literal.number(int(silent.this))
        kind = "bool" if how in ("exists", "match") else "jsonb"
        return _call(f"pg_jp_{how}", args[0], args[1], variables, silent, kind=kind, pgname=name)
    if name == "pg_sj_scalar":
        return None if node.meta.get("pgname") else _call("pg_sj_scalar", *args, kind="json", pgname="json_scalar")
    if not name.startswith("pg_sj_") or not args or not isinstance(args[0], exp.Literal):
        return None
    if node.meta.get("pgname"):
        return None
    opts = json.loads(args[0].name)
    if name == "pg_sj_object":
        out = _returning(opts, "json")
        return _with_type(_call(name, *args, kind=_KIND_NAMES[out], pgname="json_object"), opts, out)
    if name == "pg_sj_finish":
        out = _returning(opts, "json")
        label = {"array": "json_array", "objectagg": "json_objectagg", "arrayagg": "json_arrayagg"}[opts["kind"]]
        return _with_type(_call(name, *args, kind=_KIND_NAMES[out], pgname=label), opts, out)
    if name == "pg_sj_json":
        return _call(name, *args, kind="json", pgname="json")
    if name == "pg_sj_serialize":
        out = _returning(opts, "text")
        return _with_type(_call(name, *args, kind="text", pgname="json_serialize"), opts, out)
    if name == "pg_sj_query":
        kind = opts["kind"]
        if kind == "exists":
            return _call(name, *args, kind="bool", pgname="json_exists")
        if kind == "query":
            out = _returning(opts, "jsonb")
            return _with_type(_call(name, *args, kind=_KIND_NAMES[out], pgname="json_query"), opts, out)
        call = _call(name, *args, kind="text", pgname="json_value")
        returning = opts.get("returning")
        if returning and re.fullmatch(r"(?i)\s*(numeric|decimal)\s*", returning):
            return _call(name, *args, kind="numeric", pgname="json_value")   # the text keeps its scale ('20.00')
        if returning and not returning.lower().startswith(("text", "varchar", "character varying")):
            cast = exp.Cast(this=call, to=exp.DataType.build(returning, dialect="postgres"))
            cast.meta["pgname"] = "json_value"
            return cast
        return call
    del sqlglot, sqljson
    return None


def _with_type(call, opts, out):
    """RETURNING varchar(n), bytea and the like: a cast to the exact type after the JSON text is made."""
    returning = opts.get("returning")
    if out == "bytea" or (returning and out == "text" and not returning.lower().startswith("text")):
        cast = exp.Cast(this=call, to=exp.DataType.build(returning, dialect="postgres"))
        cast.meta["pgname"] = call.meta.get("pgname")
        return cast
    return call


def _sj_table(node, version, probe):
    """JSON_TABLE over a constant document: its rows as a VALUES list with the column types."""
    import sqlglot

    from . import sqljson
    call = node.this
    spec = json.loads(call.expressions[0].name)
    doc = _constant(call.expressions[1])
    if doc is None:
        raise errors.NotSimulated("JSON_TABLE over a column is not simulated")
    values = []
    for v in call.expressions[2:]:
        inner = v.unnest()
        target = None
        while isinstance(inner, (exp.Cast, exp.Paren)):
            if isinstance(inner, exp.Cast):
                target = target or inner.to
            inner = inner.this
        negative = isinstance(inner, exp.Neg)
        if negative:
            inner = inner.this
        if isinstance(inner, exp.Literal):
            numeric = target is not None and target.this in exp.DataType.NUMERIC_TYPES
            value = Decimal(inner.name) if (not inner.is_string or numeric) else inner.name
            values.append(-value if negative else value)
        elif isinstance(inner, exp.Boolean):
            values.append(bool(inner.this))
        else:
            raise errors.NotSimulated("JSON_TABLE with a computed PASSING value is not simulated")
    variables = dict(zip(spec.get("vars", []), values))
    columns, rows = sqljson.table_rows(spec, doc, version, variables)
    names = [c["name"] for c in columns]
    kinds = ["BIGINT" if c.get("ordinality") else c.get("type", "TEXT") for c in columns]
    data = []
    for r in rows:
        cells = []
        for c, kind in zip(columns, kinds):
            v = r.get(c["name"])
            cells.append("NULL" if v is None else f"CAST({exp.Literal.string(str(v)).sql()} AS {kind})")
        data.append("(" + ", ".join(cells) + ")")
    alias = node.alias or "json_table"
    collist = ", ".join(f'"{n}"' for n in names)
    if data:
        body = f"SELECT {', '.join('v.' + chr(34) + n + chr(34) for n in names)} FROM (VALUES {', '.join(data)}) AS v({collist})"
    else:
        body = "SELECT " + ", ".join(f'CAST(NULL AS {k}) AS "{n}"' for n, k in zip(names, kinds)) + " WHERE false"
    return sqlglot.parse_one(f"SELECT * FROM ({body}) AS {alias}", read="postgres").args["from_"].this


def _number_or_text(x):
    if x is None:
        return None
    try:
        return int(x)
    except ValueError:
        try:
            return float(x)
        except ValueError:
            return x


_ZONES = {"UTC": 0, "GMT": 0, "Z": 0, "UT": 0, "EST": -300, "EDT": -240, "CST": -360, "CDT": -300, "MST": -420,
          "MDT": -360, "PST": -480, "PDT": -420, "AKST": -540, "AKDT": -480, "HST": -600, "CET": 60, "CEST": 120,
          "EET": 120, "EEST": 180, "WET": 0, "WEST": 60, "BST": 60, "MSK": 180, "IST": 120, "JST": 540, "KST": 540,
          "AEST": 600, "AEDT": 660, "ACST": 570, "AWST": 480, "NZST": 720, "NZDT": 780, "SGT": 480}


def interval_text(seconds: float) -> str:
    """An interval's text as PostgreSQL shows it: '1 day 03:00:00', '-05:00:00', 'infinity'."""
    if seconds == float("inf"):
        return "infinity"
    if seconds == float("-inf"):
        return "-infinity"
    negative = seconds < 0
    total = abs(seconds)
    days, rest = divmod(total, 86400)
    days = int(days)
    hours, left = divmod(rest, 3600)
    minutes, secs = divmod(left, 60)
    whole = int(secs)
    frac = round(secs - whole, 6)
    clock = f"{int(hours):02d}:{int(minutes):02d}:{whole:02d}" + (f"{frac:.6f}"[1:].rstrip("0") if frac else "")
    parts = []
    if days:
        parts.append(f"{'-' if negative else ''}{days} day{'s' if days != 1 or negative else ''}")
    if rest or not days:
        parts.append(("-" if negative else "") + clock)
    return " ".join(parts)


_ZONE_NAMES: dict = {}


def zone_info(name):
    """A time zone by name, as PostgreSQL finds it: the case of the name does not matter."""
    import zoneinfo
    text = str(name)
    if re.fullmatch(r"\s*[+-]?\d+(\.\d+)?\s*", text):    # AT TIME ZONE INTERVAL '+05:30': its seconds, east of UTC
        import datetime as _dt
        return _dt.timezone(_dt.timedelta(seconds=float(text)))
    posix = re.fullmatch(r"\s*([A-Za-z]{3,5})([+-])(\d{1,2})(?::(\d{2}))?\s*", text)
    if posix and posix.group(1).upper() not in ("ETC",):   # POSIX: 'UTC+05:30' is five and a half hours WEST
        import datetime as _dt
        minutes = int(posix.group(3)) * 60 + int(posix.group(4) or 0)
        return _dt.timezone(_dt.timedelta(minutes=-minutes if posix.group(2) == "+" else minutes))
    try:
        return zoneinfo.ZoneInfo(text)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        pass
    if not _ZONE_NAMES:
        _ZONE_NAMES.update({z.lower(): z for z in zoneinfo.available_timezones()})
    found = _ZONE_NAMES.get(text.lower())
    if found is None:
        raise errors.Error(f'time zone "{text}" not recognized', "22023")
    return zoneinfo.ZoneInfo(found)
