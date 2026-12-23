# Limits

This is PostgreSQL's behaviour reproduced on SQLite for the SQL that application code sends. It is not PostgreSQL.

## Not simulated

Each entry was run on real PostgreSQL 15, 16 and 17 and on this version (0.6.0). These raise `NotSimulated` or another
error, so a test never passes on a wrong answer:

- `LATERAL` with `GROUP BY`, a join, a window function or `generate_series` inside it, and `JSON_TABLE` or
  `generate_series` over a column of another table. The other forms work (see the [reference](reference.md#behaviour-covered)).
- Writing through a view; triggers, functions and procedures; `CREATE DOMAIN`; `CREATE SCHEMA`; `COPY`; extensions other
  than pgvector; full-text search; range types; `inet`.
- `jsonb_path_query` and the other JSON path functions (the `@?` and `@@` operators work).
- Numeric `Infinity`; `SET CONSTRAINTS`; `SHOW ALL`; a `MERGE` in `WITH` beside other `WITH` queries.
- `pg_input_is_valid` of array texts with non-decimal numbers.
- Two columns whose quoted names differ only by case in one table.
- System catalogs (`pg_catalog`), `information_schema` beyond `tables`, `columns` and `views`, and the plan text of
  `EXPLAIN` (its option checks are simulated per version).
- Numerics of more than 15 digits inside a function that is not arithmetic (`to_char`, `json_build_object`,
  `array_agg`, `sum(...) OVER`): refused when the value has more than 15 digits, computed otherwise.

## Simulated with a difference

| Topic | Difference |
|---|---|
| Concurrency | One connection is one database. No locks, no isolation levels; `FOR UPDATE` is accepted and does nothing |
| `numeric` arithmetic | Exact for quotients, averages, columns of more than 15 digits, `NUMERIC` without precision, long literals and `bigint` with `numeric`. Columns of 15 digits or fewer are computed in 64-bit floats and rounded at PostgreSQL's scale. `sqrt` of a `numeric` gives a `float` with 12 digits, where PostgreSQL gives a `numeric` |
| `UNION` of equal numerics | Of `0.5` and `0.5000` PostgreSQL keeps one, and which one is not defined; here it can be the other |
| `MATCH FULL` | A composite foreign key accepts a row with some NULL parts, which PostgreSQL refuses (23503) |
| Interval text | `'1 day ago 2 hours'` read from a column is accepted; PostgreSQL refuses it. As a literal it is refused |
| Time zones | The session's time zone is UTC. `TIMESTAMPTZ` input with an offset is converted; `AT TIME ZONE` works with IANA names; `SET TIME ZONE` is accepted and shown by `SHOW`, but values are still read and returned in UTC |
| Identifiers | Names without quotes fold to lower case. Quoted names keep their case, but a quoted name is found without quotes too, where PostgreSQL gives 42703 |
| Text comparison | Columns and literals sort and compare like PostgreSQL's default `en_US` locale approximately |
| Type checking | The mismatches that application code meets are refused (`text + integer`, `boolean = integer`, `CASE` / `COALESCE` / `UNION` of text and number, `WHERE` on a number, an integer for a boolean column). A wrong argument type for a function is not always caught |
| Data-modifying `WITH` | Every part reads the rows as they were before the statement, as in PostgreSQL. The writers run twice inside (once to learn what they return); a function with side effects other than a sequence would be seen twice |
| Rows with equal sort keys | PostgreSQL's order among them is not defined; here it is the engine's. Give `ORDER BY` a tie-breaker |
| `UPDATE ... FROM` with several matches | PostgreSQL takes one of the matching rows; here the first |
| Order of constraint checks | When a row breaks two constraints, the error reported can be the other one |
| Error messages | SQLSTATE codes follow the recordings; messages are PostgreSQL's for the common cases and shorter elsewhere |
| JSON | `jsonb` values, operators and the functions in the [reference](reference.md#json); the JSON path functions (`jsonb_path_query`) are not simulated |
| Performance | meant for unit tests, not for load |

## What was removed from this page in 0.6.0

The page used to list gaps that later versions had closed. 25 of them are now scenarios of their own
(`tests/fixtures/scenarios/limits_closed.json`) that agree with all three real versions, so they cannot come back
unnoticed. The scores of every scenario file, with what the engine scored the first time it saw a file, are in the
[comparison](comparison.md).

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
