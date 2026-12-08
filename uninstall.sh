#!/usr/bin/env bash
# Remove the Music Streamer.
#   sudo /opt/music-streamer/uninstall.sh           # program and service gone, playlist/cache/settings stay
#   sudo /opt/music-streamer/uninstall.sh --purge   # everything gone, also data and the service user
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "Please run with sudo." >&2; exit 1; }
PURGE=0
[[ "${1:-}" == "--purge" ]] && PURGE=1

systemctl disable --now music-streamer.service music-streamer-update.timer >/dev/null 2>&1 || true
rm -f /etc/systemd/system/music-streamer.service \
      /etc/systemd/system/music-streamer-update.service \
      /etc/systemd/system/music-streamer-update.timer
systemctl daemon-reload
rm -rf /opt/music-streamer
echo "Service and program removed."

if [[ $PURGE -eq 1 ]]; then
  rm -rf /var/lib/music-streamer /etc/music-streamer
  userdel musicstreamer >/dev/null 2>&1 || true
  echo "Data, settings and service user removed."
else
  echo "Kept: /var/lib/music-streamer (playlist, cache) and /etc/music-streamer (settings)."
  echo "Delete everything: sudo ./uninstall.sh --purge"
fi
echo "Firewall rules (if any were added) are not removed automatically, e.g.: sudo ufw delete allow 88/tcp"
