#!/bin/sh
# Starts the Music Streamer inside the container.
#
# YouTube changes often, and an old yt-dlp then stops working. So yt-dlp is updated when the container
# starts and once a day afterwards, into its own environment in the data volume (/data/yt-dlp), just like
# the systemd timer does for the regular installation. Switch it off with YTDLP_AUTO_UPDATE=0 in config.env
# (or the environment variable MS_YTDLP_AUTO_UPDATE=0) to keep the version from the image.
set -eu

VENV=/data/yt-dlp

update_ytdlp() {
  if [ ! -x "$VENV/bin/python" ]; then
    python3 -m venv "$VENV" || return 1
  fi
  "$VENV/bin/python" -m pip install --quiet --disable-pip-version-check --no-cache-dir --upgrade "yt-dlp[default]"
}

if [ "${MS_YTDLP_AUTO_UPDATE:-${YTDLP_AUTO_UPDATE:-1}}" = "1" ]; then
  if update_ytdlp; then
    echo "yt-dlp $("$VENV/bin/yt-dlp" --version) ready"
  else
    echo "yt-dlp update failed (no internet?), using the existing version." >&2
  fi
  if [ -x "$VENV/bin/yt-dlp" ]; then
    export MS_YTDLP="$VENV/bin/yt-dlp"
  fi
  # daily update in the background; yt-dlp starts anew for every download, no restart needed
  (
    while sleep 86400; do
      update_ytdlp || echo "Daily yt-dlp update failed, next attempt tomorrow." >&2
    done
  ) &
fi

exec python3 -m music_streamer "$@"
