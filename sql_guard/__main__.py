"""Command line: python -m sql_guard "SELECT ..." [--schema file.json] [--json]"""

from __future__ import annotations

import argparse
import json
import sys

from .pipeline import QueryGuard
from .sandbox import PostgresSandbox
from .schema import Schema, load_default_schema


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="sql_guard", description="Validate and safely run a SQL query.")
    p.add_argument("sql", nargs="?", help="SQL (or raw LLM output). Reads stdin if omitted.")
    p.add_argument("--schema", help="Schema JSON file (default: data/mock_schema.json)")
    p.add_argument("--postgres", metavar="DSN", help="Run on PostgreSQL instead of the SQLite sandbox")
    p.add_argument("--validate-only", action="store_true", help="Do not execute, only validate")
    p.add_argument("--json", action="store_true", help="Print the full result as JSON")
    args = p.parse_args(argv)

    text = args.sql if args.sql is not None else sys.stdin.read()
    schema = Schema.from_json(args.schema) if args.schema else load_default_schema()
    guard = QueryGuard(schema, PostgresSandbox(args.postgres)) if args.postgres else QueryGuard.default(schema)

    if args.validate_only:
        v = guard.validate(text)
        if args.json:
            print(json.dumps(v.to_dict(), ensure_ascii=False, indent=2))
        else:
            print("VALID" if v.ok else "INVALID")
            for e in v.errors:
                print(f"  [{e.code.value}] {e.message}")
        return 0 if v.ok else 1

    r = guard.run(text)
    if args.json:
        print(json.dumps(r.to_dict(), ensure_ascii=False, indent=2, default=str))
        return 0 if r.ok else 1

    print(f"Status: {r.status}   ({r.total_ms:.1f} ms)")
    for e in r.validation.errors:
        print(f"  [{e.code.value}] {e.message}")
    ex = r.execution
    if ex and not ex.ok:
        print(f"  [{ex.error_code}] {ex.error_message}")
    if ex and ex.ok:
        print(" | ".join(ex.columns))
        for row in ex.rows[:20]:
            print(" | ".join(str(v) for v in row))
        more = ex.row_count - 20
        if more > 0 or ex.truncated:
            print(f"... ({ex.row_count} rows{', truncated' if ex.truncated else ''})")
    return 0 if r.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
