# Limits

This is PostgreSQL's behaviour reproduced on SQLite for the SQL that application code sends. It is not PostgreSQL.

## Not simulated

Raises `NotSimulated` or a syntax error: `LATERAL` other than the top-n per row form (one equality with the outer
row, ORDER BY, LIMIT) and the JSON set-returning functions, writing through a view, triggers, functions and
procedures, extensions other than pgvector, `COPY`, schemas other than the default, system catalogs (`pg_catalog`)
and `information_schema` beyond `tables`, `columns` and `views`, `SHOW ALL`, full-text search, `jsonb_path_query`
and the other JSON path functions (the `@?` and `@@` operators work), numeric `Infinity`, composite foreign keys
with `MATCH FULL` or `SET NULL (column)`, range types, `inet`, `CREATE DOMAIN`.

Found by the 0.5.0 held-out file and left as they are: `JSON_TABLE` in a LATERAL join; `ALTER TABLE ... ADD
CONSTRAINT ... FOREIGN KEY`; `SET CONSTRAINTS`; on 17, an interval text with `ago` before its end read from a column
(a literal is refused as on 17); `pg_input_is_valid` of array texts with non-decimal numbers; `to_bin` / `to_oct` of
a negative `int4` (printed with 64 bits); `date_add` with a time zone argument; a table rebuilt by `ALTER TABLE` (for
example `SET EXPRESSION`) whose own foreign key has `ON DELETE SET NULL` loses its references to itself.

Simulated although this page listed them until 0.5.0: `ENUM` types, `GENERATED ALWAYS AS (...) STORED` columns,
`UNIQUE NULLS NOT DISTINCT`, row tests such as `(a, b) IS NULL`, `generate_series` over dates, `CHAR(n)`, the
pgvector extension (0.4.0). New in 0.5.0: array columns with subscripts, `@>`, `<@`, `&&`, `= ANY(column)` and the
array functions; `SET`, `SET LOCAL`, `RESET`, `SHOW`, `current_setting`, `set_config`; the JSON set-returning
functions.

- The plan text of `EXPLAIN` (its option checks are simulated per version); `pg_attribute` and the
  `information_schema` views that describe `information_schema` itself.
- `bytea`, and `numeric` values beyond 2^63 (they become approximate; PostgreSQL keeps every digit).
- `JSON_TABLE` and `JSON_ARRAY` over a column of another table (a lateral document): only constant documents.
- `generate_series` over columns; a `MERGE` in `WITH` beside other `WITH` queries.

## Simulated with a difference

| Topic | Difference |
|---|---|
| Concurrency | One connection is one database. No locks, no isolation levels; `FOR UPDATE` is accepted and does nothing |
| `numeric` arithmetic | Computed in 64-bit floats, rounded and formatted at PostgreSQL's scale: right to 15 significant digits, so money-sized sums and rounding agree, 20-digit arithmetic does not. A `NUMERIC` column declared without precision shows a value with the digits it has (`2.5`, where PostgreSQL remembers `2.5000` if that was written) |
| Time zones | The session's time zone is UTC. `TIMESTAMPTZ` input with an offset is converted; `AT TIME ZONE` works with IANA names; `SET TIME ZONE` is refused |
| Identifiers | Names without quotes fold to lower case. Quoted names keep their case, but two names that differ only by case cannot exist in one table, and a quoted name is found without quotes too |
| Text comparison | Columns and literals sort and compare like PostgreSQL's default `en_US` locale approximately |
| Type checking | The mismatches that application code meets are refused (`text + integer`, `boolean = integer`, `CASE` / `COALESCE` / `UNION` of text and number, `WHERE` on a number, an integer for a boolean column). A wrong argument type for a function is not always caught |
| Data-modifying `WITH` | Every part reads the rows as they were before the statement, as in PostgreSQL. The writers run twice inside (once to learn what they return); a function with side effects other than a sequence would be seen twice |
| Rows with equal sort keys | PostgreSQL's order among them is not defined; here it is the engine's. Give `ORDER BY` a tie-breaker |
| `UPDATE ... FROM` with several matches | PostgreSQL takes one of the matching rows; here the first |
| Order of constraint checks | When a row breaks two constraints, the error reported can be the other one |
| Error messages | SQLSTATE codes follow the recordings; messages are PostgreSQL's for the common cases and shorter elsewhere |
| JSON | `jsonb` values, operators and the functions in the [reference](reference.md#json); JSON path queries (`@?`, `jsonb_path_query`) and set-returning functions (`jsonb_array_elements`, `jsonb_each`) are not simulated |
| Performance | meant for unit tests, not for load |

## Differences the held-out scenarios found

The held-out file for 0.2.0 (40 scenarios, 357 statements, written by Gemini after the engine was frozen) was scored
once and the engine was not changed afterwards: 29 of 40 scenarios agree, 93.6% of the statements have the same
outcome and 92.4% the same result. Inside a transaction one wrong answer makes every later statement differ, so one
cause often costs a whole scenario. What it found:

| What the scenario used | Real PostgreSQL | Here |
|---|---|---|
| One sequence as the `DEFAULT nextval('seq')` of two tables | both tables draw from it | the default is not evaluated through the sequence: ids start at 1, `currval` is undefined |
| `SUM(x) FILTER (WHERE ...)` on the subtotal rows of `GROUPING SETS` | the filtered sum | NULL on the subtotal rows |
| `TIME - TIME`, `TIME '24:00:01'` | an interval; error 22008 | a Python `ValueError` escapes instead of a PostgreSQL error |
| `TRUNCATE a RESTART IDENTITY CASCADE` | also restarts the identity of the tables it cascades to | only of the named table |
| `DELETE ... USING (VALUES ...) AS v(a, b)` | works | the names of the `VALUES` columns are not found |
| `ALTER TABLE ... ADD COLUMN c NUMERIC(8,2) NOT NULL DEFAULT 1.50` on a table with rows | works | fails with an error of the engine underneath; add the column without `NOT NULL`, or before the rows |
| `UNIQUE NULLS NOT DISTINCT` | two NULLs collide | accepted, but NULLs stay distinct |
| `ARRAY[]::integer[]`, `= ANY` of an empty array | false for every row | refused (`NotSimulated`) |
| `FULL JOIN ... ON a IS NOT DISTINCT FROM b` | refused (0A000) | runs |
| `SELECT b AS a ... GROUP BY a` when the table also has a column `a` | groups by the column `a` and fails (42803) | groups by the alias |
| `DROP COLUMN` of a column that a view shows through `SELECT *` | refused (2BP01) | reported one statement late in that scenario, after the `ADD COLUMN` above failed |

The held-out file of 0.1.0 found 28 scenarios that differed. It was used to correct the engine for 0.2.0 (33 of its
40 scenarios agree now; that is no longer a held-out number). What is still open from it: `LATERAL`, quoted names
that differ only by case, `NaN` / `Infinity`, composite foreign keys with `MATCH FULL` or `SET NULL (column)`, row
tests such as `(a, b) IS NULL`, the scale that an unconstrained `NUMERIC` remembers.

## What the 0.3.0 held-out file found

36 scenarios recorded on PostgreSQL 15, 16 and 17, scored once with the engine frozen (82856cf). They agreed on 30 of
36 (15), 26 of 36 (16) and 28 of 36 (17). The differences:

- `ALTER TABLE ... SET EXPRESSION` and `WITH m AS (MERGE ...)` on 15 and 16 are run instead of being refused as a
  syntax error.
- `INTERVAL 'infinity'` (the typed literal form) is refused; `'infinity'::interval` works.
- `pg_input_is_valid` with some arguments fails with a syntax error.
- `to_bin` inside `MERGE ... RETURNING` fails.
- A float `NaN` result comes back as NULL.
- `JSON_OBJECT(NULL VALUE 1)` gives 22004 where PostgreSQL gives 22023.
- `.decimal(6, 2)` inside `JSON_VALUE` loses its scale.
- A hex literal beyond 2^63 becomes approximate.
- On 15, a subquery without an alias is reported after an unknown function instead of before.

## What "checked against real PostgreSQL" covers

The recordings are the scenarios in `tests/fixtures/scenarios`: what is in them is checked; what is not is the
author's reading of PostgreSQL. If you find a difference, the most useful report is a scenario that shows it.

## pgvector

The pgvector extension (0.8.7) was recorded on PostgreSQL 15.20, 16.16 and 17.12 (pgvector/pgvector images): a base
file and four Gemini files agree 39 of 39 (base 24 of 24) on every version. The held-out file was scored once on the
frozen engine 4b2ea12: **27 of 39 on each version**; after the fixes it agrees 39 of 39. What is not simulated:

- **Approximate indexes.** `CREATE INDEX ... USING hnsw | ivfflat` is checked (operator classes, options,
  dimensions) and kept, but every search is exact. On a real server an index scan can return other rows (ivfflat with
  few probes, hnsw with a small ef_search, iterative scans).
- **Float32 sums** follow the recorded build (aarch64): four lanes with fused multiply-add. A server built for
  another CPU (x86 with AVX) can round the last bits of a distance differently.
- **`avg(vector)` / `sum(vector)` OVER (...)** need Python 3.11 or newer (SQLite window functions from Python);
  on 3.10 they are refused.
- `hnsw.*` / `ivfflat.*` settings are placeholders until a pgvector value is used in the session, as on the server;
  a value set before that and refused when the library loads is dropped without the server's WARNING.
