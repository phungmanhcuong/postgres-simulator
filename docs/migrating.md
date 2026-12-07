# Migrating from a PostgreSQL container or a mock

| Before | postgres-simulator |
|---|---|
| `docker run postgres:17` or testcontainers in CI, then `psycopg.connect(dsn)` | the `postgres` fixture, or `monkeypatch.setattr(psycopg, "connect", postgres_connect)` ([recipes](recipes.md)) |
| waiting for the server; a database or schema per test | `connect()` gives a new, empty database at once |
| `sqlite3` standing in for PostgreSQL | PostgreSQL's types, SQLSTATE codes, transaction rules (25P02 after an error) per version 15, 16, 17 |
| a mocked cursor returning fixed rows | real SQL: CTEs, window functions, JSONB, MERGE, ON CONFLICT, arrays, pgvector |

Keep a real server for what is not simulated ([limits](limits.md)): triggers and functions, `COPY`, schemas,
system catalogs, full-text search, several connections sharing one database.
