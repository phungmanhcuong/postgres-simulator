"""What 0.6.0 added, as application code meets it, written as stories (mockkit): Given / When / Then. The recordings in
tests/fixtures compare the same features with real PostgreSQL statement by statement."""
from decimal import Decimal

import pytest
from mockkit.story import feature

import postgres_simulator

pytestmark = feature("Keys, LATERAL, bytea and long numerics")


@pytest.fixture
def cur():
    return postgres_simulator.connect().cursor()


def shop(cur):
    cur.execute("CREATE TABLE customers (id INT PRIMARY KEY, name TEXT)")
    cur.execute("CREATE TABLE orders (id INT PRIMARY KEY, customer_id INT, amount INT)")
    cur.execute("INSERT INTO customers VALUES (1, 'ann'), (2, 'bob')")
    cur.execute("INSERT INTO orders VALUES (1, 1, 10), (2, 1, 30), (3, 2, 20)")


def ask(cur, sql, params=None):
    cur.execute(sql, params)
    return cur.fetchall()


def test_a_migration_adds_a_foreign_key(story, cur):
    """A migration that adds a key to a table with rows protects it from then on."""
    story.given("customers and their orders, with no key between them")
    shop(cur)

    with story.when("a migration adds the key, and an order for an unknown customer is written"):
        cur.execute("ALTER TABLE orders ADD CONSTRAINT orders_customer FOREIGN KEY (customer_id) REFERENCES customers (id)")
    with story.when("an order for a customer who does not exist is written") as wrong:
        cur.execute("INSERT INTO orders VALUES (4, 99, 5)")

    with story.then("the order is refused with 23503"):
        assert wrong.raised(postgres_simulator.IntegrityError)
        assert wrong.error.sqlstate == "23503"


def test_changing_a_parent_table_keeps_its_children(story, cur):
    """ALTER TABLE on a parent never deletes child rows, even with ON DELETE CASCADE."""
    story.given("orders that are deleted with their customer")
    shop(cur)
    cur.execute("ALTER TABLE orders ADD FOREIGN KEY (customer_id) REFERENCES customers (id) ON DELETE CASCADE")

    with story.when("a column of customers changes its type"):
        cur.execute("ALTER TABLE customers ALTER COLUMN name TYPE VARCHAR(50)")

    with story.then("all three orders are still there"):
        assert ask(cur, "SELECT count(*) FROM orders") == [(3,)]


@pytest.mark.parametrize("sql, rows", [
    ("SELECT c.name, o.amount FROM customers c CROSS JOIN LATERAL (SELECT amount FROM orders WHERE customer_id = c.id "
     "ORDER BY amount DESC LIMIT 1) o ORDER BY 1", [("ann", 30), ("bob", 20)]),
    ("SELECT c.name, s.total FROM customers c, LATERAL (SELECT sum(amount) AS total FROM orders WHERE customer_id = c.id) s "
     "ORDER BY 1", [("ann", 40), ("bob", 20)]),
    ("SELECT v.k FROM customers c, LATERAL (VALUES (c.id), (c.id * 10)) AS v(k) ORDER BY 1", [(1,), (2,), (10,), (20,)]),
    ("SELECT * FROM customers c JOIN LATERAL (SELECT o.amount FROM orders o JOIN customers k ON k.id = o.customer_id "
     "WHERE k.id = c.id ORDER BY o.amount LIMIT 1) x ON true ORDER BY 1", [(1, "ann", 10), (2, "bob", 20)]),
], ids=["largest order", "total", "values", "a join, read with *"])
def test_lateral_runs_once_per_outer_row(story, cur, sql, rows):
    """A LATERAL subquery sees the row it is joined to."""
    story.given("ann with orders of 10 and 30, and bob with one of 20")
    shop(cur)

    with story.when("the query runs"):
        got = ask(cur, sql)

    with story.then("each customer gets the rows of their own orders"):
        assert got == rows


@pytest.mark.parametrize("inner", [
    "SELECT customer_id, sum(amount) FROM orders WHERE customer_id = c.id GROUP BY customer_id",
    "SELECT o.id FROM orders o JOIN customers k ON k.id = o.customer_id WHERE k.id > c.id",
    "SELECT row_number() OVER (ORDER BY amount) FROM orders WHERE customer_id = c.id",
    "SELECT sum(amount) FROM orders WHERE customer_id = c.id LIMIT 1",
    "SELECT DISTINCT amount FROM orders WHERE customer_id = c.id LIMIT 1",
], ids=["group by", "join", "window", "limited aggregate", "limited distinct"])
def test_a_lateral_it_cannot_run_is_refused(story, cur, inner):
    """An unsupported LATERAL raises instead of giving wrong rows."""
    story.given("customers and orders")
    shop(cur)

    with story.when("a form that is not simulated is used") as query:
        cur.execute(f"SELECT * FROM customers c, LATERAL ({inner}) x")

    with story.then("NotSimulated is raised"):
        assert query.raised(postgres_simulator.NotSimulated)


def test_bytes_go_in_and_come_back(story, cur):
    """A file's bytes, zero bytes included, are stored and found again."""
    story.given("a table of files")
    cur.execute("CREATE TABLE files (id INT PRIMARY KEY, body BYTEA DEFAULT '\\x00')")

    with story.when("one file is written as bytes and one takes the default"):
        cur.execute("INSERT INTO files VALUES (%s, %s)", [1, b"\x00\xff%s"])
        cur.execute("INSERT INTO files (id) VALUES (2)")

    with story.then("the same bytes are read, and can be searched for"):
        assert ask(cur, "SELECT body FROM files ORDER BY id") == [(b"\x00\xff%s",), (b"\x00",)]
        assert ask(cur, "SELECT id FROM files WHERE body = %s", [bytearray(b"\x00\xff%s")]) == [(1,)]


@pytest.mark.parametrize("sql, code", [
    ("SELECT decode('a', 'hex')", "22023"), ("SELECT decode('*', 'base64')", "22023"),
    ("SELECT '\\x01'::bytea::int", "42846"), ("SELECT 5::bytea", "42846"),
    ("SELECT get_byte('\\x01'::bytea, 7)", "2202E"), ("SELECT convert_from('\\xff'::bytea, 'UTF8')", "22021"),
    ("SELECT convert_from('\\x41'::bytea, 'nope')", "22023"), ("SELECT substring('\\x01'::bytea FROM 1 FOR -1)", "22011"),
    ("SELECT min('\\x01'::bytea)", "42883"),
])
def test_wrong_bytes_give_postgresql_errors(story, cur, sql, code):
    """Malformed binary input fails with PostgreSQL's SQLSTATE."""
    story.given("a connection")

    with story.when("the statement runs") as query:
        cur.execute(sql)

    with story.then(f"it fails with {code}"):
        assert query.raised(postgres_simulator.Error)
        assert query.error.sqlstate == code


def test_a_large_balance_keeps_every_cent(story, cur):
    """Money beyond 15 digits is added without rounding."""
    story.given("an account with 20 digits before the point")
    cur.execute("CREATE TABLE accounts (id INT PRIMARY KEY, balance NUMERIC(30,2))")
    cur.execute("INSERT INTO accounts VALUES (1, 12345678901234567890.10), (2, 5)")

    with story.when("one cent is added"):
        cur.execute("UPDATE accounts SET balance = balance + 0.01 WHERE id = 1")

    with story.then("the balance, the total and the order are exact"):
        assert ask(cur, "SELECT balance FROM accounts WHERE id = 1") == [(Decimal("12345678901234567890.11"),)]
        assert ask(cur, "SELECT sum(balance) FROM accounts") == [(Decimal("12345678901234567895.11"),)]
        assert ask(cur, "SELECT id FROM accounts ORDER BY balance") == [(2,), (1,)]
        assert ask(cur, "SELECT id FROM accounts WHERE balance IN (SELECT 5)") == [(2,)]
        assert ask(cur, "SELECT count(DISTINCT balance), sum(DISTINCT balance) FROM accounts WHERE id = 2") == [(1, Decimal("5.00"))]
        assert ask(cur, "SELECT balance * 2.0::float8 FROM accounts WHERE id = 2") == [(10.0,)]
        assert ask(cur, "SELECT id FROM accounts WHERE balance = 5.0::float8") == [(2,)]


def test_a_long_number_is_never_rounded_silently(story, cur):
    """A function that cannot keep 20 digits refuses the value."""
    story.given("a number of 20 digits")
    cur.execute("CREATE TABLE n (v NUMERIC(30,2))")
    cur.execute("INSERT INTO n VALUES (12345678901234567890.10)")

    with story.when("it is summed in a window") as query:
        cur.execute("SELECT sum(v) OVER () FROM n")

    with story.then("NotSimulated is raised"):
        assert query.raised(postgres_simulator.NotSimulated)


def test_long_numbers_go_into_narrow_columns_as_a_cast_would(story, cur):
    """Copying from a wide column into an integer column rounds, and refuses what does not fit."""
    story.given("a wide column with 2.5 and a value too large for an integer")
    cur.execute("CREATE TABLE wide (id INT, v NUMERIC(30,2))")
    cur.execute("CREATE TABLE small (id INT, v INT)")
    cur.execute("INSERT INTO wide VALUES (1, 2.5), (2, 12345678901234567890)")

    with story.when("the small value is copied"):
        cur.execute("INSERT INTO small SELECT id, v FROM wide WHERE id = 1")
        copied = ask(cur, "SELECT v FROM small")
    with story.when("the large one is copied") as large:
        cur.execute("INSERT INTO small (id, v) SELECT id, v FROM wide WHERE id = 2")

    with story.then("the first is rounded to 3 and the second fails with 22003"):
        assert copied == [(3,)]
        assert large.raised(postgres_simulator.Error)
        assert large.error.sqlstate == "22003"
