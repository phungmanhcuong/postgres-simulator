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

Not beyond about 15 significant digits: such values become approximate (PostgreSQL keeps every digit). Keep a real
server for arithmetic that needs more ([limits](limits.md)).
