# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.6.0] - 2026-12-23

### Added
- `ALTER TABLE ... ADD [CONSTRAINT name] FOREIGN KEY ...` (with `NOT VALID`) and `DROP CONSTRAINT` of a foreign key.
- `LATERAL` with expressions, aggregates, the rows of one table (WHERE, ORDER BY, LIMIT, DISTINCT) and `VALUES`.
- `bytea`: hex and escape input, `encode`, `decode`, `convert_from`, `convert_to`, `get_byte`, `substring`, `||`, `md5`,
  `sha224` to `sha512`, and `bytes` parameters.
- Numerics of more than 15 digits are exact, and a `NUMERIC` without precision keeps the scale that was written.

### Fixed
- Quotients and averages have PostgreSQL's scale: `3.00 / 3` is `1.00000000000000000000`, not `1.0000000000000000`.
- `ALTER TABLE` that rebuilds a parent table no longer deletes or changes its child rows through `ON DELETE`.
- `JOIN LATERAL` with `SELECT *` showed two helper columns; with `DISTINCT`, `OFFSET` or a window function it gave wrong
  rows. These forms are computed right now, or refused.
- On Python 3.10 a time with one, two, four or five fraction digits (`15:30:45.25`) raised an error.
- With SQLite 3.40 (Python on Debian 12): `left`, `right` and `octet_length` failed, and `RETURNING` lost the scale of a
  whole numeric. All recordings pass there too.
- `CROSS JOIN LATERAL` with an aggregate gave one row instead of one per outer row.
- `docs/limits.md` listed gaps that were already closed; every entry was run again on PostgreSQL 15, 16 and 17.

## [0.5.2] - 2026-12-23

### Fixed
- With sqlglot 30.41.0 (released 2026-12-17) an array subscript read the next element: `tags[1]` gave the second one.
  sqlglot no longer turns the number into a 0-based one; both forms are read now.
- The declared minimum of sqlglot was wrong: `sqlglot>=26` could install versions with which most recorded scenarios
  fail (26, 28, 30.0, 30.6 and 30.12 were run). It is `sqlglot>=30.38` now, the oldest version all of them pass with.

## [0.5.1] - 2026-12-07

### Fixed
- From the held-out file Gemini wrote for 0.5.0, recorded on 15, 16 and 17 and scored once on the frozen 0.5.0
  (19, 12 and 6 of 30 scenarios agreed; now 27, 25 and 22): a table-level `CONSTRAINT ... FOREIGN KEY` to the table
  itself; `SHOW` of `transaction_timeout` and the other version-specific settings after `SET`; `ROLLBACK TO
  SAVEPOINT` undoes settings; a dotted name set by `SET LOCAL` reads as `''` after its transaction;
  `array_prepend`, `array_positions`, `x <> ALL(array)`; ORDER BY an array column sorts element by element; column
  alias lists on the JSON set-returning functions (`AS e(val)`, `AS kv(k, v)`), also read from a subquery; `json_`
  functions keep duplicate keys. What is left is listed in [limits](docs/limits.md).

## [0.5.0] - 2026-12-07

### Added
- Session settings from pg_settings of 15, 16 and 17: `SET`, `SET LOCAL`, `SET TIME ZONE`, `RESET [ALL]`, `SHOW`,
  `current_setting(name [, missing_ok])`, `set_config`. Values are checked by type, unit, range and context with the
  server's messages (22023, 55P02, 42704); SHOW prints them as the server does (`5000` ms is `5s`); SET LOCAL ends
  with the transaction and a rolled-back SET is undone.
- Arrays: subscripts, `@>`, `<@`, `&&`, `= ANY(column)`, `array_append`, `array_remove`, `array_position`,
  `array_to_string`, `array_cat`.
- JSON set-returning functions: `jsonb_array_elements[_text]`, `jsonb_each[_text]`, `jsonb_object_keys` and the
  `json_` forms, in FROM, after a comma and in `LEFT JOIN LATERAL`.
- All recorded on 15, 16 and 17 first (`features_0_5.json`: first run 0 of 4 scenarios, outcome 13.6%; now 5 of 5,
  100%, on each version).
- pytest fixtures `postgres` (with `@pytest.mark.postgres_version`) and `postgres_connect` (`pytest11` entry point).
- Docs: [recipes](docs/recipes.md), [migrating](docs/migrating.md), [errors](docs/errors.md), [FAQ](docs/faq.md);
  every recipe runs in the tests.

### Fixed
- A table may reference itself in CREATE TABLE (`boss INT REFERENCES emp(id)`): it was "relation does not exist"
  (recorded).
- Errors of codes 22023, 42704, 55P02, 55000, 42830 raised the base `Error`; they are psycopg's classes now
  (`InvalidParameterValue`, `UndefinedObject`, `CantChangeRuntimeParam`, ...).
- From the Gemini review of the diff, recorded on 15/16/17 first (r4_checks: first run 6 of 7 scenarios): a
  session SET after SET LOCAL wins at commit; `SHOW` sees names set with `set_config`; memory settings of 0 print
  `0`; one-letter booleans (`t`, `f`); `SHOW TIME ZONE`; `x = ANY('{}')` is false even for NULL; boolean arrays
  print `t,f`; a self-reference finds a named `CONSTRAINT ... PRIMARY KEY`. The planted claim (SET LOCAL outside a
  transaction is an error; PostgreSQL only warns) was rejected.
- `version()` returned SQLite's version (`3.43.2`); it is PostgreSQL's string of each version now.
- `tags[1]` returned the whole array; `cardinality()` of an empty array is 0 (was NULL).
- docs/limits.md listed ENUM, generated columns, arrays, SET/SHOW and more as not simulated; README said
  PostgreSQL 16 and one dependency; CHANGELOG had two "Fixed" sections in 0.3.0 and no compare links after 0.2.0.
- A sum or difference with a numeric quotient in it is computed in exact decimals, each quotient rounded to its own
  scale first, as PostgreSQL adds them (the last of 20 digits was off by one); `unnest(...) [WITH ORDINALITY]` in FROM
  and in LATERAL joins. The pgvector held-out file now agrees 39 of 39 on 15, 16 and 17.

## [0.4.0] - 2026-12-06

### Added
- pgvector 0.8.7 (`CREATE EXTENSION vector`), recorded on PostgreSQL 15.20, 16.16 and 17.12 with the
  pgvector/pgvector images: the `vector`, `halfvec`, `sparsevec` and `bit` types with their text input and output,
  typmods, casts (with arrays, between the types; PostgreSQL's resolution over pgvector's implicit casts), the
  operators `<->`, `<#>`, `<=>`, `<+>`, `<~>`, `<%>`, `+`, `-`, `*`, `||`, comparisons and ordering, the functions
  (`l2_distance`, `inner_product`, `cosine_distance`, `l1_distance`, `vector_dims`, `vector_norm`, `l2_norm`,
  `l2_normalize`, `subvector`, `binary_quantize`, `hamming_distance`, `jaccard_distance`), `avg` and `sum` (also
  ordered, DISTINCT and over a window on Python 3.11+), the checks of `CREATE INDEX ... USING hnsw | ivfflat`
  (operator classes, options, dimensions) and the `hnsw.*` / `ivfflat.*` settings. Distances are computed in pgvector's
  float32 arithmetic as the recorded build does it (four lanes with fused multiply-add: 2100 of 2100 recorded values
  equal). A base file and four Gemini files agree 100% on every version; the held-out file was scored once on the
  frozen engine (27/39 on each version) and agrees 37/39 after the fixes ([limits](docs/limits.md)).
- SQL used around vectors: `ARRAY(SELECT ...)`, `array_fill`, `ALTER TABLE ... ALTER COLUMN ... TYPE [USING]`,
  `SET/DROP DEFAULT`, `SET/DROP NOT NULL`, `ADD CONSTRAINT ... CHECK`, `DISTINCT ON` and `FETCH ... WITH TIES` inside
  other statements, RETURNING that mixes the updated table and a FROM table, `DELETE ... USING ... RETURNING`, an
  aggregate's `FILTER`, `DROP INDEX a, b`, views that follow a renamed column, numbered default index names, bit
  string operators.

### Fixed
- The scale of a numeric quotient survives `+` and `COALESCE`; psycopg's own refusal of a `%` placeholder it does not
  know is simulated (the transaction is not touched).
- From the 0.3.0 held-out file, each from its recording of PostgreSQL 15, 16 and 17: syntax errors (also those of a
  version without the syntax) come before "current transaction is aborted", as PostgreSQL parses first; a subquery
  without an alias on 15 is reported before an unknown function; `MERGE ... RETURNING` is refused before 17 only for
  the MERGE's own RETURNING, not one inside `JSON_OBJECT`; `INTERVAL 'infinity'` (typed literal), infinite interval
  arithmetic and `infinity - infinity` (22008); `(pg_input_error_info(...)).sql_error_code`; `pg_input_is_valid` of
  a value only the driver refuses; a float `NaN` result; `JSON_OBJECT(NULL VALUE ... RETURNING jsonb)` is 22023;
  `to_bin` in `MERGE ... RETURNING`.

## [0.3.0] - 2026-12-06

Found by CI after the held-out run (the held-out numbers are those of the frozen engine, 82856cf): time zones need
`tzdata` where the system has no time zone database (now a dependency), and an interval plus an interval literal
(`dur + '1 day'::interval`) is interval arithmetic, not timestamp arithmetic. Time zone names are matched without regard to case, as
PostgreSQL matches them (on a case-sensitive file system `America/New_York` was not found).

### Added
- PostgreSQL 15, 16 and 17: `connect(version="15" | "16" | "17")` (17 by default). Every difference was recorded on
  real 15.20, 16.16 and 17.12 servers, and each version is tested against its own recordings
  ([versions](docs/versions.md)). Before 16 or 17 the new syntax and functions fail as on that version.
- SQL/JSON (16 and 17): `JSON_OBJECT`, `JSON_ARRAY` (also over a query), `JSON_OBJECTAGG`, `JSON_ARRAYAGG`, `JSON`,
  `JSON_SCALAR`, `JSON_SERIALIZE`, `IS JSON`, `JSON_VALUE`, `JSON_QUERY`, `JSON_EXISTS` and `JSON_TABLE` (over a
  constant document, with `NESTED PATH`, `EXISTS` and `FOR ORDINALITY` columns), with their `RETURNING`, `PASSING`,
  `FORMAT JSON`, `NULL` / `ABSENT ON NULL`, `UNIQUE KEYS`, wrapper, quotes and `ON EMPTY` / `ON ERROR` clauses.
- The JSON path language: `@?`, `@@`, `jsonb_path_exists`, `jsonb_path_match`, `jsonb_path_query_array`,
  `jsonb_path_query_first`, lax and strict mode, filters, arithmetic, the item methods and those of 17.
- `MERGE` (all `WHEN` forms; from 17 `RETURNING` with `merge_action()`, `NOT MATCHED BY SOURCE`, into a view, inside
  `WITH`); `GENERATED ALWAYS AS (...) STORED` columns and, from 17, `SET EXPRESSION`; enum types; `INTERVAL` columns;
  `CREATE UNIQUE INDEX ... NULLS NOT DISTINCT` and `ADD PRIMARY KEY USING INDEX`; `DEFAULT` in `VALUES` and `SET`;
  `generate_series` over constant timestamps (with a time zone from 16); `to_timestamp(text, format)`; casts to
  `int[]` and other arrays; the new functions of 16 and 17 (`any_value`, `erf`, `random_normal`, `array_shuffle`,
  `date_add`, `pg_input_is_valid`, `to_bin`, `uuid_extract_version`, ...); `SHOW` of the settings that differ.

### Fixed
- An interval written as text and shown as it is (`SELECT '1 day 2 hours'::interval`) was one second.

- `ALTER TABLE .. ADD COLUMN .. NOT NULL DEFAULT ..` on a table with rows (SQLite refuses NOT NULL with a CHECK there:
  the not-null rule is kept as a CHECK, and its failure is reported as PostgreSQL's not-null error); a row `IS NULL`
  when every field is null and `IS NOT NULL` when none is. Negation and `abs` of a smallint or integer value that does not fit its type are out of range. `JOIN LATERAL` (left, cross or inner) over a subquery that matches the outer row by one equality and keeps the top rows (ORDER BY .. LIMIT n); other LATERAL forms stay not simulated. `UNIQUE NULLS NOT DISTINCT`, on a column or a set of columns: two NULLs count as equal. A GROUP BY name means the input column before an output alias of the same name. In ROLLUP, CUBE and GROUPING SETS subtotals, an aggregate's FILTER still sees the rolled-up columns. TIME minus TIME is an interval; TIME plus or minus an interval wraps around midnight. `RETURNING` of `UPDATE` and `DELETE` with the table's alias (`RETURNING i.sku`), also with `USING`. `x op ANY(ARRAY[..])` and `x op ALL(ARRAY[..])` over literal arrays, empty ones included, with PostgreSQL's NULL rules.

## [0.2.1] - 2026-12-05

### Fixed
- Found by the 0.2.0 held-out file, each from its recording of PostgreSQL 16: a primary key with a `DEFAULT` (such as
  `nextval` of a shared sequence) uses that default; `currval` is the session's last `nextval` and is not moved by
  `setval(.., false)`; `TRUNCATE .. RESTART IDENTITY CASCADE` restarts the cascaded tables' identities; a `FULL JOIN`
  without an equality condition is refused as PostgreSQL refuses it; `TIME` values out of range are refused, and
  `24:00:00` fails in the driver as with psycopg, without aborting the transaction.
- From the 0.2.0 Gemini round b: `INT_MIN / -1` is out of range; `min` and `max` of a uuid do not exist; `NULLIF` of an
  integer and a text is an operator error; a constant division by zero fails at planning, except where the planner
  drops it first (a CASE branch, a COALESCE argument after a constant).

## [0.2.0] - 2026-12-05

### Added
- Transactions: `SAVEPOINT`, `ROLLBACK TO SAVEPOINT`, `RELEASE SAVEPOINT`; `BEGIN` / `START TRANSACTION` / `END` /
  `ABORT` as statements, also with `autocommit` on.
- Queries: `DISTINCT ON`, `EXCEPT ALL` / `INTERSECT ALL`, `ROLLUP` / `CUBE` / `GROUPING SETS` with `GROUPING()`,
  `(VALUES ...) AS v(a, b)`, `generate_series` over integers, row comparisons, `array_agg` and `ARRAY[...]` values,
  `<> ALL(ARRAY[...])`.
- Writes: `UPDATE ... FROM` (also returning columns of the `FROM` tables), `DELETE ... USING`, data-modifying
  statements inside `WITH` (every part reads the rows as they were), `ON CONFLICT ON CONSTRAINT`,
  `OVERRIDING SYSTEM / USER VALUE`, `TRUNCATE ... RESTART IDENTITY / CASCADE`.
- Objects: views, sequences (`nextval`, `currval`, `setval`, `lastval`, `pg_get_serial_sequence`), identity columns,
  partial unique indexes, `information_schema.tables` / `columns` / `views`, `current_schema()`, `to_regclass`.
- Types: `UUID`, `TIME`, `TIMESTAMPTZ` input with offsets and `AT TIME ZONE`, `JSON` and `JSONB` with their
  operators and the common functions ([reference](docs/reference.md#json)).
- Type checks PostgreSQL makes before running a statement: `CASE` / `COALESCE` / set operations that mix text and
  numbers, `WHERE` on a number, `boolean = integer`, an integer for a boolean column, a scalar subquery with two rows.
- DB-API: `cursor(row_factory=dict_row)`, PostgreSQL type OIDs in `cursor.description`, `$1`-style parameters,
  `dict` / `Json` and `uuid.UUID` parameters.
- [docs/related.md](docs/related.md): similar projects and what their issue trackers showed.

### Changed
- Names without quotes fold to lower case, as in PostgreSQL (`CREATE TABLE Users` is found as `users`).
- `NUMERIC(p,s)` columns store values rounded to their scale; rounding and comparisons of `numeric` results use
  15 significant digits (`0.1 + 0.2 = 0.3` is true, `round(0.115, 2)` is `0.12`).
- `VARCHAR(n)` cuts off spaces beyond `n`; `DROP COLUMN` also works for a column that a key, an index or a
  constraint uses; a syntax error inside a failed transaction is reported as a syntax error.
- The held-out file of 0.1.0 was corrected after its release (12 of 40 then, see the
  [comparison](docs/comparison.md)); a new held-out file measures 0.2.0.

## [0.1.0] - 2026-12-05

### Added
- The simulator ([reference](docs/reference.md)), with recordings of real PostgreSQL as the test suite.
- Scenario files written by Google Gemini, each scored once before the engine was changed for it
  ([comparison](docs/comparison.md)).
- [docs/real-findings.md](docs/real-findings.md) and [docs/limits.md](docs/limits.md).

[Unreleased]: https://github.com/phungmanhcuong/postgres-simulator/compare/v0.5.1...HEAD
[0.5.1]: https://github.com/phungmanhcuong/postgres-simulator/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/phungmanhcuong/postgres-simulator/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/phungmanhcuong/postgres-simulator/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/phungmanhcuong/postgres-simulator/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/phungmanhcuong/postgres-simulator/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/phungmanhcuong/postgres-simulator/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/phungmanhcuong/postgres-simulator/releases/tag/v0.1.0
