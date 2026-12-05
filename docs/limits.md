# Limits

This is PostgreSQL's behaviour reproduced on SQLite for the SQL that application code sends. It is not PostgreSQL.

## Not simulated

Raises `NotSimulated` or a syntax error: `LATERAL`, data-modifying CTEs, `INTERSECT ALL` / `EXCEPT ALL`, arrays and
JSON columns, `SERIAL` on a column that is not written through `INSERT ... VALUES`, views, sequences as objects,
triggers, functions and procedures, extensions, `COPY`, schemas other than the default, system catalogs and
`information_schema`, `SET` / `SHOW`, `EXPLAIN`, full-text search, time zones, `CHAR(n)`, `NUMERIC` special values.

## Simulated with a difference

| Topic | Difference |
|---|---|
| Concurrency | One connection is one database. No locks, no isolation levels, no `SELECT ... FOR UPDATE` |
| `numeric` arithmetic | Computed in 64-bit floats and formatted at PostgreSQL's scale; exact for money-sized values and simple fractions, not for 20-digit arithmetic. A constant `0` in `COALESCE(sum(x), 0)` gets the scale of the column |
| Text comparison of literals | Columns sort and compare like PostgreSQL's default `en_US` locale approximately; two string literals compare by bytes (`'a' < 'B'` is false here, true there) |
| `VARCHAR(n)` | Too long is refused; trailing spaces beyond `n` are accepted but not cut off |
| Type checking | Only the common mismatches are refused (`text + integer`, a non-numeric string compared with a number). `WHERE 1`, a `UNION` of different types, a wrong number of function arguments are not caught the PostgreSQL way |
| Order of constraint checks | When a row breaks two constraints, the error reported can be the other one |
| Error messages | SQLSTATE codes follow the recordings; messages are PostgreSQL's for the common cases and shorter elsewhere |
| `ON CONFLICT DO UPDATE` touching a row twice | accepted here, an error (21000) there |
| Performance | meant for unit tests, not for load |

## What "checked against real PostgreSQL" covers

The recordings are the scenarios in `tests/fixtures/scenarios`: what is in them is checked; what is not is the
author's reading of PostgreSQL. If you find a difference, the most useful report is a scenario that shows it.
