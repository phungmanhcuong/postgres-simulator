# Getting started

## 1. Install

```bash
pip install "postgres-simulator @ git+https://github.com/phungmanhcuong/postgres-simulator"
```

## 2. Use it

```python
import postgres_simulator

conn = postgres_simulator.connect()          # arguments of a real driver (host, dbname, ...) are accepted and ignored
cur = conn.cursor()
cur.execute("CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT NOT NULL UNIQUE)")
cur.execute("INSERT INTO users (email) VALUES (%s) RETURNING id", ["ann@example.com"])
print(cur.fetchone())                        # (1,)
conn.commit()
```

Every `connect()` is a new, empty database.

## 3. Transactions

As with psycopg2, a transaction starts with the first statement and ends with `conn.commit()` or `conn.rollback()`;
`conn.autocommit = True` turns that off. After a statement fails inside a transaction every further statement raises
`InFailedSqlTransaction` (SQLSTATE 25P02) until `rollback()`. `CREATE TABLE` and the other DDL statements are part of
the transaction: a rollback removes the table again.

## 4. Errors

```python
try:
    cur.execute("INSERT INTO users (email) VALUES (%s)", ["ann@example.com"])
except postgres_simulator.IntegrityError as e:
    assert e.sqlstate == "23505"             # also e.pgcode
```

The classes follow DB-API (`IntegrityError`, `ProgrammingError`, `DataError`, ...); `postgres_simulator.errors` has
the specific ones (`UniqueViolation`, `UndefinedTable`, ...).

## 5. With SQLAlchemy or an ORM

Not supported: SQLAlchemy's PostgreSQL dialects ask the server's catalogs for types and versions, which this
simulator does not have. It is meant for code that uses a DB-API connection directly.

## Next

- What is covered: [reference](reference.md).
- How close it is to real PostgreSQL: [comparison](comparison.md).
- What is not simulated: [limits](limits.md).
