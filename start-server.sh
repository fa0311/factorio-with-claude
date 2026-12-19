#!/usr/bin/env bash
# Start the headless Factorio server (game: UDP 34197, RCON: 127.0.0.1:27015).
set -euo pipefail
cd "$(dirname "$0")"
exec server/bin/x64/factorio \
  --start-server server/saves/coop.zip \
  --server-settings server/server-settings.json \
  --port 34197 \
  --rcon-bind 127.0.0.1:27015 \
  --rcon-password "$(cat .rcon-password)"
