#!/usr/bin/env bash

if [ -z "${BASH_VERSION:-}" ]; then
  exec bash "$0" "$@"
fi

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$SCRIPT_DIR"
ENV_FILE="${ENV_FILE:-$REPO_ROOT/.env}"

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

export VIOLA_HOST="${VIOLA_HOST:-0.0.0.0}"
export VIOLA_PORT="${VIOLA_PORT:-8900}"

port_in_use_pid() {
  lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null | head -n 1 || true
}

pid="$(port_in_use_pid "$VIOLA_PORT")"
if [[ -n "$pid" ]]; then
  echo "Error: Viola port $VIOLA_PORT is already in use (pid $pid)." >&2
  exit 1
fi

cd "$SCRIPT_DIR"

if ! poetry run python -c "from viola.cli.commands import app" >/dev/null 2>&1; then
  echo "Installing Viola and its runtime dependencies into Poetry env..."
  poetry run pip install -e .
fi

echo "Starting Viola on http://127.0.0.1:${VIOLA_PORT}"
echo "Press Ctrl+C to stop."

exec poetry run viola serve \
  --host "$VIOLA_HOST" \
  --port "$VIOLA_PORT" \
  -w "${VIOLA_WORKSPACE:-$HOME/.viola/workspace}" \
  --verbose