from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient

from clinical_platform.api import app


def _create_api_db(db_path) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE clean_patients (patient_token TEXT PRIMARY KEY, birth_date TEXT NOT NULL);
            CREATE TABLE clean_conditions (row_fingerprint TEXT PRIMARY KEY, patient_token TEXT, code TEXT);
            CREATE TABLE clean_medications (
                row_fingerprint TEXT PRIMARY KEY,
                patient_token TEXT,
                code TEXT,
                drug_name TEXT,
                start_date TEXT
            );
            CREATE TABLE clean_observations (
                row_fingerprint TEXT PRIMARY KEY,
                patient_token TEXT,
                code TEXT,
                description TEXT,
                obs_date TEXT,
                value_num REAL,
                unit TEXT
            );
            CREATE TABLE quarantine (
                id INTEGER PRIMARY KEY,
                source_table TEXT,
                reason TEXT,
                row_fingerprint TEXT,
                raw_payload TEXT
            );
            CREATE TABLE rule_audit (
                source_table TEXT,
                rule_name TEXT,
                affected INTEGER,
                PRIMARY KEY (source_table, rule_name)
            );
            """
        )
        conn.execute(
            "INSERT INTO clean_patients VALUES (?, ?)",
            ("pt_test", "1980-01-01"),
        )


def test_root_and_guard_are_wired(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "api.sqlite"
    _create_api_db(db_path)
    monkeypatch.setenv("CRUZTIRAX_DB_PATH", str(db_path))

    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200
        assert "CruzTiRAX" in root.text

        health = client.get("/health")
        assert health.status_code == 200

        rejected = client.post(
            "/api/guard/query",
            json={"sql": "DELETE FROM clean_patients"},
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "rejected"

        suppressed = client.post(
            "/api/guard/query",
            json={
                "sql": "SELECT COUNT(DISTINCT patient_token) AS patient_count "
                       "FROM clean_patients"
            },
        )
        assert suppressed.status_code == 200
        payload = suppressed.json()
        assert payload["status"] == "suppressed"
        assert payload["rows"][0]["patient_count"] is None


def test_audit_summary_has_suppression_shape(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "audit.sqlite"
    _create_api_db(db_path)
    monkeypatch.setenv("CRUZTIRAX_DB_PATH", str(db_path))

    with TestClient(app) as client:
        response = client.get("/api/audit/summary")
        assert response.status_code == 200
        payload = response.json()
        assert payload["quarantined_total"] is None
        assert payload["tables"]["clean_patients"] is None
