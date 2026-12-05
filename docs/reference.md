# Reference

## Module

| Name | Meaning |
|---|---|
| `connect(dsn="", **kwargs)` | A connection to a new, empty database |
| `Connection.cursor()`, `.execute(sql, params)`, `.commit()`, `.rollback()`, `.close()`, `.autocommit` | as psycopg2; the connection is a context manager that commits or rolls back |
| `Cursor.execute(sql, params)`, `.executemany`, `.fetchone()`, `.fetchmany(n)`, `.fetchall()`, `.rowcount`, `.description` | as DB-API 2.0; iterating a cursor yields its rows |
| `errors` | exception classes with `sqlstate` / `pgcode` |
| `paramstyle` | `pyformat`: `%s` with a sequence, `%(name)s` with a mapping |

## Statements

`SELECT` with joins, subqueries, CTEs, `UNION` / `INTERSECT` / `EXCEPT`, window functions, `GROUP BY` / `HAVING`,
`FILTER`, `DISTINCT`, `LIMIT` / `OFFSET`; `INSERT` (multi-row, `ON CONFLICT DO NOTHING` / `DO UPDATE`, `RETURNING`),
`UPDATE`, `DELETE` (both with `RETURNING`); `CREATE TABLE` (`IF NOT EXISTS`), `CREATE [UNIQUE] INDEX`, `ALTER TABLE`
(`ADD COLUMN`, `DROP COLUMN`, `RENAME COLUMN`), `DROP TABLE`, `TRUNCATE`; `BEGIN`, `COMMIT`, `ROLLBACK`.

## Types

`SMALLINT`, `INTEGER`, `BIGINT`, `SERIAL` / `BIGSERIAL` (with a sequence that does not go back), `NUMERIC(p,s)`,
`REAL`, `DOUBLE PRECISION`, `BOOLEAN`, `TEXT`, `VARCHAR(n)`, `DATE`, `TIMESTAMP`. Constraints: `PRIMARY KEY`,
`NOT NULL`, `UNIQUE`, `DEFAULT`, `CHECK`, `FOREIGN KEY`, and the range of each numeric type.

## Behaviour covered

| Behaviour | Notes |
|---|---|
| Arithmetic | integer division truncates; `numeric` results carry PostgreSQL's scale (`7 / 2.0` is `3.5000000000000000`); `round` half away from zero for `numeric`, half to even for `double precision`; division by zero is an error |
| Casts | `'42'::int`, failures as `22P02`, `numeric` to `integer` rounding, `::varchar(n)` cutting, `::date` validation |
| Text | case-sensitive `LIKE` with backslash escapes, `ILIKE`, `~`, `||` with NULL, `concat`, `substring`, `position`, `left`, `right`, `lpad`, `split_part`, `string_agg`, `initcap` |
| Dates | `date + integer`, `date - date`, intervals, `extract`, `date_trunc`, `to_char`, `age` |
| NULLs | last in ascending order, first in descending, `NULLS FIRST / LAST`, three-valued logic, `IS DISTINCT FROM` |
| Grouping | a column that is neither grouped nor aggregated is an error, unless the table's primary key is grouped |
| Result columns | named as PostgreSQL names them (`count`, `sum`, `?column?`, the alias) |

## SQLSTATE codes raised

`23505` unique, `23502` not null, `23503` foreign key, `23514` check, `22001` too long, `22003` out of range,
`22P02` invalid text for a type, `22012` division by zero, `22007` / `22008` dates, `42P01` unknown table, `42703`
unknown column, `42883` unknown function or operator, `42P07` duplicate table, `42601` syntax, `42803` grouping,
`25P02` failed transaction, `0A000` not simulated.
