from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import json
import math
import os
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Iterable


@dataclass
class IngestionStats:
    read_rows: int = 0
    accepted_rows: int = 0
    quarantined_rows: int = 0
    reasons: Counter[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.reasons is None:
            self.reasons = Counter()


def parse_date_only(raw: str | None) -> date | None:
    if not raw:
        return None
    value = raw.strip()
    if not value:
        return None
    # Handle ISO timestamps, Z suffix, or YYYY-MM-DD
    candidate = value.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(candidate).date()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def row_fingerprint(table: str, row: dict[str, str]) -> str:
    canonical = json.dumps({"table": table, "row": row}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def tokenize_id(raw_id: str, salt: bytes) -> str:
    digest = hmac.new(salt, raw_id.strip().encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    return f"pt_{digest}"


def normalize_drug_name(description: str | None) -> str:
    if not description:
        return ""
    cleaned = " ".join(description.lower().split())
    if "metformin" in cleaned:
        return "metformin"
    return cleaned


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode = WAL;
        PRAGMA foreign_keys = OFF;

        CREATE TABLE IF NOT EXISTS token_map (
            raw_patient_id TEXT PRIMARY KEY,
            patient_token  TEXT UNIQUE NOT NULL
        );

        CREATE TABLE IF NOT EXISTS clean_patients (
            patient_token TEXT PRIMARY KEY,
            birth_date    TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS clean_conditions (
            row_fingerprint TEXT PRIMARY KEY,
            patient_token   TEXT NOT NULL,
            code            TEXT NOT NULL,
            description     TEXT,
            start_date      TEXT,
            stop_date       TEXT
        );

        CREATE TABLE IF NOT EXISTS clean_medications (
            row_fingerprint TEXT PRIMARY KEY,
            patient_token   TEXT NOT NULL,
            code            TEXT,
            drug_name       TEXT NOT NULL,
            start_date      TEXT NOT NULL,
            stop_date       TEXT
        );

        CREATE TABLE IF NOT EXISTS clean_observations (
            row_fingerprint TEXT PRIMARY KEY,
            patient_token   TEXT NOT NULL,
            code            TEXT NOT NULL,
            description     TEXT,
            obs_date        TEXT NOT NULL,
            value_num       REAL NOT NULL,
            unit            TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS quarantine (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            source_table    TEXT NOT NULL,
            reason          TEXT NOT NULL,
            row_fingerprint TEXT,
            raw_payload     TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS rule_audit (
            source_table TEXT NOT NULL,
            rule_name    TEXT NOT NULL,
            affected     INTEGER NOT NULL,
            PRIMARY KEY (source_table, rule_name)
        );

        CREATE INDEX IF NOT EXISTS idx_conditions_patient_code
            ON clean_conditions(patient_token, code);
        CREATE INDEX IF NOT EXISTS idx_medications_patient_drug
            ON clean_medications(patient_token, drug_name);
        CREATE INDEX IF NOT EXISTS idx_medications_code
            ON clean_medications(code);
        CREATE INDEX IF NOT EXISTS idx_medications_start
            ON clean_medications(start_date);
        CREATE INDEX IF NOT EXISTS idx_observations_patient_code
            ON clean_observations(patient_token, code);
        CREATE INDEX IF NOT EXISTS idx_observations_code_unit
            ON clean_observations(code, unit);
        CREATE INDEX IF NOT EXISTS idx_observations_date
            ON clean_observations(obs_date);
        """
    )


def record_quarantine(
    conn: sqlite3.Connection,
    stats: IngestionStats,
    table: str,
    reason: str,
    row: dict[str, str],
    fp: str | None = None,
) -> None:
    redacted_keys = {
        "Id", "PATIENT", "FIRST", "LAST", "MAIDEN", "PREFIX", "SUFFIX",
        "SSN", "DRIVERS", "PASSPORT", "BIRTHPLACE", "ADDRESS", "CITY",
        "STATE", "COUNTY", "ZIP", "LAT", "LON", "DEATHDATE",
    }
    safe_row = {
        key: "[REDACTED]" if key in redacted_keys else value
        for key, value in row.items()
    }
    stats.quarantined_rows += 1
    stats.reasons[reason] += 1
    conn.execute(
        """
        INSERT INTO quarantine (source_table, reason, row_fingerprint, raw_payload)
        VALUES (?, ?, ?, ?)
        """,
        (table, reason, fp, json.dumps(safe_row, sort_keys=True)),
    )


def iter_csv(path: Path) -> Iterable[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            yield {k: (v.strip() if isinstance(v, str) else "") for k, v in row.items() if k is not None}


def ingest_patients(conn: sqlite3.Connection, csv_path: Path, salt: bytes) -> IngestionStats:
    stats = IngestionStats()
    seen_fps: set[str] = set()

    for row in iter_csv(csv_path):
        stats.read_rows += 1
        fp = row_fingerprint("patients", row)
        raw_id = row.get("Id", "")
        birth = parse_date_only(row.get("BIRTHDATE"))

        if not raw_id:
            record_quarantine(conn, stats, "patients", "missing_patient_id", row, fp)
            continue
        if birth is None or birth > date.today():
            record_quarantine(conn, stats, "patients", "invalid_birth_date", row, fp)
            continue
        if fp in seen_fps:
            record_quarantine(conn, stats, "patients", "duplicate_row", row, fp)
            continue

        seen_fps.add(fp)
        token = tokenize_id(raw_id, salt)
        conn.execute(
            "INSERT OR IGNORE INTO token_map (raw_patient_id, patient_token) VALUES (?, ?)",
            (raw_id, token),
        )
        conn.execute(
            "INSERT OR IGNORE INTO clean_patients (patient_token, birth_date) VALUES (?, ?)",
            (token, birth.isoformat()),
        )
        stats.accepted_rows += 1

    return stats


def known_patient_tokens(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        raw_id: token
        for raw_id, token in conn.execute("SELECT raw_patient_id, patient_token FROM token_map")
    }


def ingest_conditions(
    conn: sqlite3.Connection, csv_path: Path, patient_lookup: dict[str, str]
) -> IngestionStats:
    stats = IngestionStats()
    seen_fps: set[str] = set()

    for row in iter_csv(csv_path):
        stats.read_rows += 1
        fp = row_fingerprint("conditions", row)
        raw_patient = row.get("PATIENT", "")
        code = row.get("CODE", "")
        start = parse_date_only(row.get("START"))
        stop = parse_date_only(row.get("STOP"))

        token = patient_lookup.get(raw_patient)
        if not token:
            record_quarantine(conn, stats, "conditions", "unknown_patient", row, fp)
            continue
        if not code:
            record_quarantine(conn, stats, "conditions", "missing_code", row, fp)
            continue
        if row.get("START") and start is None:
            record_quarantine(conn, stats, "conditions", "invalid_start_date", row, fp)
            continue
        if start and stop and stop < start:
            record_quarantine(conn, stats, "conditions", "stop_before_start", row, fp)
            continue
        if fp in seen_fps:
            record_quarantine(conn, stats, "conditions", "duplicate_row", row, fp)
            continue

        seen_fps.add(fp)
        conn.execute(
            """
            INSERT OR IGNORE INTO clean_conditions
                (row_fingerprint, patient_token, code, description, start_date, stop_date)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                fp,
                token,
                code,
                row.get("DESCRIPTION", ""),
                start.isoformat() if start else None,
                stop.isoformat() if stop else None,
            ),
        )
        stats.accepted_rows += 1

    return stats


def ingest_medications(
    conn: sqlite3.Connection, csv_path: Path, patient_lookup: dict[str, str]
) -> IngestionStats:
    stats = IngestionStats()
    seen_fps: set[str] = set()

    for row in iter_csv(csv_path):
        stats.read_rows += 1
        fp = row_fingerprint("medications", row)
        raw_patient = row.get("PATIENT", "")
        start = parse_date_only(row.get("START"))
        stop = parse_date_only(row.get("STOP"))

        token = patient_lookup.get(raw_patient)
        if not token:
            record_quarantine(conn, stats, "medications", "unknown_patient", row, fp)
            continue
        if start is None:
            record_quarantine(conn, stats, "medications", "invalid_start_date", row, fp)
            continue
        if stop and stop < start:
            record_quarantine(conn, stats, "medications", "stop_before_start", row, fp)
            continue
        if fp in seen_fps:
            record_quarantine(conn, stats, "medications", "duplicate_row", row, fp)
            continue

        seen_fps.add(fp)
        drug_name = normalize_drug_name(row.get("DESCRIPTION"))
        conn.execute(
            """
            INSERT OR IGNORE INTO clean_medications
                (row_fingerprint, patient_token, code, drug_name, start_date, stop_date)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                fp,
                token,
                row.get("CODE", ""),
                drug_name,
                start.isoformat(),
                stop.isoformat() if stop else None,
            ),
        )
        stats.accepted_rows += 1

    return stats


def ingest_observations(
    conn: sqlite3.Connection, csv_path: Path, patient_lookup: dict[str, str]
) -> IngestionStats:
    stats = IngestionStats()
    seen_fps: set[str] = set()

    for row in iter_csv(csv_path):
        stats.read_rows += 1
        fp = row_fingerprint("observations", row)
        raw_patient = row.get("PATIENT", "")
        code = row.get("CODE", "")
        obs_date = parse_date_only(row.get("DATE"))
        unit = row.get("UNITS", "")
        raw_val = row.get("VALUE", "")

        token = patient_lookup.get(raw_patient)
        if not token:
            record_quarantine(conn, stats, "observations", "unknown_patient", row, fp)
            continue
        if not code:
            record_quarantine(conn, stats, "observations", "missing_code", row, fp)
            continue
        if obs_date is None:
            record_quarantine(conn, stats, "observations", "invalid_date", row, fp)
            continue
        if code == "4548-4" and unit != "%":
            record_quarantine(conn, stats, "observations", "hba1c_wrong_unit", row, fp)
            continue
        try:
            value_num = float(raw_val)
        except ValueError:
            record_quarantine(conn, stats, "observations", "non_numeric_value", row, fp)
            continue
        if not math.isfinite(value_num):
            record_quarantine(conn, stats, "observations", "non_finite_value", row, fp)
            continue
        if fp in seen_fps:
            record_quarantine(conn, stats, "observations", "duplicate_row", row, fp)
            continue

        seen_fps.add(fp)
        conn.execute(
            """
            INSERT OR IGNORE INTO clean_observations
                (row_fingerprint, patient_token, code, description, obs_date, value_num, unit)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (fp, token, code, row.get("DESCRIPTION", ""), obs_date.isoformat(), value_num, unit),
        )
        stats.accepted_rows += 1

    return stats


def persist_audit(conn: sqlite3.Connection, table: str, stats: IngestionStats) -> None:
    for rule, count in stats.reasons.items():
        conn.execute(
            """
            INSERT INTO rule_audit (source_table, rule_name, affected)
            VALUES (?, ?, ?)
            ON CONFLICT(source_table, rule_name)
            DO UPDATE SET affected = rule_audit.affected + excluded.affected
            """,
            (table, rule, count),
        )


def run_ingestion(data_dir: Path, db_path: Path, salt: bytes) -> dict[str, IngestionStats]:
    required = ["patients.csv", "conditions.csv", "medications.csv", "observations.csv"]
    missing = [name for name in required if not (data_dir / name).is_file()]
    if missing:
        raise FileNotFoundError(f"Missing required CSV files in {data_dir}: {', '.join(missing)}")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        init_db(conn)
        results: dict[str, IngestionStats] = {}

        with conn:
            # Make a run a complete refresh of the warehouse rather than
            # appending quarantine and audit history to an earlier run.
            conn.execute("DELETE FROM quarantine")
            conn.execute("DELETE FROM rule_audit")
            conn.execute("DELETE FROM clean_observations")
            conn.execute("DELETE FROM clean_medications")
            conn.execute("DELETE FROM clean_conditions")
            conn.execute("DELETE FROM clean_patients")
            conn.execute("DELETE FROM token_map")

            p_stats = ingest_patients(conn, data_dir / "patients.csv", salt)
            persist_audit(conn, "patients", p_stats)
            results["patients"] = p_stats

            lookup = known_patient_tokens(conn)

            for name, fn in (
                ("conditions", ingest_conditions),
                ("medications", ingest_medications),
                ("observations", ingest_observations),
            ):
                stats = fn(conn, data_dir / f"{name}.csv", lookup)
                persist_audit(conn, name, stats)
                results[name] = stats

        return results
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest and quarantine clinical CSVs.")
    parser.add_argument("--data-dir", required=True, type=Path, help="Folder containing the 4 CSVs.")
    parser.add_argument("--db-path", type=Path, default=Path("data/cruztirax.sqlite"))
    args = parser.parse_args()

    salt_env = os.environ.get("CRUZTIRAX_TOKEN_SALT", "")
    salt = salt_env.encode("utf-8") if salt_env else b"local-dev-change-in-prod"

    results = run_ingestion(args.data_dir, args.db_path, salt)
    for table, stats in results.items():
        print(
            f"{table}: read={stats.read_rows} accepted={stats.accepted_rows} "
            f"quarantined={stats.quarantined_rows} reasons={dict(stats.reasons)}"
        )


if __name__ == "__main__":
    main()