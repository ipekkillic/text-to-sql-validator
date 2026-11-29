"""One call that validates and then safely runs an LLM's SQL.

This is the interface the other roles use:

    from sql_guard import QueryGuard
    guard = QueryGuard.default()            # mock schema + SQLite sandbox
    result = guard.run(llm_output)          # llm_output: text from role 1
    result.status                           # "ok", "rejected", "timeout", ...
    result.execution.rows                   # rows, for role 4's accuracy check

Status values:
    ok             - valid and executed successfully
    rejected       - failed static validation; never sent to the database
    blocked        - the database refused it (read-only / permissions)
    timeout        - exceeded the time limit
    runtime_error  - valid SQL that failed while running (e.g. type error)
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .sandbox import ExecutionResult, Sandbox, SQLiteSandbox
from .schema import Schema, load_default_schema
from .validator import SQLValidator, ValidationResult

_STATUS_BY_ERROR = {"TIMEOUT": "timeout", "BLOCKED": "blocked", "RUNTIME_ERROR": "runtime_error"}


@dataclass
class GuardResult:
    status: str
    validation: ValidationResult
    execution: ExecutionResult | None
    total_ms: float

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def sql(self) -> str:
        return self.validation.sql

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "sql": self.sql,
            "validation": self.validation.to_dict(),
            "execution": self.execution.to_dict() if self.execution else None,
            "total_ms": round(self.total_ms, 3),
        }


class QueryGuard:
    def __init__(self, schema: Schema, sandbox: Sandbox):
        self.schema = schema
        self.validator = SQLValidator(schema)
        self.sandbox = sandbox

    @classmethod
    def default(cls, schema: Schema | None = None, **sandbox_kwargs) -> "QueryGuard":
        schema = schema or load_default_schema()
        return cls(schema, SQLiteSandbox(schema, **sandbox_kwargs))

    def validate(self, llm_output: str) -> ValidationResult:
        return self.validator.validate(llm_output)

    def run(self, llm_output: str) -> GuardResult:
        start = time.perf_counter()
        validation = self.validator.validate(llm_output)
        if not validation.ok:
            return GuardResult("rejected", validation, None, (time.perf_counter() - start) * 1000)

        execution = self.sandbox.execute(validation.sql)
        status = "ok" if execution.ok else _STATUS_BY_ERROR.get(execution.error_code, "runtime_error")
        return GuardResult(status, validation, execution, (time.perf_counter() - start) * 1000)

    def run_many(self, outputs: list[str]) -> list[GuardResult]:
        return [self.run(o) for o in outputs]
