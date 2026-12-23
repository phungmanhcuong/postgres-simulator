# FAQ

## Is it a drop-in for psycopg?

For the DB-API part: `connect`, `cursor`, `execute` with `%s` and `%(name)s` parameters, `executemany`, `fetch*`,
`rowcount`, `description`, `commit`, `rollback`, context managers, the exception classes with `.sqlstate`. Patch
`psycopg.connect` with it ([recipes](recipes.md)).

## Which PostgreSQL versions?

15, 16 and 17 (default): `connect(version="15")` ([versions](versions.md)).

## Can two connections share a database?

No: each `connect()` is its own database. Code that opens several connections to one database needs a real server.

## Why does every statement fail after an error?

PostgreSQL aborts the transaction on an error (25P02 until ROLLBACK); the simulator does the same.

## Are big numerics exact?

Yes, since 0.6.0: a column declared with more than 15 digits, a `NUMERIC` without precision, a long literal and every
quotient keep every digit. A function that cannot do so refuses the value instead of rounding it ([limits](limits.md)).
