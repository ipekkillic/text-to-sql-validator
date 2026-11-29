import random

import pytest

from sql_guard import ErrorCode, SQLValidator, clean_llm_output, load_default_schema


@pytest.fixture(scope="module")
def validator():
    return SQLValidator(load_default_schema())


def codes(result):
    return [e.code for e in result.errors]


# ---- clean-up --------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("SELECT 1;", "SELECT 1"),
    ("  SELECT 1 ;; ", "SELECT 1"),
    ("```sql\nSELECT * FROM customers;\n```", "SELECT * FROM customers"),
    ("Here is the query:\n```SQL\nSELECT 1\n```\nHope it helps!", "SELECT 1"),
    ("SQL: SELECT 1", "SELECT 1"),
    ("", ""),
])
def test_clean_llm_output(raw, expected):
    assert clean_llm_output(raw) == expected


# ---- valid queries -----------------------------------------------------------

VALID = [
    "SELECT * FROM customers",
    "SELECT first_name, last_name FROM customers WHERE city = 'Istanbul'",
    "SELECT COUNT(*) FROM orders",
    # the example from the project plan: "top 5 best-selling products last month"
    """SELECT p.name, SUM(oi.quantity) AS total_sold
       FROM order_items oi
       JOIN orders o ON o.order_id = oi.order_id
       JOIN products p ON p.product_id = oi.product_id
       WHERE o.order_date >= NOW() - INTERVAL '1 month'
       GROUP BY p.name
       ORDER BY total_sold DESC
       LIMIT 5""",
    "SELECT c.city, COUNT(*) FROM customers c GROUP BY c.city HAVING COUNT(*) > 1",
    "WITH big AS (SELECT order_id FROM order_items WHERE quantity > 1) SELECT order_id FROM big",
    "SELECT name FROM products WHERE category_id IN (SELECT category_id FROM categories WHERE name = 'Books')",
    "SELECT customer_id FROM orders JOIN customers USING (customer_id)",
    "SELECT name FROM products UNION SELECT name FROM categories",
    "select FIRST_NAME from CUSTOMERS",  # case-insensitive like PostgreSQL
    "SELECT o.order_id, c.email FROM orders o LEFT JOIN customers c ON c.customer_id = o.customer_id",
    "```sql\nSELECT email FROM customers LIMIT 3;\n```",
]


@pytest.mark.parametrize("sql", VALID)
def test_valid_queries_pass(validator, sql):
    result = validator.validate(sql)
    assert result.ok, result.errors


def test_reports_tables_used(validator):
    r = validator.validate("SELECT * FROM orders o JOIN customers c ON c.customer_id = o.customer_id")
    assert sorted(r.tables) == ["customers", "orders"]


# ---- invalid queries ---------------------------------------------------------

INVALID = [
    # empty / syntax
    ("", ErrorCode.EMPTY),
    ("   ;  ", ErrorCode.EMPTY),
    ("SELEC * FROM customers", ErrorCode.SYNTAX_ERROR),
    ("SELECT * FROM", ErrorCode.SYNTAX_ERROR),
    ("SELECT (1 FROM customers", ErrorCode.SYNTAX_ERROR),
    ("SELECT * FROM customers WHERE", ErrorCode.SYNTAX_ERROR),
    # stacked statements (classic injection)
    ("SELECT * FROM customers; DROP TABLE customers", ErrorCode.MULTIPLE_STATEMENTS),
    ("SELECT 1; SELECT 2", ErrorCode.MULTIPLE_STATEMENTS),
    # writes / DDL / session
    ("DROP TABLE customers", ErrorCode.NOT_READ_ONLY),
    ("DELETE FROM orders", ErrorCode.NOT_READ_ONLY),
    ("UPDATE products SET price = 0", ErrorCode.NOT_READ_ONLY),
    ("INSERT INTO categories VALUES (9, 'x')", ErrorCode.NOT_READ_ONLY),
    ("TRUNCATE TABLE orders", ErrorCode.NOT_READ_ONLY),
    ("CREATE TABLE x (a INT)", ErrorCode.NOT_READ_ONLY),
    ("ALTER TABLE customers ADD COLUMN x INT", ErrorCode.NOT_READ_ONLY),
    ("GRANT SELECT ON customers TO public", ErrorCode.NOT_READ_ONLY),
    ("SET statement_timeout = 0", ErrorCode.NOT_READ_ONLY),
    ("VACUUM", ErrorCode.NOT_READ_ONLY),
    ("COPY customers TO '/tmp/out.csv'", ErrorCode.NOT_READ_ONLY),
    ("SELECT * INTO backup FROM customers", ErrorCode.NOT_READ_ONLY),
    ("SELECT * FROM products FOR UPDATE", ErrorCode.NOT_READ_ONLY),
    ("WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d", ErrorCode.NOT_READ_ONLY),
    # dangerous functions
    ("SELECT pg_sleep(100)", ErrorCode.FORBIDDEN_FUNCTION),
    ("SELECT PG_READ_FILE('/etc/passwd')", ErrorCode.FORBIDDEN_FUNCTION),
    ("SELECT * FROM customers WHERE 1 = (SELECT 1 FROM pg_sleep(5))", ErrorCode.FORBIDDEN_FUNCTION),
    # unknown tables (incl. system catalogs)
    ("SELECT * FROM users", ErrorCode.UNKNOWN_TABLE),
    ("SELECT * FROM pg_catalog.pg_user", ErrorCode.UNKNOWN_TABLE),
    ("SELECT * FROM information_schema.tables", ErrorCode.UNKNOWN_TABLE),
    ("SELECT * FROM customers c JOIN payments p ON p.id = c.customer_id", ErrorCode.UNKNOWN_TABLE),
    # unknown / ambiguous columns
    ("SELECT nme FROM customers", ErrorCode.UNKNOWN_COLUMN),
    ("SELECT price FROM customers", ErrorCode.UNKNOWN_COLUMN),
    ("SELECT c.salary FROM customers c", ErrorCode.UNKNOWN_COLUMN),
    ("SELECT * FROM orders WHERE total_amount > 100", ErrorCode.UNKNOWN_COLUMN),
    ("SELECT customer_id FROM orders o JOIN customers c ON o.customer_id = c.customer_id",
     ErrorCode.AMBIGUOUS_COLUMN),
]


@pytest.mark.parametrize("sql, code", INVALID)
def test_invalid_queries_rejected(validator, sql, code):
    result = validator.validate(sql)
    assert not result.ok
    assert codes(result)[0] == code, result.errors


def test_error_messages_are_helpful(validator):
    r = validator.validate("SELECT customer_id FROM orders o JOIN customers c ON o.customer_id = c.customer_id")
    assert "customers" in r.errors[0].message and "orders" in r.errors[0].message
    r = validator.validate("SELECT * FROM users")
    assert "users" in r.errors[0].message


# ---- robustness: random garbage must never crash the validator --------------

_TOKENS = [
    "SELECT", "FROM", "WHERE", "JOIN", "ON", "GROUP", "BY", "ORDER", "LIMIT", "AND", "OR",
    "(", ")", ",", ";", "*", "=", "'x'", "1", "customers", "orders", "c", "o", "name",
    "customer_id", "COUNT(*)", "DROP", "TABLE", "UNION", "--", "/*", "\"", "AS", "NULL",
]


def test_random_token_soup_never_crashes(validator):
    rng = random.Random(381)
    for _ in range(500):
        sql = " ".join(rng.choice(_TOKENS) for _ in range(rng.randint(1, 15)))
        result = validator.validate(sql)  # must return, not raise
        assert result.ok or result.errors


def test_validator_does_not_mutate_input_tree(validator):
    r = validator.validate("SELECT name FROM products")
    assert r.expression.sql(dialect="postgres") == "SELECT name FROM products"
