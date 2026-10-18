#!/usr/bin/env bash
# Rebuild and restart the bank (api + worker; postgres is left running), then wait until the
# api answers /healthz. Re-reads .env, so use it after changing config too.
#
# Usage: scripts/restart.sh [--sync-discord]
#   --sync-discord  first refresh BANK_DISCORD_* from the Exchange (scripts/sync_discord_env.sh)
set -euo pipefail

cd "$(dirname "$0")/.."

if [ "${1:-}" = "--sync-discord" ]; then
  scripts/sync_discord_env.sh
fi

echo "building and restarting api + worker..."
docker compose up -d --build api worker

echo -n "waiting for the api"
for _ in $(seq 1 60); do
  if curl -fsS --max-time 3 http://127.0.0.1:8210/healthz >/dev/null 2>&1; then
    echo " up."
    docker compose ps
    exit 0
  fi
  echo -n "."
  sleep 2
done

echo " not healthy after 2 minutes. Last api logs:" >&2
docker compose logs --tail 50 api >&2
exit 1
