"""Numerics of more than 15 digits. SQLite computes with 64-bit floats, so these values are kept as text marked '='
("=12345678901234567890.12"), computed by the functions here and compared with the collation pg_numeric.

An expression is exact when a long literal, a column declared with more than 15 digits, or a bigint combined with a
numeric is part of it (Wide.of). Everything else stays on SQLite's numbers. An exact value that reaches a function
without exact arithmetic becomes a float, or raises NotSimulated when a float cannot hold its digits.
"""
from __future__ import annotations

import decimal
from decimal import Decimal

from sqlglot import exp

from . import errors

INT, NUM, FLOAT, TEXT = "int", "numeric", "float", "text"
DIGITS = 15                                                 # what a 64-bit float always holds
PRECISION = 1000                                            # digits kept while computing
COMPARISONS = (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.NullSafeEQ, exp.NullSafeNEQ)
ARITHMETIC = {exp.Add: "+", exp.Sub: "-", exp.Mul: "*", exp.Div: "/", exp.Mod: "%"}
CHOICES = (exp.Coalesce, exp.Greatest, exp.Least, exp.Nullif)


# ---- values ----

def number(x) -> Decimal:
    if isinstance(x, str) and x.startswith("="):
        return Decimal(x[1:])
    return Decimal(repr(x)) if isinstance(x, float) else Decimal(str(x))


def text(d: Decimal) -> str:
    return "=" + format(d if d else abs(d), "f")            # PostgreSQL has no negative zero


def _rounded(d: Decimal, places: int, how=decimal.ROUND_HALF_UP) -> Decimal:
    return d.quantize(Decimal(1).scaleb(-int(places)), rounding=how)


def _computed(f):
    """A function of values that are never None, computed with enough digits; NULL when any value is NULL."""
    def run(*args):
        if any(a is None for a in args):
            return None
        with decimal.localcontext() as ctx:
            ctx.prec = PRECISION
            return f(*args)
    return run


def _first_group(d: Decimal) -> tuple:
    """The position and the value of the first base-10000 digit of a numeric, as PostgreSQL stores it."""
    if not d:
        return 0, 0
    at = d.adjusted() // 4
    return at, int(abs(d).scaleb(-4 * at))


def quotient_places(a: Decimal, b: Decimal) -> int:
    """The scale of a / b (select_div_scale in PostgreSQL's numeric.c): 16 significant digits, estimated from the first
    base-10000 digits of the operands, and at least the scale of either operand."""
    (at_a, first_a), (at_b, first_b) = _first_group(a), _first_group(b)
    size = at_a - at_b - (1 if first_a <= first_b else 0)
    return min(max(16 - 4 * size, -a.as_tuple().exponent, -b.as_tuple().exponent, 0), 1000)


def _operate(symbol, a, b):
    a, b = number(a), number(b)
    if symbol in "/%" and not b:
        raise errors.DivisionByZero("division by zero")
    if symbol == "/":
        return text(_rounded(a / b, quotient_places(a, b)))
    return text(a + b if symbol == "+" else a - b if symbol == "-" else a * b if symbol == "*" else a % b)


def _fit(v, precision, scale):
    """v as numeric(precision, scale)."""
    d = _rounded(number(v), scale)
    if abs(d) >= Decimal(10) ** (precision - scale):
        raise errors.NumericValueOutOfRange("numeric field overflow")
    return text(d)


def _integer(v, bits):
    n = int(_rounded(number(v), 0))
    if not -2 ** bits <= n < 2 ** bits:
        raise errors.NumericValueOutOfRange({15: "smallint", 31: "integer", 63: "bigint"}[bits] + " out of range")
    return n


def _narrow(v):
    d = number(v)
    if len(d.normalize().as_tuple().digits) > DIGITS:
        raise errors.NotSimulated(f"this function on a numeric of more than {DIGITS} digits is not simulated")
    return float(d) if d.as_tuple().exponent < 0 else int(d)


def _operand(v, scale):
    """Any number as an exact value. A float is first given the digits its type has (scale: see engine.convert)."""
    if v is None:
        return None
    if isinstance(v, str):
        return v if v.startswith("=") else text(Decimal(v.strip()))
    from .engine import convert
    return text(convert(v, NUM, scale))


def _most(sign, *args):
    known = [a for a in args if a is not None]
    return (max if sign > 0 else min)(known, key=number) if known else None


class _Total:
    def __init__(self):
        self.total, self.count = Decimal(0), 0

    def step(self, v):
        if v is not None:
            with decimal.localcontext() as ctx:
                ctx.prec = PRECISION
                self.total, self.count = self.total + number(v), self.count + 1

    def finalize(self):
        return text(self.total) if self.count else None


class _Mean(_Total):
    def finalize(self):
        return _computed(_operate)("/", text(self.total), self.count) if self.count else None


def install(db, fn):
    fn("pg_exact", 2, _operand)
    fn("pg_exact_op", 3, _computed(_operate))
    fn("pg_exact_neg", 1, _computed(lambda v: text(-number(v))))
    fn("pg_exact_abs", 1, _computed(lambda v: text(abs(number(v)))))
    fn("pg_exact_round", 2, _computed(lambda v, n: text(_rounded(number(v), n))))
    fn("pg_exact_trunc", 2, _computed(lambda v, n: text(_rounded(number(v), n, decimal.ROUND_DOWN))))
    fn("pg_exact_ceil", 1, _computed(lambda v: text(_rounded(number(v), 0, decimal.ROUND_CEILING))))
    fn("pg_exact_floor", 1, _computed(lambda v: text(_rounded(number(v), 0, decimal.ROUND_FLOOR))))
    fn("pg_exact_fit", 3, _computed(_fit))
    fn("pg_exact_int", 2, _computed(_integer))
    fn("pg_exact_float", 1, _computed(lambda v: float(number(v))))
    fn("pg_exact_text", 1, _computed(lambda v: format(number(v), "f")))
    fn("pg_exact_narrow", 1, _computed(_narrow))
    fn("pg_exact_most", -1, _most)
    db.create_aggregate("pg_exact_sum", 1, _Total)
    db.create_aggregate("pg_exact_avg", 1, _Mean)


# ---- expressions ----

def precise(node) -> bool:
    """Whether a type is numeric(p, s) with more digits than a float holds."""
    digits = [int(x.name) for x in node.expressions if x.name.isdigit()]
    return bool(digits) and digits[0] > DIGITS


def long_literal(e) -> bool:
    if not isinstance(e, exp.Literal) or e.is_string:
        return False
    d = Decimal(e.name)
    return len(d.as_tuple().digits) > DIGITS if d.as_tuple().exponent else abs(d) >= 2 ** 63


def _windowed(e) -> bool:
    parent = e.parent
    return isinstance(parent, exp.Window) or (isinstance(parent, exp.Filter) and isinstance(parent.parent, exp.Window))


class Wide:
    """Which expressions are exact. `typer` gives types and columns, `width` the bits of an integer expression."""

    def __init__(self, typer, width=lambda e: 0):
        self.typer, self.width = typer, width

    def of(self, e) -> bool:
        if not isinstance(e, exp.Expression):
            return False
        if "pgwide" in e.meta:
            return e.meta["pgwide"]
        if isinstance(e, exp.Literal):
            return long_literal(e)
        if isinstance(e, exp.Column):
            col = self.typer.column(e)
            return col is not None and col.wide
        if isinstance(e, (exp.Alias, exp.Paren, exp.Filter, exp.Ordered, exp.Order)):
            return self.of(e.this)
        if isinstance(e, exp.Subquery):
            inner = e.this
            while isinstance(inner, (exp.SetOperation, exp.Subquery)):
                inner = inner.this
            return isinstance(inner, exp.Select) and len(inner.selects) == 1 and self.of(inner.selects[0])
        if isinstance(e, (exp.Cast, exp.TryCast)):
            if self.typer.of(e)[0] != NUM:
                return False
            if e.to.expressions:
                return precise(e.to)
            return self.of(e.this) or (isinstance(e.this, exp.Literal) and e.this.is_string and _decimal_text(e.this.name))
        parts = operands(e)
        if not parts or self.typer.of(e)[0] != NUM or _windowed(e):
            return False
        if isinstance(e, (exp.Div, exp.Avg)) or any(self.of(p) for p in parts):
            return True                                     # a quotient has 16 digits and more: always exact
        return isinstance(e, (exp.Add, exp.Sub, exp.Mul)) and \
            any(self.typer.of(p)[0] == INT and self.width(p) == 63 and p.find(exp.Column, exp.Cast) for p in parts)


def _decimal_text(value: str) -> bool:
    try:
        d = Decimal(value.strip())
    except decimal.InvalidOperation:
        return False
    return d.is_finite() and "_" not in value


def operands(e) -> list:
    """The parts of an expression whose value can become its value."""
    if isinstance(e, tuple(ARITHMETIC)):
        return [e.this, e.expression]
    if isinstance(e, exp.Nullif):
        return [e.this, e.expression]
    if isinstance(e, CHOICES):
        return [e.this, *e.expressions]
    if isinstance(e, exp.Case):
        return [x for x in [i.args.get("true") for i in e.args.get("ifs") or []] + [e.args.get("default")] if x is not None]
    if isinstance(e, (exp.Sum, exp.Avg, exp.Min, exp.Max)):
        return [e.this.expressions[0] if isinstance(e.this, exp.Distinct) and len(e.this.expressions) == 1 else e.this]
    if isinstance(e, (exp.Neg, exp.Abs, exp.Round, exp.Trunc, exp.Ceil, exp.Floor)):
        return [e.this]
    if isinstance(e, exp.Anonymous) and e.name.lower() == "trunc" and e.expressions:
        return [e.expressions[0]]
    return []


def collated(e):
    out = exp.Collate(this=e, expression=exp.to_identifier("pg_numeric", quoted=True))
    out.meta.update(e.meta)
    return out


def rewrite(node, wide: Wide, call):
    """The SQLite form of a node that is exact or has an exact part; None when it is neither."""
    typer = wide.typer
    kids = [c for v in node.args.values() for c in (v if isinstance(v, list) else [v])
            if isinstance(c, exp.Expression) and c.meta.get("pgwide")]
    result = bool(node.meta.get("pgwide"))
    if not result and not kids:
        return None
    kind = typer.of(node)[0]

    def numeric(x) -> bool:
        return typer.of(x)[0] in (INT, NUM) or isinstance(x, exp.Null)

    def exact(x):
        if x.meta.get("pgwide") or isinstance(x, exp.Null):
            return x
        if isinstance(x, exp.Literal) and x.is_string:
            x = call("pg_to_numeric", x)
        scale = typer.of(x)[1]
        return call("pg_exact", x, exp.Literal.number(scale) if isinstance(scale, int) else exp.Null())

    def leave(x, form: str):
        """Put the float, text or narrow form of an exact part in its place."""
        made = call(f"pg_exact_{form}", x.copy())
        made.meta["pgtype"] = {"float": (FLOAT, None), "text": (TEXT, None)}.get(form) or typer.of(x)
        x.replace(made)

    if isinstance(node, exp.Literal):
        return call("pg_exact", exp.Literal.string("=" + format(Decimal(node.name), "f")), exp.Null())
    if isinstance(node, exp.Column):
        if node.find_ancestor(exp.Returning) is not None:   # RETURNING runs before the trigger that rounds the column
            col = typer.column(node)
            if not col.precision:
                return call("pg_exact", node, exp.Null())
            return call("pg_exact_fit", node, exp.Literal.number(col.precision), exp.Literal.number(col.scale))
        return None
    if isinstance(node, (exp.Cast, exp.TryCast)):
        return _cast(node, wide, call, exact, bool(kids))
    if isinstance(node, COMPARISONS) and not isinstance(node.parent, (exp.Update, exp.OnConflict)):
        other = node.expression if node.this.meta.get("pgwide") else node.this
        if isinstance(other, (exp.Any, exp.All)):
            raise errors.NotSimulated("ANY and ALL over numerics of more than 15 digits are not simulated")
        if typer.of(other)[0] == FLOAT:
            for key in ("this", "expression"):
                if node.args[key].meta.get("pgwide"):
                    node.set(key, call("pg_exact_float", node.args[key]))
        elif numeric(other) or (isinstance(other, exp.Literal) and other.is_string) or typer.of(other)[0] is None:
            node.set("this", collated(exact(node.this)))
            node.set("expression", exact(node.expression))
        return None
    if isinstance(node, exp.EQ):                            # SET column = value
        return None
    if isinstance(node, exp.Between):
        node.set("this", collated(exact(node.this)))
        node.set("low", exact(node.args["low"]))
        node.set("high", exact(node.args["high"]))
        return None
    if isinstance(node, exp.In):
        node.set("this", collated(exact(node.this)))
        node.set("expressions", [exact(x) for x in node.expressions])
        query = node.args.get("query")
        inner = query.this if isinstance(query, exp.Subquery) else query
        if isinstance(inner, exp.Select) and len(inner.selects) == 1:
            inner.set("expressions", [exact(inner.selects[0].unalias())])
        return None
    if isinstance(node, exp.Case) and node.this is not None and (
            node.this.meta.get("pgwide") or any(i.this.meta.get("pgwide") for i in node.args.get("ifs") or [])):
        node.set("this", collated(exact(node.this)))
        for i in node.args.get("ifs") or []:
            i.set("this", exact(i.this))
        kids = []
    if isinstance(node, (exp.Ordered, exp.Min, exp.Max)) and node.this.meta.get("pgwide"):
        node.set("this", collated(node.this))
        return None
    if isinstance(node, (exp.Group, exp.Select, exp.Distinct)):
        node.set("expressions", [_output(x) if x.meta.get("pgwide") else x for x in node.expressions])
        return None
    if isinstance(node, tuple(ARITHMETIC)) and kind == FLOAT:
        for x in kids:
            leave(x, "float")
        return None
    if result:
        made = _operation(node, call, exact)
        if made is not None:
            return made
    if isinstance(node, (exp.DPipe, exp.Concat, exp.ConcatWs)):
        for x in kids:
            leave(x, "text")
        return None
    if isinstance(node, (exp.Count, exp.If)) or (isinstance(node, exp.Is) and isinstance(node.expression, exp.Null)):
        return None
    if isinstance(node, exp.Func) and not result:
        for x in kids:
            leave(x, "narrow")
    return None


def _output(x):
    if isinstance(x, exp.Alias):
        x.set("this", collated(x.this))
        return x
    return x if isinstance(x, exp.Column) else collated(x)


def _operation(node, call, exact):
    if type(node) in ARITHMETIC:
        return call("pg_exact_op", exp.Literal.string(ARITHMETIC[type(node)]), exact(node.this), exact(node.expression))
    if isinstance(node, exp.Neg):
        return call("pg_exact_neg", node.this)
    if isinstance(node, exp.Abs):
        return call("pg_exact_abs", node.this)
    if isinstance(node, exp.Ceil):
        return call("pg_exact_ceil", node.this)
    if isinstance(node, exp.Floor):
        return call("pg_exact_floor", node.this)
    if isinstance(node, (exp.Round, exp.Trunc)):
        return call("pg_exact_round" if isinstance(node, exp.Round) else "pg_exact_trunc", node.this,
                    node.args.get("decimals") or exp.Literal.number(0))
    if isinstance(node, exp.Anonymous):
        return call("pg_exact_trunc", node.expressions[0], node.expressions[1] if len(node.expressions) > 1 else exp.Literal.number(0))
    if isinstance(node, (exp.Sum, exp.Avg)):
        name = "pg_exact_sum" if isinstance(node, exp.Sum) else "pg_exact_avg"
        if isinstance(node.this, exp.Distinct):
            return call(name, exp.Distinct(expressions=[collated(x) for x in node.this.expressions]))
        return call(name, node.this)
    if isinstance(node, (exp.Greatest, exp.Least)):
        sign = exp.Literal.number(1 if isinstance(node, exp.Greatest) else -1)
        return call("pg_exact_most", sign, exact(node.this), *[exact(x) for x in node.expressions])
    if isinstance(node, exp.Nullif):
        node.set("this", collated(exact(node.this)))
        node.set("expression", exact(node.expression))
        return node
    if isinstance(node, exp.Coalesce):
        node.set("this", exact(node.this))
        node.set("expressions", [exact(x) for x in node.expressions])
        return node
    if isinstance(node, exp.Case):
        for i in node.args.get("ifs") or []:
            i.set("true", exact(i.args["true"]))
        if node.args.get("default") is not None:
            node.set("default", exact(node.args["default"]))
        return node
    return None


def _cast(node, wide: Wide, call, exact, has_kid: bool):
    from .engine import datatype
    col = datatype(node.to)
    if col.kind == NUM:
        digits = [int(x.name) for x in node.to.expressions if x.name.isdigit()]
        inner = node.this
        if isinstance(inner, exp.Literal) and inner.is_string and _decimal_text(inner.name):
            inner = call("pg_exact", exp.Literal.string("=" + format(Decimal(inner.name.strip()), "f")), exp.Null())
        elif wide.typer.of(inner)[0] not in (INT, NUM):
            inner = call("pg_exact", call("pg_to_numeric", inner), exp.Null())
        else:
            inner = exact(inner)
        if not digits:
            return inner
        made = call("pg_exact_fit", inner, exp.Literal.number(digits[0]), exp.Literal.number(digits[1] if len(digits) > 1 else 0))
        return made if col.wide else call("pg_exact_narrow", made)
    if not has_kid:
        return None
    if col.kind == INT:
        return call("pg_exact_int", node.this, exp.Literal.number({"BIGINT": 63, "SMALLINT": 15}.get(col.declared, 31)))
    if col.kind == FLOAT:
        return call("pg_exact_float", node.this)
    if col.kind == TEXT:
        shown = call("pg_exact_text", node.this)
        shown.meta["pgtype"] = (TEXT, None)
        return shown if col.length is None else exp.Substring(this=shown, start=exp.Literal.number(1),
                                                              length=exp.Literal.number(col.length))
    return None


def same_form(node, call, typer):
    """The branches of a set operation: when one gives an exact column, the numbers of the others become exact too."""
    leaves = [s for s in node.find_all(exp.Select) if _leaf_of(s, node)]
    size = len(leaves[0].selects) if leaves else 0
    if any(len(s.selects) != size for s in leaves):
        return
    for i in range(size):
        if not any(s.selects[i].meta.get("pgwide") for s in leaves):
            continue
        for s in leaves:
            item = s.selects[i]
            value = item.this if isinstance(item, exp.Alias) else item
            if item.meta.get("pgwide") or typer.of(value)[0] not in (INT, NUM):
                continue
            scale = typer.of(value)[1]
            made = collated(call("pg_exact", value.copy(), exp.Literal.number(scale) if isinstance(scale, int) else exp.Null()))
            made.meta["pgwide"] = True
            if isinstance(item, exp.Alias):
                item.set("this", made)
                item.meta["pgwide"] = True
            else:
                item.replace(made)


def _leaf_of(select, operation) -> bool:
    at = select.parent
    while at is not operation:
        if not isinstance(at, (exp.SetOperation, exp.Subquery)):
            return False
        at = at.parent
    return True
