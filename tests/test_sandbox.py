import pytest

from sql_guard import SQLiteSandbox, load_default_schema


@pytest.fixture(scope="module")
def sandbox():
    sb = SQLiteSandbox(load_default_schema(), timeout_s=1.0, max_rows=3)
    yield sb
    sb.close()


def test_select_returns_rows(sandbox):
    r = sandbox.execute("SELECT name FROM categories ORDER BY category_id")
    assert r.ok
    assert r.columns == ["name"]
    assert r.rows == [("Electronics",), ("Books",), ("Clothing",)]
    assert r.elapsed_ms >= 0


def test_row_limit_truncates(sandbox):
    r = sandbox.execute("SELECT * FROM order_items")  # 8 rows, limit is 3
    assert r.ok and r.row_count == 3 and r.truncated


def test_postgres_syntax_is_translated(sandbox):
    r = sandbox.execute("SELECT first_name FROM customers WHERE first_name ILIKE 'a%'")
    assert r.ok and r.rows == [("Ayse",)]


def test_interval_arithmetic_runs(sandbox):
    r = sandbox.execute("SELECT COUNT(*) FROM orders WHERE order_date >= NOW() - INTERVAL '100 years'")
    assert r.ok and r.rows == [(5,)]


@pytest.mark.parametrize("sql", [
    "DELETE FROM orders",
    "DROP TABLE customers",
    "INSERT INTO categories VALUES (9, 'x')",
    "UPDATE products SET price = 0",
    "CREATE TABLE evil (a INT)",
    "ATTACH DATABASE 'evil.db' AS evil",
    "PRAGMA query_only = OFF",
])
def test_writes_blocked_at_database_level(sandbox, sql):
    """Even if the validator were bypassed, the database refuses writes."""
    r = sandbox.execute(sql)
    assert not r.ok
    assert r.error_code in {"BLOCKED", "RUNTIME_ERROR"}
    # data is still intact
    assert sandbox.execute("SELECT COUNT(*) FROM orders").rows == [(5,)]


def test_runtime_error_reported(sandbox):
    r = sandbox.execute("SELECT * FROM table_that_does_not_exist")
    assert not r.ok and r.error_code == "RUNTIME_ERROR"


def test_timeout_stops_long_query():
    sb = SQLiteSandbox(load_default_schema(), timeout_s=0.2)
    slow = """
        WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt)
        SELECT COUNT(*) FROM cnt
    """
    r = sb.execute(slow)
    assert not r.ok and r.error_code == "TIMEOUT"
    # sandbox still usable afterwards
    assert sb.execute("SELECT 1").ok
    sb.close()
