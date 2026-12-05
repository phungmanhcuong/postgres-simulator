# What real PostgreSQL does

Behaviours found in the recordings that an emulation on another engine gets wrong unless it handles them.

| Statement | Real PostgreSQL 16 |
|---|---|
| `CREATE TABLE` then `ROLLBACK` | the table is gone: DDL is transactional |
| any statement after a failed one, before `ROLLBACK` | SQLSTATE 25P02, also for `SELECT 1`; `COMMIT` then acts as a rollback |
| `SELECT 7 / 2`, `7 / 2.0`, `1.0 / 2` | `3`, `3.5000000000000000` (16 digits), `0.50000000000000000000` (20 digits: the scale grows for quotients below 1) |
| `avg` of an integer column | `numeric` with 16 digits after the point |
| `sum` of a `bigint` column | `numeric`; of an `integer` column, `bigint` |
| `round(2.5)` / `round(2.5::double precision)` | `3` / `2` (half to even for floats); `round(double precision, integer)` does not exist |
| `CAST(2.5::numeric AS integer)` / of a double | `3` / `2` |
| `extract(year from d)` | `numeric`, not an integer |
| `date_trunc('month', a_date)` | a timestamp with time zone |
| `'a' || NULL` / `concat('a', NULL)` | NULL / `a` |
| `ORDER BY x` with NULLs | NULLs last; first with `DESC` |
| `email LIKE 'A%'` | case-sensitive; a backslash escapes `%` and `_` without an `ESCAPE` clause |
| a `SERIAL` column after a failed insert, or after rows with explicit ids | the failed insert used a number; explicit ids do not move the sequence, so a later insert can collide |
| `INSERT ... VALUES (32768)` into `SMALLINT`, `1000.00` into `NUMERIC(5,2)` | SQLSTATE 22003 |
| a text column compared with a number, `text + 5` | SQLSTATE 42883: no such operator |
| `SELECT label, count(*) ... GROUP BY amt` | SQLSTATE 42803 |
| `age(DATE '2024-03-01', DATE '2024-01-15')` | 1 month 17 days: the days come from the earlier month |
