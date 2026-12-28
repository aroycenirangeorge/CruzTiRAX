# CruzTiRAX

CruzTiRAX is a local, privacy-focused clinical cohort console. It:

1. Reads four Synthea-style CSV files.
2. Pseudonymizes patient IDs with HMAC-SHA256.
3. Validates and normalizes rows into a read-only SQLite warehouse.
4. Quarantines invalid rows and records aggregate rule audit counts.
5. Serves fixed cohort counts and a guarded aggregate-query API.
6. Presents the results in a small browser console.

The API never exposes raw patient IDs and applies small-cell suppression below 10.

## Project layout

- `src/clinical_platform/ingest.py` — CSV ingestion and SQLite warehouse
- `src/clinical_platform/api.py` — FastAPI routes and small-cell suppression
- `src/clinical_platform/nl2sql_guard.py` — read-only aggregate SQL validation
- `static/index.html` — browser console
- `tests/` — ingestion, privacy, guard, and API tests
- `scripts/run.sh` — repeatable ingestion, verification, and server launcher

## Requirements

- Python 3.10 or newer
- A virtual environment is recommended
- Packages: `fastapi`, `uvicorn`, `pydantic`, `pytest`

Install from a prepared environment:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install fastapi uvicorn pydantic pytest
```

## Prepare data

Place these CSV files under `data/`

```text
patients.csv
conditions.csv
medications.csv
observations.csv
```

Set a stable, private tokenization salt before ingestion:

```bash
export CRUZTIRAX_TOKEN_SALT="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
```

Keep the same salt across runs for the same patient IDs. Do not commit the salt.

## Run the complete pipeline

### One-click command

The easiest way to rebuild the data, run verification, and start the console is:

```bash
chmod +x scripts/run.sh
./scripts/run.sh --data-dir data --db-path data/cruztirax.sqlite --fresh
```

The script:

1. Clears and rebuilds the warehouse for that database path.
2. Runs the full pytest suite.
3. Starts FastAPI on `http://127.0.0.1:8000`.

Open:

- `http://127.0.0.1:8000/`
- `http://127.0.0.1:8000/docs`

If port 8000 is unavailable:

```bash
./scripts/run.sh --data-dir data --db-path data/cruztirax.sqlite --fresh --port 8080
```

## Run without rebuilding

```bash
./scripts/run.sh --data-dir data --db-path data/cruztirax.sqlite
```

This still refreshes warehouse tables and audit state during ingestion.

## Run individual commands

Ingest only:

```bash
export PYTHONPATH=src
export CRUZTIRAX_TOKEN_SALT="replace-with-a-private-stable-salt"
.venv/bin/python -m clinical_platform.ingest \
  --data-dir data \
  --db-path data/cruztirax.sqlite
```

Run tests:

```bash
PYTHONPATH=src .venv/bin/pytest -v
```

Start the API only:

```bash
export PYTHONPATH=src
export CRUZTIRAX_DB_PATH="$PWD/data/cruztirax.sqlite"
.venv/bin/uvicorn clinical_platform.api:app --app-dir src --host 127.0.0.1 --port 8000
```

## API

| Method | Route | Purpose |
|---|---|---|
| GET | `/health` | Verify database connectivity |
| GET | `/api/cohort/metformin-hba1c` | Frozen metformin/HbA1c cohort count |
| GET | `/api/counts/by-code` | Suppressed count for a condition, medication, or observation code |
| GET | `/api/audit/summary` | Suppressed warehouse and quarantine summary |
| POST | `/api/guard/query` | Execute a validated aggregate-only read |

Example:

```bash
curl "http://127.0.0.1:8000/api/cohort/metformin-hba1c"
```

Guarded query example:

```bash
curl -X POST "http://127.0.0.1:8000/api/guard/query" \
  -H "Content-Type: application/json" \
  -d '{"sql":"SELECT COUNT(DISTINCT patient_token) AS patient_count FROM clean_patients"}'
```

## Privacy and validation notes

- Raw patient identifiers are retained only in `token_map`; they are not returned by API routes.
- Quarantine payload fields containing identities are redacted before storage.
- Every SQL API connection is SQLite read-only.
- The SQL guard rejects comments, writes, DDL, `SELECT *`, unknown tables, and non-aggregate queries.
- Counts below 10 are returned as `null` with `status: "suppressed"`.
- The warehouse should not be deployed as a public unauthenticated service.
