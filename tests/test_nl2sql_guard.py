from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from clinical_platform.nl2sql_guard import (
    run_guarded_aggregate_query,
    validate_aggregate_sql,
)


def _create_test_db(db_path: Path) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE clean_patients (patient_token TEXT, birth_year INT)")
        conn.execute("CREATE TABLE token_map (raw_id TEXT, patient_token TEXT)")
        conn.executemany(
            "INSERT INTO clean_patients (patient_token, birth_year) VALUES (?, ?)",
            [(f"tok_{i}", 1980 + (i % 15)) for i in range(12)],
        )
        conn.execute("INSERT INTO token_map VALUES ('raw_1', 'tok_0')")
        conn.commit()


@pytest.mark.parametrize(
    "bad_sql",
    [
        "DELETE FROM clean_patients",
        "DROP TABLE clean_patients; SELECT COUNT(*) AS patient_count FROM clean_patients",
        "SELECT COUNT(*) AS patient_count FROM clean_patients -- comment",
        "SELECT COUNT(*) AS patient_count FROM token_map",
        "ATTACH DATABASE '/tmp/pwn.db' AS pwn; SELECT COUNT(*) AS patient_count FROM clean_patients",
    ],
)
def test_rejects_sql_injection_and_disallowed_tables(bad_sql: str) -> None:
    res = validate_aggregate_sql(bad_sql)
    assert res.ok is False


@pytest.mark.parametrize(
    "star_sql",
    [
        "SELECT * FROM clean_patients",
        "SELECT DISTINCT * FROM clean_patients",
    ],
)
def test_rejects_select_star(star_sql: str) -> None:
    res = validate_aggregate_sql(star_sql)
    assert res.ok is False
    assert "SELECT *" in (res.reason or "")


def test_small_cell_suppression_and_threshold(tmp_path: Path) -> None:
    db_path = tmp_path / "test_warehouse.sqlite"
    _create_test_db(db_path)

    # 12 total patients -> above threshold 10
    ok_res = run_guarded_aggregate_query(
        str(db_path),
        "SELECT COUNT(DISTINCT patient_token) AS patient_count FROM clean_patients",
        threshold=10,
    )
    assert ok_res["status"] == "ok"
    assert ok_res["rows"][0]["patient_count"] == 12
    assert ok_res["rows"][0]["status"] == "ok"

    # Filtered to 1 patient -> below threshold 10, must be suppressed
    suppressed_res = run_guarded_aggregate_query(
        str(db_path),
        "SELECT COUNT(DISTINCT patient_token) AS patient_count FROM clean_patients WHERE patient_token = 'tok_0'",
        threshold=10,
    )
    assert suppressed_res["status"] == "suppressed"
    assert suppressed_res["rows"][0]["patient_count"] is None
    assert suppressed_res["rows"][0]["status"] == "suppressed"