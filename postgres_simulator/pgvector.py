"""pgvector 0.8: the vector, halfvec and sparsevec types, bit distances, their operators, functions, casts, aggregates,
index checks and settings, recorded on pgvector 0.8.7 over PostgreSQL 15, 16 and 17 (pgvector/pgvector images).

Values are kept as pgvector's own text ('[1,2,3]', '{1:1.5,3:2}/5', '101'); every operation reads them back as
float32 numbers and computes the way pgvector's C code does on the recorded build: a sum over a vector runs in four
float32 lanes with fused multiply-add, the lanes are added as (0+1)+(2+3), the elements left over are added one by
one; norms and averages are summed in double precision.
"""
from __future__ import annotations

import json
import math
import re
import struct

from . import errors

VECTOR, HALFVEC, SPARSEVEC, BIT = "vector", "halfvec", "sparsevec", "bit"
KINDS = (VECTOR, HALFVEC, SPARSEVEC)
MAX_DIM = {VECTOR: 16000, HALFVEC: 16000, SPARSEVEC: 1000000000}
DISTANCE_OPS = {"<->": "l2", "<#>": "ip", "<=>": "cos", "<+>": "l1", "<~>": "hamming", "<%>": "jaccard"}
OPERATOR_TOKENS = ("<#>", "<+>", "<~>", "<%>")         # sqlglot cannot read these: written as OPERATOR(...) first
FUNCTIONS = {
    # name: (the types it is defined for, its result: a type, "same" or "float")
    "l2_distance": (KINDS, "float"), "inner_product": (KINDS, "float"), "cosine_distance": (KINDS, "float"),
    "l1_distance": (KINDS, "float"), "vector_dims": ((VECTOR, HALFVEC), "int"), "vector_norm": ((VECTOR,), "float"),
    "l2_norm": ((HALFVEC, SPARSEVEC), "float"), "l2_normalize": (KINDS, "same"), "subvector": ((VECTOR, HALFVEC), "same"),
    "binary_quantize": ((VECTOR, HALFVEC), BIT), "hamming_distance": ((BIT,), "float"),
    "jaccard_distance": ((BIT,), "float"),
}
GUCS = {      # name: (kind, low, high, default)
    "hnsw.ef_search": ("int", 1, 1000, "40"),
    "hnsw.iterative_scan": ("enum", ("off", "relaxed_order", "strict_order"), None, "off"),
    "hnsw.max_scan_tuples": ("int", 1, 2147483647, "20000"),
    "hnsw.scan_mem_multiplier": ("real", 1, 1000, "1"),
    "ivfflat.probes": ("int", 1, 32768, "1"),
    "ivfflat.iterative_scan": ("enum", ("off", "relaxed_order"), None, "off"),
    "ivfflat.max_probes": ("int", 1, 32768, "32768"),
}
OPCLASSES = {   # access method -> operator class -> the type it indexes
    "hnsw": {"vector_l2_ops": VECTOR, "vector_ip_ops": VECTOR, "vector_cosine_ops": VECTOR, "vector_l1_ops": VECTOR,
             "halfvec_l2_ops": HALFVEC, "halfvec_ip_ops": HALFVEC, "halfvec_cosine_ops": HALFVEC,
             "halfvec_l1_ops": HALFVEC, "sparsevec_l2_ops": SPARSEVEC, "sparsevec_ip_ops": SPARSEVEC,
             "sparsevec_cosine_ops": SPARSEVEC, "sparsevec_l1_ops": SPARSEVEC, "bit_hamming_ops": BIT,
             "bit_jaccard_ops": BIT},
    "ivfflat": {"vector_l2_ops": VECTOR, "vector_ip_ops": VECTOR, "vector_cosine_ops": VECTOR,
                "halfvec_l2_ops": HALFVEC, "halfvec_ip_ops": HALFVEC, "halfvec_cosine_ops": HALFVEC,
                "bit_hamming_ops": BIT},
}
DEFAULT_OPCLASS = {("ivfflat", VECTOR): "vector_l2_ops"}       # measured: the only default (pg_opclass)
INDEX_MAX_DIM = {VECTOR: 2000, HALFVEC: 4000, BIT: 64000}
FLT_MAX = 3.4028234663852886e38


def error(message: str, code: str = "22000") -> errors.Error:
    return errors.Error(message, code)


# -- float32 and float16

def f32(x: float) -> float:
    try:
        return struct.unpack("f", struct.pack("f", x))[0]
    except OverflowError:
        return math.copysign(math.inf, x)


def f16(x: float) -> float:
    try:
        return struct.unpack("e", struct.pack("e", x))[0]
    except OverflowError:
        return math.copysign(math.inf, x)


def fmt(x: float) -> str:
    """A float4 as PostgreSQL writes it: the shortest digits that read back to the same float4; exponent form below
    1e-4 and from 1e6 on (two exponent digits at least)."""
    if x == 0:
        return "-0" if math.copysign(1, x) < 0 else "0"
    for p in range(1, 10):
        s = f"{x:.{p - 1}e}"
        if f32(float(s)) == x:
            break
    mant, e = s.split("e")
    exp10 = int(e)
    digits = mant.replace("-", "").replace(".", "")
    sign = "-" if x < 0 else ""
    if -4 <= exp10 < 6:
        if exp10 >= 0:
            whole = digits[:exp10 + 1].ljust(exp10 + 1, "0")
            frac = digits[exp10 + 1:]
            return sign + whole + ("." + frac if frac else "")
        return sign + "0." + "0" * (-exp10 - 1) + digits
    body = digits[0] + ("." + digits[1:] if len(digits) > 1 else "")
    return f"{sign}{body}e{'-' if exp10 < 0 else '+'}{abs(exp10):02d}"


_NUMBER = re.compile(r"[ \t\n\r\v\f]*([+-]?(?:0[xX](?:[0-9a-fA-F]+\.?[0-9a-fA-F]*|\.[0-9a-fA-F]+)(?:[pP][+-]?\d+)?"
                     r"|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?|[iI][nN][fF](?:[iI][nN][iI][tT][yY])?|[nN][aA][nN]))")
_SPACE = " \t\n\r\v\f"


def _strtof(text: str, pos: int):
    """(float32 value, end, consumed text) as C's strtof reads at pos, or None when nothing is read."""
    m = _NUMBER.match(text, pos)
    if not m:
        return None
    raw = m.group(1)
    low = raw.lower().lstrip("+-")
    if low.startswith("0x"):
        value = float.fromhex(raw)
    elif low.startswith("inf"):
        value = math.copysign(math.inf, -1.0 if raw.startswith("-") else 1.0)
    elif low == "nan":
        value = math.nan
    else:
        value = float(raw)
    out = f32(value) if math.isfinite(value) else value
    overflow = math.isinf(out) and math.isfinite(value)
    return out, m.end(), raw, overflow


def _check_element(x: float, kind: str):
    if math.isnan(x):
        raise error(f"NaN not allowed in {kind}")
    if math.isinf(x):
        raise error(f"infinite value not allowed in {kind}")


def parse(text, kind: str, dims=None) -> list:
    """A vector or halfvec from its text, as pgvector's input function reads it."""
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        text = str(text)
    if not isinstance(text, str):
        raise error(f"invalid input syntax for type {kind}", "22P02")
    bad = error(f'invalid input syntax for type {kind}: "{text}"', "22P02")
    pos, n = 0, len(text)
    while pos < n and text[pos] in _SPACE:
        pos += 1
    if pos >= n or text[pos] != "[":
        raise bad
    pos += 1
    while pos < n and text[pos] in _SPACE:
        pos += 1
    if pos < n and text[pos] == "]":
        raise error(f"{kind} must have at least 1 dimension")
    out = []
    while True:
        if len(out) == MAX_DIM[kind]:
            raise error(f"{kind} cannot have more than {MAX_DIM[kind]} dimensions", "54000")
        read = _strtof(text, pos)
        if read is None:
            raise bad
        value, pos, raw, overflow = read
        if overflow:
            raise error(f'"{raw}" is out of range for type {kind}', "22003")
        _check_element(value, kind)
        if kind == HALFVEC:
            half = f16(value)
            if math.isinf(half):
                raise error(f'"{raw}" is out of range for type {kind}', "22003")
            value = half
        out.append(value)
        while pos < n and text[pos] in _SPACE:
            pos += 1
        if pos < n and text[pos] == ",":
            pos += 1
        elif pos < n and text[pos] == "]":
            pos += 1
            break
        else:
            raise bad
    while pos < n and text[pos] in _SPACE:
        pos += 1
    if pos != n:
        raise bad
    check_dims(out, dims)
    return out


def check_dims(values, dims, length=None):
    have = length if length is not None else len(values)
    if dims is not None and dims >= 0 and have != dims:
        raise error(f"expected {dims} dimensions, not {have}")


def show(values: list) -> str:
    return "[" + ",".join(fmt(f32(x)) for x in values) + "]"


# -- sparsevec: (dimensions, {index (0-based): value})

_INT = re.compile(r"[ \t\n\r\v\f]*([+-]?\d+)")


def parse_sparse(text, dims=None) -> tuple:
    if not isinstance(text, str):
        raise error("invalid input syntax for type sparsevec", "22P02")
    bad = error(f'invalid input syntax for type sparsevec: "{text}"', "22P02")
    pos, n = 0, len(text)
    while pos < n and text[pos] in _SPACE:
        pos += 1
    if pos >= n or text[pos] != "{":
        raise bad
    pos += 1
    while pos < n and text[pos] in _SPACE:
        pos += 1
    pairs = []
    if pos < n and text[pos] == "}":
        pos += 1
    else:
        while True:
            m = _INT.match(text, pos)
            if not m:
                raise bad
            index, pos = int(m.group(1)), m.end()
            while pos < n and text[pos] in _SPACE:
                pos += 1
            if pos >= n or text[pos] != ":":
                raise bad
            read = _strtof(text, pos + 1)
            if read is None:
                raise bad
            value, pos, raw, overflow = read
            if overflow:
                raise error(f'"{raw}" is out of range for type sparsevec', "22003")
            _check_element(value, "sparsevec")
            pairs.append((index, value))
            while pos < n and text[pos] in _SPACE:
                pos += 1
            if pos < n and text[pos] == ",":
                pos += 1
            elif pos < n and text[pos] == "}":
                pos += 1
                break
            else:
                raise bad
    while pos < n and text[pos] in _SPACE:
        pos += 1
    if pos >= n or text[pos] != "/":
        raise bad
    m = _INT.match(text, pos + 1)
    if not m:
        raise bad
    dim, pos = int(m.group(1)), m.end()
    while pos < n and text[pos] in _SPACE:
        pos += 1
    if pos != n:
        raise bad
    if dim < 1:
        raise error("sparsevec must have at least 1 dimension")
    if dim > MAX_DIM[SPARSEVEC]:
        raise error(f"sparsevec cannot have more than {MAX_DIM[SPARSEVEC]} dimensions", "54000")
    seen = {}
    for index, value in sorted(pairs, key=lambda p: p[0]):
        if index in seen:
            raise error("sparsevec indices must not contain duplicates")
        if index < 1 or index > dim:
            raise error("sparsevec index out of bounds")
        seen[index] = value
    check_dims(None, dims, dim)
    return dim, {i - 1: v for i, v in seen.items() if v != 0}


def show_sparse(dim: int, values: dict) -> str:
    if len(values) > 16000:
        raise error("sparsevec cannot have more than 16000 non-zero elements", "54000")
    return "{" + ",".join(f"{i + 1}:{fmt(f32(v))}" for i, v in sorted(values.items())) + f"}}/{dim}"


# -- bit strings

def parse_bit(text, length=None, varying=False) -> str:
    if not isinstance(text, str) or any(c not in "01" for c in text):
        bad = next((c for c in str(text) if c not in "01"), "")
        raise error(f'"{bad}" is not a valid binary digit', "22P02")
    if length is not None and not varying and len(text) != length:
        raise error(f"bit string length {len(text)} does not match type bit({length})", "22026")
    if length is not None and varying and len(text) > length:
        raise error(f"bit string too long for type bit varying({length})", "22026")
    return text


# -- reading a value of any of the types

def read(value, kind: str, dims=None):
    """The numbers of a value: a list for vector and halfvec, (dim, {index: value}) for sparsevec, text for bit."""
    if value is None:
        return None
    if kind == SPARSEVEC:
        return parse_sparse(value, dims)
    if kind == BIT:
        return parse_bit(value)
    return parse(value, kind, dims)


def write(values, kind: str) -> str:
    if kind == SPARSEVEC:
        return show_sparse(*values)
    if kind == BIT:
        return values
    if kind == HALFVEC:
        return show([f16(x) for x in values])
    return show(values)


def dense(values, kind: str) -> list:
    if kind == SPARSEVEC:
        dim, nz = values
        return [nz.get(i, 0.0) for i in range(dim)]
    return list(values)


# -- sums as the recorded build computes them

def lane_sum(terms_exact) -> float:
    """Four float32 lanes, each term added with one rounding (fused multiply-add), lanes added (0+1)+(2+3), then the
    terms left over one by one."""
    terms = list(terms_exact)
    n4 = len(terms) // 4 * 4
    acc = [0.0, 0.0, 0.0, 0.0]
    for i in range(n4):
        acc[i % 4] = f32(acc[i % 4] + terms[i])
    s = f32(f32(acc[0] + acc[1]) + f32(acc[2] + acc[3])) if n4 else 0.0
    for t in terms[n4:]:
        s = f32(s + t)
    return s


def seq_sum(terms) -> float:
    s = 0.0
    for t in terms:
        s = f32(s + t)
    return s


def _same_dims(a, b, what="vector"):
    if len(a) != len(b):
        raise error(f"different {what} dimensions {len(a)} and {len(b)}")


def distance(op: str, a, b, kind: str) -> float:
    """op: l2, ip (inner product, not negated), cos, l1."""
    if kind == SPARSEVEC:
        return _sparse_distance(op, a, b)
    _same_dims(a, b, "halfvec" if kind == HALFVEC else "vector")
    if op == "l2":
        return math.sqrt(lane_sum(f32(x - y) * f32(x - y) for x, y in zip(a, b)))
    if op == "ip":
        return lane_sum(x * y for x, y in zip(a, b))
    if op == "l1":
        return lane_sum(abs(f32(x - y)) for x, y in zip(a, b))
    dot = lane_sum(x * y for x, y in zip(a, b))
    na = lane_sum(x * x for x in a)
    nb = lane_sum(y * y for y in b)
    return _cosine(dot, na, nb)


def _cosine(dot, na, nb) -> float:
    denom = math.sqrt(na * nb)
    if denom == 0:
        return math.nan
    sim = dot / denom
    sim = 1.0 if sim > 1 else -1.0 if sim < -1 else sim
    return 1.0 - sim


def _sparse_distance(op, a, b) -> float:
    (da, xa), (db, xb) = a, b
    if da != db:
        raise error(f"different sparsevec dimensions {da} and {db}")
    keys = sorted(set(xa) | set(xb))
    if op == "ip":
        return seq_sum(xa[k] * xb[k] for k in sorted(set(xa) & set(xb)))
    if op == "l2":
        return math.sqrt(seq_sum(f32(xa.get(k, 0.0) - xb.get(k, 0.0)) ** 2 if k in xa and k in xb
                                 else (xa.get(k, 0.0) or xb.get(k, 0.0)) ** 2 for k in keys))
    if op == "l1":
        return seq_sum(abs(f32(xa.get(k, 0.0) - xb.get(k, 0.0))) for k in keys)
    dot = seq_sum(xa[k] * xb[k] for k in sorted(set(xa) & set(xb)))
    na = lane_sum(v * v for _, v in sorted(xa.items()))      # a plain loop over the values: vectorised
    nb = lane_sum(v * v for _, v in sorted(xb.items()))
    return _cosine(dot, na, nb)


def norm(values, kind: str) -> float:
    xs = values[1].values() if kind == SPARSEVEC else values
    return math.sqrt(sum(float(x) * float(x) for x in xs))


def normalize(values, kind: str):
    n = norm(values, kind)
    if kind == SPARSEVEC:
        dim, nz = values
        return dim, ({i: f32(v / n) for i, v in nz.items() if f32(v / n) != 0} if n > 0 else nz)
    if n <= 0:
        return list(values)
    out = [f32(x / n) for x in values]
    return [f16(x) for x in out] if kind == HALFVEC else out


def subvector(values, start: int, count: int, kind: str):
    dim = len(values)
    if count < 1:
        raise error(f"{kind} must have at least 1 dimension")
    end = dim + 1 if start > dim - count else start + count
    if start < 1:
        start = 1
    elif start > dim:
        raise error(f"{kind} must have at least 1 dimension")
    if end - start < 1:
        raise error(f"{kind} must have at least 1 dimension")
    return values[start - 1:end - 1]


def arith(op: str, a, b, kind: str):
    _same_dims(a, b, "halfvec" if kind == HALFVEC else "vector")
    out = []
    for x, y in zip(a, b):
        r = f32(x + y if op == "+" else x - y if op == "-" else x * y)      # float arithmetic, then the type
        r = f16(r) if kind == HALFVEC else r
        if math.isinf(r):
            raise error("value out of range: overflow", "22003")
        if op == "*" and r == 0 and x != 0 and y != 0:
            raise error("value out of range: underflow", "22003")
        out.append(r)
    return out


def compare(a, b) -> int:
    for x, y in zip(a, b):
        if x != y:
            return -1 if x < y else 1
    return (len(a) > len(b)) - (len(a) < len(b))


def bit_distance(op: str, a: str, b: str) -> float:
    if len(a) != len(b):
        raise error(f"different bit lengths {len(a)} and {len(b)}")
    if op == "hamming":
        return float(sum(x != y for x, y in zip(a, b)))
    ab = sum(x == y == "1" for x, y in zip(a, b))
    if ab == 0:
        return 1.0
    aa, bb = a.count("1"), b.count("1")
    return 1.0 - (ab / (aa + bb - ab))


# -- casts

def from_array(items, kind: str, dims=None, element="float"):
    """real[], double precision[], integer[] or numeric[] to a vector type: numeric beyond float4 is an overflow,
    a double beyond it becomes infinity (refused as an element)."""
    if items is None:
        return None
    if isinstance(items, str):
        text = items.strip()
        items = _pg_array(text) if text.startswith("{") or re.match(r"\[-?\d+:-?\d+\]", text) else json.loads(text)
    if any(isinstance(x, list) for x in items):
        raise error("array must be 1-D")
    if any(x is None for x in items):
        raise error("array must not contain nulls", "22004")
    if not items:
        raise error(f"{kind} must have at least 1 dimension")
    out = []
    for x in items:
        v = f32(float(x))
        if math.isinf(v) and math.isfinite(float(x)) and element == "numeric":
            raise error("value out of range: overflow", "22003")
        _check_element(v, VECTOR if kind == SPARSEVEC else kind)
        if kind == HALFVEC:
            h = f16(v)
            if math.isinf(h):
                raise error(f'"{fmt(v)}" is out of range for type halfvec', "22003")
            v = h
        out.append(v)
    check_dims(out, dims)
    if kind == SPARSEVEC:
        return show_sparse(len(out), {i: v for i, v in enumerate(out) if v != 0})
    if len(out) > MAX_DIM[kind]:
        raise error(f"{kind} cannot have more than {MAX_DIM[kind]} dimensions", "54000")
    return write(out, kind)


def _pg_array(text: str) -> list:
    """A one-dimensional PostgreSQL array literal of numbers: '{1,2.5,NULL}'."""
    body = text.strip()
    if body.startswith("["):                            # explicit bounds: '[5:7]={1,2,3}'
        body = body.split("=", 1)[1].strip()
    if body.startswith("{{"):
        return [[0]]                                    # more than one dimension: refused by the caller
    inner = body[1:-1].strip()
    if not inner:
        return []
    out = []
    for part in inner.split(","):
        part = part.strip().strip('"')
        out.append(None if part.upper() == "NULL" else float(part))
    return out


def to_array(value, kind: str):
    """vector -> real[]: the float4 numbers as a driver reads them back from their text."""
    if value is None:
        return None
    values = dense(read(value, kind), kind)
    return json.dumps([float(fmt(f32(x))) for x in values])


def convert(value, source: str, target: str, dims=None):
    """A cast between the types (and from text: the value's own input)."""
    if value is None:
        return None
    if source == "untyped" and isinstance(value, str) and value.startswith("["):
        try:                                     # an array whose type the engine lost on the way (a derived column)
            return from_array(json.loads(value), target, dims)
        except ValueError:
            pass
    if source in (None, "text", "None", "", "untyped") or source == target:
        values = read(value, target, dims)
        return write(values, target)
    if source.startswith("array:"):
        return from_array(value, target, dims, source[6:])
    values = read(value, source)
    if target == SPARSEVEC:
        dense_values = dense(values, source)
        check_dims(dense_values, dims)
        return show_sparse(len(dense_values), {i: v for i, v in enumerate(dense_values) if v != 0})
    if source == SPARSEVEC:
        if values[0] > MAX_DIM[target]:
            raise error(f"{target} cannot have more than {MAX_DIM[target]} dimensions", "54000")
        dense_values = dense(values, SPARSEVEC)
    else:
        dense_values = list(values)
    if target == HALFVEC:
        halves = []
        for v in dense_values:
            h = f16(v)
            if math.isinf(h):
                raise error(f'"{fmt(v)}" is out of range for type halfvec', "22003")
            halves.append(h)
        dense_values = halves
    check_dims(dense_values, dims)
    return write(dense_values, target)


# -- aggregates

class Avg:
    def __init__(self):
        self.sums, self.n, self.kind = None, 0, VECTOR

    def step(self, value, kind):
        if value is None:
            return
        self.kind = kind
        xs = read(value, kind)
        if self.sums is None:
            self.sums = [0.0] * len(xs)
        elif len(xs) != len(self.sums):
            raise error(f"expected {len(self.sums)} dimensions, not {len(xs)}")
        for i, x in enumerate(xs):
            self.sums[i] += x
        self.n += 1

    def finalize(self):
        if self.sums is None:
            return None
        out = [f32(s / self.n) for s in self.sums]
        return write([f16(x) for x in out] if self.kind == HALFVEC else out, self.kind)


class Sum:
    def __init__(self):
        self.total, self.kind = None, VECTOR

    def step(self, value, kind):
        if value is None:
            return
        self.kind = kind
        xs = read(value, kind)
        self.total = xs if self.total is None else arith("+", self.total, xs, kind)

    def finalize(self):
        return None if self.total is None else write(self.total, self.kind)


# -- settings

def setting_value(name: str, value: str, loaded: bool) -> str:
    """The value a SET stores, checked as pgvector checks it once its library is loaded."""
    spec = GUCS.get(name)
    if spec is None or not loaded:
        return value
    kind, low, high, _ = spec
    if kind == "enum":
        if value.lower() not in low:
            raise errors.Error(f'invalid value for parameter "{name}": "{value}"', "22023")
        return value.lower()
    try:
        number = int(value) if kind == "int" else float(value)
    except ValueError:
        what = "integer" if kind == "int" else "floating point"
        raise errors.Error(f'parameter "{name}" requires a{"n" if kind == "int" else ""} {what} value', "22023") from None
    if number < low or number > high:
        raise errors.Error(f'{value} is outside the valid range for parameter "{name}" ({low} .. {high})', "22023")
    return str(number) if kind == "int" else fmt_real(number)


def fmt_real(x: float) -> str:
    return str(int(x)) if x == int(x) else repr(x)


# -- index checks

def check_index(method: str, columns: list, options: dict, unique: bool):
    """columns: [(type kind, dimensions or None, operator class or None, type name)]."""
    method = method.lower()
    if method not in OPCLASSES:
        return
    if unique:
        raise errors.Error(f'access method "{method}" does not support unique indexes', "0A000")
    if len(columns) > 1:
        raise errors.Error(f'access method "{method}" does not support multicolumn indexes', "0A000")
    kind, dims, opclass, typename = columns[0]
    if opclass is None:
        opclass = DEFAULT_OPCLASS.get((method, kind))
        if opclass is None:
            raise errors.Error(f'data type {typename} has no default operator class for access method "{method}"',
                               "42704")
    elif opclass not in OPCLASSES[method]:
        raise errors.Error(f'operator class "{opclass}" does not exist for access method "{method}"', "42704")
    if OPCLASSES[method][opclass] != kind:
        raise errors.Error(f'operator class "{opclass}" does not accept data type {typename}', "42804")
    allowed = {"hnsw": {"m": (2, 100, 16), "ef_construction": (4, 1000, 64)},
               "ivfflat": {"lists": (1, 32768, 100)}}[method]
    values = {}
    for key, raw in options.items():
        key = key.lower()
        if key not in allowed:
            raise errors.Error(f'unrecognized parameter "{key}"', "22023")
        low, high, _ = allowed[key]
        try:
            number = int(str(raw))
        except ValueError:
            raise errors.Error(f'invalid value for integer option "{key}": {raw}', "22023") from None
        if number < low or number > high:
            raise errors.Error(f'value {raw} out of bounds for option "{key}"', "22023")
        values[key] = number
    if dims is None:
        raise errors.Error("column does not have dimensions", "22023")
    limit = INDEX_MAX_DIM.get(kind)
    if limit is not None and dims is not None and dims > limit:
        raise errors.Error(f"column cannot have more than {limit} dimensions for {method} index", "54000")
    if method == "hnsw" and values.get("ef_construction", 64) < 2 * values.get("m", 16):
        raise errors.Error("ef_construction must be greater than or equal to 2 * m", "22023")


# -- the engine's functions

def install(db, fail):
    """Register pgvector's functions, aggregates and orderings on a SQLite connection."""
    def guard(f):
        def wrapped(*args):
            try:
                return f(*args)
            except errors.Error as e:
                fail(e)
        return wrapped

    def number(x):
        return "NaN" if isinstance(x, float) and math.isnan(x) else x

    def cast(value, source, target, dims):
        return convert(value, source, target, None if dims < 0 else dims)

    def op(symbol, a, b, kind):
        if a is None or b is None:
            return None
        if kind == BIT:
            return bit_distance(DISTANCE_OPS[symbol], parse_bit(a), parse_bit(b))
        x, y = read(a, kind), read(b, kind)
        if symbol in DISTANCE_OPS:
            d = distance(DISTANCE_OPS[symbol], x, y, kind)
            return number(-d if symbol == "<#>" else d)
        if symbol == "||":
            if len(x) + len(y) > MAX_DIM[kind]:
                raise error(f"{kind} cannot have more than {MAX_DIM[kind]} dimensions", "54000")
            return write(list(x) + list(y), kind)
        return write(arith(symbol, x, y, kind), kind)

    def fn(name, kind, *args):
        if any(a is None for a in args):
            return None
        if kind == BIT:
            return bit_distance(name.split("_")[0], parse_bit(args[0]), parse_bit(args[1]))
        x = read(args[0], kind)
        if name in ("l2_distance", "inner_product", "cosine_distance", "l1_distance"):
            which = {"l2_distance": "l2", "inner_product": "ip", "cosine_distance": "cos", "l1_distance": "l1"}[name]
            return number(distance(which, x, read(args[1], kind), kind))
        if name == "vector_dims":
            return len(x)
        if name in ("vector_norm", "l2_norm"):
            return norm(x, kind)
        if name == "l2_normalize":
            return write(normalize(x, kind), kind)
        if name == "subvector":
            return write(subvector(x, int(args[1]), int(args[2]), kind), kind)
        if name == "binary_quantize":
            return "".join("1" if v > 0 else "0" for v in x)
        raise error(f"function {name} is not simulated", "0A000")

    def typmod(value, kind, dims):
        if value is not None and dims >= 0:
            values = read(value, kind)
            check_dims(values, dims, values[0] if kind == SPARSEVEC else None)
        return 1

    def bit(value, length, flags):
        """flags: 1 varying, 2 the value is a bit string already (an explicit cast cuts or pads it)."""
        if value is None:
            return None
        if flags & 2 and length >= 0:
            value = parse_bit(value)
            return value[:length] if flags & 1 else value[:length].ljust(length, "0")
        return parse_bit(value, None if length < 0 else length, bool(flags & 1))

    db.create_function("pgv_cast", 4, guard(cast), deterministic=True)
    db.create_function("pgv_op", 4, guard(op), deterministic=True)
    db.create_function("pgv_fn", -1, guard(fn), deterministic=True)
    db.create_function("pgv_typmod", 3, guard(typmod), deterministic=True)
    db.create_function("pgv_bit", 3, guard(bit), deterministic=True)
    db.create_function("pgv_to_array", 2, guard(to_array), deterministic=True)
    db.create_function("pgv_text", 1, lambda v: v, deterministic=True)

    def array_fill(value, dims, lower=None):
        sizes = json.loads(dims) if isinstance(dims, str) else [dims]
        if any(s is None for s in sizes):
            raise error("dimension array or low bound array cannot be null", "22004")
        out = value
        for size in reversed(sizes):
            out = [out] * max(int(size), 0)
        return json.dumps(out)
    db.create_function("pgv_array_fill", 2, guard(array_fill), deterministic=True)
    db.create_function("pgv_array_fill", 3, guard(array_fill), deterministic=True)

    def aggregate(cls):
        class Wrapped(cls):
            def step(self, value, kind):
                try:
                    super().step(value, kind)
                except errors.Error as e:
                    self.failed = e

            def finalize(self):
                if getattr(self, "failed", None) is not None:
                    try:
                        fail(self.failed)
                    except Exception:  # noqa: BLE001   (the engine reads the remembered error)
                        raise
                return super().finalize()
        return Wrapped

    class OrderedSum:
        """sum(v ORDER BY keys): the rows added in the order asked (float rounding depends on it)."""
        def __init__(self):
            self.rows, self.kind, self.spec, self.failed = [], VECTOR, "", None

        def step(self, value, kind, spec, *keys):
            self.kind, self.spec = kind, spec
            self.rows.append((keys, value))

        def finalize(self):
            import functools

            def cmp(a, b):
                for i, d in enumerate(self.spec.lstrip("!")):
                    x, y = a[0][i], b[0][i]
                    if x == y:
                        continue
                    nulls_first = d in "AD"
                    if x is None or y is None:
                        return (-1 if x is None else 1) * (1 if nulls_first else -1)
                    r = -1 if x < y else 1
                    return -r if d in "dD" else r
                return 0
            total = Sum()
            try:
                for _, value in sorted(self.rows, key=functools.cmp_to_key(cmp)):
                    total.step(value, self.kind)
                return total.finalize()
            except errors.Error as e:
                fail(e)

    db.create_aggregate("pgv_sum_ordered", -1, OrderedSum)

    def windowed(cls, kind=None):
        """An aggregate that also works over a window frame: the frame's values are kept and folded again."""
        class Frame:
            def __init__(self):
                self.values, self.kind = [], kind or VECTOR

            def step(self, value, *rest):
                if rest:
                    self.kind = rest[0]
                self.values.append(value)

            def inverse(self, value, *rest):
                self.values.remove(value)

            def value(self):
                folded = cls()
                try:
                    for v in self.values:
                        folded.step(v, self.kind)
                    return folded.finalize()
                except errors.Error as e:
                    fail(e)

            def finalize(self):
                return self.value()
        return Frame

    if hasattr(db, "create_window_function"):       # Python 3.11+: also usable with OVER (...)
        db.create_window_function("pgv_avg", 2, windowed(Avg))
        db.create_window_function("pgv_sum", 2, windowed(Sum))
    else:
        db.create_aggregate("pgv_avg", 2, windowed(Avg))
        db.create_aggregate("pgv_sum", 2, windowed(Sum))
    for kind in (VECTOR, HALFVEC):                  # one argument, so that DISTINCT can be used
        db.create_aggregate(f"pgv_avg_{kind}", 1, windowed(Avg, kind))
        db.create_aggregate(f"pgv_sum_{kind}", 1, windowed(Sum, kind))

    def bitop(op, a, b):
        if a is None or (op != "~" and b is None):
            return None
        a = parse_bit(a)
        if op == "~":
            return "".join("1" if c == "0" else "0" for c in a)
        b = parse_bit(b)
        if len(a) != len(b):
            word = {"&": "AND", "|": "OR", "#": "XOR"}[op]
            raise error(f"cannot {word} bit strings of different sizes", "22026")
        f = {"&": lambda x, y: x & y, "|": lambda x, y: x | y, "#": lambda x, y: x ^ y}[op]
        return "".join(str(f(int(x), int(y))) for x, y in zip(a, b))
    db.create_function("pgv_bitop", 3, guard(bitop), deterministic=True)

    def ordering(kind):
        def cmp(a, b):
            try:
                x, y = dense(read(a, kind), kind), dense(read(b, kind), kind)
            except errors.Error:
                return (a > b) - (a < b)
            return compare(x, y)
        return cmp
    for kind in KINDS:
        db.create_collation(f"pgv_{kind}", ordering(kind))


USES = re.compile(r"(?i)\b(vector|halfvec|sparsevec)\b|<->|<=>|<#>|<\+>|<~>|<%>|\b(l2_distance|inner_product|"
                  r"cosine_distance|l1_distance|vector_dims|vector_norm|l2_norm|l2_normalize|subvector|"
                  r"binary_quantize|hamming_distance|jaccard_distance)\s*\(")


def operators_as_calls(text: str) -> str:
    """<#>, <+>, <~>, <%> outside quoted text written as OPERATOR(pg_catalog.op), which sqlglot reads."""
    if not any(t in text for t in OPERATOR_TOKENS):
        return text
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c in "'\"":
            j = i + 1
            while j < n:
                if text[j] == c:
                    if j + 1 < n and text[j + 1] == c:
                        j += 2
                        continue
                    break
                j += 1
            out.append(text[i:j + 1])
            i = j + 1
            continue
        token = text[i:i + 3]
        if token in OPERATOR_TOKENS:
            out.append(f" OPERATOR(pg_catalog.{token}) ")
            i += 3
            continue
        out.append(c)
        i += 1
    return "".join(out)


# -- which type an operator or a function works on (PostgreSQL's resolution over pgvector's casts)

IMPLICIT = {(VECTOR, HALFVEC), (VECTOR, SPARSEVEC), (HALFVEC, SPARSEVEC)}      # measured: pg_cast, context 'i'
OPERATOR_TYPES = {"<->": KINDS, "<#>": KINDS, "<=>": KINDS, "<+>": KINDS, "+": (VECTOR, HALFVEC),
                  "-": (VECTOR, HALFVEC), "*": (VECTOR, HALFVEC), "||": (VECTOR, HALFVEC), "<~>": (BIT,),
                  "<%>": (BIT,)}
UNTYPED = ("unknown", "null")


def resolve(kinds: list, allowed) -> tuple:
    if None in kinds and not any(k in KINDS or k == BIT for k in kinds) and VECTOR in allowed:
        return VECTOR, None                         # values the engine could not type: taken as vectors
    kinds = ["unknown" if k is None else k for k in kinds]
    """(type, None) or (None, "ambiguous" | "missing"): the candidate every argument reaches (itself, by an implicit
    cast, or untyped), the one with the most arguments of exactly its type; a tie is ambiguous."""
    fits = [t for t in allowed if all(k in UNTYPED or k == t or (k, t) in IMPLICIT for k in kinds)]
    if not fits:
        return None, "missing"
    exact = {t: sum(k == t for k in kinds) for t in fits}
    best = max(exact.values())
    top = [t for t in fits if exact[t] == best]
    return (top[0], None) if len(top) == 1 else (None, "ambiguous")
