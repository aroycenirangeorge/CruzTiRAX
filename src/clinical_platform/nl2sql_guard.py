from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Any

ALLOWED_TABLES = frozenset(
    {
        "clean_patients",
        "clean_conditions",
        "clean_medications",
        "clean_observations",
    }
)
FORBIDDEN_KEYWORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|ATTACH|DETACH|PRAGMA|VACUUM|REPLACE|TRUNCATE|WITH_RECURSIVE)\b",
    re.IGNORECASE,
)
TABLE_REF_RE = re.compile(r"\b(?:FROM|JOIN)\s+([a-zA-Z_][a-zA-Z0-9_]*)", re.IGNORECASE)
AGG_FUNC_RE = re.compile(r"\b(COUNT|SUM|AVG|MIN|MAX)\s*\(", re.IGNORECASE)
SELECT_STAR_RE = re.compile(r"\bSELECT\s+(?:DISTINCT\s+)?\*", re.IGNORECASE)


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    reason: str | None = None
    sql: str | None = None


def validate_aggregate_sql(sql: str, allowed_tables: frozenset[str] = ALLOWED_TABLES) -> ValidationResult:
    cleaned = sql.strip().rstrip(";").strip()
    if not cleaned or ";" in cleaned:
        return ValidationResult(False, "SQL must be a single non-empty statement.")
    if "--" in cleaned or "/*" in cleaned:
        return ValidationResult(False, "SQL comments are not allowed.")
    if not re.match(r"^(SELECT|WITH)\b", cleaned, re.IGNORECASE):
        return ValidationResult(False, "Only SELECT or CTE queries are allowed.")
    if FORBIDDEN_KEYWORDS.search(cleaned):
        return ValidationResult(False, "Forbidden SQL keyword detected.")
    if SELECT_STAR_RE.search(cleaned):
        return ValidationResult(False, "SELECT * is not allowed; return aggregates only.")
    if not AGG_FUNC_RE.search(cleaned):
        return ValidationResult(False, "Query must include an aggregate function (COUNT, SUM, AVG, MIN, MAX).")

    # Extract CTE names so internal CTE references aren't mistaken for external tables.
    cte_names = {
        m.group(1).lower()
        for m in re.finditer(r"(?:WITH|,)\s*([a-zA-Z_][a-zA-Z0-9_]*)\s+AS\s*\(", cleaned, re.IGNORECASE)
    }
    referenced = {m.group(1).lower() for m in TABLE_REF_RE.finditer(cleaned)}
    external_refs = referenced - cte_names
    if not external_refs or not external_refs.issubset(allowed_tables):
        bad = sorted(external_refs - allowed_tables)
        return ValidationResult(False, f"Disallowed or missing table references: {bad or 'none'}")

    return ValidationResult(True, sql=cleaned)


def run_guarded_aggregate_query(
    db_path: str,
    sql: str,
    *,
    threshold: int = 10,
    count_column: str = "patient_count",
) -> dict[str, Any]:
    check = validate_aggregate_sql(sql)
    if not check.ok or check.sql is None:
        return {"status": "rejected", "reason": check.reason, "threshold": threshold, "rows": []}

    uri = f"file:{db_path}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(check.sql)
        rows = [dict(r) for r in cur.fetchall()]

    safe_rows: list[dict[str, Any]] = []
    suppressed_any = False
    for row in rows:
        val = row.get(count_column)
        if isinstance(val, (int, float)) and val < threshold:
            suppressed_any = True
            safe_rows.append({**row, count_column: None, "status": "suppressed"})
        else:
            safe_rows.append({**row, "status": "ok"})

    return {
        "status": "suppressed" if suppressed_any else "ok",
        "threshold": threshold,
        "sql": check.sql,
        "rows": safe_rows,
    }