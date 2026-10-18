#!/usr/bin/env bash
# Copy the Exchange's Discord app + bot settings into the bank's .env as BANK_DISCORD_*.
#
# The Exchange keeps them in Doppler (its docker/.env only holds DOPPLER_TOKEN). Only the keys
# below are copied; the bank never gets the Exchange's Doppler token or any other secret.
# Values are never printed. Re-run after the Exchange rotates any of them, then
# `docker compose up -d` to restart api + worker.
#
# Usage: scripts/sync_discord_env.sh [path/to/Exchange/docker/.env]
set -euo pipefail

BANK_DIR="$(cd "$(dirname "$0")/.." && pwd)"
EXCHANGE_ENV="${1:-$HOME/Exchange/docker/.env}"
BANK_ENV="$BANK_DIR/.env"

[ -r "$EXCHANGE_ENV" ] || { echo "cannot read $EXCHANGE_ENV" >&2; exit 1; }
[ -w "$BANK_ENV" ] || { echo "cannot write $BANK_ENV" >&2; exit 1; }
command -v doppler >/dev/null || { echo "doppler CLI not installed" >&2; exit 1; }

DOPPLER_TOKEN="$(sed -n 's/^DOPPLER_TOKEN=//p' "$EXCHANGE_ENV" | tail -n1 | tr -d '"'"'"'')"
[ -n "$DOPPLER_TOKEN" ] || { echo "no DOPPLER_TOKEN in $EXCHANGE_ENV" >&2; exit 1; }

# Secrets travel over stdin/env only, never argv (visible in ps).
DOPPLER_TOKEN="$DOPPLER_TOKEN" doppler secrets download --no-file --format json \
  | BANK_ENV="$BANK_ENV" python3 -c '
import json, os, sys

# Exchange key -> bank key. The first three are required for login; the last two enable the
# blacklist-role gate.
KEYS = {
    "DISCORD_CLIENT_ID": "BANK_DISCORD_CLIENT_ID",
    "DISCORD_CLIENT_SECRET": "BANK_DISCORD_CLIENT_SECRET",
    "DISCORD_BOT_TOKEN": "BANK_DISCORD_BOT_TOKEN",
    "DISCORD_GUILD_ID": "BANK_DISCORD_GUILD_ID",
    "DISCORD_BLACKLIST_ROLE_ID": "BANK_DISCORD_BLACKLIST_ROLE_ID",
}
src = json.load(sys.stdin)
missing = [k for k in KEYS if not src.get(k)]
if missing:
    sys.exit("missing in the Exchange Doppler config: " + ", ".join(missing))
for k, v in src.items():
    if k in KEYS and any(c in v for c in "\n\r"):
        sys.exit(k + " contains a newline; refusing to write it")

path = os.environ["BANK_ENV"]
lines = open(path).read().splitlines()
wanted = {KEYS[k]: src[k] for k in KEYS}
out, done = [], set()
for line in lines:
    # Replace existing lines, including commented-out placeholders ("# BANK_DISCORD_X=").
    key = line.lstrip("# ").split("=", 1)[0]
    if "=" in line and key in wanted:
        if key not in done:
            out.append(f"{key}={wanted[key]}")
            done.add(key)
        continue
    out.append(line)
rest = [k for k in wanted if k not in done]
if rest:
    out += ["", "# Discord app + bot shared with the Exchange (scripts/sync_discord_env.sh)"]
    out += [f"{k}={wanted[k]}" for k in rest]

tmp = path + ".tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    f.write("\n".join(out) + "\n")
os.replace(tmp, path)
print("updated " + path + ": " + ", ".join(wanted))
'
