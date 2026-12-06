"""SQL/JSON clause syntax (PostgreSQL 16 and 17): JSON_OBJECT, JSON_ARRAY, JSON_OBJECTAGG, JSON_ARRAYAGG, JSON,
JSON_SCALAR, JSON_SERIALIZE, JSON_VALUE, JSON_QUERY, JSON_EXISTS and JSON_TABLE with their RETURNING, PASSING,
FORMAT JSON, NULL / ABSENT ON NULL, UNIQUE KEYS, WRAPPER, QUOTES and ON EMPTY / ON ERROR clauses. The parser below
SQL does not read these clauses, so each call is rewritten into a plain function call before parsing: the clauses go
into a JSON text argument, the expressions stay SQL arguments. The functions themselves are registered by install()."""
import datetime
import json
import re
from decimal import Decimal, InvalidOperation

from . import errors, jsonpath
from .versions import outside

CALLS = ("JSON_OBJECTAGG", "JSON_ARRAYAGG", "JSON_OBJECT", "JSON_ARRAY", "JSON_VALUE", "JSON_QUERY", "JSON_EXISTS",
         "JSON_SERIALIZE", "JSON_SCALAR", "JSON_TABLE", "JSON")
_START = re.compile(r"(?<![\w.$:])(" + "|".join(CALLS) + r")\s*\(", re.I)


def _close(words: str, start: int) -> int:
    depth = 0
    for i in range(start, len(words)):
        if words[i] == "(":
            depth += 1
        elif words[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    raise errors.SyntaxError("syntax error at end of input")


def _tokens(text: str) -> list:
    """Top-level tokens of a call's inside: (WORD or symbol, start, end); a parenthesised part or a string is one token."""
    words, out, i = outside(text), [], 0
    while i < len(words):
        ch = words[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "(":
            j = _close(words, i)
            out.append(("()", i, j + 1))
            i = j + 1
            continue
        if ch in "'\"":
            j = words.index(ch, i + 1)
            out.append(("'" if ch == "'" else "id", i, j + 1))
            i = j + 1
            continue
        m = re.compile(r"[A-Za-z_][\w$]*").match(words, i)
        if m:
            out.append((m.group(0).upper(), i, m.end()))
            i = m.end()
            continue
        m = re.compile(r"\d[\w.]*|::|->>|->|#>>|#>|@>|<@|\|\||[^\w\s()'\"]").match(words, i)
        out.append((m.group(0), i, m.end()))
        i = m.end()
    return out


def _q(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


BEHAVIOURS = ("ERROR", "NULL", "TRUE", "FALSE", "UNKNOWN", "EMPTY", "DEFAULT")


class Clauses:
    """The trailing clauses of a call, read from its tokens starting at index `k`."""

    def __init__(self, text, toks, k):
        self.text, self.toks, self.k = text, toks, k
        self.opts, self.defaults, self.passing = {}, {}, []

    def at(self, *words):
        return all(self.k + n < len(self.toks) and self.toks[self.k + n][0] == w for n, w in enumerate(words))

    def word(self, n=0):
        return self.toks[self.k + n][0] if self.k + n < len(self.toks) else None

    def until_clause(self, stops):
        """The SQL text from here to the next clause keyword (or the end)."""
        start = self.k
        while self.k < len(self.toks) and not self.is_clause(stops):
            self.k += 1
        if start == self.k:
            return ""
        return self.text[self.toks[start][1]:self.toks[self.k - 1][2]]

    def is_clause(self, stops):
        w = self.word()
        if w in ("RETURNING", "PASSING", "COLUMNS") and w in stops:
            return True
        if w in ("WITH", "WITHOUT") and ("WRAPPER" in stops or "UNIQUE" in stops):
            return self.word(1) in ("UNIQUE", "WRAPPER", "ARRAY", "CONDITIONAL", "UNCONDITIONAL")
        if w in ("KEEP", "OMIT") and "QUOTES" in stops:
            return self.word(1) == "QUOTES"
        if w in ("NULL", "ABSENT") and "ONNULL" in stops:
            return self.word(1) == "ON" and self.word(2) == "NULL"
        if w == "FORMAT" and "FORMAT" in stops:
            return self.word(1) == "JSON"
        if w in BEHAVIOURS and "ON" in stops:
            n = 1
            if w == "EMPTY" and self.word(1) in ("ARRAY", "OBJECT"):
                n = 2
            if w == "DEFAULT":
                j = self.k + 1
                while j < len(self.toks) and not (self.toks[j][0] == "ON" and j + 1 < len(self.toks) and
                                                  self.toks[j + 1][0] in ("EMPTY", "ERROR")):
                    j += 1
                return j < len(self.toks)
            return self.word(n) == "ON" and self.word(n + 1) in ("EMPTY", "ERROR")
        return False

    def read(self, stops):
        """Read every clause up to the end."""
        while self.k < len(self.toks):
            w = self.word()
            if w == "RETURNING":
                self.k += 1
                start = self.k
                while self.k < len(self.toks) and not self.is_clause(stops | {"FORMAT"}):
                    self.k += 1
                self.opts["returning"] = self.text[self.toks[start][1]:self.toks[self.k - 1][2]].strip()
                if self.at("FORMAT", "JSON"):
                    self.k += 2
            elif w == "PASSING":
                self.k += 1
                body = self.until_clause(stops)
                for part in _split(body):
                    m = re.match(r"(?is)(.*)\s+AS\s+(\"?[\w$]+\"?)\s*$", part)
                    if not m:
                        raise errors.SyntaxError('syntax error at or near "PASSING"')
                    self.passing.append((m.group(2).strip('"'), m.group(1).strip()))
            elif w in ("WITH", "WITHOUT") and self.word(1) == "UNIQUE":
                self.opts["unique"] = w == "WITH"
                self.k += 3 if self.word(2) == "KEYS" else 2
            elif w == "WITHOUT" and self.word(1) in ("ARRAY", "WRAPPER"):
                self.opts["wrapper"] = "none"
                self.k += 3 if self.word(1) == "ARRAY" else 2
            elif w == "WITH" and self.word(1) in ("ARRAY", "WRAPPER", "CONDITIONAL", "UNCONDITIONAL"):
                self.k += 1
                kind = "unconditional"
                if self.word() in ("CONDITIONAL", "UNCONDITIONAL"):
                    kind = self.word().lower()
                    self.k += 1
                if self.word() == "ARRAY":
                    self.k += 1
                self.k += 1                                   # WRAPPER
                self.opts["wrapper"] = kind
            elif w in ("KEEP", "OMIT") and self.word(1) == "QUOTES":
                self.opts["quotes"] = w.lower()
                self.k += 2
                if self.at("ON", "SCALAR", "STRING"):
                    self.k += 3
            elif w in ("NULL", "ABSENT") and self.word(1) == "ON" and self.word(2) == "NULL":
                self.opts["absent"] = w == "ABSENT"
                self.k += 3
            elif w == "FORMAT" and self.word(1) == "JSON":
                self.k += 2
                if self.at("ENCODING"):
                    self.k += 2
            elif w in BEHAVIOURS:
                if w == "DEFAULT":
                    self.k += 1
                    start = self.k
                    while not (self.word() == "ON" and self.word(1) in ("EMPTY", "ERROR")):
                        self.k += 1
                    expr = self.text[self.toks[start][1]:self.toks[self.k - 1][2]]
                    which = self.word(1).lower()
                    self.opts[which] = "default"
                    self.defaults[which] = expr
                    self.k += 2
                else:
                    kind = w.lower()
                    self.k += 1
                    if w == "EMPTY":
                        kind = "empty_array"
                        if self.word() in ("ARRAY", "OBJECT"):
                            kind = "empty_" + self.word().lower()
                            self.k += 1
                    if self.word() != "ON":
                        raise errors.SyntaxError(f'syntax error at or near "{w}"')
                    self.opts[self.word(1).lower()] = kind
                    self.k += 2
            else:
                tok = self.toks[self.k]
                raise errors.SyntaxError(f'syntax error at or near "{self.text[tok[1]:tok[2]]}"')
        return self


def _split(text: str) -> list:
    """Top-level comma-separated parts."""
    words, parts, depth, last = outside(text), [], 0, 0
    for i, ch in enumerate(words):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[last:i])
            last = i + 1
    parts.append(text[last:])
    return [p.strip() for p in parts if p.strip()]


def _first_clause(text, toks, stops) -> int:
    c = Clauses(text, toks, 0)
    while c.k < len(toks) and not c.is_clause(stops):
        c.k += 1
    return c.k


def prepare(text: str, version: int) -> str:
    """Rewrite every SQL/JSON call (innermost first) into a pg_sj_* call."""
    pos = 0
    while True:
        words = outside(text)
        m = _START.search(words, pos)
        if not m:
            return text
        name = m.group(1).upper()
        open_at = m.end() - 1
        close_at = _close(words, open_at)
        if name == "JSON" and re.search(r"(?i)\bIS\s+(NOT\s+)?$", words[:m.start()]):
            pos = m.end()
            continue
        inner = prepare(text[open_at + 1:close_at], version)
        after = close_at + 1
        tail = ""
        if name in ("JSON_ARRAYAGG", "JSON_OBJECTAGG"):
            f = re.compile(r"\s*FILTER\s*\(", re.I).match(words, after)
            if f:
                end = _close(words, f.end() - 1)
                tail = " " + text[after:end + 1].strip()
                after = end + 1
        new = HANDLERS[name](inner, version, tail)
        text = text[:m.start()] + new + text[after:]
        pos = m.start() + len(new)


def _object(inner, version, tail):
    toks = _tokens(inner)
    if toks and not any(t[0] in ("VALUE", ":") for t in toks) and _first_clause(inner, toks, {"RETURNING", "UNIQUE",
                                                                                                "ONNULL"}) == len(toks):
        return f"pg_json_object_legacy({inner})" if inner.strip() else \
            f"pg_sj_object({_q(json.dumps({'format': []}))})"
    k = _first_clause(inner, toks, {"RETURNING", "UNIQUE", "ONNULL"})
    body = inner[:toks[k][1]] if k < len(toks) else inner
    c = Clauses(inner, toks, k).read({"RETURNING", "UNIQUE", "ONNULL"})
    args, formats = [], []
    for entry in _split(body):
        words = outside(entry)
        m = re.search(r"(?i)\s+VALUE\s+", words) or re.search(r"\s*(?<!:):(?!:)\s*", words)
        if not m:
            raise errors.SyntaxError('syntax error at or near ")"')
        key, value = entry[:m.start()].strip(), entry[m.end():].strip()
        fj = re.search(r"(?i)\s+FORMAT\s+JSON\s*$", outside(value))
        if fj:
            value = value[:fj.start()]
        formats.append(bool(fj))
        args += [key, value if fj else f"to_jsonb({value})"]
    c.opts["format"] = formats
    return f"pg_sj_object({_q(json.dumps(c.opts))}{''.join(', ' + a for a in args)})"


def _array(inner, version, tail):
    toks = _tokens(inner)
    if toks and toks[0][0] in ("SELECT", "WITH", "VALUES"):
        k = _first_clause(inner, toks, {"RETURNING"})
        query = inner[:toks[k][1]] if k < len(toks) else inner
        c = Clauses(inner, toks, k).read({"RETURNING"})
        c.opts["kind"], c.opts["absent"] = "array", True
        return (f"(SELECT pg_sj_finish({_q(json.dumps(c.opts))}, json_agg(_sj_q._sj_first)) FROM ({query}) AS _sj_q)")
    k = _first_clause(inner, toks, {"RETURNING", "ONNULL"})
    body = inner[:toks[k][1]] if k < len(toks) else inner
    c = Clauses(inner, toks, k).read({"RETURNING", "ONNULL"})
    args = []
    for value in _split(body):
        fj = re.search(r"(?i)\s+FORMAT\s+JSON\s*$", outside(value))
        args.append(f"CAST(({value[:fj.start()]}) AS json)" if fj else f"to_jsonb({value})")
    c.opts.setdefault("absent", True)
    c.opts["kind"] = "array"
    return f"pg_sj_finish({_q(json.dumps(c.opts))}, json_build_array({', '.join(args)}))"


def _objectagg(inner, version, tail):
    toks = _tokens(inner)
    k = _first_clause(inner, toks, {"RETURNING", "UNIQUE", "ONNULL"})
    body = inner[:toks[k][1]] if k < len(toks) else inner
    c = Clauses(inner, toks, k).read({"RETURNING", "UNIQUE", "ONNULL"})
    words = outside(body)
    m = re.search(r"(?i)\s+VALUE\s+", words) or re.search(r"\s*(?<!:):(?!:)\s*", words)
    key, value = body[:m.start()].strip(), body[m.end():].strip()
    fj = re.search(r"(?i)\s+FORMAT\s+JSON\s*$", outside(value))
    value = f"CAST(({value[:fj.start()]}) AS json)" if fj else f"to_jsonb({value})"
    c.opts["kind"] = "objectagg"
    return f"pg_sj_finish({_q(json.dumps(c.opts))}, json_agg(json_build_array({key}, {value})){tail})"


def _arrayagg(inner, version, tail):
    toks = _tokens(inner)
    k = _first_clause(inner, toks, {"RETURNING", "ONNULL"})
    body = inner[:toks[k][1]] if k < len(toks) else inner
    c = Clauses(inner, toks, k).read({"RETURNING", "ONNULL"})
    c.opts.setdefault("absent", True)
    c.opts["kind"] = "arrayagg"
    return f"pg_sj_finish({_q(json.dumps(c.opts))}, json_agg({body}){tail})"


def _query_fn(kind):
    def handle(inner, version, tail):
        parts = _split(inner)
        if len(parts) < 2:
            raise errors.SyntaxError('syntax error at or near ")"')
        first_comma = len(inner) - len(inner.lstrip()) + len(parts[0])
        words = outside(inner)
        depth, cut = 0, None
        for i, ch in enumerate(words):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 0:
                cut = i
                break
        del first_comma
        ctx, rest = inner[:cut].strip(), inner[cut + 1:]
        fj = re.search(r"(?i)\s+FORMAT\s+JSON\s*$", outside(ctx))
        if fj:
            ctx = ctx[:fj.start()]
        toks = _tokens(rest)
        stops = {"RETURNING", "PASSING", "WRAPPER", "QUOTES", "ON", "FORMAT"}
        k = _first_clause(rest, toks, stops)
        path = rest[:toks[k][1]] if k < len(toks) else rest
        c = Clauses(rest, toks, k).read(stops)
        c.opts["kind"] = kind
        c.opts["vars"] = [n for n, _ in c.passing]
        def kept(v):                                   # a numeric default keeps its scale (0.00) as text
            if re.fullmatch(r"(?i)\s*(numeric|decimal)\s*", c.opts.get("returning") or "") and \
                    re.fullmatch(r"\s*[+-]?\d+\.\d+\s*", v or ""):
                return "'" + v.strip() + "'"
            return v
        extra = [kept(c.defaults.get("empty", "NULL")), kept(c.defaults.get("error", "NULL"))] + [v for _, v in c.passing]
        return f"pg_sj_query({_q(json.dumps(c.opts))}, {ctx.strip()}, {path.strip()}, {', '.join(extra)})"
    return handle


def _serialize(inner, version, tail):
    toks = _tokens(inner)
    k = _first_clause(inner, toks, {"RETURNING", "FORMAT"})
    body = inner[:toks[k][1]] if k < len(toks) else inner
    c = Clauses(inner, toks, k).read({"RETURNING", "FORMAT"})
    c.opts["kind"] = "serialize"
    return f"pg_sj_serialize({_q(json.dumps(c.opts))}, {body})"


def _scalar(inner, version, tail):
    return f"pg_sj_scalar(to_jsonb({inner}))"


def _json(inner, version, tail):
    toks = _tokens(inner)
    k = _first_clause(inner, toks, {"UNIQUE", "FORMAT"})
    body = inner[:toks[k][1]] if k < len(toks) else inner
    c = Clauses(inner, toks, k).read({"UNIQUE", "FORMAT"})
    return f"pg_sj_json({_q(json.dumps(c.opts))}, {body})"


def _columns(text: str) -> list:
    """The COLUMNS (...) list of JSON_TABLE."""
    out = []
    for part in _split(text):
        toks = _tokens(part)
        if toks[0][0] == "NESTED":
            k = 1
            if toks[k][0] == "PATH":
                k += 1
            path = part[toks[k][1] + 1:toks[k][2] - 1].replace("''", "'")
            k += 1
            if k < len(toks) and toks[k][0] == "AS":
                k += 2
            if toks[k][0] != "COLUMNS":
                raise errors.SyntaxError('syntax error at or near "NESTED"')
            group = part[toks[k + 1][1] + 1:toks[k + 1][2] - 1]
            out.append({"nested": path, "columns": _columns(group)})
            continue
        name = part[toks[0][1]:toks[0][2]].strip('"')
        if len(toks) > 2 and toks[1][0] == "FOR" and toks[2][0] == "ORDINALITY":
            out.append({"name": name, "ordinality": True})
            continue
        k, type_start = 1, toks[1][1]
        while k < len(toks) and toks[k][0] not in ("PATH", "EXISTS", "FORMAT", "WITH", "WITHOUT", "KEEP", "OMIT") + BEHAVIOURS:
            k += 1
        coltype = part[type_start:toks[k - 1][2]].strip()
        col = {"name": name, "type": coltype}
        if k < len(toks) and toks[k][0] == "EXISTS":
            col["exists"] = True
            k += 1
        if k < len(toks) and toks[k][0] == "FORMAT":
            col["format_json"] = True
            k += 2
        if k < len(toks) and toks[k][0] == "PATH":
            col["path"] = part[toks[k + 1][1] + 1:toks[k + 1][2] - 1].replace("''", "'")
            k += 2
        c = Clauses(part, toks, k).read({"WRAPPER", "QUOTES", "ON"})
        col.update(c.opts)
        if c.defaults:
            col["defaults"] = c.defaults
        out.append(col)
    return out


def _table(inner, version, tail):
    words = outside(inner)
    depth, cut = 0, None
    for i, ch in enumerate(words):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            cut = i
            break
    ctx, rest = inner[:cut].strip(), inner[cut + 1:]
    toks = _tokens(rest)
    path = rest[toks[0][1] + 1:toks[0][2] - 1].replace("''", "'")
    k = 1
    if k < len(toks) and toks[k][0] == "AS":
        k += 2
    passing = []
    if k < len(toks) and toks[k][0] == "PASSING":
        start = k + 1
        while toks[k][0] != "COLUMNS":
            k += 1
        for part in _split(rest[toks[start][1]:toks[k - 1][2]]):
            m = re.match(r"(?is)(.*)\s+AS\s+(\"?[\w$]+\"?)\s*$", part)
            passing.append((m.group(2).strip('"'), m.group(1).strip()))
    if toks[k][0] != "COLUMNS":
        raise errors.SyntaxError('syntax error at or near "JSON_TABLE"')
    spec = {"path": path, "columns": _columns(rest[toks[k + 1][1] + 1:toks[k + 1][2] - 1]),
            "vars": [n for n, _ in passing]}
    c = Clauses(rest, toks, k + 2).read({"ON"})
    spec["error"] = c.opts.get("error", "empty")
    return f"pg_sj_table({_q(json.dumps(spec))}, {ctx}{''.join(', ' + v for _, v in passing)})"


HANDLERS = {"JSON_OBJECT": _object, "JSON_ARRAY": _array, "JSON_OBJECTAGG": _objectagg, "JSON_ARRAYAGG": _arrayagg,
            "JSON_VALUE": _query_fn("value"), "JSON_QUERY": _query_fn("query"), "JSON_EXISTS": _query_fn("exists"),
            "JSON_SERIALIZE": _serialize, "JSON_SCALAR": _scalar, "JSON": _json, "JSON_TABLE": _table}


# -- evaluation
def _load(text, unique=False):
    if text is None:
        return None
    seen = []

    def hook(pairs):
        if unique:
            keys = [k for k, _ in pairs]
            for key in keys:
                if keys.count(key) > 1:
                    raise errors.Error(f'duplicate JSON object key value: "{key}"', "22030")
        seen.append(1)
        return dict(pairs)
    try:
        return json.loads(text, parse_float=Decimal, object_pairs_hook=hook)
    except ValueError:
        raise errors.InvalidTextRepresentation("invalid input syntax for type json") from None


def _jsonb_text(o) -> str:
    from .jsonb import dumps
    return dumps(o)


def _json_text(pairs_or_items, kind) -> str:
    """The json type's text of a constructor: '{"a" : 1, "b" : 2}' and '[1, 2]'."""
    if kind == "object":
        return "{" + ", ".join(f"{json.dumps(k)} : {v}" for k, v in pairs_or_items) + "}"
    return "[" + ", ".join(pairs_or_items) + "]"


def returning_kind(opts: dict, default: str) -> str:
    """json, jsonb, text or bytea: what the RETURNING type is (the cast to the exact type is added by the engine)."""
    r = (opts.get("returning") or default).lower()
    if r.startswith("jsonb"):
        return "jsonb"
    if r.startswith("json"):
        return "json"
    if r.startswith("bytea"):
        return "bytea"
    return "text"


def _scalar_text(v):
    if v is None:
        return None
    if v is True or v is False:
        return "true" if v else "false"
    if isinstance(v, Decimal):
        return format(v, "f") if v == v.to_integral_value() and "E" not in str(v) else str(v)
    if isinstance(v, (datetime.date, datetime.time)):
        return v.isoformat()
    return str(v)


def _check_cast(text, target: str):
    """Raise if `text` is not a value of the RETURNING type (JSON_VALUE turns this into ON ERROR)."""
    t = target.lower()
    if text is None:
        return
    if re.match(r"(int|integer|smallint|bigint|int2|int4|int8)\b", t):
        if not re.fullmatch(r"\s*[+-]?\d+\s*", text):
            raise errors.InvalidTextRepresentation(f'invalid input syntax for type integer: "{text}"')
    elif re.match(r"(numeric|decimal|real|double|float)", t):
        try:
            Decimal(text)
        except InvalidOperation:
            raise errors.InvalidTextRepresentation(f'invalid input syntax for type numeric: "{text}"') from None
    elif re.match(r"bool", t):
        if text.strip().lower() not in ("t", "true", "y", "yes", "on", "1", "f", "false", "n", "no", "off", "0"):
            raise errors.InvalidTextRepresentation(f'invalid input syntax for type boolean: "{text}"')
    elif re.match(r"date\b", t):
        if not re.fullmatch(r"\s*\d{4}-\d{1,2}-\d{1,2}\s*", text):
            raise errors.InvalidDatetimeFormat(f'invalid input syntax for type date: "{text}"')


def _variables(names, values):
    out = {}
    for n, v in zip(names, values):
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[n] = Decimal(str(v))
        elif isinstance(v, str):
            try:
                parsed = json.loads(v, parse_float=Decimal)
                out[n] = parsed if isinstance(parsed, (dict, list)) else v
            except ValueError:
                out[n] = v
        else:
            out[n] = v
    return out


def query_value(opts, doc, path, empty_default, error_default, version, variables, parsed=False):
    """JSON_VALUE, JSON_QUERY, JSON_EXISTS: (value, kind) where kind tells the engine how the text is typed."""
    kind = opts["kind"]
    error_mode = opts.get("error", "false" if kind == "exists" else "null")
    empty_mode = opts.get("empty", "null")
    if doc is None or path is None:
        return None

    def on(mode, default, exc):
        if mode == "error":
            raise exc
        if mode == "default":
            return default
        if mode in ("empty_array", "empty"):
            return "[]"
        if mode == "empty_object":
            return "{}"
        if mode == "true":
            return 1
        if mode == "false":
            return 0
        return None
    try:
        items = jsonpath.query(doc if parsed else _load(doc), path, version, variables)
    except jsonpath.PathError as e:
        return on(error_mode, error_default, e)
    if kind == "exists":
        return int(bool(items))
    if not items:
        return on(empty_mode, empty_default, errors.Error("no SQL/JSON item found for specified path", "22035"))
    if kind == "value":
        if len(items) > 1:
            return on(error_mode, error_default, errors.Error(
                "JSON path expression in JSON_VALUE must return single scalar item", "22034"))
        if isinstance(items[0], (dict, list)):
            return on(error_mode, error_default, errors.Error(
                "JSON path expression in JSON_VALUE must return single scalar item", "2203F"))
        text = _scalar_text(items[0])
        try:
            _check_cast(text, opts.get("returning") or "text")
        except errors.Error as e:
            return on(error_mode, error_default, e)
        return text
    wrapper = opts.get("wrapper", "none")
    items = [jsonpath.to_json(x) for x in items]
    if wrapper == "unconditional" or (wrapper == "conditional" and len(items) != 1):
        value = items
    elif len(items) > 1:
        return on(error_mode, error_default, errors.Error(
            "JSON path expression in JSON_QUERY must return single item when no wrapper is requested", "22034"))
    else:
        value = items[0]
    out_kind = returning_kind(opts, "jsonb")
    if isinstance(value, str) and opts.get("quotes") == "omit":
        if out_kind in ("json", "jsonb"):
            try:
                return _jsonb_text(_load(value))
            except errors.Error as e:
                return on(error_mode, error_default, e)
        return value
    return _jsonb_text(value)


def finish(opts, built):
    """The end of a constructor or aggregate: NULL handling, unique keys and the RETURNING type."""
    kind = opts["kind"]
    if built is None:
        return None
    out_kind = returning_kind(opts, "json")
    if kind == "objectagg":
        pairs = []
        for k, v in json.loads(built, parse_float=Decimal):
            if k is None:
                raise errors.Error("null value not allowed for object key", "22004")
            if v is None and opts.get("absent"):
                continue
            pairs.append((str(k) if not isinstance(k, str) else k, v))
        return _object_out(pairs, opts, out_kind)
    items = json.loads(built, parse_float=Decimal)
    if opts.get("absent", True):
        items = [x for x in items if x is not None]
    if out_kind == "jsonb":
        return _jsonb_text(items)
    return _json_text([_jsonb_text(x) for x in items], "array")


def _object_out(pairs, opts, out_kind):
    keys = [k for k, _ in pairs]
    if opts.get("unique"):
        for k in keys:
            if keys.count(k) > 1:
                raise errors.Error(f'duplicate JSON object key value: "{k}"', "22030")
    if out_kind == "jsonb":
        return _jsonb_text(dict(pairs))
    return _json_text([(k, _jsonb_text(v)) for k, v in pairs], "object")


def build_object(opts, *args):
    pairs = []
    for i in range(0, len(args), 2):
        k, v = args[i], args[i + 1]
        if k is None:
            if returning_kind(opts, "json") == "jsonb":       # built as jsonb_build_object would build it
                raise errors.InvalidParameterValue(f"argument {i + 1}: key must not be null") if hasattr(
                    errors, "InvalidParameterValue") else errors.Error(f"argument {i + 1}: key must not be null", "22023")
            raise errors.Error("null value not allowed for object key", "22004")
        value = _load(v) if v is not None else None
        if value is None and opts.get("absent"):
            continue
        pairs.append((k if isinstance(k, str) else str(k), value))
    return _object_out(pairs, opts, returning_kind(opts, "json"))


def serialize(opts, value, kind):
    if value is None:
        return None
    if kind == "jsonb":                           # what PostgreSQL 17 gives for a jsonb value (its version byte)
        return "\x01"
    _load(value)
    if returning_kind(opts, "text") == "bytea":
        return value.encode()
    return value


def table_rows(spec, doc, version, variables):
    """The rows of JSON_TABLE: (columns, rows of text values with their column specs)."""
    plain = _flat_columns(spec["columns"])
    try:
        items = jsonpath.query(_load(doc) if isinstance(doc, str) else doc, spec["path"], version, variables)
    except jsonpath.PathError:
        if spec.get("error") == "error":
            raise
        return plain, []
    rows = []
    for n, item in enumerate(items, 1):
        rows += _expand(spec["columns"], item, n, version, variables)
    return plain, rows


def _flat_columns(columns) -> list:
    out = []
    for c in columns:
        if "nested" in c:
            out += _flat_columns(c["columns"])
        else:
            out.append(c)
    return out


def _expand(columns, item, n, version, variables) -> list:
    base, nested = {}, []
    for c in columns:
        if "nested" in c:
            nested.append(c)
            continue
        base[c["name"]] = _column_value(c, item, n, version, variables)
    if not nested:
        return [base]
    rows = []
    for group in nested:
        try:
            subs = jsonpath.query(item, group["nested"], version, variables)
        except jsonpath.PathError:
            subs = []
        produced = []
        for m, sub in enumerate(subs, 1):
            produced += _expand(group["columns"], sub, m, version, variables)
        for r in produced:
            rows.append({**base, **r})
    return rows or [base]


def _column_value(c, item, n, version, variables):
    if c.get("ordinality"):
        return str(n)
    path = c.get("path") or ("$." + json.dumps(c["name"]) if not re.fullmatch(r"[A-Za-z_]\w*", c["name"]) else "$." + c["name"])
    if c.get("exists"):
        yes, no = ("true", "false") if c["type"].lower().startswith("bool") else ("1", "0")
        try:
            return yes if jsonpath.query(item, path, version, variables) else no
        except jsonpath.PathError:
            if c.get("error") == "error":
                raise
            return {"true": yes, "unknown": None}.get(c.get("error", "false"), no)
    typ = c["type"].lower()
    as_json = c.get("format_json") or typ.startswith("json")
    opts = {"kind": "query" if as_json else "value", "returning": c["type"], "wrapper": c.get("wrapper", "none"),
            "quotes": c.get("quotes"), "error": c.get("error", "null"), "empty": c.get("empty", "null")}
    defaults = {k: _sql_literal(v) for k, v in c.get("defaults", {}).items()}
    return query_value(opts, item, path, defaults.get("empty"), defaults.get("error"), version, variables, parsed=True)


def _sql_literal(text: str):
    """A DEFAULT of a JSON_TABLE column: a constant written in SQL."""
    t = text.strip()
    m = re.fullmatch(r"'((?:[^']|'')*)'(::\w+)?", t)
    if m:
        return m.group(1).replace("''", "'")
    if t.upper() == "NULL":
        return None
    return t


def install(fn, version):
    def opts_of(text):
        return json.loads(text)

    fn("pg_sj_object", -1, lambda o, *a: build_object(opts_of(o), *a))
    fn("pg_sj_finish", 2, lambda o, built: finish(opts_of(o), built))
    fn("pg_sj_query", -1, lambda o, doc, path, empty, error, *values: query_value(
        opts_of(o), doc, path, empty, error, version, _variables(opts_of(o).get("vars", []), values)))
    fn("pg_sj_serialize", 3, lambda o, v, kind: serialize(opts_of(o), v, kind))
    fn("pg_sj_scalar", 1, lambda v: v)

    def legacy(*arrays):
        lists = [json.loads(a) if a is not None else None for a in arrays]
        if any(x is None for x in lists):
            return None
        if len(lists) == 1:
            flat = lists[0]
            if flat and isinstance(flat[0], list):
                flat = [y for x in flat for y in x]
            if len(flat) % 2:
                raise errors.Error("array must have even number of elements", "2202E")
            keys, values = flat[0::2], flat[1::2]
        else:
            keys, values = lists
            if len(keys) != len(values):
                raise errors.Error("mismatched array dimensions", "2202E")
        for k in keys:
            if k is None:
                raise errors.Error("null value not allowed for object key", "22004")
        return _json_text([(str(k), json.dumps(None if v is None else str(v))) for k, v in zip(keys, values)], "object")
    fn("pg_json_object_legacy", -1, legacy)

    def as_json(o, v):
        if v is None:
            return None
        _load(v, unique=opts_of(o).get("unique", False))
        return v
    fn("pg_sj_json", 2, as_json)

    def jp(doc, path, variables, silent, how):
        if doc is None or path is None:
            return None
        values = json.loads(variables) if variables else {}
        values = {k: (Decimal(str(v)) if isinstance(v, (int, float)) and not isinstance(v, bool) else v)
                  for k, v in values.items()}
        data = _load(doc)
        if how == "match":
            r = jsonpath.match(data, path, version, values, bool(silent))
            return None if r is None else int(r)
        items = jsonpath.query(data, path, version, values, bool(silent))
        if items is None:                            # an error the silent flag drops
            return "[]" if how == "array" else None
        if how == "exists":
            return int(bool(items))
        if how == "array":
            return _jsonb_text([jsonpath.to_json(x) for x in items])
        return _jsonb_text(jsonpath.to_json(items[0])) if items else None
    for how in ("exists", "match", "array", "first"):
        fn(f"pg_jp_{how}", 4, lambda d, p, v, s, how=how: jp(d, p, v, s, how))


def gate(text: str, version: int):
    """What a version without SQL/JSON clause syntax says about it: a syntax error at the first clause word anywhere in
    the statement (the parser runs before functions are looked up), else an unknown function."""
    words = outside(text)
    missing = None
    for m in _START.finditer(words):
        name = m.group(1).upper()
        if name == "JSON" and re.search(r"(?i)\bIS\s+(NOT\s+)?$", words[:m.start()]):
            continue
        open_at = m.end() - 1
        inner = text[open_at + 1:_close(words, open_at)]
        toks = _tokens(inner)
        if version < 17 and name in ("JSON_VALUE", "JSON_QUERY", "JSON_EXISTS", "JSON", "JSON_SERIALIZE", "JSON_SCALAR"):
            stops = {"RETURNING", "PASSING", "WRAPPER", "QUOTES", "ON", "FORMAT", "UNIQUE"}
            c = Clauses(inner, toks, 0)
            while c.k < len(toks) and not c.is_clause(stops):
                c.k += 1
            if c.k < len(toks):
                tok = toks[c.k]
                raise errors.SyntaxError(f'syntax error at or near "{inner[tok[1]:tok[2]]}"')
            if name != "JSON" and missing is None:
                missing = errors.UndefinedFunction(f"function {name.lower()} does not exist")
        if version < 16 and name in ("JSON_OBJECT", "JSON_OBJECTAGG"):
            for tok in toks:
                if tok[0] == "VALUE":
                    raise errors.SyntaxError('syntax error at or near "VALUE"')
            if not toks and missing is None:
                missing = errors.UndefinedFunction(f"function {name.lower()}() does not exist")
    return missing
