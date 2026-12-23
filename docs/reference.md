# Reference

## Module

| Name | Meaning |
|---|---|
| `connect(dsn="", **kwargs)` | A connection to a new, empty database |
| `Connection.cursor()`, `.execute(sql, params)`, `.commit()`, `.rollback()`, `.close()`, `.autocommit` | as psycopg2; the connection is a context manager that commits or rolls back |
| `Connection.cursor(row_factory=dict_row)` | rows as dicts, as in psycopg 3; a psycopg2 `cursor_factory` named `RealDictCursor` or `DictCursor` does the same |
| `Cursor.execute(sql, params)`, `.executemany`, `.fetchone()`, `.fetchmany(n)`, `.fetchall()`, `.rowcount`, `.description` | as DB-API 2.0; iterating a cursor yields its rows; `description` carries PostgreSQL's type OID of each column |
| Parameters | `None`, `bool`, `int`, `float`, `Decimal`, `str`, `date`, `datetime`, `uuid.UUID`, a `list` (an array for `= ANY(%s)`), a `dict` or psycopg's `Json` / `Jsonb` wrapper (JSON) |
| `errors` | exception classes with `sqlstate` / `pgcode` |
| `paramstyle` | `pyformat`: `%s` with a sequence, `%(name)s` with a mapping |

## Statements

| Kind | Covered |
|---|---|
| `SELECT` | joins, subqueries (a scalar subquery with two rows is an error), CTEs, `UNION` / `INTERSECT` / `EXCEPT` with and without `ALL`, window functions, `GROUP BY` / `HAVING`, `ROLLUP` / `CUBE` / `GROUPING SETS` with `GROUPING()`, `FILTER`, `DISTINCT`, `DISTINCT ON`, `LIMIT` / `OFFSET` / `FETCH FIRST`, `(VALUES ...) AS v(a, b)`, `generate_series` over integers, row comparisons `(a, b) < (1, 2)` |
| `INSERT` | multi-row, `ON CONFLICT DO NOTHING` / `DO UPDATE` (also `ON CONSTRAINT name`), `RETURNING`, `DEFAULT` for an identity column, `OVERRIDING SYSTEM / USER VALUE` |
| `UPDATE`, `DELETE` | `RETURNING`, `UPDATE ... FROM`, `DELETE ... USING` |
| `WITH` | queries, and `INSERT` / `UPDATE` / `DELETE ... RETURNING` inside `WITH`: every part reads the rows as they were before the statement |
| Tables | `CREATE TABLE` (`IF NOT EXISTS`), `ALTER TABLE` (`ADD COLUMN`, `DROP COLUMN`, `RENAME COLUMN`), `DROP TABLE`, `TRUNCATE` (`RESTART IDENTITY`, `CASCADE`) |
| Indexes | `CREATE [UNIQUE] INDEX`, also partial (`WHERE ...`), `DROP INDEX` |
| Views | `CREATE VIEW`, `CREATE OR REPLACE VIEW` (PostgreSQL's rules for changing columns), `DROP VIEW`; read only |
| Sequences | `CREATE SEQUENCE` (`START`, `INCREMENT`), `DROP SEQUENCE`, `nextval`, `currval`, `setval`, `lastval`, `pg_get_serial_sequence` |
| Transactions | `BEGIN` / `START TRANSACTION`, `COMMIT` / `END`, `ROLLBACK` / `ABORT`, `SAVEPOINT`, `ROLLBACK TO SAVEPOINT`, `RELEASE SAVEPOINT` |

Names without quotes fold to lower case, as in PostgreSQL.

## Types

`SMALLINT`, `INTEGER`, `BIGINT`, `SERIAL` / `BIGSERIAL` and `GENERATED ALWAYS / BY DEFAULT AS IDENTITY` (with a
sequence that does not go back), `NUMERIC(p,s)`, `REAL`, `DOUBLE PRECISION`, `BOOLEAN`, `TEXT`, `VARCHAR(n)`, `DATE`,
`TIME`, `TIMESTAMP`, `TIMESTAMPTZ` (the session's time zone is UTC), `UUID`, `JSON`, `JSONB`, `BYTEA`. Constraints:
`PRIMARY KEY`, `NOT NULL`, `UNIQUE`, `DEFAULT`, `CHECK`, `FOREIGN KEY`, and the range of each numeric type.

| Python value returned | For |
|---|---|
| `int`, `float`, `bool`, `str` | integers, `REAL` / `DOUBLE PRECISION`, `BOOLEAN`, text |
| `Decimal` at PostgreSQL's scale, every digit kept | `NUMERIC` |
| `bytes` | `BYTEA` (`bytes`, `bytearray` and `memoryview` parameters are accepted) |
| `date`, `time`, `datetime`, `datetime` with UTC | `DATE`, `TIME`, `TIMESTAMP`, `TIMESTAMPTZ` |
| `timedelta` | intervals from `age` and timestamp differences |
| `uuid.UUID` | `UUID` |
| `dict`, `list` or a scalar | `JSON`, `JSONB` |
| `list` | `array_agg(...)`, `ARRAY[...]` |

## JSON

`->`, `->>`, `#>`, `#>>`, `@>`, `?`, `||`, `-`, `jsonb_set`, `jsonb_build_object`, `jsonb_build_array`, `to_jsonb`,
`jsonb_agg`, `jsonb_object_agg`, `row_to_json`, `jsonb_typeof`, `jsonb_array_length` and their `json_` forms. A
`jsonb` value is kept the way PostgreSQL keeps it: keys ordered by length then name, the last duplicate key wins.

## Behaviour covered

| Behaviour | Notes |
|---|---|
| Arithmetic | integer division truncates; `numeric` results carry PostgreSQL's scale (`7 / 2.0` is `3.5000000000000000`); `round` half away from zero for `numeric`, half to even for `double precision`; division by zero is an error |
| Casts | `'42'::int`, failures as `22P02`, `numeric` to `integer` rounding, `::varchar(n)` cutting, `::date` validation |
| Text | case-sensitive `LIKE` with backslash escapes, `ILIKE`, `~`, `||` with NULL, `concat`, `substring`, `position`, `left`, `right`, `lpad`, `split_part`, `string_agg`, `initcap` |
| `LATERAL` | expressions of the outer row, aggregates, the rows of one table with `WHERE`, `ORDER BY`, `LIMIT` or `DISTINCT`, and `VALUES`; anything else is refused |
| Binary | hex and escape input, `encode`, `decode`, `convert_from`, `convert_to`, `get_byte`, `substring`, `length`, `\|\|`, `md5`, `sha224` to `sha512` |
| Foreign keys | `ALTER TABLE ... ADD [CONSTRAINT name] FOREIGN KEY` checks the existing rows (not with `NOT VALID`); `DROP CONSTRAINT` |
| Dates | `date + integer`, `date - date`, intervals, `extract`, `date_trunc`, `to_char`, `age` |
| NULLs | last in ascending order, first in descending, `NULLS FIRST / LAST`, three-valued logic, `IS DISTINCT FROM` |
| Grouping | a column that is neither grouped nor aggregated is an error, unless the table's primary key is grouped |
| Result columns | named as PostgreSQL names them (`count`, `sum`, `?column?`, the alias) |

## SQLSTATE codes raised

`23505` unique, `23502` not null, `23503` foreign key, `23514` check, `22001` too long, `22003` out of range,
`22P02` invalid text for a type, `22012` division by zero, `22007` / `22008` dates, `42P01` unknown table, `42703`
unknown column, `42883` unknown function or operator, `42P07` duplicate table, `42601` syntax, `42803` grouping,
`25P02` failed transaction, `0A000` not simulated, `21000` a subquery or an upsert touching a row twice, `42804`
types that cannot be matched, `42P10` `DISTINCT ON` / `ON CONFLICT` without a match, `428C9` identity column, `3B001`
unknown savepoint, `2BP01` an object others depend on, `42P16` a view's columns, `55000` `currval` / `lastval` before
`nextval`, `22023` invalid argument.
