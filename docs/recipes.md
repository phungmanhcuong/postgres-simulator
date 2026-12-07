# Recipes

Every Python block on this page runs in the test suite (`tests/test_docs.py`).

## pytest fixtures

Installing the package registers `postgres` (a new, empty connection per test, PostgreSQL 17 unless the test is
marked `@pytest.mark.postgres_version("15")` or `"16"`) and `postgres_connect` (the `connect` function).

```python
import pytest


def test_email_is_unique(postgres):
    cur = postgres.cursor()
    cur.execute("CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT NOT NULL UNIQUE)")
    cur.execute("INSERT INTO users (email) VALUES (%s)", ["ann@example.com"])
    with pytest.raises(Exception) as err:
        cur.execute("INSERT INTO users (email) VALUES (%s)", ["ann@example.com"])
    assert err.value.sqlstate == "23505"


@pytest.mark.postgres_version("15")
def test_on_postgres_15(postgres):
    cur = postgres.cursor()
    cur.execute("SHOW server_version")
    assert cur.fetchone()[0].startswith("15.")
```

## Code that calls `psycopg.connect` itself

```python
import pytest

psycopg = pytest.importorskip("psycopg")


def count_users(dsn: str) -> int:                # the code under test
    with psycopg.connect(dsn) as conn:
        cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS users (id INT PRIMARY KEY)")
        cur.execute("SELECT count(*) FROM users")
        return cur.fetchone()[0]


def test_count_users(monkeypatch, postgres_connect):
    monkeypatch.setattr(psycopg, "connect", postgres_connect)
    assert count_users("postgresql://app@db.internal/shop") == 0
```

## Session settings

`SET`, `SET LOCAL`, `RESET`, `SHOW`, `current_setting` and `set_config` check values as the server does.

```python
import postgres_simulator

conn = postgres_simulator.connect()
cur = conn.cursor()
cur.execute("SET statement_timeout = 5000")
cur.execute("SHOW statement_timeout")
assert cur.fetchone() == ("5s",)
cur.execute("SET LOCAL work_mem = '64MB'")          # until the transaction ends
conn.commit()
cur.execute("SELECT current_setting('work_mem')")
assert cur.fetchone() == ("4MB",)
try:
    cur.execute("SET work_mem = 10")
except postgres_simulator.Error as e:
    assert e.sqlstate == "22023"                     # 10 kB is outside the valid range
    conn.rollback()
```

## Arrays

```python
import postgres_simulator

cur = postgres_simulator.connect().cursor()
cur.execute("CREATE TABLE posts (id INT PRIMARY KEY, tags TEXT[] NOT NULL)")
cur.execute("INSERT INTO posts VALUES (1, ARRAY['db', 'sql']), (2, '{web}')")
cur.execute("SELECT id, tags[1] FROM posts WHERE tags @> ARRAY['sql']")
assert cur.fetchall() == [(1, "db")]
cur.execute("SELECT array_append(tags, 'x') FROM posts WHERE 'web' = ANY(tags)")
assert cur.fetchone() == (["web", "x"],)
```

## One row per element of a JSONB array

```python
import postgres_simulator

cur = postgres_simulator.connect().cursor()
cur.execute("CREATE TABLE orders (id INT PRIMARY KEY, doc JSONB)")
cur.execute("""INSERT INTO orders VALUES (1, '{"items": [{"sku": "a", "n": 2}, {"sku": "b", "n": 1}]}'),
                                        (2, '{"items": []}')""")
cur.execute("SELECT o.id, e->>'sku' FROM orders o, jsonb_array_elements(o.doc->'items') AS e ORDER BY 1, 2")
assert cur.fetchall() == [(1, "a"), (1, "b")]
cur.execute("""SELECT o.id, count(e) FROM orders o
               LEFT JOIN LATERAL jsonb_array_elements(o.doc->'items') e ON true GROUP BY o.id ORDER BY o.id""")
assert cur.fetchall() == [(1, 2), (2, 0)]
```
