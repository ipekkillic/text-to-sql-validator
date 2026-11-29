"""Database schema description used by the validator and the sandbox.

The schema is the single source of truth for which tables and columns
exist. Role 2 (dataset & schema design) will deliver the real schema; until
then `data/mock_schema.json` stands in for it.

JSON format:
{
  "tables": {
    "customers": {
      "columns": {"customer_id": "INTEGER", "first_name": "TEXT", ...},
      "rows": [[1, "Ayse", ...], ...]          # optional seed data
    },
    ...
  }
}
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Table:
    name: str
    columns: dict[str, str]  # column name -> SQL type
    rows: list[list[Any]] = field(default_factory=list)


class Schema:
    def __init__(self, tables: dict[str, Table]):
        # PostgreSQL folds unquoted identifiers to lower case, so we store
        # everything in lower case and compare in lower case.
        self.tables: dict[str, Table] = {
            name.lower(): Table(
                name=name.lower(),
                columns={c.lower(): t for c, t in table.columns.items()},
                rows=table.rows,
            )
            for name, table in tables.items()
        }

    # ---- construction -------------------------------------------------
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Schema":
        tables = {}
        for name, spec in data["tables"].items():
            tables[name] = Table(
                name=name,
                columns=dict(spec["columns"]),
                rows=[list(r) for r in spec.get("rows", [])],
            )
        return cls(tables)

    @classmethod
    def from_json(cls, path: str | Path) -> "Schema":
        with open(path, encoding="utf-8") as f:
            return cls.from_dict(json.load(f))

    # ---- queries ------------------------------------------------------
    def has_table(self, name: str) -> bool:
        return name.lower() in self.tables

    def columns_of(self, table: str) -> dict[str, str]:
        return self.tables[table.lower()].columns

    def tables_with_column(self, column: str, among: list[str] | None = None) -> list[str]:
        candidates = among if among is not None else list(self.tables)
        col = column.lower()
        return [t for t in candidates if t in self.tables and col in self.tables[t].columns]

    def to_sqlglot(self) -> dict[str, dict[str, str]]:
        """Schema in the shape sqlglot's optimizer expects."""
        return {name: dict(t.columns) for name, t in self.tables.items()}

    def describe(self) -> str:
        """Plain-text schema summary, handy as LLM prompt context (role 1)."""
        lines = []
        for name, t in self.tables.items():
            cols = ", ".join(f"{c} {ty}" for c, ty in t.columns.items())
            lines.append(f"{name}({cols})")
        return "\n".join(lines)


DEFAULT_SCHEMA_PATH = Path(__file__).resolve().parent.parent / "data" / "mock_schema.json"


def load_default_schema() -> Schema:
    return Schema.from_json(DEFAULT_SCHEMA_PATH)
