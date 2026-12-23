# Related projects

Read through the GitHub API on 2026-12-05 before version 0.2.0: what each project is, and what this one took from
its issue tracker. Ideas only; no code was copied.

| Project | Licence | What it is | Fit for a Python unit test |
|---|---|---|---|
| [electric-sql/pglite](https://github.com/electric-sql/pglite) | Apache-2.0 | Real PostgreSQL compiled to WebAssembly | Real behaviour; needs a JavaScript runtime |
| [wey-gu/py-pglite](https://github.com/wey-gu/py-pglite) | Apache-2.0 | Python wrapper that starts PGlite through Node.js | Real PostgreSQL in 2 to 3 s per start; needs Node.js installed |
| [oguimbal/pg-mem](https://github.com/oguimbal/pg-mem) | MIT | PostgreSQL emulated in TypeScript | JavaScript only; the closest project in kind |
| [hexclave/pgmock](https://github.com/hexclave/pgmock) | MIT | PostgreSQL in an x86 emulator in WebAssembly | JavaScript only |
| [dbfixtures/pytest-postgresql](https://github.com/dbfixtures/pytest-postgresql) | LGPL-3.0 | pytest fixtures that start a real server | Real behaviour; needs PostgreSQL installed |
| [tk0miya/testing.postgresql](https://github.com/tk0miya/testing.postgresql) | Apache-2.0 | Starts a temporary real server | Needs PostgreSQL installed; last change 2023 |
| [zonkyio/embedded-postgres](https://github.com/zonkyio/embedded-postgres) | Apache-2.0 | Downloads and runs real PostgreSQL binaries | Java |

When a real PostgreSQL can run where the tests run, use it: `pytest-postgresql` or `py-pglite` answer exactly like
PostgreSQL because they are PostgreSQL. This package is for the case where nothing may be installed or started: it is
pure Python on the standard library's SQLite, starts in about a millisecond, and says what it does not cover.

## What the issue trackers showed

pg-mem is the one project that, like this one, re-implements PostgreSQL. Its most discussed open issues are the
features users miss first in an emulator. Each was checked here against real PostgreSQL 16:

| pg-mem issue (comments) | Here |
|---|---|
| `GROUP BY` ... `HAVING` raises (10) | recorded and equal ([comparison](comparison.md)) |
| Subquery using an alias of its outer query (9, 17 reactions) | correlated subqueries are recorded and equal |
| Window functions, `ROW_NUMBER` (7 + 4) | recorded and equal |
| `= ANY(...)` returns no rows (6) | `= ANY(ARRAY[...])` and `<> ALL(ARRAY[...])` recorded and equal |
| `SERIAL` does not create its sequence (6) | `nextval`, `currval`, `setval`, `pg_get_serial_sequence` work on the sequence of a `SERIAL` column |
| Transaction isolation level not supported (5) | `BEGIN ISOLATION LEVEL ...` is accepted; there is one connection, so the level changes nothing |
| `LATERAL` (4, 7 reactions) | expressions, aggregates, rows of one table and `VALUES` are recorded and equal (0.6.0); other forms are refused |
| `GENERATED ALWAYS AS` columns (11 reactions) | identity and `STORED` columns are recorded and equal |
| Partial constraints not working (4) | `CREATE UNIQUE INDEX ... WHERE` recorded and equal |
| Error codes missing from errors (3) | every error carries the SQLSTATE that real PostgreSQL returned in the recordings |
| "Different results between pg-mem and postgresql" | the reason this project scores every scenario against a recording of the real server |

The lesson taken from that tracker is the last line: an emulator's users find out late and one case at a time where
it differs. So every statement kind listed as supported here has recorded scenarios behind it, the held-out numbers
are published with their misses, and what is not covered raises instead of answering.
