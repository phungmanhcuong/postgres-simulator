import postgres_simulator

conn = postgres_simulator.connect()                 # a new, empty database; no server
cur = conn.cursor()
cur.execute("CREATE TABLE accounts (id SERIAL PRIMARY KEY, owner TEXT NOT NULL UNIQUE, balance NUMERIC(10,2) DEFAULT 0)")
cur.execute("INSERT INTO accounts (owner, balance) VALUES (%s, %s), (%s, %s) RETURNING id", ["ann", 10.5, "bob", 3])
print(cur.fetchall())
conn.commit()

cur.execute("SELECT owner, balance, balance / 3 AS third FROM accounts ORDER BY id")
print(cur.fetchall())

try:
    cur.execute("INSERT INTO accounts (owner) VALUES (%s)", ["ann"])
except postgres_simulator.IntegrityError as e:
    print(type(e).__name__, e.sqlstate, "-", e)
try:
    cur.execute("SELECT 1")                         # PostgreSQL refuses everything until the transaction is rolled back
except postgres_simulator.Error as e:
    print(type(e).__name__, e.sqlstate)
conn.rollback()
cur.execute("SELECT count(*) FROM accounts")
print(cur.fetchone())
