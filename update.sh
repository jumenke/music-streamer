#!/usr/bin/env bash
# Update yt-dlp. Runs daily via music-streamer-update.timer, also works by hand:
#   sudo /opt/music-streamer/update.sh           # yt-dlp only
#   sudo /opt/music-streamer/update.sh --deno    # also Deno
# The service does not need a restart: yt-dlp is started anew for every download.
set -euo pipefail

PREFIX=/opt/music-streamer
[[ $EUID -eq 0 ]] || { echo "Please run with sudo." >&2; exit 1; }

before="$("$PREFIX/venv/bin/yt-dlp" --version 2>/dev/null || echo "?")"
"$PREFIX/venv/bin/python" -m pip install -q --disable-pip-version-check --upgrade "yt-dlp[default]"
after="$("$PREFIX/venv/bin/yt-dlp" --version)"
if [[ "$before" != "$after" ]]; then
  echo "yt-dlp updated: $before → $after"
else
  echo "yt-dlp is up to date ($after)"
fi

if [[ "${1:-}" == "--deno" && -x "$PREFIX/bin/deno" ]]; then
  "$PREFIX/bin/deno" upgrade --quiet || echo "Deno update failed (not a problem, everything keeps running)." >&2
  echo "Deno: $("$PREFIX/bin/deno" --version | head -n1)"
fi
