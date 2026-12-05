"""JSON and JSONB values: kept as text in the engine, with PostgreSQL's operators and functions over them."""
from __future__ import annotations

import json
from decimal import Decimal

from . import errors


def loads(text):
    try:
        return json.loads(text, parse_float=Decimal)
    except (ValueError, TypeError):
        raise errors.InvalidTextRepresentation("invalid input syntax for type json") from None


def dumps(o) -> str:
    """The text PostgreSQL shows for a jsonb value: keys ordered by length then bytes, ', ' and ': ' between parts."""
    if o is None:
        return "null"
    if o is True:
        return "true"
    if o is False:
        return "false"
    if isinstance(o, Decimal):
        return format(o, "f")
    if isinstance(o, int):
        return str(o)
    if isinstance(o, float):
        return repr(o)
    if isinstance(o, str):
        return json.dumps(o, ensure_ascii=False)
    if isinstance(o, list):
        return "[" + ", ".join(dumps(x) for x in o) + "]"
    items = sorted(o.items(), key=lambda kv: (len(kv[0].encode()), kv[0].encode()))
    return "{" + ", ".join(f"{json.dumps(k, ensure_ascii=False)}: {dumps(v)}" for k, v in items) + "}"


def _same(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    return a == b and (isinstance(a, (int, Decimal, float)) == isinstance(b, (int, Decimal, float)))


def contains(a, b) -> bool:
    if isinstance(a, dict) and isinstance(b, dict):
        return all(k in a and contains(a[k], v) for k, v in b.items())
    if isinstance(a, list) and isinstance(b, list):
        return all(any(contains(x, y) for x in a) for y in b)
    if isinstance(a, list) and not isinstance(b, dict):
        return any(not isinstance(x, (dict, list)) and _same(x, b) for x in a)
    if isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
        return False
    return _same(a, b)


def install(db, fn):
    def to_jsonb(text):
        return None if text is None else dumps(loads(text))

    def to_json(text):
        if text is None:
            return None
        loads(text)
        return str(text)

    def as_text(value):
        if value is None:
            return None
        return value if isinstance(value, str) else dumps(value)

    def get(doc, key, text):
        if doc is None or key is None:
            return None
        o = loads(doc)
        if isinstance(key, int) and not isinstance(key, bool) and isinstance(o, list):
            if not -len(o) <= key < len(o):
                return None
            found = o[key]
        elif isinstance(key, str) and isinstance(o, dict):
            if key not in o:
                return None
            found = o[key]
        else:
            return None
        return as_text(found) if text else dumps(found)

    def path_of(text) -> list:
        inner = str(text).strip()
        if not (inner.startswith("{") and inner.endswith("}")):
            raise errors.Error(f'malformed array literal: "{text}"', "22P02")
        return [p.strip().strip('"') for p in inner[1:-1].split(",")] if inner[1:-1].strip() else []

    def step(o, part):
        if isinstance(o, dict):
            return (True, o[part]) if part in o else (False, None)
        if isinstance(o, list) and part.lstrip("-").isdigit() and -len(o) <= int(part) < len(o):
            return True, o[int(part)]
        return False, None

    def path(doc, where, text):
        if doc is None or where is None:
            return None
        o = loads(doc)
        for part in path_of(where):
            ok, o = step(o, part)
            if not ok:
                return None
        return as_text(o) if text else dumps(o)

    def set_(doc, where, new, create=1):
        if doc is None or where is None or new is None:
            return None
        root, value, parts = loads(doc), loads(new), path_of(where)
        if not parts:
            return dumps(root)
        o = root
        for part in parts[:-1]:
            ok, o = step(o, part)
            if not ok:
                return dumps(root)
        last = parts[-1]
        if isinstance(o, dict):
            if last in o or create:
                o[last] = value
        elif isinstance(o, list) and last.lstrip("-").isdigit():
            i = int(last)
            if -len(o) <= i < len(o):
                o[i] = value
            elif create:
                o.insert(0, value) if i < 0 else o.append(value)
        return dumps(root)

    def exists(doc, key):
        if doc is None or key is None:
            return None
        o = loads(doc)
        if isinstance(o, dict):
            return int(key in o)
        if isinstance(o, list):
            return int(any(isinstance(x, str) and x == key for x in o))
        return int(isinstance(o, str) and o == key)

    def concat(a, b):
        if a is None or b is None:
            return None
        x, y = loads(a), loads(b)
        if isinstance(x, dict) and isinstance(y, dict):
            return dumps({**x, **y})
        return dumps((x if isinstance(x, list) else [x]) + (y if isinstance(y, list) else [y]))

    def delete(doc, key):
        if doc is None or key is None:
            return None
        o = loads(doc)
        if isinstance(key, int) and isinstance(o, list):
            if -len(o) <= key < len(o):
                del o[key]
        elif isinstance(o, dict):
            o.pop(str(key), None)
        elif isinstance(o, list):
            o = [x for x in o if not (isinstance(x, str) and x == key)]
        else:
            raise errors.Error("cannot delete from scalar", "22023")
        return dumps(o)

    def typeof(doc):
        if doc is None:
            return None
        o = loads(doc)
        return ("null" if o is None else "boolean" if isinstance(o, bool) else "object" if isinstance(o, dict)
                else "array" if isinstance(o, list) else "string" if isinstance(o, str) else "number")

    def array_length(doc):
        if doc is None:
            return None
        o = loads(doc)
        if not isinstance(o, list):
            raise errors.Error("cannot get array length of a " + ("non-array" if isinstance(o, dict) else "scalar"), "22023")
        return len(o)

    def value(v, kind, scale):
        """A value of the engine as JSON text, by its PostgreSQL type."""
        if v is None:
            return "null"
        if kind in ("json", "jsonb"):
            return str(v)
        if kind == "bool":
            return "true" if v else "false"
        if kind == "int":
            return str(int(v))
        if kind == "numeric" or (kind in ("None", "", "float") and isinstance(v, (int, float)) and not isinstance(v, bool)):
            d = Decimal(format(v, ".15g")) if isinstance(v, float) else Decimal(str(v))
            if kind == "numeric" and scale is not None and scale >= 0:
                d = d.quantize(Decimal(1).scaleb(-scale))
            return format(d, "f")
        text = str(v)
        if kind in ("timestamp", "timestamptz"):
            text = text.replace(" ", "T") + ("+00:00" if kind == "timestamptz" else "")
        return json.dumps(text, ensure_ascii=False)

    def build_object(*args):
        if len(args) % 2:
            raise errors.Error("argument list must have even number of elements", "22023")
        out = {}
        for k, v in zip(args[::2], args[1::2]):
            if k is None:
                raise errors.Error("argument 1: key must not be null", "22004")
            out[str(k)] = loads(v)
        return dumps(out)

    class Agg:
        def __init__(self):
            self.rows, self.way = [], 0

        def step(self, item, key=None, way=0):
            self.way = way
            self.rows.append((key, item))

        def ordered(self):
            rows = self.rows
            if self.way:
                rows = sorted(rows, key=lambda r: (r[0] is None, r[0]), reverse=self.way < 0)
            return rows

        def finalize(self):
            return "[" + ", ".join(v for _, v in self.ordered()) + "]" if self.rows else None

    class ObjectAgg(Agg):
        def step(self, name, item, key=None, way=0):
            self.way = way
            self.rows.append((key, (name, item)))

        def finalize(self):
            if not self.rows:
                return None
            return dumps({str(k): loads(v) for _, (k, v) in self.ordered()})

    fn("pg_jsonb", 1, to_jsonb)
    fn("pg_json", 1, to_json)
    fn("pg_json_get", 3, get)
    fn("pg_json_path", 3, path)
    fn("pg_jsonb_set", 3, set_)
    fn("pg_jsonb_set", 4, set_)
    fn("pg_jsonb_exists", 2, exists)
    fn("pg_jsonb_contains", 2, lambda a, b: None if a is None or b is None else int(contains(loads(a), loads(b))))
    fn("pg_jsonb_concat", 2, concat)
    fn("pg_jsonb_delete", 2, delete)
    fn("pg_json_typeof", 1, typeof)
    fn("pg_json_array_length", 1, array_length)
    fn("pg_to_jsonb", 3, value)
    fn("pg_json_build_object", -1, build_object)
    fn("pg_json_build_array", -1, lambda *items: "[" + ", ".join(items) + "]")
    db.create_aggregate("pg_json_agg", 3, Agg)
    db.create_aggregate("pg_json_object_agg", 4, ObjectAgg)
