"""SQL/JSON path language (jsonpath): parsing and evaluation in lax and strict mode, as PostgreSQL does it, with the
literal forms of 16 (0x1F, 1_000) and the type conversion methods of 17 (.integer(), .string(), ...)."""
import datetime
import re
from decimal import Decimal, InvalidOperation

from . import errors


class PathError(errors.Error):
    """An error inside path evaluation; lax mode and the jsonpath operators turn some of them into nothing."""


def _err(code, message):
    return PathError(message, code)


METHODS_16 = {"type", "size", "double", "ceiling", "floor", "abs", "keyvalue", "datetime"}
METHODS_17 = {"bigint", "boolean", "date", "decimal", "integer", "number", "string", "time", "time_tz", "timestamp",
              "timestamp_tz"}

_TOKEN = re.compile(r"""
    (?P<space>\s+)
  | (?P<string>"(?:[^"\\]|\\.)*")
  | (?P<var>\$"(?:[^"\\]|\\.)*"|\$[A-Za-z_][\w]*|\$)
  | (?P<number>0[xX][0-9A-Fa-f_]+|0[oO][0-7_]+|0[bB][01_]+|(?:\d[\d_]*)?\.?\d[\d_]*(?:[eE][+-]?\d+)?)
  | (?P<op>==|!=|<>|<=|>=|&&|\|\||\*\*|[-+*/%<>!()\[\],.?@{}:])
  | (?P<word>[A-Za-z_][\w]*)
""", re.X)


def tokenize(text: str, version: int):
    out, pos = [], 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            raise errors.Error(f'syntax error at or near "{text[pos]}" of jsonpath input', "42601")
        kind = m.lastgroup
        value = m.group(kind)
        pos = m.end()
        if kind == "space":
            continue
        if kind == "number":
            v = value
            if re.search(r"[xXoObB_]", v):
                if version < 16:
                    raise errors.Error(f'trailing junk after numeric literal at or near "{v}" of jsonpath input', "42601")
                base = {"x": 16, "o": 8, "b": 2}.get(v[1:2].lower()) if v.startswith("0") and len(v) > 1 and v[1].isalpha() else None
                if base:
                    value = Decimal(int(v[2:].replace("_", ""), base))
                else:
                    value = Decimal(v.replace("_", ""))
            else:
                value = Decimal(v)
            out.append(("number", value))
            continue
        if kind == "string":
            out.append(("string", _unescape(value[1:-1])))
            continue
        if kind == "var":
            name = value[1:]
            if name.startswith('"'):
                name = _unescape(name[1:-1])
            out.append(("var", name))
            continue
        out.append((kind, value))
    out.append(("end", None))
    return out


def _unescape(s: str) -> str:
    return re.sub(r'\\(u[0-9A-Fa-f]{4}|.)', lambda m: chr(int(m.group(1)[1:], 16)) if m.group(1).startswith("u") and
                  len(m.group(1)) == 5 else {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}.get(m.group(1), m.group(1)),
                  s)


class Parser:
    def __init__(self, text: str, version: int):
        self.version = version
        self.toks = tokenize(text, version)
        self.i = 0

    def peek(self, k=0):
        return self.toks[self.i + k]

    def take(self):
        t = self.toks[self.i]
        self.i += 1
        return t

    def word(self, w):
        t = self.peek()
        return t[0] == "word" and t[1].lower() == w

    def op(self, o):
        t = self.peek()
        return t[0] == "op" and t[1] == o

    def expect(self, o):
        if not self.op(o):
            self.fail()
        self.take()

    def fail(self):
        t = self.peek()
        near = "end of jsonpath input" if t[0] == "end" else f'"{t[1]}"'
        raise errors.Error(f"syntax error at or near {near} of jsonpath input" if t[0] != "end" else
                           "syntax error at end of jsonpath input", "42601")

    def parse(self):
        strict = False
        if self.word("strict") or self.word("lax"):
            strict = self.take()[1].lower() == "strict"
        node = self.expr()
        if self.peek()[0] != "end":
            self.fail()
        return strict, node

    def expr(self):
        left = self.and_()
        while self.op("||"):
            self.take()
            left = ("or", left, self.and_())
        return left

    def and_(self):
        left = self.not_()
        while self.op("&&"):
            self.take()
            left = ("and", left, self.not_())
        return left

    def not_(self):
        if self.op("!"):
            self.take()
            self.expect("(")
            inner = self.expr()
            self.expect(")")
            return ("not", inner)
        return self.predicate()

    def predicate(self):
        if self.word("exists") and self.peek(1) == ("op", "("):
            self.take()
            self.take()
            inner = self.expr()
            self.expect(")")
            return ("exists", inner)
        left = self.additive()
        t = self.peek()
        if t[0] == "op" and t[1] in ("==", "!=", "<>", "<", "<=", ">", ">="):
            self.take()
            return ("cmp", "!=" if t[1] == "<>" else t[1], left, self.additive())
        if self.word("like_regex"):
            self.take()
            pat = self.take()
            if pat[0] != "string":
                self.fail()
            flags = ""
            if self.word("flag"):
                self.take()
                flags = self.take()[1]
            return ("like", left, pat[1], flags)
        if self.word("starts") and self.peek(1)[0] == "word" and self.peek(1)[1].lower() == "with":
            self.take()
            self.take()
            return ("starts", left, self.primary())
        if self.word("is") and self.peek(1)[0] == "word" and self.peek(1)[1].lower() == "unknown":
            self.take()
            self.take()
            return ("isunknown", left)
        return left

    def additive(self):
        left = self.mult()
        while self.op("+") or self.op("-"):
            o = self.take()[1]
            left = ("arith", o, left, self.mult())
        return left

    def mult(self):
        left = self.unary()
        while self.op("*") or self.op("/") or self.op("%"):
            o = self.take()[1]
            left = ("arith", o, left, self.unary())
        return left

    def unary(self):
        if self.op("-") or self.op("+"):
            o = self.take()[1]
            return ("unary", o, self.unary())
        return self.accessors(self.primary())

    def primary(self):
        t = self.take()
        if t[0] == "var":
            return ("root",) if t[1] == "" else ("var", t[1])
        if t == ("op", "@"):
            return ("current",)
        if t[0] == "number":
            return ("lit", t[1])
        if t[0] == "string":
            return ("lit", t[1])
        if t[0] == "word" and t[1].lower() in ("true", "false", "null"):
            return ("lit", {"true": True, "false": False, "null": None}[t[1].lower()])
        if t[0] == "word" and t[1].lower() == "last":
            return ("last",)
        if t == ("op", "("):
            inner = self.expr()
            self.expect(")")
            return inner
        self.i -= 1
        self.fail()

    def accessors(self, node):
        while True:
            if self.op("."):
                self.take()
                t = self.take()
                if t == ("op", "*"):
                    node = ("wildmember", node)
                elif t == ("op", "**"):
                    lo, hi = 0, None
                    if self.op("{"):
                        self.take()
                        a = self.take()
                        lo = int(a[1]) if a[0] == "number" else ("last" if a[1] == "last" else self.fail())
                        hi = lo
                        if self.word("to"):
                            self.take()
                            b = self.take()
                            hi = int(b[1]) if b[0] == "number" else "last"
                        self.expect("}")
                    node = ("any", node, lo, hi)
                elif t[0] == "string":
                    node = ("member", node, t[1])
                elif t[0] == "word":
                    name = t[1]
                    if self.op("("):
                        method = name.lower()
                        known = METHODS_16 | (METHODS_17 if self.version >= 17 else set())
                        if method not in known:
                            self.i -= 1
                            raise errors.Error(f'syntax error at or near "{name}" of jsonpath input' if method in METHODS_17
                                               else 'syntax error at or near "(" of jsonpath input', "42601")
                        self.take()
                        args = []
                        while not self.op(")"):
                            a = self.take()
                            if a[0] in ("number", "string"):
                                args.append(a[1])
                            elif a == ("op", "-") and self.peek()[0] == "number":
                                args.append(-self.take()[1])
                            elif a == ("op", ","):
                                continue
                            else:
                                self.i -= 1
                                self.fail()
                        self.take()
                        node = ("method", node, method, args)
                    else:
                        node = ("member", node, name)
                else:
                    self.i -= 1
                    self.fail()
            elif self.op("["):
                self.take()
                if self.op("*"):
                    self.take()
                    self.expect("]")
                    node = ("wildarray", node)
                    continue
                subs = []
                while True:
                    a = self.expr()
                    b = None
                    if self.word("to"):
                        self.take()
                        b = self.expr()
                    subs.append((a, b))
                    if self.op(","):
                        self.take()
                        continue
                    break
                self.expect("]")
                node = ("index", node, subs)
            elif self.op("?"):
                self.take()
                self.expect("(")
                pred = self.expr()
                self.expect(")")
                node = ("filter", node, pred)
            else:
                return node


UNKNOWN = object()


def _typename(v):
    if v is None:
        return "null"
    if v is True or v is False:
        return "boolean"
    if isinstance(v, (int, float, Decimal)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    if isinstance(v, dict):
        return "object"
    if isinstance(v, datetime.datetime):
        return "timestamp with time zone" if v.tzinfo else "timestamp without time zone"
    if isinstance(v, datetime.date):
        return "date"
    if isinstance(v, datetime.time):
        return "time with time zone" if v.tzinfo else "time without time zone"
    return "unknown"


def _num(v):
    return isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)


class Evaluator:
    def __init__(self, strict: bool, variables: dict, version: int):
        self.strict, self.vars, self.version = strict, variables, version
        self.root = None

    def run(self, node, doc):
        self.root = doc
        return self.ev(node, doc, None)

    def ev(self, node, cur, last):
        kind = node[0]
        if kind == "root":
            return [self.root]
        if kind == "current":
            return [cur]
        if kind == "var":
            if node[1] not in self.vars:
                raise errors.Error(f'could not find jsonpath variable "{node[1]}"', "42704")
            return [self.vars[node[1]]]
        if kind == "lit":
            return [node[1]]
        if kind == "last":
            if last is None:
                raise errors.Error("LAST is allowed only in array subscripts", "42601")
            return [Decimal(last)]
        if kind == "member":
            out = []
            for item in self.ev(node[1], cur, last):
                for x in self.unwrap(item):
                    if isinstance(x, dict):
                        if node[2] in x:
                            out.append(x[node[2]])
                        elif self.strict:
                            raise _err("2203A", f'JSON object does not contain key "{node[2]}"')
                    elif self.strict:
                        raise _err("2203A", "jsonpath member accessor can only be applied to an object")
            return out
        if kind == "wildmember":
            out = []
            for item in self.ev(node[1], cur, last):
                for x in self.unwrap(item):
                    if isinstance(x, dict):
                        out += list(x.values())
                    elif self.strict:
                        raise _err("2203C", "jsonpath wildcard member accessor can only be applied to an object")
            return out
        if kind == "wildarray":
            out = []
            for item in self.ev(node[1], cur, last):
                if isinstance(item, list):
                    out += item
                elif self.strict:
                    raise _err("22039", "jsonpath wildcard array accessor can only be applied to an array")
                else:
                    out.append(item)
            return out
        if kind == "index":
            out = []
            for item in self.ev(node[1], cur, last):
                arr = item if isinstance(item, list) else None
                if arr is None:
                    if self.strict:
                        raise _err("22039", "jsonpath array accessor can only be applied to an array")
                    arr = [item]
                for a, b in node[2]:
                    lo = self._int(self.ev(a, cur, len(arr) - 1))
                    hi = self._int(self.ev(b, cur, len(arr) - 1)) if b is not None else lo
                    if self.strict and (lo < 0 or hi >= len(arr) or lo > hi):
                        raise _err("22033", "jsonpath array subscript is out of bounds")
                    out += [arr[k] for k in range(max(lo, 0), min(hi, len(arr) - 1) + 1)]
            return out
        if kind == "any":
            out = []

            def walk(v, depth):
                hi = node[3]
                if depth >= node[2] and (hi is None or hi == "last" or depth <= hi):
                    out.append(v)
                if hi is not None and hi != "last" and depth >= hi:
                    return
                children = v.values() if isinstance(v, dict) else v if isinstance(v, list) else []
                for c in children:
                    walk(c, depth + 1)
            for item in self.ev(node[1], cur, last):
                walk(item, 0)
            return out
        if kind == "filter":
            out = []
            for item in self.ev(node[1], cur, last):
                for x in self.unwrap(item):
                    if self.pred(node[2], x, last) is True:
                        out.append(x)
            return out
        if kind == "method":
            return self.method(node, cur, last)
        if kind == "unary":
            out = []
            for item in self.ev(node[2], cur, last):
                for x in self.unwrap(item):
                    if not _num(x):
                        raise _err("22038", f"operand of unary jsonpath operator {node[1]} is not a numeric value")
                    out.append(-x if node[1] == "-" else x)
            return out
        if kind == "arith":
            left, right = self.ev(node[2], cur, last), self.ev(node[3], cur, last)
            left = [y for x in left for y in self.unwrap(x)]
            right = [y for x in right for y in self.unwrap(x)]
            if len(left) != 1 or not _num(left[0]):
                raise _err("22038", f"left operand of jsonpath operator {node[1]} is not a single numeric value")
            if len(right) != 1 or not _num(right[0]):
                raise _err("22038", f"right operand of jsonpath operator {node[1]} is not a single numeric value")
            a, b = Decimal(left[0]), Decimal(right[0])
            if node[1] in "/%" and b == 0:
                raise _err("22012", "division by zero")
            return [{"+": a + b, "-": a - b, "*": a * b, "/": a / b if node[1] == "/" else None,
                     "%": a % b if node[1] == "%" else None}[node[1]]]
        if kind in ("cmp", "and", "or", "not", "exists", "like", "starts", "isunknown"):
            r = self.pred(node, cur, last)
            return [None if r is UNKNOWN else r]
        raise errors.NotSimulated(f"jsonpath item {kind} is not simulated")

    def _int(self, items):
        if len(items) != 1 or not _num(items[0]):
            raise _err("22033", "jsonpath array subscript is not a single numeric value")
        return int(items[0])

    def unwrap(self, item):
        return item if isinstance(item, list) and not self.strict else [item]

    def pred(self, node, cur, last):
        kind = node[0]
        if kind == "and":
            a = self.pred(node[1], cur, last)
            if a is False:
                return False
            b = self.pred(node[2], cur, last)
            if b is False:
                return False
            return True if a is True and b is True else UNKNOWN
        if kind == "or":
            a = self.pred(node[1], cur, last)
            if a is True:
                return True
            b = self.pred(node[2], cur, last)
            if b is True:
                return True
            return False if a is False and b is False else UNKNOWN
        if kind == "not":
            a = self.pred(node[1], cur, last)
            return UNKNOWN if a is UNKNOWN else not a
        if kind == "isunknown":
            return self.pred(node[1], cur, last) is UNKNOWN
        if kind == "exists":
            try:
                return bool(self.ev(node[1], cur, last))
            except PathError:
                return UNKNOWN
        try:
            left = [y for x in self.ev(node[1] if kind != "cmp" else node[2], cur, last) for y in self.unwrap(x)]
            right = [y for x in self.ev(node[3], cur, last) for y in self.unwrap(x)] if kind == "cmp" else None
        except PathError:
            return UNKNOWN
        if kind == "cmp":
            found, error = False, False
            for a in left:
                for b in right:
                    r = _compare(node[1], a, b)
                    if r is UNKNOWN:
                        error = True
                        if self.strict:
                            return UNKNOWN
                    elif r:
                        found = True
                        if not self.strict:
                            return True
            return True if found and not error else (UNKNOWN if error else False)
        if kind == "like":
            flags = 0
            for f in node[3]:
                flags |= {"i": re.I, "s": re.S, "m": re.M, "x": re.X}.get(f, 0)
            found, error = False, False
            for a in left:
                if not isinstance(a, str):
                    error = True
                    continue
                if re.search(node[2], a, flags):
                    found = True
            return True if found else (UNKNOWN if error else False)
        if kind == "starts":
            prefix = self.ev(node[2], cur, last)
            found, error = False, False
            for a in left:
                if not isinstance(a, str) or len(prefix) != 1 or not isinstance(prefix[0], str):
                    error = True
                    continue
                if a.startswith(prefix[0]):
                    found = True
            return True if found else (UNKNOWN if error else False)
        items = self.ev(node, cur, last)
        return items[0] if len(items) == 1 and isinstance(items[0], bool) else UNKNOWN

    def method(self, node, cur, last):
        _, inner, name, args = node
        items = self.ev(inner, cur, last)
        if name not in ("type", "size"):
            items = [y for x in items for y in self.unwrap(x)]
        out = []
        for v in items:
            out.append(self.apply(name, v, args))
        return [x for x in out if x is not _SKIP] if name != "keyvalue" else [y for x in out for y in x]

    def apply(self, name, v, args):
        if name == "type":
            return _typename(v)
        if name == "size":
            if isinstance(v, list):
                return Decimal(len(v))
            if self.strict:
                raise _err("22039", "jsonpath item method .size() can only be applied to an array")
            return Decimal(1)
        if name in ("abs", "floor", "ceiling"):
            if not _num(v):
                raise _err("22038", f"jsonpath item method .{name}() can only be applied to a numeric value")
            d = Decimal(v)
            return abs(d) if name == "abs" else d.to_integral_value(rounding="ROUND_FLOOR" if name == "floor" else
                                                                     "ROUND_CEILING")
        if name in ("double", "number", "decimal"):
            if _num(v):
                d = Decimal(v)
            elif isinstance(v, str):
                try:
                    d = Decimal(v.strip())
                except InvalidOperation:
                    raise _err("22038", f'argument "{v}" of jsonpath item method .{name}() is invalid for type '
                               f'{"double precision" if name == "double" else "numeric"}') from None
                if not d.is_finite() and name != "double":
                    raise _err("22038", f'NaN or Infinity is not allowed for jsonpath item method .{name}()')
            else:
                raise _err("22038", f"jsonpath item method .{name}() can only be applied to a string or numeric value")
            if name == "decimal" and args:
                precision = int(args[0])
                scale = int(args[1]) if len(args) > 1 else 0
                d = d.quantize(Decimal(1).scaleb(-scale))
                if len(d.as_tuple().digits) > precision:
                    raise _err("22003", "numeric field overflow")
            return d
        if name in ("integer", "bigint"):
            limit = 2 ** 31 if name == "integer" else 2 ** 63
            if _num(v):
                d = Decimal(v).to_integral_value(rounding="ROUND_HALF_UP")
            elif isinstance(v, str) and re.fullmatch(r"\s*[+-]?\d+\s*", v):
                d = Decimal(v.strip())
            else:
                raise _err("22038", f'argument "{v}" of jsonpath item method .{name}() is invalid for type '
                           f'{"integer" if name == "integer" else "bigint"}' if isinstance(v, str) else
                           f"jsonpath item method .{name}() can only be applied to a string or numeric value")
            if not -limit <= d < limit:
                raise _err("22003", f"{'integer' if name == 'integer' else 'bigint'} out of range")
            return d
        if name == "boolean":
            if isinstance(v, bool):
                return v
            if _num(v):
                if Decimal(v) != Decimal(v).to_integral_value():
                    raise _err("22038", f'argument "{v}" of jsonpath item method .boolean() is invalid for type boolean')
                return Decimal(v) != 0
            if isinstance(v, str):
                low = v.strip().lower()
                if low in ("t", "true", "y", "yes", "on", "1"):
                    return True
                if low in ("f", "false", "n", "no", "off", "0"):
                    return False
                raise _err("22038", f'argument "{v}" of jsonpath item method .boolean() is invalid for type boolean')
            raise _err("22038", "jsonpath item method .boolean() can only be applied to a boolean, string, or numeric value")
        if name == "string":
            if isinstance(v, (dict, list)) or v is None:
                raise _err("22038", "jsonpath item method .string() can only be applied to a boolean, string, numeric, "
                           "or datetime value")
            if isinstance(v, bool):
                return "true" if v else "false"
            if isinstance(v, Decimal):
                return format(v, "f") if v == v.to_integral_value() or "E" not in str(v) else str(v)
            if isinstance(v, (datetime.date, datetime.time)):
                return v.isoformat().replace("T", "T")
            return str(v)
        if name == "keyvalue":
            if not isinstance(v, dict):
                raise _err("22038", "jsonpath item method .keyvalue() can only be applied to an object")
            return [{"key": k, "value": x, "id": Decimal(0)} for k, x in v.items()]
        if name in ("datetime", "date", "timestamp", "timestamp_tz", "time", "time_tz"):
            if not isinstance(v, str):
                raise _err("22038", f"jsonpath item method .{name}() can only be applied to a string")
            return _parse_datetime(v, name)
        raise errors.NotSimulated(f"jsonpath method .{name}() is not simulated")


_SKIP = object()


def _parse_datetime(text, name):
    t = text.strip()
    for fmt, kind in (("%Y-%m-%d %H:%M:%S%z", "tz"), ("%Y-%m-%dT%H:%M:%S%z", "tz"), ("%Y-%m-%d %H:%M:%S", "ts"),
                      ("%Y-%m-%dT%H:%M:%S", "ts"), ("%Y-%m-%d", "date"), ("%H:%M:%S%z", "ttz"), ("%H:%M:%S", "time")):
        try:
            v = datetime.datetime.strptime(t, fmt)
        except ValueError:
            continue
        if kind == "date":
            v = v.date()
        elif kind in ("time", "ttz"):
            v = v.timetz() if kind == "ttz" else v.time()
        if name == "date" and isinstance(v, datetime.datetime):
            return v.date()
        if name == "timestamp" and isinstance(v, datetime.date) and not isinstance(v, datetime.datetime):
            return datetime.datetime.combine(v, datetime.time())
        return v
    raise _err("22007", f'{"date" if name == "date" else "datetime"} format is not recognized: "{text}"')


def _compare(op, a, b):
    if a is None or b is None:
        if op in ("==", "!="):
            return (a is None and b is None) == (op == "==")
        return False
    if isinstance(a, bool) != isinstance(b, bool):
        return UNKNOWN
    if _num(a) and _num(b):
        a, b = Decimal(a), Decimal(b)
    elif isinstance(a, str) and isinstance(b, str):
        pass
    elif isinstance(a, bool) and isinstance(b, bool):
        if op not in ("==", "!="):
            return UNKNOWN
    elif type(a) is type(b) and isinstance(a, (datetime.date, datetime.time)):
        pass
    else:
        return UNKNOWN
    return {"==": a == b, "!=": a != b, "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]


def compile_path(text: str, version: int):
    return Parser(text, version).parse()


def query(doc, path: str, version: int, variables=None, silent=False):
    """The items the path selects. `silent` drops the errors that the jsonpath operators and the silent flag drop."""
    strict, node = compile_path(path, version)
    ev = Evaluator(strict, variables or {}, version)
    try:
        return ev.run(node, doc)
    except PathError:
        if silent:
            return None
        raise


def match(doc, path: str, version: int, variables=None, silent=False):
    """@@ and jsonb_path_match: the path's single boolean result, or NULL."""
    strict, node = compile_path(path, version)
    ev = Evaluator(strict, variables or {}, version)
    try:
        items = ev.run(node, doc)
    except PathError:
        if silent:
            return None
        raise
    if len(items) == 1 and (isinstance(items[0], bool) or items[0] is None):
        return items[0]
    if silent:
        return None
    raise errors.Error("single boolean result is expected", "22038")


def to_json(v):
    """A path item as JSON (datetimes as their ISO text)."""
    if isinstance(v, (datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, list):
        return [to_json(x) for x in v]
    if isinstance(v, dict):
        return {k: to_json(x) for k, x in v.items()}
    return v
