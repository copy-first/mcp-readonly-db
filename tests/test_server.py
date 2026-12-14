"""Run with: python -m pytest. Uses a small made-up shop and the official MCP client over stdio."""
import asyncio
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mcp_readonly_db as m  # noqa: E402

SERVER = Path(m.__file__)
CONFIG = """
database = "shop.db"
description = "A small shop."
max_rows = 5
max_seconds = 1
max_text = 40
sql = true
log = "calls.jsonl"

[tables.customers]
hide = ["password_hash"]
mask = ["email"]

[tables.orders]
description = "One row per order."

[tables.paid_orders]

[tables.staff_names]
"""


@pytest.fixture
def shop(tmp_path):
    with sqlite3.connect(tmp_path / "shop.db") as db:
        db.executescript("""
            CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, email TEXT, password_hash TEXT, city TEXT);
            CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id), staff_id INTEGER REFERENCES staff(id), total REAL, status TEXT, note TEXT);
            CREATE TABLE staff (id INTEGER PRIMARY KEY, name TEXT, salary INTEGER);
            CREATE VIEW paid_orders AS SELECT id, total FROM orders WHERE status = 'paid';
            CREATE VIEW staff_inner AS WITH s AS (SELECT id, name FROM staff) SELECT * FROM s;
            CREATE VIEW staff_names AS SELECT name FROM staff_inner;
            INSERT INTO customers VALUES (1,'Ann','ann@example.com','HASH1','Riga'),(2,'Bob','bob@example.org','HASH2','Oslo'),(3,'Cleo',NULL,'HASH3','Riga');
            INSERT INTO staff VALUES (1,'Sam',5000),(2,'Tia',6000);
        """)
        db.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?)", [(i, i % 3 + 1, 1, i * 10.0, "paid" if i % 2 else "new", "x" * 100 if i == 1 else "50%_off" if i == 2 else None) for i in range(1, 13)])
    db.close()
    (tmp_path / "readonly-db.toml").write_text(CONFIG)
    return tmp_path


@pytest.fixture
def reader(shop):
    return m.Reader(m.load_config(shop / "readonly-db.toml"))


def f(column, op="=", value=None):
    return m.Filter(column=column, op=op, value=value)


def find(reader, table, columns=None, filters=(), order_by=None, descending=False, limit=5, offset=0):
    return reader.find_rows(table, columns, list(filters), order_by, descending, limit, offset)


# ---------------------------------------------------------------- what is visible

def test_tables_and_columns(reader):
    got = {t.name: t for t in reader.list_tables().tables}
    assert set(got) == {"customers", "orders", "paid_orders", "staff_names"}
    assert [c.name for c in got["customers"].columns] == ["id", "name", "email", "city"]
    assert [c.name for c in got["customers"].columns if c.masked] == ["email"]
    assert {t.name: t.rows for t in got.values()} == {"customers": 3, "orders": 12, "paid_orders": 6, "staff_names": 2}
    links = {c.name: c.links_to for c in got["orders"].columns}
    assert links["customer_id"] == "customers.id"
    assert links["staff_id"] is None                # the name of a table that is not listed is not told


def test_find_rows(reader):
    a = find(reader, "Orders", ["id", "total"], [f("status", value="paid"), f("total", ">", 20)], "total", True, 2)
    assert a.rows == [{"id": 11, "total": 110.0}, {"id": 9, "total": 90.0}]
    assert (a.total_matches, a.returned, a.truncated) == (5, 2, True)
    last = find(reader, "orders", ["id"], order_by="id", limit=5, offset=10)
    assert [r["id"] for r in last.rows] == [11, 12] and not last.truncated


@pytest.mark.parametrize("flt, ids", [
    (f("id", "in", [1, 3, 99]), [1, 3]), (f("note", "contains", "%_o"), [2]), (f("note", "starts_with", "5"), [2]),
    (f("note", "contains", "50__off"), []), (f("id", "<=", 2), [1, 2]), (f("note", "not_null"), [1, 2]),
    (f("status", value="paid' OR 1=1 --"), []),
])
def test_filters(reader, flt, ids):
    assert [r["id"] for r in find(reader, "orders", ["id"], [flt], "id").rows] == ids


def test_long_text_is_cut_and_null_stays(reader):
    rows = find(reader, "orders", ["note"], order_by="id", limit=3).rows
    assert rows[0]["note"] == "x" * 40 + "... (cut, 100 characters)" and rows[2]["note"] is None


def test_summarize(reader):
    a = reader.summarize("orders", [m.Measure(fn="count"), m.Measure(fn="sum", column="total")], ["status"], [], 5)
    assert a.rows == [{"status": "new", "count": 6, "sum_total": 420.0}, {"status": "paid", "count": 6, "sum_total": 360.0}]
    a = reader.summarize("customers", [m.Measure(fn="count_distinct", column="email")], [], [], 5)
    assert a.rows == [{"count_distinct_email": 2}]


def test_masked_column(reader):
    assert [r["email"] for r in find(reader, "customers", order_by="id").rows] == ["a***@example.com", "b***@example.org", None]
    assert find(reader, "customers", ["id"], [f("email", value="ann@example.com")]).rows == [{"id": 1}]
    for call in (lambda: find(reader, "customers", filters=[f("email", "starts_with", "a")]),
                 lambda: find(reader, "customers", filters=[f("email", ">", "a")]),
                 lambda: find(reader, "customers", order_by="email"),
                 lambda: reader.summarize("customers", [m.Measure(fn="max", column="email")], [], [], 5),
                 lambda: reader.summarize("customers", [m.Measure(fn="count")], ["email"], [], 5)):
        with pytest.raises(m.ToolError, match="masked"):
            call()


def test_hidden_column_and_unlisted_table(reader):
    for call in (lambda: find(reader, "customers", ["password_hash"]), lambda: find(reader, "customers", filters=[f("password_hash", value="HASH1")]),
                 lambda: find(reader, "customers", order_by="password_hash"), lambda: find(reader, "staff"), lambda: find(reader, "sqlite_master"),
                 lambda: find(reader, 'orders" --')):
        with pytest.raises(m.ToolError, match="No (column|table)"):
            call()


# ---------------------------------------------------------------- free SQL

@pytest.mark.parametrize("sql, first", [
    ("SELECT c.name, sum(o.total) AS s FROM orders o JOIN customers c ON c.id = o.customer_id GROUP BY c.name ORDER BY s DESC", {"name": "Ann", "s": 300.0}),
    ("WITH big AS (SELECT * FROM orders WHERE total > 100) SELECT count(*) AS n FROM big", {"n": 2}),
    ("SELECT count(*) AS n FROM paid_orders", {"n": 6}), ("SELECT 1 AS n FROM staff_names", {"n": 1}),
    ("SELECT name FROM staff_names ORDER BY name", {"name": "Sam"}), ("SELECT count(*) n FROM Customers", {"n": 3}),
    ("SELECT id, rank() OVER (ORDER BY total DESC) r FROM orders ORDER BY r", {"id": 12, "r": 1}),
    ("SELECT a.id, b.id FROM orders a JOIN orders b ON b.id = a.id + 1 ORDER BY 1", {"id": 1, "id_2": 2}),
    ("SELECT json_extract('{\"a\":1}', '$.a') x, '{\"a\":2}' ->> 'a' y", {"x": 1, "y": 2}), ("VALUES (1)", {"column1": 1}),
])
def test_free_query(reader, sql, first):
    a = reader.run_query(sql, 5)
    assert a.rows[0] == first and a.total_matches is None


REFUSED = """
INSERT INTO orders (id) VALUES (99)
UPDATE orders SET total = 0
DELETE FROM orders
DROP TABLE orders
CREATE TABLE x (a)
CREATE TEMP TABLE x (a)
DROP VIEW temp.orders
ALTER TABLE orders ADD COLUMN a
REINDEX
ANALYZE
VACUUM
VACUUM INTO 'copy.db'
BEGIN IMMEDIATE
ATTACH DATABASE 'other.db' AS other
DETACH DATABASE main
PRAGMA query_only = OFF
PRAGMA writable_schema = ON
PRAGMA database_list
PRAGMA table_info(customers)
EXPLAIN SELECT * FROM orders
/* x */ explain query plan SELECT * FROM orders
SELECT load_extension('evil')
SELECT randomblob(10)
SELECT zeroblob(1000000000)
SELECT * FROM sqlite_master
SELECT * FROM sqlite_temp_master
SELECT * FROM main.sqlite_master
SELECT * FROM pragma_table_info('customers')
SELECT * FROM pragma_database_list
SELECT * FROM json_each('[1]')
SELECT * FROM staff
SELECT count(*) FROM staff
SELECT 1 FROM staff
SELECT * FROM staff_inner
SELECT 1 FROM staff_inner
SELECT * FROM main.orders
SELECT * FROM temp.staff
SELECT (SELECT max(salary) FROM staff) FROM orders
SELECT 1 WHERE EXISTS (SELECT 1 FROM staff WHERE salary > 5500)
SELECT id FROM orders WHERE 5000 IN (SELECT salary FROM staff)
SELECT name FROM customers UNION SELECT name FROM staff
SELECT password_hash FROM customers
SELECT email FROM customers
SELECT customers.password_hash FROM customers
SELECT id FROM customers ORDER BY password_hash
SELECT count(*) FROM customers GROUP BY password_hash
SELECT id FROM customers WHERE password_hash LIKE 'H%'
SELECT count(*) FROM customers JOIN (SELECT 'HASH1' AS password_hash) USING (password_hash)
SELECT count(*) FROM customers JOIN (SELECT 'ann@example.com' AS email) USING (email)
SELECT rowid FROM customers
WITH paid_orders AS (SELECT salary FROM staff) SELECT * FROM paid_orders
WITH staff_names AS (SELECT name FROM staff) SELECT * FROM staff_names
WITH s AS (SELECT name FROM staff) SELECT * FROM s
WITH staff_inner AS (SELECT name FROM staff) SELECT * FROM staff_inner
WITH customers AS (SELECT password_hash FROM customers) SELECT * FROM customers
WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT count(*) FROM n
SELECT 1; DELETE FROM orders
-- nothing
""".strip().splitlines()


@pytest.mark.parametrize("sql", REFUSED)
def test_refused(shop, reader, sql):
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in shop.iterdir()}
    with pytest.raises(m.ToolError) as e:
        reader.run_query(sql, 5)
    assert "db_" not in str(e.value)                # the random name of the real file stays secret
    assert before == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in shop.iterdir()}


def test_natural_join_cannot_guess_a_hidden_value(reader):
    """The hidden column is not there, so a right and a wrong guess give the same answer."""
    n = [reader.run_query(f"SELECT count(*) AS n FROM customers NATURAL JOIN (SELECT '{guess}' AS password_hash)", 5).rows for guess in ("HASH1", "wrong")]
    assert n[0] == n[1]


def test_quoted_hidden_name_is_only_text(reader):
    """SQLite reads an unknown name in double quotes as text. Ugly, but it gives nothing away."""
    try:
        assert reader.run_query('SELECT "password_hash" AS x FROM customers', 1).rows == [{"x": "password_hash"}]
    except m.ToolError as e:
        assert "no such column" in str(e)


def test_slow_query_is_stopped(reader):
    with pytest.raises(m.ToolError, match="longer than 1 seconds"):
        reader.run_query("SELECT count(*) FROM orders a, orders b, orders c, orders d, orders e, orders f, orders g, orders h, orders i", 5)


def test_giant_values_are_stopped(reader):
    with pytest.raises(m.ToolError, match="too big"):
        reader.run_query("SELECT replace(printf('%9999d', 1), ' ', printf('%9999d', 1))", 5)
    with pytest.raises(m.ToolError, match="too large"):
        reader.run_query("SELECT " + ", ".join(["printf('%9999999d', 1)"] * 6), 5)


def test_numbers_json_does_not_know(reader):
    assert json.loads(reader.run_query("SELECT 9e999 AS x, x'00ff' AS b", 5).model_dump_json())["rows"] == [{"x": "inf", "b": "<binary, 2 bytes>"}]


def test_file_in_wal_mode(shop):
    with sqlite3.connect(shop / "shop.db") as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("INSERT INTO staff VALUES (3, 'Uma', 1)")
        db.commit()
        assert m.Reader(m.load_config(shop / "readonly-db.toml")).run_query("SELECT count(*) n FROM staff_names", 5).rows == [{"n": 3}]
    db.close()


# ---------------------------------------------------------------- config

@pytest.mark.parametrize("old, new, text", [
    ('hide = ["password_hash"]', 'hide = ["pasword_hash"]', "no column pasword_hash"), ("hide", "hidden", "unknown setting hidden"),
    ("[tables.orders]", "[tables.order]", "no table or view called order"), ("max_rows = 5", "max_rows = 100000", "max_rows must be"),
    ("max_rows = 5", "max_row = 5", "unknown setting max_row"), ('"shop.db"', '"shop2.db"', "Database not found"), ('"shop.db"', '"readonly-db.toml"', "Cannot read"),
    ("sql = true", 'sql = "no"', "sql must be"), ("[tables.customers]", "[tables.customers", "readonly-db.toml"),
    ('hide = ["password_hash"]', 'hide = "password_hash"', "must be a list"),
])
def test_mistakes_in_the_config_stop_the_start(shop, old, new, text):
    (shop / "readonly-db.toml").write_text(CONFIG.replace(old, new, 1))
    with pytest.raises(m.ConfigError, match=text):
        m.load_config(shop / "readonly-db.toml")


def test_inspect_gives_a_config_that_works(shop):
    text = m.inspect(shop / "shop.db")
    assert 'hide = ["password_hash"]' in text and 'mask = ["email"]' in text
    (shop / "first.toml").write_text(text, encoding="utf-8")
    c = m.load_config(shop / "first.toml")
    assert set(c.tables) == {"customers", "orders", "staff", "paid_orders", "staff_inner", "staff_names"} and not c.sql


# ---------------------------------------------------------------- over the real protocol

def talk(shop, work):
    async def go():
        async with Client(StdioServerParameters(command=sys.executable, args=[str(SERVER), str(shop / "readonly-db.toml")])) as client:
            return await work(client)
    return asyncio.run(asyncio.wait_for(go(), 60))


def test_official_client(shop):
    async def work(client):
        tools = (await client.list_tools()).tools
        good = await client.call_tool("find_rows", {"table": "orders", "filters": [{"column": "status", "value": "paid"}], "limit": 2})
        bad = await client.call_tool("run_query", {"sql": "DELETE FROM orders"})
        many = await client.call_tool("find_rows", {"table": "orders", "limit": 6})
        return tools, good, bad, many
    tools, good, bad, many = talk(shop, work)
    assert {t.name for t in tools} == {"list_tables", "find_rows", "summarize", "run_query"}
    assert all(t.annotations.read_only_hint for t in tools)
    assert not good.is_error and good.structured_content["total_matches"] == 6 and len(good.structured_content["rows"]) == 2
    assert bad.is_error and "Not allowed" in bad.content[0].text
    assert many.is_error                            # over max_rows
    log = [json.loads(x) for x in (shop / "calls.jsonl").read_text().splitlines()]
    assert [(x["tool"], x["rows"]) for x in log] == [("find_rows", 2), ("run_query", None)] and log[1]["error"]


def test_run_query_is_off_by_default(shop):
    (shop / "readonly-db.toml").write_text(CONFIG.replace("sql = true\n", ""))
    async def work(client):
        return {t.name for t in (await client.list_tools()).tools}
    assert talk(shop, work) == {"list_tables", "find_rows", "summarize"}
