#!/usr/bin/env bash
set -euo pipefail

DATA_DIR=""
DB_PATH="data/cruztirax.sqlite"
HOST="127.0.0.1"
PORT="8000"
FRESH=0

usage() {
  cat <<'EOF'
Usage: scripts/run.sh --data-dir /path/to/csvs [options]

Options:
  --data-dir DIR   Directory containing patients.csv, conditions.csv, medications.csv, observations.csv
  --db-path PATH   SQLite output path (default: data/cruztirax.sqlite)
  --host HOST      Uvicorn bind host (default: 127.0.0.1)
  --port PORT      Uvicorn bind port (default: 8000)
  --fresh          Remove existing --db-path before ingesting (avoids duplicate audit counts)
  -h, --help       Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --data-dir)
      DATA_DIR="${2:-}"
      shift 2
      ;;
    --db-path)
      DB_PATH="${2:-}"
      shift 2
      ;;
    --host)
      HOST="${2:-}"
      shift 2
      ;;
    --port)
      PORT="${2:-}"
      shift 2
      ;;
    --fresh)
      FRESH=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage
      exit 1
      ;;
  esac
done

if [[ -z "$DATA_DIR" ]]; then
  echo "Error: --data-dir is required." >&2
  usage
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [[ -x ".venv/bin/python" ]]; then
  PYTHON=".venv/bin/python"
  PYTEST=".venv/bin/pytest"
  UVICORN=".venv/bin/uvicorn"
else
  PYTHON="python3"
  PYTEST="pytest"
  UVICORN="uvicorn"
fi

if [[ "$FRESH" -eq 1 && -f "$DB_PATH" ]]; then
  rm -f "$DB_PATH"
  rm -f "${DB_PATH}-shm" "${DB_PATH}-wal"
fi

export PYTHONPATH="src"
export CRUZTIRAX_DB_PATH="$DB_PATH"
export CRUZTIRAX_TOKEN_SALT="${CRUZTIRAX_TOKEN_SALT:-local-dev-change-in-prod}"

echo "[1/3] Ingesting CSVs from: $DATA_DIR -> $DB_PATH"
"$PYTHON" -m clinical_platform.ingest --data-dir "$DATA_DIR" --db-path "$DB_PATH"

echo "[2/3] Running verification tests"
"$PYTEST" -v tests

echo "[3/3] Starting FastAPI query API on http://${HOST}:${PORT}"
exec "$UVICORN" clinical_platform.api:app \
  --app-dir src \
  --host "$HOST" \
  --port "$PORT"