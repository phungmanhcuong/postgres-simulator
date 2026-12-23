<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img alt="postgres-simulator" src="docs/assets/logo-light.svg" width="420">
  </picture>
</p>

<p align="center"><em>A PostgreSQL-shaped DB-API connection without a server: SQL, types, transactions and SQLSTATE errors checked against recordings of real PostgreSQL 15, 16 and 17.</em></p>

<p align="center">
  <a href="https://github.com/phungmanhcuong/postgres-simulator/actions/workflows/tests.yml"><img src="https://github.com/phungmanhcuong/postgres-simulator/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <img src="https://img.shields.io/badge/python-3.10%20%7C%203.13%20%7C%203.14-3776AB?logo=python&logoColor=white" alt="Python 3.10 | 3.13 | 3.14">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="License: Apache-2.0"></a>
  <a href="https://github.com/astral-sh/ruff"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff"></a>
</p>

---

postgres-simulator gives your tests `connect()`, a connection and cursors that behave like a PostgreSQL driver's, with
no server behind them. Each statement is parsed as PostgreSQL, rewritten where SQLite would answer differently
(division, casts, NULL ordering, text case, dates), run on an in-memory SQLite database, and the rows are converted
to the Python types psycopg returns: `Decimal` with PostgreSQL's scale, `bool`, `date`, `datetime`, `UUID`, parsed
JSON. Savepoints, views, sequences, identity columns, `JSONB`, writable CTEs and `ON CONFLICT` are covered. Errors are
DB-API exceptions carrying PostgreSQL's SQLSTATE, and a failed statement aborts the transaction as PostgreSQL does.
Every behaviour in the test suite was recorded from real PostgreSQL 15, 16 and 17 servers.

## Highlights

| | |
|---|---|
| 🔌 **DB-API 2.0** | `connect()`, cursors, `%s` and `%(name)s` parameters, `rowcount`, `description`, `commit` / `rollback`, `autocommit` |
| 🎯 **Recorded from real PostgreSQL** | Scenarios run on PostgreSQL 15, 16 and 17 through psycopg, kept as fixtures; the tests replay every one |
| 🔢 **PostgreSQL's types** | `NUMERIC` results as `Decimal` with the scale PostgreSQL gives them, integer division, booleans, dates, timestamps with time zone, `UUID`, `JSONB` |
| 🧱 **PostgreSQL's SQL** | `RETURNING`, `ON CONFLICT`, writable CTEs, `DISTINCT ON`, `ROLLUP`, window functions, views, sequences, identity columns, `information_schema` |
| 🧯 **Its errors and transactions** | SQLSTATE on every error (`23505`, `23503`, `22P02`, ...), transactional DDL, savepoints, "current transaction is aborted" after a failure |
| 🚫 **No silent guesses** | A statement the rewriter does not cover raises `NotSimulated` |

## Installation

```bash
pip install "postgres-simulator @ git+https://github.com/phungmanhcuong/postgres-simulator@v0.6.0"
```

Python 3.10+. Dependencies: `sqlglot` and `tzdata` (time zones where the system has none).

## A 30-second example

<!-- file: examples/quickstart.py -->
```python
import postgres_simulator

conn = postgres_simulator.connect()                 # a new, empty database; no server
cur = conn.cursor()
cur.execute("CREATE TABLE accounts (id SERIAL PRIMARY KEY, owner TEXT NOT NULL UNIQUE, balance NUMERIC(10,2) DEFAULT 0)")
cur.execute("INSERT INTO accounts (owner, balance) VALUES (%s, %s), (%s, %s) RETURNING id", ["ann", 10.5, "bob", 3])
print(cur.fetchall())
conn.commit()

cur.execute("SELECT owner, balance, balance / 3 AS third FROM accounts ORDER BY id")
print(cur.fetchall())

try:
    cur.execute("INSERT INTO accounts (owner) VALUES (%s)", ["ann"])
except postgres_simulator.IntegrityError as e:
    print(type(e).__name__, e.sqlstate, "-", e)
try:
    cur.execute("SELECT 1")                         # PostgreSQL refuses everything until the transaction is rolled back
except postgres_simulator.Error as e:
    print(type(e).__name__, e.sqlstate)
conn.rollback()
cur.execute("SELECT count(*) FROM accounts")
print(cur.fetchone())
```

<!-- output: examples/quickstart.py -->
```text
[(1,), (2,)]
[('ann', Decimal('10.50'), Decimal('3.5000000000000000')), ('bob', Decimal('3.00'), Decimal('1.00000000000000000000'))]
UniqueViolation 23505 - duplicate key value violates unique constraint "accounts_owner_key"
InFailedSqlTransaction 25P02
(2,)
```

In pytest:

```python
import pytest
import postgres_simulator

@pytest.fixture()
def db():
    conn = postgres_simulator.connect()
    yield conn
    conn.close()
```

Pass the connection to the code under test where it would get one from psycopg2 or psycopg.

## pgvector

The pgvector extension (0.8.7) is simulated too: `CREATE EXTENSION vector`, the `vector`, `halfvec`, `sparsevec`
and `bit` types, the distance operators `<->`, `<#>`, `<=>`, `<+>`, `<~>` and `<%>`, the functions, `avg` and `sum`,
casts with arrays, and the checks of `CREATE INDEX ... USING hnsw | ivfflat`. Distances come out with the same float32
rounding as the real extension (fitted on 300 recorded pairs: every value equal to 12 significant digits). Indexes are
checked and kept, but every search is exact.

```python
import postgres_simulator

conn = postgres_simulator.connect()
cur = conn.cursor()
cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
cur.execute("CREATE TABLE items (id int PRIMARY KEY, embedding vector(3))")
cur.execute("INSERT INTO items VALUES (1, '[1,2,3]'), (2, '[4,5,6]'), (3, '[0.1,0.2,0.3]')")
cur.execute("SELECT id, embedding <-> '[1,1,1]' FROM items ORDER BY embedding <-> '[1,1,1]' LIMIT 2")
print(cur.fetchall())          # [(3, 1.3928388054657184), (1, 2.23606797749979)]
```

## PostgreSQL versions

`connect(version=...)` picks the version a connection behaves like: `"15"`, `"16"` or `"17"` (the default). Syntax
and functions a version does not have fail as they fail there; [versions](docs/versions.md) lists every difference,
each recorded on real PostgreSQL 15.20, 16.16 and 17.12. On a held-out file that no fix had seen, the simulator agreed with
the real server on 30 of 36 scenarios for 15, 26 for 16 and 28 for 17.

```python
conn = postgres_simulator.connect(version="15")
cur = conn.cursor()
cur.execute("SELECT * FROM (SELECT 1 AS x)")     # SyntaxError on 15: subquery in FROM must have an alias
```

## How it works

```mermaid
flowchart LR
    C["your code<br/>cursor.execute(sql, params)"] --> P["parse as PostgreSQL<br/>(sqlglot)"]
    P --> W["rewrite: division · casts · dates<br/>NULL order · text"]
    W --> S[("SQLite in memory")]
    S --> T["convert rows to PostgreSQL's<br/>Python types and scales"]
    T --> C
    R[("recordings of real PostgreSQL<br/>tests/fixtures/real")] -. "tests replay every scenario" .-> S
```

Details: [how it works](docs/how-it-works.md) and [what real PostgreSQL does](docs/real-findings.md).

## How close is it to real PostgreSQL?

<!-- scores -->
Held-out scenarios (40 scenarios, 357 statements; the engine was frozen before they were written and not changed after):

| | postgres-simulator |
|---|---|
| Scenarios that agree with real PostgreSQL | 29 of 40 |
| Statements with the same outcome (success, or the same error) | 93.6% |
| Statements with the same outcome and the same result | 92.4% |
<!-- /scores -->

> [!NOTE]
> The held-out file is SQL written to break an emulator: savepoints around failing upserts, views read after writable CTEs, `ROLLUP` feeding window functions. Version 0.1.0 agreed on 12 of 40 such scenarios, this version on 29 of 40 of a new file. It is still an emulation on another engine, not PostgreSQL: locking, isolation levels, triggers, functions and extensions other than pgvector are outside. What the held-out file found is listed in [limits](docs/limits.md).

## Documentation

| Guide | What is in it |
|---|---|
| [Getting started](docs/getting-started.md) | Install, first use, what to know before relying on it |
| [Reference](docs/reference.md) | Everything that is covered |
| [How it works](docs/how-it-works.md) | The engine, and how the recordings become tests |
| [Comparison](docs/comparison.md) | Agreement with real PostgreSQL, per scenario file, first run and now |
| [Real findings](docs/real-findings.md) | Behaviours of real PostgreSQL the recordings showed |
| [Versions](docs/versions.md) | What changes between PostgreSQL 15, 16 and 17, and how each is checked |
| [Limits](docs/limits.md) | What is not simulated or only approximate |
| [Stories](docs/stories.md) | Every test, as Given / When / Then: what the simulator is checked to do |
| [Related projects](docs/related.md) | pg-mem, PGlite and the test-server packages, and what was learned from them |

## Contributing

Issues and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md). Changes are listed in
[CHANGELOG.md](CHANGELOG.md).

## License

[Apache-2.0](LICENSE). Not affiliated with the project or company behind PostgreSQL; see [NOTICE](NOTICE).

More: [recipes](docs/recipes.md) (pytest fixtures, patching psycopg, settings, arrays, JSONB rows) · [migrating](docs/migrating.md) · [errors](docs/errors.md) · [FAQ](docs/faq.md)
