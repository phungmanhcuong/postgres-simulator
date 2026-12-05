# How it works

## The pipeline

1. **Parameters** are written into the statement as PostgreSQL literals, the way psycopg2 does on the client.
2. The statement is **parsed as PostgreSQL** with sqlglot. What does not parse is a syntax error (42601).
3. A small **type inference** gives every expression its PostgreSQL type and, for `numeric`, its scale, from the
   table definitions the simulator keeps.
4. The tree is **rewritten** bottom-up where SQLite differs: division and modulo (errors on zero, integer or exact),
   casts (validation, rounding), date arithmetic, NULL ordering, `LIKE` escapes, text comparison on columns, and
   functions SQLite lacks, which are registered on the SQLite connection as Python functions.
5. The statement runs on **SQLite in memory**. `VARCHAR(n)`, numeric ranges and `SERIAL` are CHECK constraints and
   a sequence the simulator keeps.
6. **Rows are converted**: booleans, `Decimal` at the inferred scale, dates and timestamps.
7. SQLite's errors are **translated** to PostgreSQL's SQLSTATE and message; an error inside a transaction marks it
   failed until rollback.

## From real PostgreSQL to tests

A scenario is a list of statements (`tests/fixtures/scenarios`), run once on a real PostgreSQL 16 server through
psycopg 3 in its own schema, with the results recorded (`tests/fixtures/real`): rows as typed values, row counts,
SQLSTATE of errors. `tests/test_real.py` runs every scenario on a fresh simulated connection and compares.

Scenario files named `gemini_*` and `holdout_*` were written by Google Gemini, asked for SQL an emulator on another
engine is likely to get wrong. Each was scored once before the engine was changed for it; the held-out file was
scored once and the engine was not changed afterwards.
