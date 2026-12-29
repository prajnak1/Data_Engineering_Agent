"""Local read-only MCP tools for CSV and SQLite data-quality analysis."""
from __future__ import annotations

import csv
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("cleardata-quality-tools")
SOURCE = Path(sys.argv[1]).resolve()


def _read_csv() -> tuple[list[str], list[dict[str, str]]]:
    with SOURCE.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError("The CSV must have a header row.")
        headers = [str(name or f"column_{i + 1}").strip() for i, name in enumerate(reader.fieldnames)]
        rows = [{header: (row.get(raw) or "") for raw, header in zip(reader.fieldnames, headers)} for row in reader]
    return headers, rows


def _is_sqlite() -> bool:
    return SOURCE.suffix.lower() in {".db", ".sqlite", ".sqlite3"}


def _read_connection() -> sqlite3.Connection:
    if not _is_sqlite():
        raise ValueError("This tool requires an uploaded SQLite database file.")
    conn = sqlite3.connect(f"file:{SOURCE.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _kind(values: list[str]) -> str:
    present = [v.strip() for v in values if v and v.strip()]
    if not present:
        return "empty"
    if sum(bool(re.fullmatch(r"[+-]?\d+(\.\d+)?", v)) for v in present) / len(present) >= 0.8:
        return "number"
    if all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) for v in present):
        return "date"
    if all(v.lower() in {"true", "false", "yes", "no"} for v in present):
        return "boolean"
    return "text"


@mcp.tool()
def inspect_source() -> dict[str, Any]:
    """Profile the active uploaded CSV or SQLite database: schema, missing values, cardinality, samples, and exact duplicate rows."""
    if _is_sqlite():
        with _read_connection() as conn:
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            return {"source_type": "sqlite", "tables": tables, "note": "Use database_metadata and run_read_only_sql for table-level profiling."}
    headers, rows = _read_csv()
    profile = []
    for name in headers:
        values = [row.get(name, "") for row in rows]
        nonempty = [v for v in values if v.strip()]
        profile.append({
            "column": name,
            "inferred_type": _kind(values),
            "missing_count": len(values) - len(nonempty),
            "distinct_nonempty": len(set(nonempty)),
            "sample_values": list(dict.fromkeys(nonempty))[:5],
        })
    signatures = [tuple(row.get(h, "") for h in headers) for row in rows]
    duplicate_count = len(signatures) - len(set(signatures))
    return {"source_type": "csv", "row_count": len(rows), "column_count": len(headers), "columns": profile,
            "exact_duplicate_rows": duplicate_count, "preview": rows[:5]}


@mcp.tool()
def database_metadata() -> dict[str, Any]:
    """List SQLite tables, columns, declared types, and row counts for the active read-only database."""
    with _read_connection() as conn:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        output = []
        for name in names:
            escaped = name.replace('"', '""')
            columns = [dict(row) for row in conn.execute(f'PRAGMA table_info("{escaped}")')]
            count = conn.execute(f'SELECT COUNT(*) FROM "{escaped}"').fetchone()[0]
            output.append({"table": name, "row_count": count, "columns": columns})
        return {"tables": output}


@mcp.tool()
def run_read_only_sql(query: str) -> dict[str, Any]:
    """Run one read-only SELECT, WITH, or PRAGMA query against the uploaded SQLite database. Results are capped at 200 rows."""
    statement = query.strip()
    is_select = bool(re.match(r"(?is)^(SELECT|WITH)\b", statement))
    safe_pragma = bool(re.match(
        r"(?is)^PRAGMA\s+(table_info|table_list|database_list|foreign_key_list|index_list|index_info|foreign_key_check)\b",
        statement,
    ))
    if not (is_select or safe_pragma) or ";" in statement.rstrip(";"):
        raise ValueError("Only one SELECT, WITH, or PRAGMA statement is permitted.")
    with _read_connection() as conn:
        cursor = conn.execute(statement)
        rows = [dict(row) for row in cursor.fetchmany(201)]
        return {"columns": [col[0] for col in (cursor.description or [])], "rows": rows[:200], "truncated": len(rows) > 200}


@mcp.tool()
def validate_proposal(proposal_json: str) -> dict[str, Any]:
    """Simulate a proposed CSV cleanup without writing the source. Accepts operations: trim_whitespace, normalize_case, drop_exact_duplicates, replace_missing. Returns changed cells/rows and QA preservation checks."""
    if _is_sqlite():
        return {"status": "review_required", "reason": "CSV previews are supported; SQLite is strictly read-only and no database mutation is available."}
    try:
        proposal = json.loads(proposal_json)
    except json.JSONDecodeError as exc:
        raise ValueError("proposal_json must be valid JSON.") from exc
    headers, original = _read_csv()
    rows = [dict(row) for row in original]
    operations = proposal.get("operations", [])
    allowed = {"trim_whitespace", "normalize_case", "drop_exact_duplicates", "replace_missing"}
    changed_cells = 0
    approved_columns: set[str] = set()
    for operation in operations:
        kind = operation.get("type")
        if kind not in allowed:
            raise ValueError(f"Unsupported operation: {kind}")
        column = operation.get("column")
        if kind != "drop_exact_duplicates" and column not in headers:
            raise ValueError(f"Unknown column: {column}")
        if column:
            approved_columns.add(column)
        for row in rows:
            if kind == "trim_whitespace":
                value = row[column]
                updated = value.strip()
                changed_cells += updated != value
                row[column] = updated
            elif kind == "normalize_case":
                value = row[column]
                mode = operation.get("mode", "lower")
                updated = value.lower() if mode == "lower" else value.upper() if mode == "upper" else value.title()
                changed_cells += updated != value
                row[column] = updated
            elif kind == "replace_missing":
                value = row[column]
                if not value.strip() or value.strip().lower() in {"na", "n/a", "null", "none", "-", "?"}:
                    replacement = str(operation.get("value", ""))
                    changed_cells += replacement != value
                    row[column] = replacement
        if kind == "drop_exact_duplicates":
            unique, seen = [], set()
            for row in rows:
                signature = tuple(row.get(h, "") for h in headers)
                if signature not in seen:
                    seen.add(signature)
                    unique.append(row)
            rows = unique
    valid_headers = set(headers) == {key for row in rows for key in row}
    duplicate_removal = any(op.get("type") == "drop_exact_duplicates" for op in operations)
    untouched = [column for column in headers if column not in approved_columns]
    if duplicate_removal:
        original_signatures = Counter(tuple(row.get(column, "") for column in untouched) for row in original)
        output_signatures = Counter(tuple(row.get(column, "") for column in untouched) for row in rows)
        untouched_cells_preserved = all(count <= original_signatures[signature] for signature, count in output_signatures.items())
    else:
        untouched_cells_preserved = all(
            row.get(column) == source_row.get(column)
            for row, source_row in zip(rows, original)
            for column in untouched
        )
    semantic_review = any(op.get("type") in {"normalize_case", "replace_missing", "drop_exact_duplicates"} for op in operations)
    status = "failed" if not valid_headers or not untouched_cells_preserved else "review_required" if semantic_review else "passed"
    return {
        "status": status,
        "rows_before": len(original), "rows_after": len(rows), "changed_cells": changed_cells,
        "approved_columns": sorted(approved_columns), "headers_preserved": valid_headers,
        "untouched_columns_preserved": untouched_cells_preserved,
        "semantic_review_required": semantic_review,
        "duplicate_removal_requires_business_key_review": duplicate_removal,
        "source_written": False,
        "note": "Simulation only. Review operation semantics before exporting or applying anywhere.",
    }


if __name__ == "__main__":
    mcp.run(transport="stdio")
