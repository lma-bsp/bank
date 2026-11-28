#!/usr/bin/env bash
# Restart the bank service from the repo root. Thin wrapper over scripts/restart.sh, which rebuilds
# and restarts api + worker (postgres is left running) and waits for /healthz.
# Usage: ./restart.sh [--sync-discord]
exec "$(dirname "$0")/scripts/restart.sh" "$@"
