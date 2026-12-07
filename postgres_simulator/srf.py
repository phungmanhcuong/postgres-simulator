"""The JSON set-returning functions in FROM (also after a comma or in LEFT JOIN LATERAL): jsonb_array_elements[_text],
jsonb_each[_text], jsonb_object_keys and their json_ forms, and jsonb_object_keys alone in a select list. Each becomes
SQLite's json_each over the checked argument; references to its columns become the values PostgreSQL gives
(recorded on 15, 16 and 17: features_0_5.json, jsonb_set_returning)."""
from __future__ import annotations

import json

from sqlglot import exp

from . import errors

# name -> (what the argument must be, columns, kind of value, sort object keys as jsonb does)
SRF = {
    "jsonb_array_elements": ("array", "value", "jsonb", True),
    "jsonb_array_elements_text": ("array", "value", "text", True),
    "jsonb_each": ("object", "each", "jsonb", True),
    "jsonb_each_text": ("object", "each", "text", True),
    "jsonb_object_keys": ("object", "keys", "text", True),
    "json_array_elements": ("array", "value", "json", False),
    "json_array_elements_text": ("array", "value", "text", False),
    "json_each": ("object", "each", "json", False),
    "json_each_text": ("object", "each", "text", False),
    "json_object_keys": ("object", "keys", "text", False),
}


def _call(name, *args):
    return exp.Anonymous(this=name, expressions=list(args))


def _value(alias: str, kind: str, name: str):
    out = _call("pg_srf_text" if kind == "text" else "pg_srf_value", exp.column("type", alias), exp.column("value", alias))
    out.meta["pgtype"] = (kind, None)
    out.meta["pgname"] = name
    return out


def _key(alias: str, name: str):
    out = exp.column("key", alias)
    out.meta["pgtype"] = ("text", None)
    out.meta["pgname"] = name
    return out


def _source(fname: str, args: list, alias: str):
    checked = _call("pg_srf_arg", args[0] if args else exp.Null(), exp.Literal.string(fname))
    return exp.Table(this=_call("json_each", checked), alias=exp.TableAlias(this=exp.to_identifier(alias)))


def _put(column, new):
    """Replace a column; a bare column in a select list keeps its name as the alias (a subquery reads it by name)."""
    name = new.meta.get("pgname")
    if isinstance(column.parent, exp.Select) and column.arg_key == "expressions" and name:
        new = exp.alias_(new, name)
    column.replace(new)


def rewrite(tree):
    """The statement with its JSON set-returning functions as json_each; unchanged when it has none."""
    count = 0
    for select in list(tree.find_all(exp.Select)):
        found = {}                                      # internal alias -> (name, given alias or None)
        holders = []
        if select.args.get("from_") is not None:
            holders.append(select.args["from_"])
        holders += list(select.args.get("joins") or [])
        for holder in holders:
            node = holder.this
            call = node.this if isinstance(node, (exp.Table, exp.Lateral)) else None
            if not isinstance(call, exp.Anonymous) or call.name.lower() not in SRF:
                continue
            given = node.alias or None
            alias = node.args.get("alias")
            named = [c.name for c in (alias.columns if alias is not None else [])]   # AS e(val), AS kv(k, v)
            count += 1
            internal = given or f"_srf{count}"
            holder.set("this", _source(call.name.lower(), list(call.expressions), internal))
            found[internal] = (call.name.lower(), given, named)
        if not found and not select.args.get("from_") and len(select.expressions) == 1:
            only = select.expressions[0]
            inner = only.this if isinstance(only, exp.Alias) else only
            if isinstance(inner, exp.Anonymous) and SRF.get(inner.name.lower(), ("", ""))[1] == "keys":
                count += 1
                internal = f"_srf{count}"
                select.set("from_", exp.From(this=_source(inner.name.lower(), list(inner.expressions), internal)))
                name = only.alias if isinstance(only, exp.Alias) else inner.name.lower()
                select.set("expressions", [_key(internal, name)])
                continue
        if not found:
            continue
        def columns(fname, given, named):
            """The names of the function's result columns in this query."""
            shape = SRF[fname][1]
            if shape == "each":
                return (named + ["key", "value"][len(named):])[:2]
            default = given or (fname if shape == "keys" else "value")
            return [named[0] if named else default]

        if len(select.expressions) == 1 and isinstance(select.expressions[0], exp.Star) and len(holders) == 1:
            internal, (fname, given, named) = next(iter(found.items()))
            shape, kind = SRF[fname][1], SRF[fname][2]
            cols = columns(fname, given, named)
            if shape == "each":
                select.set("expressions", [_key(internal, cols[0]), _value(internal, kind, cols[1])])
            elif shape == "keys":
                select.set("expressions", [_key(internal, cols[0])])
            else:
                select.set("expressions", [_value(internal, kind, cols[0])])
        for column in list(select.find_all(exp.Column)):
            if column.find_ancestor(exp.Select) is not select:
                continue
            for internal, (fname, given, named) in found.items():
                shape, kind = SRF[fname][1], SRF[fname][2]
                table, name = column.table, column.name
                if table not in ("", internal):
                    continue
                cols = columns(fname, given, named)
                if shape == "value" and name == cols[0]:
                    _put(column, _value(internal, kind, name))
                    break
                if shape == "each" and name in cols:
                    _put(column, _key(internal, name) if name == cols[0] else _value(internal, kind, name))
                    break
                if shape == "keys" and name == cols[0]:
                    _put(column, _key(internal, name))
                    break
    return tree


# ------------------------------------------------------------------------------------------- engine functions
def _jsonb_order(value):
    """Object keys in jsonb's order: shorter keys first, then by bytes."""
    if isinstance(value, dict):
        return {k: _jsonb_order(value[k]) for k in sorted(value, key=lambda k: (len(k.encode()), k.encode()))}
    if isinstance(value, list):
        return [_jsonb_order(v) for v in value]
    return value


def arg(doc, fname):
    if doc is None:
        return None
    want, shape, _, ordered = SRF[fname]
    pairs = []
    value = json.loads(doc, object_pairs_hook=lambda kv: pairs.append(kv) or dict(kv))
    if want == "array" and not isinstance(value, list):
        raise errors.Error("cannot extract elements from " + ("an object" if isinstance(value, dict) else "a scalar"),
                           "22023")
    if want == "object" and not isinstance(value, dict):
        what = "an array" if isinstance(value, list) else "a scalar"
        raise errors.Error(f"cannot call {fname} on {what}" if shape == "keys" else
                           f"cannot call {fname} on a non-object", "22023")
    return json.dumps(_jsonb_order(value)) if ordered else doc     # json keeps its text: duplicate keys stay


def value(kind, v):
    if kind is None:
        return None
    if kind in ("object", "array"):
        return v
    if kind in ("null", "true", "false"):
        return kind
    return json.dumps(v)


def text(kind, v):
    if kind is None or kind == "null":
        return None
    if kind in ("true", "false"):
        return kind
    return v if isinstance(v, str) else json.dumps(v) if kind in ("object", "array") else str(v)
