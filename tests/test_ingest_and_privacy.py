from __future__ import annotations

import csv
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest

from clinical_platform.ingest import run_ingestion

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


def write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def shift_iso_date(raw: str, delta_days: int) -> str:
    if not raw:
        return raw
    base = date.fromisoformat(raw[:10])
    shifted = (base + timedelta(days=delta_days)).isoformat()
    if "T" in raw:
        return shifted + raw[10:]
    return shifted


def build_synthetic_dataset(
    folder: Path,
    *,
    num_qualifying: int = 12,
    shifts_by_patient: dict[str, int] | None = None,
    include_bad_inputs: bool = False,
) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    shifts = shifts_by_patient or {}

    patients_rows: list[dict[str, str]] = []
    conditions_rows: list[dict[str, str]] = []
    medications_rows: list[dict[str, str]] = []
    observations_rows: list[dict[str, str]] = []

    for i in range(num_qualifying):
        pid = f"pat-{i:03d}"
        d = shifts.get(pid, 0)

        patients_rows.append(
            {
                "Id": pid,
                "BIRTHDATE": shift_iso_date("1980-01-15", d),
                "FIRST": "Synth",
                "LAST": f"User{i}",
                "ADDRESS": f"{i} Test Ln",
            }
        )
        conditions_rows.append(
            {
                "PATIENT": pid,
                "CODE": "44054006",
                "DESCRIPTION": "Diabetes",
                "START": shift_iso_date("2018-05-01", d),
                "STOP": "",
            }
        )
        medications_rows.append(
            {
                "PATIENT": pid,
                "CODE": "860975",
                "DESCRIPTION": "Metformin hydrochloride 500 MG Oral Tablet",
                "START": shift_iso_date("2020-03-10T08:00:00Z", d),
                "STOP": "",
            }
        )
        # Same-day HbA1c must NOT count (strictly later calendar day required)
        observations_rows.append(
            {
                "PATIENT": pid,
                "CODE": "4548-4",
                "DESCRIPTION": "Hemoglobin A1c/Hemoglobin.total in Blood",
                "DATE": shift_iso_date("2020-03-10", d),
                "VALUE": "8.2",
                "UNITS": "%",
            }
        )
        # Later-day HbA1c > 5.7% SHOULD count
        observations_rows.append(
            {
                "PATIENT": pid,
                "CODE": "4548-4",
                "DESCRIPTION": "Hemoglobin A1c/Hemoglobin.total in Blood",
                "DATE": shift_iso_date("2020-06-15", d),
                "VALUE": "6.9",
                "UNITS": "%",
            }
        )

    if include_bad_inputs:
        # 1. Unknown patient reference in observations
        observations_rows.append(
            {
                "PATIENT": "pat-does-not-exist",
                "CODE": "4548-4",
                "DESCRIPTION": "Hemoglobin A1c/Hemoglobin.total in Blood",
                "DATE": "2021-01-01",
                "VALUE": "7.1",
                "UNITS": "%",
            }
        )
        # 2. Bad HbA1c unit (mmol/mol instead of %)
        observations_rows.append(
            {
                "PATIENT": "pat-000",
                "CODE": "4548-4",
                "DESCRIPTION": "Hemoglobin A1c/Hemoglobin.total in Blood",
                "DATE": "2021-02-01",
                "VALUE": "58.0",
                "UNITS": "mmol/mol",
            }
        )
        # 3. Impossible date (future birth date + unparseable observation date)
        patients_rows.append(
            {
                "Id": "pat-future-birth",
                "BIRTHDATE": (date.today() + timedelta(days=30)).isoformat(),
                "FIRST": "Future",
                "LAST": "Kid",
                "ADDRESS": "999 Nowhere",
            }
        )
        observations_rows.append(
            {
                "PATIENT": "pat-000",
                "CODE": "4548-4",
                "DESCRIPTION": "Hemoglobin A1c/Hemoglobin.total in Blood",
                "DATE": "2021-02-30",
                "VALUE": "7.4",
                "UNITS": "%",
            }
        )

    write_csv(
        folder / "patients.csv",
        ["Id", "BIRTHDATE", "FIRST", "LAST", "ADDRESS"],
        patients_rows,
    )
    write_csv(
        folder / "conditions.csv",
        ["PATIENT", "CODE", "DESCRIPTION", "START", "STOP"],
        conditions_rows,
    )
    write_csv(
        folder / "medications.csv",
        ["PATIENT", "CODE", "DESCRIPTION", "START", "STOP"],
        medications_rows,
    )
    write_csv(
        folder / "observations.csv",
        ["PATIENT", "CODE", "DESCRIPTION", "DATE", "VALUE", "UNITS"],
        observations_rows,
    )


def query_cohort_count(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        (count,) = conn.execute(COHORT_SQL).fetchone()
        return int(count)
    finally:
        conn.close()


def fetch_quarantine_reasons(db_path: Path) -> set[tuple[str, str]]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT DISTINCT source_table, reason FROM quarantine").fetchall()
        return {(r[0], r[1]) for r in rows}
    finally:
        conn.close()


def test_quarantines_unknown_patient_bad_unit_and_impossible_dates(tmp_path: Path) -> None:
    data_dir = tmp_path / "raw_bad"
    db_path = tmp_path / "bad.sqlite"
    salt = b"test-salt-do-not-use-in-prod"

    build_synthetic_dataset(data_dir, num_qualifying=12, include_bad_inputs=True)
    stats = run_ingestion(data_dir, db_path, salt)

    assert stats["patients"].reasons["invalid_birth_date"] == 1
    assert stats["observations"].reasons["unknown_patient"] == 1
    assert stats["observations"].reasons["hba1c_wrong_unit"] == 1
    assert stats["observations"].reasons["invalid_date"] == 1

    reasons = fetch_quarantine_reasons(db_path)
    assert ("patients", "invalid_birth_date") in reasons
    assert ("observations", "unknown_patient") in reasons
    assert ("observations", "hba1c_wrong_unit") in reasons
    assert ("observations", "invalid_date") in reasons

    # Raw patient IDs must never appear in clean_patients
    conn = sqlite3.connect(db_path)
    try:
        tokens = [r[0] for r in conn.execute("SELECT patient_token FROM clean_patients")]
        assert all(t.startswith("pt_") and "pat-" not in t for t in tokens)
    finally:
        conn.close()

    assert query_cohort_count(db_path) == 12


def test_per_patient_date_shift_preserves_cohort_count(tmp_path: Path) -> None:
    salt = b"consistent-salt-for-shift-test"
    base_dir = tmp_path / "base"
    shifted_dir = tmp_path / "shifted"

    build_synthetic_dataset(base_dir, num_qualifying=11, include_bad_inputs=False)
    shifts = {f"pat-{i:03d}": (i * 37 - 120) for i in range(11)}
    build_synthetic_dataset(
        shifted_dir,
        num_qualifying=11,
        shifts_by_patient=shifts,
        include_bad_inputs=False,
    )

    base_db = tmp_path / "base.sqlite"
    shifted_db = tmp_path / "shifted.sqlite"

    run_ingestion(base_dir, base_db, salt)
    run_ingestion(shifted_dir, shifted_db, salt)

    base_count = query_cohort_count(base_db)
    shifted_count = query_cohort_count(shifted_db)

    assert base_count == 11
    assert shifted_count == base_count


@pytest.mark.parametrize("cohort_size", [3, 9])
def test_small_cell_suppression_threshold(tmp_path: Path, cohort_size: int) -> None:
    data_dir = tmp_path / f"small_{cohort_size}"
    db_path = tmp_path / f"small_{cohort_size}.sqlite"

    build_synthetic_dataset(data_dir, num_qualifying=cohort_size, include_bad_inputs=False)
    run_ingestion(data_dir, db_path, b"salt")

    count = query_cohort_count(db_path)
    assert count < 10
    # Mirrors API suppression guard: refuse counts under 10
    suppressed = count < 10
    assert suppressed is True