"""bytea: its input formats, its functions, and the rewriting of the expressions that use it. Values are SQLite BLOBs."""
from __future__ import annotations

import base64
import binascii
import codecs
import hashlib
import re

from sqlglot import exp

from . import errors

BYTES = "bytea"
HASHES = ("sha224", "sha256", "sha384", "sha512")
FUNCTIONS = {"get_byte": "int", "convert_from": "text", "convert_to": BYTES}


def _hex(digits: str) -> bytes:
    digits = re.sub(r"[ \n\t\r]", "", digits)
    bad = re.search(r"[^0-9a-fA-F]", digits)
    if bad:
        raise errors.Error(f'invalid hexadecimal digit: "{bad.group()}"', "22023")
    if len(digits) % 2:
        raise errors.Error("invalid hexadecimal data: odd number of digits", "22023")
    return bytes.fromhex(digits)


def parse(text):
    """The text of a bytea: hex (\\x6869) or escape (abc, \\\\ for a backslash, \\ooo for an octal byte)."""
    if text is None or isinstance(text, bytes):
        return text
    if text.startswith("\\x"):
        return _hex(text[2:])
    out, i = bytearray(), 0
    while i < len(text):
        if text[i] != "\\":
            out += text[i].encode()
            i += 1
        elif text[i:i + 2] == "\\\\":
            out += b"\\"
            i += 2
        elif re.fullmatch(r"\\[0-3][0-7]{2}", text[i:i + 4]):
            out.append(int(text[i + 1:i + 4], 8))
            i += 4
        else:
            raise errors.Error("invalid input syntax for type bytea", "22P02")
    return bytes(out)


def show(value):
    return None if value is None else "\\x" + value.hex()


def _format(name: str) -> str:
    if str(name).lower() not in ("hex", "base64", "escape"):
        raise errors.Error(f'unrecognized encoding: "{name}"', "22023")
    return str(name).lower()


def encode(value, name):
    if value is None or name is None:
        return None
    form = _format(name)
    if form == "hex":
        return value.hex()
    if form == "base64":                                    # a line break after every 76 characters
        text = base64.b64encode(value).decode()
        return "\n".join(text[i:i + 76] for i in range(0, len(text), 76))
    return "".join("\\\\" if b == 92 else f"\\{b:03o}" if b == 0 or b > 127 else chr(b) for b in value)


def decode(text, name):
    if text is None or name is None:
        return None
    form = _format(name)
    if form == "hex":
        return _hex(text)
    if form == "escape":
        return parse(text) if not text.startswith("\\x") else parse("\\" + text)
    try:
        return base64.b64decode(re.sub(r"\s", "", text), validate=True)
    except binascii.Error:
        raise errors.Error("invalid base64 end sequence", "22023") from None


def substring(value, start, length):
    if value is None or start is None:
        return None
    if length is not None and length < 0:
        raise errors.Error("negative substring length not allowed", "22011")
    end = len(value) if length is None else start - 1 + length
    return value[max(start - 1, 0):max(end, 0)]


def get_byte(value, n):
    if value is None or n is None:
        return None
    if not 0 <= n < len(value):
        raise errors.Error(f"index {n} out of valid range, 0..{len(value) - 1}", "2202E")
    return value[n]


def _charset(name: str) -> str:
    try:
        return codecs.lookup({"SQL_ASCII": "ascii"}.get(str(name).upper(), str(name))).name
    except LookupError:
        raise errors.Error(f'invalid source encoding name "{name}"', "22023") from None


def convert_from(value, name):
    if value is None or name is None:
        return None
    try:
        return value.decode(_charset(name))
    except UnicodeDecodeError as e:
        raise errors.Error(f'invalid byte sequence for encoding "{str(name).upper()}": 0x{value[e.start]:02x}', "22021") from None


def convert_to(text, name):
    return None if text is None or name is None else str(text).encode(_charset(name))


def digest(value, bits):
    if value is None:
        return None
    return hashlib.new("md5" if bits == 5 else f"sha{bits}", value, usedforsecurity=False).digest()


def install(fn):
    """`fn(name, number of arguments, function)` registers a SQL function that may raise PostgreSQL errors."""
    fn("pg_bytea", 1, parse)
    fn("pg_bytea_text", 1, show)
    fn("pg_bytea_encode", 2, encode)
    fn("pg_bytea_decode", 2, decode)
    fn("pg_bytea_sub", 3, substring)
    fn("pg_bytea_get", 2, get_byte)
    fn("pg_bytea_from", 2, convert_from)
    fn("pg_bytea_to", 2, convert_to)
    fn("pg_bytea_digest", 2, digest)
    fn("pg_bytea_md5", 1, lambda v: None if v is None else digest(v, 5).hex())
    fn("pg_bytea_cat", 2, lambda a, b: None if a is None or b is None else a + b)


def kind_of(e, of):
    """The (kind, scale) of an expression that makes or reads a bytea, or None. `of` is the typer."""
    if isinstance(e, (exp.Decode, exp.SHA2Digest)):
        return BYTES, None
    if isinstance(e, exp.Anonymous) and e.name.lower() in HASHES:
        return BYTES, None
    if isinstance(e, exp.Encode):
        return "text", None
    if isinstance(e, exp.Anonymous) and e.name.lower() in ("get_byte", "convert_from", "convert_to"):
        return FUNCTIONS[e.name.lower()], None
    if isinstance(e, exp.Substring) and of(e.this)[0] == BYTES:
        return BYTES, None
    if isinstance(e, exp.DPipe) and BYTES in (of(e.this)[0], of(e.expression)[0]):
        return BYTES, None
    return None


def rewrite(node, of, call, typename: dict):
    """The SQLite form of a node that works on a bytea, or None."""
    def made(name, kind, *args):
        out = call(name, *args)
        out.meta["pgtype"] = (kind, None)
        return out

    def binary(x):
        """An operand as bytes: an untyped string literal is read as a bytea."""
        return made("pg_bytea", BYTES, x) if isinstance(x, exp.Literal) and x.is_string else x

    if isinstance(node, (exp.Cast, exp.TryCast)):
        label = node.to.this.name if isinstance(node.to.this, exp.DataType.Type) else ""
        source = of(node.this)[0]
        if label == "VARBINARY":
            if source not in (BYTES, "text", None):
                raise errors.Error(f"cannot cast type {typename.get(source, source)} to bytea", "42846")
            return made("pg_bytea", BYTES, node.this)
        if source == BYTES:
            if label not in ("TEXT", "VARCHAR", "CHAR", "BPCHAR"):
                raise errors.Error(f"cannot cast type bytea to {node.to.sql(dialect='postgres').lower()}", "42846")
            return made("pg_bytea_text", "text", node.this)
        return None
    if isinstance(node, exp.Encode) and node.args.get("charset") is not None:
        return made("pg_bytea_encode", "text", binary(node.this), node.args["charset"])
    if isinstance(node, exp.Decode) and node.args.get("charset") is not None:
        return made("pg_bytea_decode", BYTES, node.this, node.args["charset"])
    if isinstance(node, exp.SHA2Digest):
        return made("pg_bytea_digest", BYTES, binary(node.this), node.args["length"])
    if isinstance(node, exp.Anonymous) and node.name.lower() in HASHES and len(node.expressions) == 1:
        return made("pg_bytea_digest", BYTES, binary(node.expressions[0]), exp.Literal.number(int(node.name[3:])))
    if isinstance(node, exp.Anonymous) and node.name.lower() in ("get_byte", "convert_from", "convert_to") and \
            len(node.expressions) == 2:
        name = node.name.lower()
        first = node.expressions[0] if name == "convert_to" else binary(node.expressions[0])
        return made({"get_byte": "pg_bytea_get", "convert_from": "pg_bytea_from", "convert_to": "pg_bytea_to"}[name],
                    FUNCTIONS[name], first, node.expressions[1])
    if isinstance(node, exp.Anonymous) and node.name.lower() == "octet_length" and len(node.expressions) == 1 and \
            of(node.expressions[0])[0] == BYTES:
        return made("length", "int", node.expressions[0])
    if isinstance(node, exp.BitLength) and of(node.this)[0] == BYTES:
        return exp.Mul(this=made("length", "int", node.this), expression=exp.Literal.number(8))
    if isinstance(node, exp.MD5) and of(node.this)[0] == BYTES:
        return made("pg_bytea_md5", "text", node.this)
    if isinstance(node, exp.Substring) and of(node.this)[0] == BYTES:
        return made("pg_bytea_sub", BYTES, node.this, node.args.get("start") or exp.Literal.number(1),
                    node.args.get("length") or exp.Null())
    if isinstance(node, exp.DPipe) and BYTES in (of(node.this)[0], of(node.expression)[0]):
        return made("pg_bytea_cat", BYTES, binary(node.this), binary(node.expression))
    if isinstance(node, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.NullSafeEQ, exp.NullSafeNEQ)) and \
            BYTES in (of(node.this)[0], of(node.expression)[0]):
        node.set("this", binary(node.this))
        node.set("expression", binary(node.expression))
        return None
    if isinstance(node, exp.In) and of(node.this)[0] == BYTES and node.expressions:
        node.set("expressions", [binary(x) for x in node.expressions])
        return None
    if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Div)) and BYTES in (of(node.this)[0], of(node.expression)[0]):
        symbol = {exp.Add: "+", exp.Sub: "-", exp.Mul: "*", exp.Div: "/"}[type(node)]
        kinds = [typename.get(of(x)[0], "unknown") for x in (node.this, node.expression)]
        raise errors.UndefinedFunction(f"operator does not exist: {kinds[0]} {symbol} {kinds[1]}")
    if isinstance(node, (exp.Min, exp.Max)) and of(node.this)[0] == BYTES:
        raise errors.UndefinedFunction(f"function {'min' if isinstance(node, exp.Min) else 'max'}(bytea) does not exist")
    return None
