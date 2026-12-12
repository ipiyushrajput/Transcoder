#!/usr/bin/env bash
#
# Install the system packages the Transcoder needs on Ubuntu 24.04 (or 22.04), before
# deploy/install.sh. Safe to re-run: anything already present at a usable version is kept.
#
#   sudo deploy/prereqs-ubuntu.sh
#
# Python: 24.04 ships 3.12 and is used as is. 22.04 ships 3.10, so 3.12 comes from the
#         deadsnakes PPA and install.sh picks it up as python3.12.
# FFmpeg: Ubuntu 24.04's ffmpeg (6.1) already includes libx264, libx265 and all three AV1
#         encoders — libsvtav1, libaom-av1 and librav1e — so no custom build is needed. This
#         script checks that and says which encoders are missing on any other release.
# Node:   the frontend build needs 20+; Ubuntu's own is older, so Node 22 comes from NodeSource.
# nginx:  Ubuntu's own (1.24 on 24.04). A host that already runs StreamLens's pinned nginx
#         (1.30.7 from nginx.org) is left exactly as it is — the Transcoder works with either.
set -euo pipefail

log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
fail() { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

case "${1:-}" in
  -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
  "") ;;
  *) fail "unknown option: $1" ;;
esac

[ "$(id -u)" -eq 0 ] || fail "Run this as root (sudo)."
# shellcheck disable=SC1091
. /etc/os-release
[ "${ID:-}" = "ubuntu" ] || echo "note: written for Ubuntu; this is ${PRETTY_NAME:-unknown}."

export DEBIAN_FRONTEND=noninteractive

log "Base packages"
apt-get update -q
apt-get install -y -q ca-certificates curl gnupg git rsync iproute2 logrotate \
  build-essential mysql-client ffmpeg

# --- Python 3.12+ -------------------------------------------------------------------------
python_ok() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; }

found_python=""
for candidate in python3.13 python3.12 python3; do
  if command -v "$candidate" >/dev/null && python_ok "$candidate"; then found_python="$candidate"; break; fi
done
if [ -n "$found_python" ]; then
  log "Python $("$found_python" -V 2>&1 | cut -d' ' -f2) ($found_python) is new enough"
  apt-get install -y -q "${found_python##*/}-venv" "${found_python##*/}-dev" 2>/dev/null ||
    apt-get install -y -q python3-venv python3-dev
else
  log "Python 3.12 from the deadsnakes PPA (this release ships $(python3 -V 2>&1 || echo none))"
  apt-get install -y -q software-properties-common
  add-apt-repository -y ppa:deadsnakes/ppa
  apt-get update -q
  apt-get install -y -q python3.12 python3.12-venv python3.12-dev
fi

# --- nginx ----------------------------------------------------------------------------------
if command -v nginx >/dev/null; then
  log "nginx $(nginx -v 2>&1 | sed -nE 's|.*nginx/([0-9.]+).*|\1|p') is installed; kept as it is"
else
  log "nginx from Ubuntu"
  apt-get install -y -q nginx
fi
mkdir -p /etc/nginx/snippets /etc/nginx/conf.d
systemctl enable nginx >/dev/null 2>&1 || true

# --- Node 20+ --------------------------------------------------------------------------------
node_major() { node --version 2>/dev/null | sed -E 's/^v([0-9]+).*/\1/'; }
if [ "$(node_major || echo 0)" -ge 20 ] 2>/dev/null; then
  log "Node $(node --version) is new enough"
else
  log "Node 22 from NodeSource"
  curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
  apt-get install -y -q nodejs
fi

# --- FFmpeg encoders --------------------------------------------------------------------------
log "FFmpeg: $(ffmpeg -hide_banner -version | head -n1)"
encoders="$(ffmpeg -hide_banner -encoders 2>/dev/null)"
missing=()
for enc in libx264 libx265 libsvtav1 libaom-av1 librav1e; do
  if printf '%s\n' "$encoders" | grep -qw "$enc"; then
    printf '    %-11s available\n' "$enc"
  else
    printf '    %-11s MISSING\n' "$enc"
    missing+=("$enc")
  fi
done
if [ "${#missing[@]}" -gt 0 ]; then
  echo "note: this FFmpeg lacks ${missing[*]}. The UI offers only the encoders FFmpeg has, so"
  echo "      jobs still run; for the full set use Ubuntu 24.04's ffmpeg, or point FFMPEG_PATH and"
  echo "      FFPROBE_PATH in backend/.env at a build that includes them."
fi

log "Prerequisites done. Next: put backend/.env in place and run: sudo deploy/install.sh"
