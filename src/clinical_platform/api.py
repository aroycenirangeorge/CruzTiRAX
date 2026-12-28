from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

from .nl2sql_guard import run_guarded_aggregate_query

SUPPRESSION_THRESHOLD = 10

COHORT_SQL = """
WITH first_metformin AS (
    SELECT
        patient_token,
        MIN(start_date) AS first_metformin_date
    FROM clean_medications
    WHERE drug_name = 'metformin'
       OR code = '860975'
    GROUP BY patient_token
),
t2d_patients AS (
    SELECT DISTINCT patient_token
    FROM clean_conditions
    WHERE code = '44054006'
),
adult_at_start AS (
    SELECT
        p.patient_token,
        fm.first_metformin_date
    FROM clean_patients p
    JOIN first_metformin fm
      ON fm.patient_token = p.patient_token
    WHERE (julianday(fm.first_metformin_date) - julianday(p.birth_date)) / 365.25 >= 18.0
),
elevated_hba1c_after AS (
    SELECT DISTINCT
        a.patient_token
    FROM adult_at_start a
    JOIN t2d_patients d
      ON d.patient_token = a.patient_token
    JOIN clean_observations o
      ON o.patient_token = a.patient_token
    WHERE o.code = '4548-4'
      AND o.unit = '%'
      AND o.value_num > 5.7
      AND o.obs_date > a.first_metformin_date
)
SELECT COUNT(*) AS qualifying_count
FROM elevated_hba1c_after;
"""


class SuppressedCountResponse(BaseModel):
    status: Literal["ok", "suppressed"]
    threshold: int = SUPPRESSION_THRESHOLD
    count: int | None
    detail: str | None = None


class GuardQueryRequest(BaseModel):
    sql: str


app = FastAPI(title="CruzTiRAX Clean Query API", version="0.1.0")


def get_db_path() -> Path:
    return Path(os.environ.get("CRUZTIRAX_DB_PATH", "data/cruztirax.sqlite"))


def open_ro_conn(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise HTTPException(status_code=503, detail=f"Database not found: {db_path}")
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def apply_suppression(count: int) -> SuppressedCountResponse:
    if count < SUPPRESSION_THRESHOLD:
        return SuppressedCountResponse(
            status="suppressed",
            threshold=SUPPRESSION_THRESHOLD,
            count=None,
            detail=f"Refused: cohort count is below {SUPPRESSION_THRESHOLD} (small-cell suppression).",
        )
    return SuppressedCountResponse(status="ok", threshold=SUPPRESSION_THRESHOLD, count=count)


@app.get("/health")
def health() -> dict[str, str]:
    db_path = get_db_path()
    conn = open_ro_conn(db_path)
    try:
        conn.execute("SELECT 1 FROM clean_patients LIMIT 1").fetchone()
    finally:
        conn.close()
    return {"status": "ok", "db": str(db_path)}


@app.get("/api/cohort/metformin-hba1c", response_model=SuppressedCountResponse)
def metformin_hba1c_cohort() -> SuppressedCountResponse:
    conn = open_ro_conn(get_db_path())
    try:
        row = conn.execute(COHORT_SQL).fetchone()
        count = int(row["qualifying_count"]) if row else 0
        return apply_suppression(count)
    finally:
        conn.close()


@app.get("/api/counts/by-code", response_model=SuppressedCountResponse)
def count_by_code(
    domain: Literal["condition", "medication", "observation"] = Query(...),
    code: str = Query(..., min_length=1, max_length=64),
    min_value: float | None = Query(default=None),
    unit: str | None = Query(default=None),
) -> SuppressedCountResponse:
    conn = open_ro_conn(get_db_path())
    try:
        if domain == "condition":
            sql = "SELECT COUNT(DISTINCT patient_token) AS n FROM clean_conditions WHERE code = ?"
            params: list[object] = [code]
        elif domain == "medication":
            sql = "SELECT COUNT(DISTINCT patient_token) AS n FROM clean_medications WHERE code = ?"
            params = [code]
        else:
            sql = "SELECT COUNT(DISTINCT patient_token) AS n FROM clean_observations WHERE code = ?"
            params = [code]
            if unit is not None:
                sql += " AND unit = ?"
                params.append(unit)
            if min_value is not None:
                sql += " AND value_num > ?"
                params.append(min_value)

        row = conn.execute(sql, params).fetchone()
        count = int(row["n"]) if row else 0
        return apply_suppression(count)
    finally:
        conn.close()


@app.get("/api/audit/summary")
def audit_summary() -> dict[str, object]:
    conn = open_ro_conn(get_db_path())
    try:
        rules = [
            {
                "source_table": r["source_table"],
                "rule_name": r["rule_name"],
                "affected": r["affected"] if r["affected"] >= SUPPRESSION_THRESHOLD else None,
                "status": "ok" if r["affected"] >= SUPPRESSION_THRESHOLD else "suppressed",
            }
            for r in conn.execute(
                "SELECT source_table, rule_name, affected FROM rule_audit ORDER BY source_table, rule_name"
            )
        ]
        table_names = (
            "clean_patients",
            "clean_conditions",
            "clean_medications",
            "clean_observations",
            "quarantine",
        )
        tables: dict[str, int | None] = {}
        for name in table_names:
            count = int(conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0])
            tables[name] = count if count >= SUPPRESSION_THRESHOLD else None

        quarantine_count = int(conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0])
        return {
            "tables": tables,
            "rule_audit": rules,
            "quarantined_total": (
                quarantine_count if quarantine_count >= SUPPRESSION_THRESHOLD else None
            ),
        }
    finally:
        conn.close()


@app.post("/api/guard/query")
def guarded_query(request: GuardQueryRequest) -> dict[str, object]:
    db_path = get_db_path()
    if not db_path.is_file():
        raise HTTPException(status_code=503, detail=f"Database not found: {db_path}")
    return run_guarded_aggregate_query(
        str(db_path.resolve()),
        request.sql,
        threshold=SUPPRESSION_THRESHOLD,
    )

from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

STATIC_DIR = Path(__file__).resolve().parents[2] / "static"
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def console() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=404, detail="UI not found")
    return FileResponse(index_path)

import json
from datetime import datetime, timezone
from pathlib import Path

AUDIT_LOG_PATH = Path("logs/nl2sql_audit.jsonl")

def log_nl2sql_event(question: str, sql: str | None, status: str, reason: str | None = None) -> None:
    AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "question": question,
        "sql": sql,
        "status": status,
        "reason": reason,
    }
    with AUDIT_LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    
from pydantic import BaseModel, Field
from clinical_platform.nl2sql_guard import run_guarded_aggregate_query

class AskRequest(BaseModel):
    question: str = Field(..., min_length=3, max_length=500)

class AskResponse(BaseModel):
    status: str
    threshold: int
    sql: str | None = None
    reason: str | None = None
    rows: list[dict] = []

def generate_sql_from_question(question: str) -> str:
    # Replace with your LLM call; constrain system prompt to clean_* tables + COUNT(DISTINCT patient_token) AS patient_count
    raise NotImplementedError("Connect your NL2SQL model here.")

@app.post("/api/ask", response_model=AskResponse)
def ask_nl2sql(payload: AskRequest) -> AskResponse:
    try:
        candidate_sql = generate_sql_from_question(payload.question)
    except Exception as exc:
        log_nl2sql_event(payload.question, None, "error", str(exc))
        raise HTTPException(status_code=502, detail="NL2SQL generation failed") from exc

    result = run_guarded_aggregate_query(
        str(DB_PATH),          # your existing read-only SQLite path
        candidate_sql,
        threshold=10,
        count_column="patient_count",
    )
    log_nl2sql_event(payload.question, result.get("sql"), result["status"], result.get("reason"))
    return AskResponse(**result)