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

## Differences the held-out scenarios found

The held-out file was scored once and the engine was not changed afterwards. It is the weakest result of this
project: 12 of 40 scenarios agree, and about 79% of the statements. Inside a transaction one wrong answer makes every
later statement differ (PostgreSQL aborts the transaction, or the simulator does), so one cause often costs a whole
scenario. What it found, by kind:

| Kind | What the scenarios used | Here |
|---|---|---|
| SQL that is not covered | `LATERAL`, data-modifying CTEs, `EXCEPT ALL` / `INTERSECT ALL`, `DISTINCT ON`, row constructors (`(a, b) IS NULL`), `ROLLUP` / `CUBE` / `GROUPING`, `DELETE ... USING`, partial unique indexes, composite foreign keys, `TRUNCATE ... CASCADE`, quoted identifiers that differ only by case, `NaN` and `Infinity` | a syntax error, `NotSimulated`, or an error of the engine underneath (SQLSTATE XX000); `DISTINCT ON` runs but orders differently |
| Type strictness | an integer for a boolean column, a `CASE` mixing text and integer, a scalar subquery returning two rows, an alias inside an `ORDER BY` expression | accepted; PostgreSQL raises 42804, 21000, 42703 |
| Value checks | `999.995` into `NUMERIC(5,2)` (overflows after rounding), `'1900-02-29'`, `CAST('-32768' AS SMALLINT)`, a `LIKE` pattern ending in the escape character | the first two are accepted, the third is refused, the fourth returns no rows |
| Result types | `sum(sum(x)) OVER ()`, a `UNION ALL` of an integer and a numeric branch | integers where PostgreSQL returns `numeric` |
| `string_agg(x, ',' ORDER BY y)` | ordered by another column | ordered by `x` itself only |
| `ALTER TABLE ... DROP COLUMN` | on a column with a length or range check, or one a constraint names | fails with an error of the engine underneath |
| A syntax error inside an aborted transaction | reported as a syntax error (42601) | reported as 25P02 |

## What "checked against real PostgreSQL" covers

The recordings are the scenarios in `tests/fixtures/scenarios`: what is in them is checked; what is not is the
author's reading of PostgreSQL. If you find a difference, the most useful report is a scenario that shows it.
