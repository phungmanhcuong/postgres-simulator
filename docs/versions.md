# PostgreSQL versions

`connect(version=...)` picks the PostgreSQL major version the connection behaves like: `"15"`, `"16"` or `"17"`
(the default). Any other version is refused with `NotSimulated`.

```python
import postgres_simulator

old = postgres_simulator.connect(version="15")
new = postgres_simulator.connect(version="17")
```

Every rule below was recorded on real servers, PostgreSQL 15.20, 16.16 and 17.12. The same scenario file was run on
all three, and a statement is listed only when the servers answered it differently. The file is
`tests/fixtures/scenarios/versions_0_3.json`, with the answers of each server in `tests/fixtures/real@15`,
`real@16` and `real@17`. The other recorded files (196 scenarios from earlier releases) gave the same answers on all
three versions.

## What changes in 16

| Area | 15 | 16 and 17 |
|---|---|---|
| Subquery or `VALUES` in `FROM` without an alias | 42601 `subquery in FROM must have an alias` | allowed |
| `JSON_OBJECT`, `JSON_ARRAY`, `JSON_OBJECTAGG`, `JSON_ARRAYAGG`, `NULL` / `ABSENT ON NULL` | 42601 or 42883 | allowed; `JSON_ARRAY` and `JSON_ARRAYAGG` leave out NULLs by default |
| `x IS [NOT] JSON [VALUE \| ARRAY \| OBJECT \| SCALAR] [WITH UNIQUE KEYS]` | 42601 | allowed |
| `any_value(x)` | 42883 | allowed |
| `0x1F`, `0o17`, `0b101`, `1_000` in SQL | 42601 `trailing junk after numeric literal` | numbers |
| `'0x10'::int`, `'1_000'::int` | 22P02 | numbers |
| `pg_input_is_valid`, `pg_input_error_info` | 42883 | allowed |
| `erf`, `erfc`, `random_normal`, `array_shuffle`, `array_sample` | 42883 | allowed |
| `date_add`, `date_subtract` with a time zone; `generate_series` with a time zone | 42883 | allowed |
| `pg_size_bytes('100 B')` | 22023 | 100 |
| `SYSTEM_USER` | 42703 | the authenticated identity |
| `'+infinity'::date` / `::timestamp` | 22007 | infinity (psycopg then refuses it, as for `'infinity'`) |
| `'epoch 12:00:00'::timestamp` | the epoch | 22007 |
| `ADD PRIMARY KEY USING INDEX` on a `NULLS NOT DISTINCT` index | allowed | 42P16 |
| `SHOW lc_collate`, `SHOW force_parallel_mode` | a value | 42704 |
| `SHOW debug_parallel_query` | 42704 | `off` |

## What changes in 17

| Area | 15 and 16 | 17 |
|---|---|---|
| `JSON_VALUE`, `JSON_QUERY`, `JSON_EXISTS` (with `RETURNING`, `ON ERROR`, `ON EMPTY`, `WITH WRAPPER`) | 42883 or 42601 | allowed |
| `JSON_TABLE` | 42601 | allowed (over a constant document here) |
| `JSON_SCALAR`, `JSON_SERIALIZE` | 42883 | allowed |
| `MERGE ... RETURNING`, `merge_action()` | 42601 | allowed |
| `WHEN NOT MATCHED BY SOURCE` / `BY TARGET` | 42601 | allowed |
| `MERGE` into a view | 0A000 `cannot execute MERGE on relation` | allowed (a plain view of one table here) |
| `random(a, b)`, `to_bin`, `to_oct`, `uuid_extract_version`, `uuid_extract_timestamp`, `unicode_version()` | 42883 | allowed |
| `'infinity'::interval` | 22007 | infinity |
| `'1 day ago 2 hours'::interval` (`ago` not at the end) | allowed | 22007 |
| `to_timestamp(text, '... OF')` | 0A000 | allowed |
| `ALTER TABLE ... ALTER COLUMN ... SET EXPRESSION AS (...)` | 42601 | allowed |
| A label added by `ALTER TYPE ... ADD VALUE` used in the same transaction as the `CREATE TYPE` | 55P04 | allowed |
| `SHOW old_snapshot_threshold` | `-1` | 42704 |
| `SHOW transaction_timeout` | 42704 | `0` |
| `EXPLAIN (MEMORY)`, `EXPLAIN (SERIALIZE)` | 42601 | allowed (`SERIALIZE` needs `ANALYZE`: 22023) |

`SHOW server_version` answers 15.20, 16.16 or 17.12, the releases the recordings were made on.

## More from the Gemini rounds

Two more files written to break a version-aware emulator were recorded on all three servers:

- `p4_pg_r1a`: SQL/JSON, JSON paths, number forms and the new functions.
- `p4_pg_r1b`: MERGE, generated columns, enums, NULLS NOT DISTINCT, dates and intervals.

They showed more differences:

| Area | 15 | 16 | 17 |
|---|---|---|---|
| `JSON_VALUE(... DEFAULT x ON ERROR)` and other clauses of the 17 functions | 42601 at the clause word | 42601 at the clause word | allowed |
| `JSON('...' WITH UNIQUE KEYS)` | 42601 | 42601 | 22030 on a repeated key |
| `JSON_OBJECTAGG(k VALUE v)`, `JSON_OBJECT()` | 42601, 42883 | allowed | allowed |
| `JSON_ARRAY(SELECT ...)` | 42601 | allowed | allowed |
| `0xFF`, `1_000` inside a JSON path | 42601 | allowed | allowed |
| `.integer()`, `.string()`, `.boolean()` and the other conversion methods of a JSON path | 42601 | 42601 | allowed |
| `'1995-08-06 epoch'::timestamp` | the epoch | 22007 | 22007 |
| `'infinity'` in an `INTERVAL` column | 22007 | 22007 | allowed |
| `JSON_SERIALIZE` of a `jsonb` value | - | - | a one-byte text (the jsonb version byte) |

First runs, before any fix (engine f62791d), and now:

| File | Version | First run | Now |
|---|---|---|---|
| p4_pg_r1a (40) | 15 | 27 | 40 |
| | 16 | 20 | 38 |
| | 17 | 13 | 37 |
| p4_pg_r1b (35) | 15 | 22 | 35 |
| | 16 | 22 | 35 |
| | 17 | 25 | 35 |

| p4_pg_r2a (40): JSON paths in depth, JSON_TABLE | 15 | 35 | 40 |
| | 16 | 34 | 40 |
| | 17 | 19 | 40 |
| p4_pg_r2b (40): everyday SQL meeting the differences | 15 | 37 | 39 |
| | 16 | 35 | 38 |
| | 17 | 30 | 37 |

What these rounds still find:
- `bytea`;
- `numeric` values beyond 2^63;
- the scale of each value of an unconstrained `numeric`;
- whether an interval column's value was written in days or in hours, which matters for `date_add` across a
  daylight-saving change;
- where real 17 puts `'-infinity'::interval` in one sort.

## Held-out file

36 scenarios that no fix had seen, recorded on all three servers and scored once with the engine frozen (82856cf):

| Version | Scenarios that agree | Statements with the same outcome |
|---|---|---|
| 15 | 30 of 36 | 96.1% |
| 16 | 26 of 36 | 95.7% |
| 17 | 28 of 36 | 96.1% |

The misses are listed in [limits](limits.md).

## How close each version is

The version file has 20 scenarios and 94 statements. It was scored once before the version work (stored in the lab's
`first_runs/postgres.json`, engine 9ecddd2) and again after it:

| Version | Before | After |
|---|---|---|
| 15 | 3 of 20 | 19 of 20 |
| 16 | 3 of 20 | 18 of 20 |
| 17 | 0 of 20 | 18 of 20 |

Still different (the same on every version, listed in [limits](limits.md)):
- the plan text of `EXPLAIN`;
- queries on `pg_attribute`;
- the `information_schema` views that describe `information_schema` itself.
