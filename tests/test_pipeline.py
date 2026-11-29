import json

import pytest

from sql_guard import QueryGuard
from sql_guard.__main__ import main


@pytest.fixture(scope="module")
def guard():
    return QueryGuard.default(timeout_s=1.0)


def test_ok_flow(guard):
    r = guard.run("```sql\nSELECT city, COUNT(*) AS n FROM customers GROUP BY city ORDER BY n DESC, city;\n```")
    assert r.status == "ok"
    assert r.execution.rows[0] == ("Istanbul", 2)


def test_plan_example_top_products(guard):
    r = guard.run("""
        SELECT p.name, SUM(oi.quantity) AS total_sold
        FROM order_items oi
        JOIN products p ON p.product_id = oi.product_id
        GROUP BY p.name ORDER BY total_sold DESC, p.name LIMIT 5
    """)
    assert r.ok
    assert r.execution.rows[0] == ("Novel", 4)
    assert len(r.execution.rows) == 5


def test_rejected_never_reaches_database(guard):
    r = guard.run("DROP TABLE customers")
    assert r.status == "rejected"
    assert r.execution is None
    assert guard.run("SELECT COUNT(*) FROM customers").execution.rows == [(4,)]


def test_timeout_status():
    g = QueryGuard.default(timeout_s=0.2)
    r = g.run("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT COUNT(*) FROM c")
    assert r.status == "timeout"


def test_result_is_json_serialisable(guard):
    for sql in ["SELECT * FROM products", "SELECT nope FROM products", "garbage ((("]:
        json.dumps(guard.run(sql).to_dict(), default=str)


def test_run_many(guard):
    statuses = [r.status for r in guard.run_many(["SELECT 1", "DELETE FROM orders", "SELECT x FROM y"])]
    assert statuses == ["ok", "rejected", "rejected"]


def test_cli(capsys):
    assert main(["SELECT name FROM categories ORDER BY name LIMIT 1"]) == 0
    assert "Books" in capsys.readouterr().out
    assert main(["--validate-only", "DROP TABLE orders"]) == 1
    assert "NOT_READ_ONLY" in capsys.readouterr().out
