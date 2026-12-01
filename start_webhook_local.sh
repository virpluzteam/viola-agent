#!/usr/bin/env bash

if [ -z "${BASH_VERSION:-}" ]; then
  exec bash "$0" "$@"
fi

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
ENV_FILE="${ENV_FILE:-$REPO_ROOT/infra/deployment/.env}"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "Error: env file not found at: $ENV_FILE" >&2
  exit 1
fi
if ! command -v poetry >/dev/null 2>&1; then
  echo "Error: poetry is not installed or not in PATH." >&2
  exit 1
fi

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

if [[ -z "${BUSINESS_SERVICE_INTERNAL_URL:-}" \
  || "$BUSINESS_SERVICE_INTERNAL_URL" == "http://backend:8000" \
  || "$BUSINESS_SERVICE_INTERNAL_URL" == "http://business-service:8010" \
  || "$BUSINESS_SERVICE_INTERNAL_URL" == "http://127.0.0.1:8010" ]]; then
  export BUSINESS_SERVICE_INTERNAL_URL="http://127.0.0.1:8080"
fi
if [[ -z "${IDENTITY_SERVICE_INTERNAL_URL:-}" \
  || "$IDENTITY_SERVICE_INTERNAL_URL" == "http://identity-service:8001" \
  || "$IDENTITY_SERVICE_INTERNAL_URL" == "http://127.0.0.1:8001" ]]; then
  export IDENTITY_SERVICE_INTERNAL_URL="http://127.0.0.1:8080"
fi
export WEBHOOK_HOST="${WEBHOOK_HOST:-0.0.0.0}"
export WEBHOOK_PORT="${WEBHOOK_PORT:-8800}"
if [[ -z "${VIOLA_API_BASE:-}" || "$VIOLA_API_BASE" == "http://viola-agent-serve:8900" ]]; then
  export VIOLA_API_BASE="http://127.0.0.1:8900"
fi

port_in_use_pid() {
  lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null | head -n 1 || true
}

pid="$(port_in_use_pid "$WEBHOOK_PORT")"
if [[ -n "$pid" ]]; then
  echo "Error: webhook port $WEBHOOK_PORT is already in use (pid $pid)." >&2
  exit 1
fi

cd "$SCRIPT_DIR"

if ! poetry run python -c "import fastapi, twilio, uvicorn" >/dev/null 2>&1; then
  echo "Installing webhook dependencies into Poetry env..."
  poetry run pip install \
    "fastapi>=0.115.0,<1.0.0" \
    "uvicorn[standard]>=0.32.0,<1.0.0" \
    "twilio>=9.0.0,<10.0.0"
fi

echo "Starting Twilio webhook on http://127.0.0.1:${WEBHOOK_PORT}"
echo "Viola API: ${VIOLA_API_BASE}"
echo "Press Ctrl+C to stop."

exec poetry run uvicorn main:app \
  --host "$WEBHOOK_HOST" \
  --port "$WEBHOOK_PORT" \
  --reload