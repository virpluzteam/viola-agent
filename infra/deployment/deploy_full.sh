#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
if [[ ! -f .env ]]; then
	printf '%s\n' 'Missing infra/deployment/.env. Configure it from .env.example before deploying.' >&2
	exit 1
fi

compose=(docker compose --env-file .env)
"${compose[@]}" config --quiet
"${compose[@]}" --parallel "${COMPOSE_BUILD_PARALLEL_LIMIT:-1}" build
"${compose[@]}" up -d --wait --wait-timeout "${DEPLOY_WAIT_TIMEOUT:-300}"
"${compose[@]}" ps
