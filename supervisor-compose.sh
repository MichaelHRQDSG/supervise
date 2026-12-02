#!/usr/bin/env bash
# docker compose wrapper for mini-supervisor.
set -Eeuo pipefail

BASE="/data/mini_program/supervisor"
ENV_FILE="${BASE}/supervisor.env"

[[ -f "${ENV_FILE}" ]] || {
  echo "缺少 ${ENV_FILE}，请先运行 ${BASE}/setup.sh" >&2
  exit 1
}

exec docker compose \
  --project-name mini-supervisor \
  --file "${BASE}/compose.yml" \
  --env-file "${ENV_FILE}" \
  "$@"
