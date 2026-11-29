"""Isolated execution of validated SQL.

Two interchangeable sandboxes share the same `execute(sql)` interface:

* SQLiteSandbox   - in-memory copy of the schema + seed data. Needs nothing
                    installed, so it is used for development and tests.
                    PostgreSQL SQL is translated to SQLite with SQLGlot.
* PostgresSandbox - runs against a real PostgreSQL database inside a
                    READ ONLY transaction with a statement timeout, and
                    always rolls back.

Even though the validator already rejects writes, the sandbox enforces
read-only access a second time at the database level (defence in depth):
if a bug in the validator lets something through, the database still
refuses it.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import sqlglot

from .schema import Schema


@dataclass
class ExecutionResult:
    ok: bool
    columns: list[str] = field(default_factory=list)
    rows: list[tuple[Any, ...]] = field(default_factory=list)
    truncated: bool = False  # True if more than max_rows rows were available
    elapsed_ms: float = 0.0
    error_code: str | None = None  # TIMEOUT | BLOCKED | RUNTIME_ERROR
    error_message: str | None = None
    executed_sql: str = ""

    @property
    def row_count(self) -> int:
        return len(self.rows)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "columns": self.columns,
            "rows": [list(r) for r in self.rows],
            "row_count": self.row_count,
            "truncated": self.truncated,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "error_code": self.error_code,
            "error_message": self.error_message,
            "executed_sql": self.executed_sql,
        }


class Sandbox(Protocol):
    def execute(self, sql: str) -> ExecutionResult: ...


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------

_SQLITE_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    getattr(sqlite3, "SQLITE_RECURSIVE", 33),
}


class SQLiteSandbox:
    def __init__(self, schema: Schema, timeout_s: float = 2.0, max_rows: int = 1000):
        self.schema = schema
        self.timeout_s = timeout_s
        self.max_rows = max_rows
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._load(schema)
        # Lock it down: no writes, no ATTACH, no PRAGMA - only reading.
        self._conn.execute("PRAGMA query_only = ON")
        self._conn.set_authorizer(self._authorizer)

    def _load(self, schema: Schema) -> None:
        cur = self._conn.cursor()
        for table in schema.tables.values():
            cols = ", ".join(f'"{c}" {t}' for c, t in table.columns.items())
            cur.execute(f'CREATE TABLE "{table.name}" ({cols})')
            if table.rows:
                marks = ", ".join("?" for _ in table.columns)
                cur.executemany(f'INSERT INTO "{table.name}" VALUES ({marks})', table.rows)
        self._conn.commit()

    @staticmethod
    def _authorizer(action, arg1, arg2, db_name, trigger) -> int:
        return sqlite3.SQLITE_OK if action in _SQLITE_ALLOWED_ACTIONS else sqlite3.SQLITE_DENY

    def translate(self, sql: str) -> str:
        return sqlglot.transpile(sql, read="postgres", write="sqlite")[0]

    def execute(self, sql: str) -> ExecutionResult:
        try:
            sqlite_sql = self.translate(sql)
        except Exception as e:
            return ExecutionResult(ok=False, error_code="RUNTIME_ERROR",
                                   error_message=f"Could not translate to SQLite: {e}",
                                   executed_sql=sql)

        deadline = time.perf_counter() + self.timeout_s
        timed_out = False

        def progress() -> int:
            nonlocal timed_out
            if time.perf_counter() > deadline:
                timed_out = True
                return 1  # non-zero aborts the running statement
            return 0

        self._conn.set_progress_handler(progress, 1000)
        start = time.perf_counter()
        try:
            cur = self._conn.execute(sqlite_sql)
            rows = cur.fetchmany(self.max_rows + 1)
            columns = [d[0] for d in cur.description] if cur.description else []
            truncated = len(rows) > self.max_rows
            return ExecutionResult(
                ok=True, columns=columns, rows=rows[: self.max_rows], truncated=truncated,
                elapsed_ms=(time.perf_counter() - start) * 1000, executed_sql=sqlite_sql,
            )
        except sqlite3.DatabaseError as e:
            elapsed = (time.perf_counter() - start) * 1000
            msg = str(e)
            if timed_out or "interrupted" in msg.lower():
                code, msg = "TIMEOUT", f"Query exceeded the {self.timeout_s}s time limit."
            elif "not authorized" in msg.lower() or "readonly" in msg.lower() or "read-only" in msg.lower():
                code = "BLOCKED"
            else:
                code = "RUNTIME_ERROR"
            return ExecutionResult(ok=False, elapsed_ms=elapsed, error_code=code,
                                   error_message=msg, executed_sql=sqlite_sql)
        finally:
            self._conn.set_progress_handler(None, 0)

    def close(self) -> None:
        self._conn.close()


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------

class PostgresSandbox:
    """Run queries on PostgreSQL safely.

    Recommended setup: connect with a dedicated role that only has SELECT
    privileges, e.g.

        CREATE ROLE llm_reader LOGIN PASSWORD '...';
        GRANT CONNECT ON DATABASE shop TO llm_reader;
        GRANT USAGE ON SCHEMA public TO llm_reader;
        GRANT SELECT ON ALL TABLES IN SCHEMA public TO llm_reader;

    On top of that every query runs in a READ ONLY transaction with a
    statement timeout and is rolled back afterwards.

    Requires: pip install "psycopg[binary]"
    """

    def __init__(self, dsn: str, timeout_s: float = 2.0, max_rows: int = 1000):
        try:
            import psycopg  # noqa: F401
        except ImportError as e:  # pragma: no cover - depends on environment
            raise ImportError('PostgresSandbox needs psycopg: pip install "psycopg[binary]"') from e
        self.dsn = dsn
        self.timeout_s = timeout_s
        self.max_rows = max_rows

    def execute(self, sql: str) -> ExecutionResult:  # pragma: no cover - needs a live server
        import psycopg
        from psycopg import errors

        timeout_ms = int(self.timeout_s * 1000)
        start = time.perf_counter()
        try:
            with psycopg.connect(self.dsn, autocommit=False) as conn:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SET TRANSACTION READ ONLY")
                        # SET does not accept bind parameters; timeout_ms is an int we control.
                        cur.execute(f"SET LOCAL statement_timeout = {timeout_ms}")
                        cur.execute(sql)
                        columns = [d.name for d in cur.description] if cur.description else []
                        rows = cur.fetchmany(self.max_rows + 1) if cur.description else []
                    return ExecutionResult(
                        ok=True, columns=columns, rows=[tuple(r) for r in rows[: self.max_rows]],
                        truncated=len(rows) > self.max_rows,
                        elapsed_ms=(time.perf_counter() - start) * 1000, executed_sql=sql,
                    )
                finally:
                    conn.rollback()
        except errors.QueryCanceled:
            code, msg = "TIMEOUT", f"Query exceeded the {self.timeout_s}s time limit."
        except (errors.ReadOnlySqlTransaction, errors.InsufficientPrivilege) as e:
            code, msg = "BLOCKED", str(e).strip()
        except psycopg.Error as e:
            code, msg = "RUNTIME_ERROR", str(e).strip()
        return ExecutionResult(ok=False, elapsed_ms=(time.perf_counter() - start) * 1000,
                               error_code=code, error_message=msg, executed_sql=sql)
