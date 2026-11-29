"""Static validation of LLM-generated SQL with SQLGlot.

Checks run in this order; the first failing stage stops the rest, because
later stages need the earlier ones to have passed (you cannot look up the
columns of a query that does not parse):

1. Clean-up      - strip markdown fences / "SQL:" labels the LLM adds
2. Syntax        - the text must parse as PostgreSQL
3. Single query  - exactly one statement (blocks "SELECT 1; DROP TABLE x")
4. Read-only     - only SELECT-style queries; no DML/DDL anywhere in the tree
5. Functions     - dangerous server functions (pg_sleep, pg_read_file, ...)
6. Tables        - every table must exist in the schema
7. Columns       - every column must exist and must not be ambiguous
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from enum import Enum

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError, TokenError
from sqlglot.optimizer.qualify import qualify

from .schema import Schema

# sqlglot logs a warning whenever it falls back to a raw Command; we report
# that ourselves as NOT_READ_ONLY, so keep the console quiet.
logging.getLogger("sqlglot").setLevel(logging.ERROR)

DIALECT = "postgres"


class ErrorCode(str, Enum):
    EMPTY = "EMPTY"
    SYNTAX_ERROR = "SYNTAX_ERROR"
    MULTIPLE_STATEMENTS = "MULTIPLE_STATEMENTS"
    NOT_READ_ONLY = "NOT_READ_ONLY"
    FORBIDDEN_FUNCTION = "FORBIDDEN_FUNCTION"
    UNKNOWN_TABLE = "UNKNOWN_TABLE"
    UNKNOWN_COLUMN = "UNKNOWN_COLUMN"
    AMBIGUOUS_COLUMN = "AMBIGUOUS_COLUMN"
    SEMANTIC_ERROR = "SEMANTIC_ERROR"


@dataclass
class ValidationIssue:
    code: ErrorCode
    message: str

    def to_dict(self) -> dict:
        return {"code": self.code.value, "message": self.message}


@dataclass
class ValidationResult:
    raw: str
    sql: str  # cleaned SQL (what would be executed)
    errors: list[ValidationIssue] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)
    expression: exp.Expression | None = field(default=None, repr=False)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "sql": self.sql,
            "tables": self.tables,
            "errors": [e.to_dict() for e in self.errors],
        }


# Statement / clause types that change data, schema, session or locks.
_WRITE_NODES: tuple[type[exp.Expression], ...] = (
    exp.Insert, exp.Update, exp.Delete, exp.Merge,
    exp.Create, exp.Drop, exp.Alter, exp.TruncateTable,
    exp.Copy, exp.Command, exp.Set, exp.Grant, exp.Revoke,
    exp.Transaction, exp.Commit, exp.Rollback, exp.Use, exp.Pragma,
    exp.Into,  # SELECT ... INTO new_table creates a table
    exp.Lock,  # SELECT ... FOR UPDATE takes row locks
)

# PostgreSQL functions that sleep, touch the file system, reach other
# servers, or change server state. Matched case-insensitively.
FORBIDDEN_FUNCTIONS = frozenset({
    "pg_sleep", "pg_sleep_for", "pg_sleep_until",
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file",
    "pg_ls_logdir", "pg_ls_waldir", "pg_ls_tmpdir",
    "lo_import", "lo_export", "lo_get", "lo_put", "lo_unlink",
    "dblink", "dblink_exec", "dblink_connect", "dblink_send_query",
    "pg_terminate_backend", "pg_cancel_backend", "pg_reload_conf",
    "pg_rotate_logfile", "pg_promote", "set_config",
    "pg_advisory_lock", "pg_advisory_xact_lock", "pg_try_advisory_lock",
    "query_to_xml", "query_to_xml_and_xmlschema", "query_to_json",
    "nextval", "setval",
})

_FENCE_RE = re.compile(r"```(?:sql|postgresql|postgres)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)
_LABEL_RE = re.compile(r"^\s*(?:sql|query|sql query)\s*:\s*", re.IGNORECASE)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_UNRESOLVED_RE = re.compile(r"Column '([^']+)' could not be resolved|Unknown column:? '?([^'\s]+)'?")
_UNKNOWN_TABLE_RE = re.compile(r"Unknown table:? '?([^'\s]+)'?", re.IGNORECASE)


def clean_llm_output(text: str) -> str:
    """Extract the SQL from a typical LLM answer.

    Handles ```sql ...``` fences (takes the first block), a leading
    "SQL:" label, surrounding whitespace and trailing semicolons.
    """
    if text is None:
        return ""
    match = _FENCE_RE.search(text)
    sql = match.group(1) if match else text
    sql = _LABEL_RE.sub("", sql).strip()
    while sql.endswith(";"):
        sql = sql[:-1].rstrip()
    return sql


def _short(msg: str) -> str:
    """First line of a sqlglot error message, without terminal colours."""
    msg = _ANSI_RE.sub("", str(msg)).strip()
    return msg.splitlines()[0] if msg else "unknown error"


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower()
    return node.sql_name().lower()


class SQLValidator:
    def __init__(self, schema: Schema):
        self.schema = schema

    def validate(self, llm_output: str) -> ValidationResult:
        sql = clean_llm_output(llm_output)
        result = ValidationResult(raw=llm_output, sql=sql)

        # 1. empty
        if not sql:
            result.errors.append(ValidationIssue(ErrorCode.EMPTY, "No SQL found in the input."))
            return result

        # 2. syntax
        try:
            statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
        except (ParseError, TokenError) as e:
            result.errors.append(ValidationIssue(ErrorCode.SYNTAX_ERROR, _short(e)))
            return result
        except Exception as e:  # sqlglot can raise other errors on garbage input
            result.errors.append(ValidationIssue(ErrorCode.SYNTAX_ERROR, f"Unparseable SQL: {_short(e)}"))
            return result
        if not statements:
            result.errors.append(ValidationIssue(ErrorCode.EMPTY, "No SQL statement found."))
            return result

        # 3. single statement
        if len(statements) > 1:
            result.errors.append(ValidationIssue(
                ErrorCode.MULTIPLE_STATEMENTS,
                f"Expected exactly one statement, found {len(statements)}.",
            ))
            return result

        tree = statements[0]
        result.expression = tree

        # 4. read-only
        issue = self._check_read_only(tree)
        if issue:
            result.errors.append(issue)
            return result

        # 5. forbidden functions
        bad = sorted({_function_name(f) for f in tree.find_all(exp.Func)} & FORBIDDEN_FUNCTIONS)
        if bad:
            result.errors.append(ValidationIssue(
                ErrorCode.FORBIDDEN_FUNCTION, f"Forbidden function(s): {', '.join(bad)}."
            ))
            return result

        # 6. tables
        tables, table_issues = self._check_tables(tree)
        result.tables = tables
        if table_issues:
            result.errors.extend(table_issues)
            return result

        # 7. columns
        col_issue = self._check_columns(tree, tables)
        if col_issue:
            result.errors.append(col_issue)
        return result

    # ---- individual checks ---------------------------------------------
    def _check_read_only(self, tree: exp.Expression) -> ValidationIssue | None:
        if not isinstance(tree, exp.Query):
            return ValidationIssue(
                ErrorCode.NOT_READ_ONLY,
                f"Only SELECT queries are allowed, got {tree.key.upper()}.",
            )
        for node in tree.walk():
            if isinstance(node, _WRITE_NODES):
                what = "SELECT ... INTO" if isinstance(node, exp.Into) else (
                    "FOR UPDATE/SHARE lock" if isinstance(node, exp.Lock) else node.key.upper()
                )
                return ValidationIssue(
                    ErrorCode.NOT_READ_ONLY, f"Query contains a forbidden operation: {what}."
                )
        return None

    def _check_tables(self, tree: exp.Expression) -> tuple[list[str], list[ValidationIssue]]:
        cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
        seen: list[str] = []
        issues: list[ValidationIssue] = []
        for table in tree.find_all(exp.Table):
            name = table.name.lower()
            if not name:
                continue  # e.g. a table-valued function; columns check will catch misuse
            db = table.db.lower() if table.db else ""
            if db and db != "public":
                issues.append(ValidationIssue(
                    ErrorCode.UNKNOWN_TABLE, f"Schema '{db}' is not allowed (table {db}.{name})."
                ))
                continue
            if name in cte_names:
                continue
            if not self.schema.has_table(name):
                msg = f"Table '{name}' does not exist."
                if msg not in [i.message for i in issues]:
                    issues.append(ValidationIssue(ErrorCode.UNKNOWN_TABLE, msg))
                continue
            if name not in seen:
                seen.append(name)
        return seen, issues

    def _check_columns(self, tree: exp.Expression, tables: list[str]) -> ValidationIssue | None:
        try:
            qualify(
                tree.copy(),
                schema=self.schema.to_sqlglot(),
                dialect=DIALECT,
                validate_qualify_columns=True,
            )
        except OptimizeError as e:
            msg = _short(e)
            m = _UNRESOLVED_RE.search(msg)
            if m:
                column = (m.group(1) or m.group(2)).split(".")[-1]
                owners = self.schema.tables_with_column(column, among=tables)
                if len(owners) > 1:
                    return ValidationIssue(
                        ErrorCode.AMBIGUOUS_COLUMN,
                        f"Column '{column}' is ambiguous; it exists in {', '.join(owners)}. "
                        "Prefix it with a table name or alias.",
                    )
                return ValidationIssue(ErrorCode.UNKNOWN_COLUMN, f"Column '{column}' does not exist.")
            m = _UNKNOWN_TABLE_RE.search(msg)
            if m:
                return ValidationIssue(
                    ErrorCode.UNKNOWN_TABLE, f"Unknown table or alias '{m.group(1)}'."
                )
            return ValidationIssue(ErrorCode.SEMANTIC_ERROR, msg)
        except Exception as e:  # sqlglot internals on odd input: never crash the pipeline
            return ValidationIssue(ErrorCode.SEMANTIC_ERROR, f"Could not analyse query: {_short(e)}")
        return None
