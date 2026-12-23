"""LATERAL subqueries in FROM, which SQLite does not have, written as joins and expressions it does have.

Four forms are rewritten; any other LATERAL stays in the tree and is refused by the engine:

- no FROM, `LATERAL (SELECT c.id + 1 AS b) z`: z.b becomes the expression;
- aggregates without GROUP BY, always one row: each output becomes a correlated scalar subquery;
- rows of one table: a join on `rowid IN (the subquery's rowids)`, so WHERE, ORDER BY, LIMIT and OFFSET stay correlated;
- `VALUES` that name outer columns: a join on the row numbers, each output a CASE over them.
"""
from __future__ import annotations

from typing import Optional

from sqlglot import exp

from . import errors


def rewrite(tree, schema: dict):
    """`schema`: table -> {column: Column}."""
    for select in list(tree.find_all(exp.Select)):
        _check_siblings(select)
        joins = select.args.get("joins") or []
        for n, join in enumerate(list(joins)):              # left to right: a later LATERAL may name an earlier one
            if isinstance(join.this, exp.Lateral):
                _rewrite_join(select, join, schema, n)
    return tree


def _check_siblings(select):
    """A subquery in FROM without LATERAL cannot see the tables beside it (42P01)."""
    items = _items(select)
    names = {i.alias_or_name for i in items if i.alias_or_name}
    for item in items:
        if not isinstance(item, exp.Subquery):
            continue
        inner = {s.alias_or_name for s in item.this.find_all(exp.Table, exp.Subquery, exp.Lateral, exp.CTE)}
        for column in item.this.find_all(exp.Column):
            if column.table in names - inner - {item.alias_or_name}:
                raise errors.UndefinedTable(f'invalid reference to FROM-clause entry for table "{column.table}"')


def _items(select) -> list:
    start = select.args.get("from_")
    return ([start.this] if start is not None else []) + [j.this for j in select.args.get("joins") or []]


def _rewrite_join(select, join, schema: dict, n: int):
    lateral = join.this
    inner = lateral.this.this if isinstance(lateral.this, exp.Subquery) else lateral.this
    alias = lateral.args.get("alias")
    if alias is None or not alias.name:
        return
    listed = [c.name for c in alias.args.get("columns") or []]
    left = str(join.args.get("side") or "").upper() == "LEFT"
    if str(join.args.get("side") or "").upper() in ("RIGHT", "FULL"):
        return
    on = join.args.get("on")
    on = None if on is None or (isinstance(on, exp.Boolean) and on.this) else on
    if isinstance(inner, exp.Values):
        made = _values(inner, listed, f"pg_lat{n}")
    elif isinstance(inner, exp.Select):
        made = _select(inner, listed, f"pg_lat{n}", schema, left)
    else:
        return
    if made is None:
        return
    outputs, source, condition = made
    if not expand_stars(select, alias.name, outputs, schema):
        return
    if on is not None:
        on = _replace(on.copy(), alias.name, outputs)
        condition = on if condition is None else exp.and_(condition, on)
    if source is None:                                      # no rows of its own: only expressions are left
        if condition is not None and left:                  # LEFT JOIN: NULL where the condition does not hold
            outputs = {k: exp.Case(ifs=[exp.If(this=condition.copy(), true=v)]) for k, v in outputs.items()}
        join.pop()
    else:
        join.set("this", source)
        join.set("on", condition if condition is not None else exp.true())
        join.set("kind", None)
    _replace(select, alias.name, outputs, _other_columns(select, schema))
    if source is None and condition is not None and not left:
        select.where(condition, copy=False)


def aggregates(select) -> bool:
    """Whether the select list has an aggregate of this SELECT (not of a subquery, not a window function)."""
    return any(a.find_ancestor(exp.Select) is select and a.find_ancestor(exp.Window) is None
               for e in select.expressions for a in e.find_all(exp.AggFunc))


def _select(inner, listed: list, name: str, schema: dict, left: bool) -> Optional[tuple]:
    """(outputs by name, the source to join or None, a condition or None) of a lateral SELECT, or None."""
    from .engine import colname
    refused = ("group", "with_", "with", "windows", "qualify")
    if any(inner.args.get(k) for k in refused) or any(e.find(exp.Window, exp.Star, exp.Unnest, exp.ExplodingGenerateSeries)
                                                      for e in inner.expressions if not e.find(exp.Count)):
        return None
    names = [colname(e) for e in inner.expressions]
    names = listed + names[len(listed):]
    values = [(e.this if isinstance(e, exp.Alias) else e) for e in inner.expressions]
    limited = any(inner.args.get(k) is not None for k in ("limit", "offset"))
    where = inner.args.get("where")
    if inner.args.get("from_") is None:
        if limited or inner.args.get("having") or aggregates(inner):
            return None
        return dict(zip(names, (v.copy() for v in values))), None, where.this.copy() if where is not None else None
    if aggregates(inner):
        if limited or (inner.args.get("having") is not None and not left):   # HAVING can remove the row
            return None
        outputs = {}
        for k, v in zip(names, values):
            if v.find(exp.AggFunc) is None and v.find(exp.Subquery) is None:      # the same for every row
                outputs[k] = v.copy()
                continue
            one = inner.copy()
            one.set("order", None)
            one.set("expressions", [v.copy()])
            outputs[k] = exp.Subquery(this=one)
        return outputs, None, None
    table = inner.args["from_"].this
    distinct = inner.args.get("distinct")
    if distinct is not None and (limited or distinct.args.get("on") is not None):
        return None
    if inner.args.get("joins") or inner.args.get("having") or not isinstance(table, exp.Table) or table.name not in schema:
        return None
    mine = table.alias_or_name
    outputs = {}
    for k, v in zip(names, values):
        v = v.copy()
        holder = exp.Paren(this=v)
        for column in list(holder.find_all(exp.Column)):
            if column.table == mine or (not column.table and column.name in schema[table.name]):
                column.set("table", exp.to_identifier(name))
        outputs[k] = holder.this
    rows = inner.copy()
    aliases = {e.alias: e.this for e in rows.expressions if isinstance(e, exp.Alias)}
    for key in (rows.args["order"].expressions if rows.args.get("order") is not None else []):
        if isinstance(key.this, exp.Column) and not key.this.table and key.this.name in aliases:
            key.set("this", aliases[key.this.name].copy())
    if distinct is not None:                                # the first row of each different output
        rows.set("distinct", None)
        rows.set("order", None)
        rows.set("group", exp.Group(expressions=[v.copy() for v in values]))
        rows.set("expressions", [exp.Min(this=exp.column("rowid", table=mine))])
    else:
        rows.set("expressions", [exp.column("rowid", table=mine)])
        if rows.args.get("order") is not None:
            rows = _keys_selected(rows)
    source = exp.Table(this=exp.to_identifier(table.name), alias=exp.TableAlias(this=exp.to_identifier(name)))
    return outputs, source, exp.In(this=exp.column("rowid", table=name), query=exp.Subquery(this=rows))


def _keys_selected(rows):
    """The same rowids with the sort keys in the select list: SQLite 3.40 does not find an outer column in
    the ORDER BY of a subquery of an ON condition."""
    rows.set("expressions", [exp.alias_(rows.expressions[0], "pg_r")])
    for i, key in enumerate(rows.args["order"].expressions):
        rows.append("expressions", exp.alias_(key.this.copy(), f"pg_k{i}"))
        if isinstance(key, exp.Ordered):
            key.set("this", exp.column(f"pg_k{i}"))
        else:
            key.replace(exp.Ordered(this=exp.column(f"pg_k{i}")))
    return exp.select("pg_r").from_(exp.Subquery(this=rows, alias=exp.TableAlias(this=exp.to_identifier("pg_s"))))


def _values(inner, listed: list, name: str) -> Optional[tuple]:
    rows = [list(r.expressions) if isinstance(r, exp.Tuple) else [r] for r in inner.expressions]
    width = len(rows[0])
    names = listed + [f"column{i + 1}" for i in range(len(listed), width)]
    at = exp.column("pg_i", table=name)
    outputs = {names[c]: exp.Case(ifs=[exp.If(this=exp.EQ(this=at.copy(), expression=exp.Literal.number(i)), true=row[c].copy())
                                       for i, row in enumerate(rows)]) for c in range(width)}
    numbers = exp.select(exp.alias_(exp.Literal.number(0), "pg_i"))
    for i in range(1, len(rows)):
        numbers = exp.Union(this=numbers, expression=exp.select(exp.alias_(exp.Literal.number(i), "pg_i")), distinct=False)
    return outputs, exp.Subquery(this=numbers, alias=exp.TableAlias(this=exp.to_identifier(name))), None


def _other_columns(select, schema: dict) -> set:
    return {c for item in _items(select) if isinstance(item, exp.Table) for c in schema.get(item.name, {})}


def expand_stars(select, alias: str, outputs: dict, schema: dict) -> bool:
    """Write `*` and `alias.*` out, as the lateral's columns are about to become expressions; False: cannot."""
    fixed = []
    for e in select.expressions:
        named = isinstance(e, exp.Column) and isinstance(e.this, exp.Star)
        if named and e.table == alias:
            fixed += [exp.column(c, table=alias) for c in outputs]
        elif isinstance(e, exp.Star):
            for item in _items(select):
                label = item.alias_or_name
                if label == alias:
                    fixed += [exp.column(c, table=alias) for c in outputs]
                elif isinstance(item, exp.Table) and item.name in schema:
                    fixed += [exp.column(c, table=label) for c in schema[item.name]]
                else:
                    return False
        else:
            fixed.append(e)
    select.set("expressions", fixed)
    return True


def _replace(root, alias: str, outputs: dict, others: Optional[set] = None):
    """Put the expression of an output in place of each `alias.name` (and of a bare `name` no other table has)."""
    holder = exp.Paren(this=root) if root.parent is None and isinstance(root, exp.Column) else None
    labels = {e.alias for e in root.expressions if isinstance(e, exp.Alias)} if isinstance(root, exp.Select) else set()
    for column in list((holder or root).find_all(exp.Column)):
        bare = not column.table and others is not None and column.name in outputs and column.name not in others \
            and column.find_ancestor(exp.Select) is root
        if bare and column.name in labels and column.find_ancestor(exp.Order) is not None:
            continue                                        # ORDER BY names the select list's own alias
        if column.table != alias and not bare:
            continue
        if column.name not in outputs:
            raise errors.UndefinedColumn(f"column {alias}.{column.name} does not exist")
        made = exp.Paren(this=outputs[column.name].copy())
        if column.parent is root and column.arg_key == "expressions":
            made = exp.alias_(made, column.name)
        column.replace(made)
    return holder.this if holder is not None else root
