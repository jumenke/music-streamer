#!/usr/bin/env bash
# Music Streamer – installation as a systemd service (Debian/Ubuntu, x86_64 or ARM64)
#
#   sudo ./install.sh                      # port 88, speakers are found automatically
#   sudo ./install.sh --port 8088          # other port
#   sudo ./install.sh --speaker 192.168.1.31 --speaker 192.168.1.32
#
# Running it again = update (settings and playlist are kept).
set -euo pipefail

PREFIX=/opt/music-streamer
CONF_DIR=/etc/music-streamer
CONF="$CONF_DIR/config.env"
DATA=/var/lib/music-streamer
SERVICE_USER=musicstreamer
UNIT_DIR=/etc/systemd/system
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PORT=""
TITLE=""
SPEAKERS=()
FIREWALL=1
USE_UV=0

say()  { printf '\n\033[1;33m==>\033[0m %s\n' "$*"; }
ok()   { printf '  \033[1;32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[1;35m!\033[0m %s\n' "$*"; }
die()  { printf '\n\033[1;31mError:\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Install or update the Music Streamer.

  sudo ./install.sh [options]

Options:
  --port N          port of the web interface (default 88)
  --speaker IP      IP address of a speaker, in case automatic discovery does not find it
                    (can be given several times)
  --title TEXT      name shown at the top of the web interface
  --no-firewall     leave the firewall (ufw/firewalld) alone
  --use-uv          bring Python 3.12 via uv, even if the system Python is new enough
  -h, --help        this help

All other settings (password, cache, playlist limits …) are in /etc/music-streamer/config.env,
a copy of the standard configuration config.env. After changing it:
sudo systemctl restart music-streamer
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port) PORT="${2:-}"; shift 2 ;;
    --speaker) SPEAKERS+=("${2:-}"); shift 2 ;;
    --title) TITLE="${2:-}"; shift 2 ;;
    --no-firewall) FIREWALL=0; shift ;;
    --use-uv) USE_UV=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage; die "Unknown option: $1" ;;
  esac
done

trap 'printf "\n\033[1;31mInstallation aborted\033[0m (line %s). The message above gives the reason – fix it and simply run the script again.\n" "$LINENO" >&2' ERR

[[ $EUID -eq 0 ]] || die "Please run with sudo:  sudo ./install.sh"
[[ -z "$PORT" || "$PORT" =~ ^[0-9]+$ ]] || die "--port needs a number."
if [[ -n "$PORT" ]] && (( PORT < 1 || PORT > 65535 )); then die "There is no port $PORT."; fi
command -v systemctl >/dev/null || die "systemd is required."
command -v apt-get >/dev/null || die "This script is for Debian/Ubuntu (apt). See the README for other systems."
[[ -d "$SRC/app/music_streamer" ]] || die "Please run it from the music-streamer folder."

ARCH="$(uname -m)"
case "$ARCH" in
  x86_64|amd64) DENO_TARGET="x86_64-unknown-linux-gnu"; UV_TARGET="x86_64-unknown-linux-gnu" ;;
  aarch64|arm64) DENO_TARGET="aarch64-unknown-linux-gnu"; UV_TARGET="aarch64-unknown-linux-gnu" ;;
  *) DENO_TARGET=""; UV_TARGET=""; warn "Processor $ARCH: there is no Deno for it – YouTube then only works partly." ;;
esac

python_ok() { "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; }

# ---------------------------------------------------------------- packages
say "Installing packages (Python, ffmpeg, curl, unzip) …"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv ffmpeg curl ca-certificates unzip iproute2 >/dev/null
ok "ffmpeg $(ffmpeg -version | head -n1 | awk '{print $3}')"

# --------------------------------------------------------- user and folders
say "Creating the service user and folders …"
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "$DATA" --no-create-home --shell /usr/sbin/nologin \
    --comment "Music Streamer" "$SERVICE_USER"
  ok "User $SERVICE_USER created"
else
  ok "User $SERVICE_USER exists already"
fi
install -d -m 755 "$PREFIX" "$PREFIX/bin" "$CONF_DIR"
install -d -m 750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$DATA"

# ----------------------------------------------------------------- program
say "Copying the program to $PREFIX …"
rm -rf "$PREFIX/app.new"
cp -r "$SRC/app" "$PREFIX/app.new"
find "$PREFIX/app.new" -name '__pycache__' -type d -prune -exec rm -rf {} +
rm -rf "$PREFIX/app"
mv "$PREFIX/app.new" "$PREFIX/app"
chmod -R u=rwX,go=rX "$PREFIX/app"
install -m 644 "$SRC/requirements.txt" "$PREFIX/requirements.txt"
install -m 644 "$SRC/README.md" "$PREFIX/README.md"
install -m 755 "$SRC/update.sh" "$PREFIX/update.sh"
install -m 755 "$SRC/uninstall.sh" "$PREFIX/uninstall.sh"
rm -f "$PREFIX/config.example.env"   # left over from older versions
ok "Program files updated"

# ------------------------------------------------------------------ Python
say "Setting up the Python environment …"
PYTHON=""
if [[ $USE_UV -eq 0 ]] && python_ok python3; then
  PYTHON="$(command -v python3)"
  ok "System Python $("$PYTHON" -c 'import platform; print(platform.python_version())') is new enough"
else
  [[ -n "$UV_TARGET" ]] || die "Python 3.11 or newer is missing and cannot be fetched automatically for $ARCH."
  if [[ $USE_UV -eq 1 ]]; then
    warn "Bringing Python 3.12 via uv (--use-uv)."
  else
    warn "System Python is older than 3.11 (yt-dlp and pychromecast need 3.11+) – fetching Python 3.12 via uv."
  fi
  if [[ ! -x "$PREFIX/bin/uv" ]]; then
    tmp="$(mktemp -d)"
    curl -fsSL -o "$tmp/uv.tar.gz" "https://github.com/astral-sh/uv/releases/latest/download/uv-$UV_TARGET.tar.gz"
    tar -xzf "$tmp/uv.tar.gz" -C "$tmp"
    install -m 755 "$tmp/uv-$UV_TARGET/uv" "$PREFIX/bin/uv"
    rm -rf "$tmp"
  fi
  export UV_PYTHON_INSTALL_DIR="$PREFIX/python"
  "$PREFIX/bin/uv" python install 3.12 >/dev/null
  PYTHON="$("$PREFIX/bin/uv" python find 3.12)"
  chmod -R go+rX "$PREFIX/python"
  ok "Python $("$PYTHON" -c 'import platform; print(platform.python_version())') in $PREFIX/python"
fi
if [[ -x "$PREFIX/venv/bin/python" ]] && python_ok "$PREFIX/venv/bin/python" \
   && [[ "$("$PREFIX/venv/bin/python" -c 'import sys; print(sys.base_prefix)')" == "$("$PYTHON" -c 'import sys; print(sys.base_prefix)')" ]]; then
  ok "Virtual environment exists"
else
  rm -rf "$PREFIX/venv"
  "$PYTHON" -m venv "$PREFIX/venv"
  ok "Virtual environment created"
fi
"$PREFIX/venv/bin/python" -m pip install -q --disable-pip-version-check --upgrade pip
"$PREFIX/venv/bin/python" -m pip install -q --disable-pip-version-check --upgrade -r "$PREFIX/requirements.txt"
# precompile: the service itself may not write to /opt
"$PREFIX/venv/bin/python" -m compileall -q "$PREFIX/app" >/dev/null || true
ok "yt-dlp $("$PREFIX/venv/bin/yt-dlp" --version), $("$PREFIX/venv/bin/python" -m pip show pychromecast 2>/dev/null | awk '/^Version/{print "pychromecast " $2}')"

# -------------------------------------------------------------------- Deno
say "Deno for YouTube (yt-dlp needs a JavaScript runtime) …"
deno_version() { "$PREFIX/bin/deno" --version 2>/dev/null | awk 'NR==1{print $2}'; }
deno_new_enough() {
  local v; v="$(deno_version)"
  [[ -n "$v" ]] && [[ "$(printf '%s\n%s\n' "2.3.0" "$v" | sort -V | head -n1)" == "2.3.0" ]]
}
if [[ -z "$DENO_TARGET" ]]; then
  warn "Skipped (processor $ARCH)."
elif deno_new_enough; then
  ok "Deno $(deno_version) present"
else
  tmp="$(mktemp -d)"
  if curl -fsSL -o "$tmp/deno.zip" "https://github.com/denoland/deno/releases/latest/download/deno-$DENO_TARGET.zip"; then
    unzip -o -q "$tmp/deno.zip" -d "$tmp"
    install -m 755 "$tmp/deno" "$PREFIX/bin/deno"
    ok "Deno $(deno_version) installed"
  else
    warn "Could not download Deno – YouTube then only works partly. Later: sudo ./install.sh"
  fi
  rm -rf "$tmp"
fi

# ---------------------------------------------------------------- settings
say "Settings ($CONF) …"
set_conf() {  # set_conf NAME VALUE – replaces the line (also a commented-out one or the old MS_NAME) or appends it
  python3 - "$CONF" "$1" "$2" <<'PY'
import re, sys
path, key, value = sys.argv[1:]
if re.search(r"[\s#\"'\\$]", value):
    value = "'" + value.replace("'", "") + "'"
with open(path, encoding="utf-8") as f:
    lines = f.read().splitlines()
pattern = re.compile(rf"^\s*#?\s*(?:MS_)?{re.escape(key)}=")
for i, line in enumerate(lines):
    if pattern.match(line):
        lines[i] = f"{key}={value}"
        break
else:
    lines.append(f"{key}={value}")
with open(path, "w", encoding="utf-8") as f:
    f.write("\n".join(lines) + "\n")
PY
}
if [[ ! -f "$CONF" ]]; then
  install -m 600 "$SRC/config.env" "$CONF"
  set_conf PORT "${PORT:-88}"   # default for the service; a direct start uses 8088
  ok "Created from the standard configuration config.env"
else
  # older versions wrote the names with MS_ (MS_PORT=88); rename them, the values stay
  sed -i -E 's/^([[:space:]]*#?[[:space:]]*)MS_([A-Z][A-Z0-9_]*=)/\1\2/' "$CONF"
  ok "Existing settings are kept"
fi
# may contain a password (AUTH): readable only by root and the service, which reads it itself
chown "root:$SERVICE_USER" "$CONF"
chmod 640 "$CONF"
[[ -n "$PORT" ]] && set_conf PORT "$PORT"
[[ -n "$TITLE" ]] && set_conf TITLE "${TITLE//\"/}"
if [[ ${#SPEAKERS[@]} -gt 0 ]]; then
  set_conf SPEAKER_HOSTS "$(IFS=,; echo "${SPEAKERS[*]}")"
fi
PORT="$(grep -E '^PORT=' "$CONF" | tail -n1 | cut -d= -f2 | tr -dc '0-9')"
PORT="${PORT:-8088}"
ok "Port $PORT"

# ----------------------------------------------------------------- service
say "Setting up the systemd service …"
install -m 644 "$SRC/systemd/music-streamer.service" "$UNIT_DIR/music-streamer.service"
install -m 644 "$SRC/systemd/music-streamer-update.service" "$UNIT_DIR/music-streamer-update.service"
install -m 644 "$SRC/systemd/music-streamer-update.timer" "$UNIT_DIR/music-streamer-update.timer"
systemctl daemon-reload

if command -v ss >/dev/null; then
  other="$(ss -ltnpH "sport = :$PORT" 2>/dev/null | grep -v 'music_streamer\|python' || true)"
  if [[ -n "$other" ]]; then
    warn "Port $PORT is already used by another program:"
    printf '      %s\n' "$other"
    warn "Choose another port:  sudo ./install.sh --port 8088"
  fi
fi

systemctl enable music-streamer.service >/dev/null 2>&1
systemctl enable --now music-streamer-update.timer >/dev/null 2>&1
systemctl restart music-streamer.service
ok "Service music-streamer started (also starts after every reboot)"
ok "Daily yt-dlp update active (music-streamer-update.timer)"

# ---------------------------------------------------------------- firewall
if [[ $FIREWALL -eq 1 ]]; then
  if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q "Status: active"; then
    ufw allow "$PORT/tcp" comment "Music Streamer" >/dev/null
    ufw allow 5353/udp comment "mDNS – speaker discovery" >/dev/null
    ok "ufw: port $PORT/tcp and mDNS (5353/udp) opened"
  elif command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then
    firewall-cmd --permanent --add-port="$PORT/tcp" >/dev/null
    firewall-cmd --permanent --add-service=mdns >/dev/null
    firewall-cmd --reload >/dev/null
    ok "firewalld: port $PORT/tcp and mDNS opened"
  fi
fi

# -------------------------------------------------------------------- test
say "Waiting for the service …"
for _ in $(seq 1 30); do
  if curl -fsS -m 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
    ok "Running"
    break
  fi
  sleep 1
done
if ! curl -fsS -m 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
  journalctl -u music-streamer -n 25 --no-pager 2>/dev/null || true
  die "The service does not answer. Log:  journalctl -u music-streamer -e"
fi

addresses="$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' || true)"
printf '\n\033[1;32mDone!\033[0m The Music Streamer is reachable on the LAN at:\n\n'
for ip in $addresses; do printf '    http://%s:%s\n' "$ip" "$PORT"; done
printf '    http://%s:%s   (if the router resolves names)\n\n' "$(hostname)" "$PORT"
printf 'Settings:   %s\nLog:        journalctl -u music-streamer -f\nUninstall:  sudo %s/uninstall.sh\n\n' \
  "$CONF" "$PREFIX"
