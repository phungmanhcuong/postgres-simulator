"""pytest fixtures, registered through the `pytest11` entry point when postgres-simulator is installed.

    def test_signup(postgres):
        cur = postgres.cursor()
        cur.execute("CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT UNIQUE)")

`postgres`: a new, empty connection per test (PostgreSQL 17; mark a test with `@pytest.mark.postgres_version("15")`
for another version), closed afterwards. `postgres_connect`: the `connect` function, to patch a driver with
`monkeypatch.setattr(psycopg, "connect", postgres_connect)`.
"""
import pytest


def pytest_configure(config):
    config.addinivalue_line("markers", "postgres_version(v): the PostgreSQL version of the `postgres` fixture (15, 16, 17)")


@pytest.fixture()
def postgres(request):
    from .dbapi import connect
    marker = request.node.get_closest_marker("postgres_version")
    conn = connect(version=marker.args[0]) if marker else connect()
    yield conn
    conn.close()


@pytest.fixture()
def postgres_connect():
    from .dbapi import connect
    return connect
