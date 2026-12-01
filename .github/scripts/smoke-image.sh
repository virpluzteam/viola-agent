#!/usr/bin/env bash
# Smoke-test a built viola image: start `viola serve` with fake credentials and check
# /health, /v1 auth and the Twilio signature check.
#
#   .github/scripts/smoke-image.sh <image>
set -euo pipefail

image="${1:?usage: smoke-image.sh <image>}"
name="viola-smoke-$$"
port="${SMOKE_PORT:-18900}"
key="smoke-server-key"

cleanup() {
    if [ "${status:-0}" -ne 0 ]; then docker logs "$name" 2>&1 | tail -50 || true; fi
    docker rm -f "$name" >/dev/null 2>&1 || true
}
trap 'status=$?; cleanup' EXIT

docker run -d --name "$name" -p "127.0.0.1:${port}:8900" \
    -e APP_ENV=development \
    -e LLM_PROVIDER=openrouter \
    -e LLM_API_KEY=sk-smoke-not-a-real-key \
    -e LLM_MODEL_DEFAULT=smoke/model \
    -e TWILIO_ACCOUNT_SID=ACsmoke00000000000000000000000000 \
    -e TWILIO_AUTH_TOKEN=smoke-auth-token \
    -e TWILIO_WHATSAPP_NUMBER=whatsapp:+10000000000 \
    -e VIOLA_API_SERVER_KEY="$key" \
    "$image" >/dev/null

base="http://127.0.0.1:${port}"
for _ in $(seq 1 60); do
    if curl -fsS "$base/health" >/dev/null 2>&1; then break; fi
    sleep 1
done

expect() {  # expect <status> <description> <curl args...>
    local want="$1" what="$2"; shift 2
    local got
    got=$(curl -s -o /dev/null -w '%{http_code}' "$@")
    if [ "$got" != "$want" ]; then
        echo "FAIL: $what: expected $want, got $got" >&2
        return 1
    fi
    echo "ok:   $what ($got)"
}

expect 200 "GET /health" "$base/health"
expect 401 "GET /v1/models without key" "$base/v1/models"
expect 200 "GET /v1/models with key" -H "Authorization: Bearer $key" "$base/v1/models"
expect 403 "POST /twilio/webhook unsigned" -X POST -d "From=whatsapp:+10000000001" \
    "$base/twilio/webhook"

docker exec "$name" viola --version
echo "smoke test passed"
