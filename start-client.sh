#!/usr/bin/env bash
# Launch the Factorio client on this desktop (GPU via VirtualGL) and join the local server.
cd "$(dirname "$0")"
export DISPLAY="${DISPLAY:-:1}"
exec vglrun -d egl client/bin/x64/factorio --mp-connect 127.0.0.1:34197 "$@"
