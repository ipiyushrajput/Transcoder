#!/usr/bin/env bash
#
# Install or upgrade the Inhouse Transcoder on an Ubuntu host (one machine: nginx + backend).
#
# The UI is served under /transcoder/ and the API under /transcoder/api/, so the Transcoder
# never claims `/` on a host that serves other things.
#
#   sudo deploy/install.sh                      # backend on 127.0.0.1:8020, nginx site on :8090
#   sudo deploy/install.sh --snippet-only       # inside an existing site that owns `/`: then add
#                                               #   include /etc/nginx/snippets/transcoder.conf;
#                                               # to that site's server block
#
# Options:
#   --base-path /transcoder   the path the UI and API are served under (default /transcoder)
#   --snippet-only            install the nginx locations only, not the :8090 site
#
# Ports: backend 8020 (loopback only), site 8090. Never 8001 (Metanalyser) or 8010/8080
# (StreamLens). On a first install, if a port is already bound, this script stops and says
# which one. Run deploy/prereqs-ubuntu.sh first on a fresh host.
#
# Put the environment's backend.env at /opt/transcoder/backend/.env (mode 600) BEFORE the first
# run, so the first run migrates the real database and starts the service. Without one, the
# installer writes a template from .env.example and stops: fill it in and run it again.
#
# Re-running upgrades in place: .env, the data directory and the database are kept; the code
# and the frontend bundle are replaced; migrations run; the backend restarts (running live
# channels are resumed under the same job ids, see backend/lifecycle.py).
set -euo pipefail

PREFIX="${PREFIX:-/opt/transcoder}"
DATA_DIR="${DATA_DIR:-/var/lib/transcoder}"
BACKEND_PORT="${TRANSCODER_PORT:-8020}"
FRONTEND_PORT="${TRANSCODER_FRONTEND_PORT:-8090}"
BASE_PATH="${TRANSCODER_BASE_PATH:-/transcoder}"
SNIPPET_ONLY=0
RESERVED_PORTS="8001 8010 8080"   # Metanalyser, StreamLens backend, StreamLens site
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_ROOT="$REPO_ROOT/transcoder"
SERVICE=transcoder-backend
UNIT=/etc/systemd/system/$SERVICE.service
SITE=/etc/nginx/conf.d/transcoder.conf
SNIPPET=/etc/nginx/snippets/transcoder.conf
LOGROTATE=/etc/logrotate.d/transcoder
WEBROOT="$PREFIX/www"

log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
note() { printf '\033[1;33mnote:\033[0m %s\n' "$*"; }
fail() { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --base-path) BASE_PATH="${2:-}"; shift 2 ;;
    --base-path=*) BASE_PATH="${1#*=}"; shift ;;
    --snippet-only) SNIPPET_ONLY=1; shift ;;
    -h|--help) sed -n '2,28p' "$0"; exit 0 ;;
    *) fail "unknown option: $1 (see --help)" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || fail "Run this as root (sudo)."
[ -d "$APP_ROOT/backend" ] && [ -d "$APP_ROOT/frontend" ] || fail "Run this from a checkout of the Transcoder repository."

# /transcoder, /transcoder/ and transcoder all mean /transcoder.
BASE_PATH="/$(printf '%s' "$BASE_PATH" | sed -E 's|^/+||; s|/+$||')"
[ "$BASE_PATH" != "/" ] || fail "--base-path must be a path such as /transcoder; the Transcoder does not take /."
printf '%s' "$BASE_PATH" | grep -Eq '^(/[A-Za-z0-9._-]+)+$' ||
  fail "--base-path '$BASE_PATH' may contain only letters, digits, '.', '_', '-' and '/'."

for reserved in $RESERVED_PORTS; do
  [ "$BACKEND_PORT" != "$reserved" ] || fail "Port $reserved belongs to another service on these hosts; choose another TRANSCODER_PORT."
  [ "$FRONTEND_PORT" != "$reserved" ] || fail "Port $reserved belongs to another service on these hosts; choose another TRANSCODER_FRONTEND_PORT."
done

# systemd manages the service on a real host; a container without it gets the steps printed.
HAVE_SYSTEMD=0
[ -d /run/systemd/system ] && HAVE_SYSTEMD=1

log "UI under ${BASE_PATH}/ · backend on 127.0.0.1:$BACKEND_PORT · site on :$FRONTEND_PORT"

# --- port check ------------------------------------------------------------------------------
port_in_use() { ss -ltn "( sport = :$1 )" 2>/dev/null | tail -n +2 | grep -q . ; }
ports=()
[ -f "$UNIT" ] || ports+=("$BACKEND_PORT")
if [ "$SNIPPET_ONLY" -eq 0 ] && [ ! -f "$SITE" ]; then ports+=("$FRONTEND_PORT"); fi
log "Checking ports"
for port in "${ports[@]}"; do
  if port_in_use "$port"; then
    ss -ltnp "( sport = :$port )" || true
    fail "Port $port is already bound. Choose a free port, set TRANSCODER_PORT / TRANSCODER_FRONTEND_PORT, and record it in docs/INFRA_REQUEST.md and backend/.env."
  fi
done
[ "${#ports[@]}" -eq 0 ] && log "Upgrade: the ports belong to the installed Transcoder" || log "Port(s) ${ports[*]} free"

# --- prerequisites -----------------------------------------------------------------------------
for binary in ss rsync curl node npm nginx ffmpeg ffprobe; do
  command -v "$binary" >/dev/null || fail "$binary is not installed. Run deploy/prereqs-ubuntu.sh first."
done
PYTHON="${PYTHON:-}"
if [ -z "$PYTHON" ]; then
  for candidate in python3.13 python3.12 python3; do
    if command -v "$candidate" >/dev/null &&
       "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
      PYTHON="$candidate"; break
    fi
  done
fi
[ -n "$PYTHON" ] || fail "Python 3.12 or newer is not installed. Run deploy/prereqs-ubuntu.sh first."
"$PYTHON" -c 'import venv, ensurepip' 2>/dev/null ||
  fail "$PYTHON has no venv module. Install ${PYTHON##*/}-venv."
NODE_MAJOR="$(node --version | sed -E 's/^v([0-9]+).*/\1/')"
[ "$NODE_MAJOR" -ge 20 ] || fail "Node $(node --version) is too old; 20+ is needed. Run deploy/prereqs-ubuntu.sh first."
log "Using $("$PYTHON" -V), Node $(node --version), $(nginx -v 2>&1 | sed 's/^nginx version: //'), $(ffmpeg -hide_banner -version | head -n1 | cut -d' ' -f1-3)"

# --- backend -------------------------------------------------------------------------------------
id -u transcoder >/dev/null 2>&1 || useradd --system --home "$PREFIX" --shell /usr/sbin/nologin transcoder

log "Installing the backend to $PREFIX/backend"
mkdir -p "$PREFIX/backend" "$DATA_DIR/work" "$DATA_DIR/output" "$DATA_DIR/logs"
# Logs may contain input URLs: the data tree is private to the service account.
chmod 750 "$DATA_DIR"
# .env is the host's own and is never replaced by the checkout's.
rsync -a --delete --exclude '.venv' --exclude '__pycache__' --exclude 'var' --exclude 'logs' \
  --exclude '.env' --exclude '.pytest_cache' --exclude '.ruff_cache' --exclude 'tests' \
  "$APP_ROOT/backend/" "$PREFIX/backend/"

# A venv keeps the Python that built it; one from before 3.12 is rebuilt.
if [ -x "$PREFIX/backend/.venv/bin/python" ] &&
   ! "$PREFIX/backend/.venv/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
  log "Rebuilding the venv on $("$PYTHON" -V)"
  rm -rf "$PREFIX/backend/.venv"
fi
[ -x "$PREFIX/backend/.venv/bin/python" ] || "$PYTHON" -m venv "$PREFIX/backend/.venv"
"$PREFIX/backend/.venv/bin/python" -m pip install --quiet --upgrade pip
"$PREFIX/backend/.venv/bin/python" -m pip install --quiet -r "$PREFIX/backend/requirements.txt"

NEW_ENV=0
if [ ! -f "$PREFIX/backend/.env" ]; then
  NEW_ENV=1
  # Server paths under $DATA_DIR (the one tree the service may write), the ports above.
  sed -e "s|^TRANSCODER_DATA_DIR=.*|TRANSCODER_DATA_DIR=${DATA_DIR}|" \
      -e "s|^TRANSCODER_WORK_DIR=.*|TRANSCODER_WORK_DIR=${DATA_DIR}/work|" \
      -e "s|^TRANSCODER_LOG_DIR=.*|TRANSCODER_LOG_DIR=${DATA_DIR}/logs|" \
      -e "s|^TRANSCODER_OUTPUT_ROOT=.*|TRANSCODER_OUTPUT_ROOT=${DATA_DIR}/output|" \
      -e "s|^TRANSCODER_PORT=.*|TRANSCODER_PORT=${BACKEND_PORT}|" \
      -e "s|^TRANSCODER_HOST=.*|TRANSCODER_HOST=127.0.0.1|" \
      -e "s|^TRANSCODER_BASE_PATH=.*|TRANSCODER_BASE_PATH=${BASE_PATH}|" \
      "$PREFIX/backend/.env.example" > "$PREFIX/backend/.env"
fi
# A .env edited on Windows carries CRLF line ends, which make "sqlite" read as "sqlite\r".
sed -i 's/\r$//' "$PREFIX/backend/.env"

# Every writable path must be inside $DATA_DIR: the systemd unit lets the service write there
# and nowhere else (ReadWritePaths), and /opt/transcoder is root's. Missing keys are added;
# a path elsewhere is refused before it can crash the service at boot.
env_value() { sed -n "s/^$1=//p" "$PREFIX/backend/.env" | tail -n1 | sed -E 's/^["'"'"']//; s/["'"'"']$//'; }
ensure_dir_key() {
  local key="$1" default="$2" value
  value="$(env_value "$key")"
  if [ -z "$value" ]; then
    printf '\n# Added by install.sh: the service may write only under %s.\n%s=%s\n' "$DATA_DIR" "$key" "$default" >> "$PREFIX/backend/.env"
    log "Set $key=$default in .env"
  else
    case "$value" in
      "$DATA_DIR"|"$DATA_DIR"/*) ;;
      *) fail "$key=$value in $PREFIX/backend/.env is outside $DATA_DIR. The service can only write under $DATA_DIR — remove the line (the default is $default) or point it inside $DATA_DIR." ;;
    esac
  fi
}
ensure_dir_key TRANSCODER_DATA_DIR "$DATA_DIR"
ensure_dir_key TRANSCODER_WORK_DIR "$DATA_DIR/work"
ensure_dir_key TRANSCODER_LOG_DIR "$DATA_DIR/logs"
ensure_dir_key TRANSCODER_OUTPUT_ROOT "$DATA_DIR/output"
mkdir -p "$DATA_DIR/work" "$DATA_DIR/output" "$DATA_DIR/logs"

# Code is root's (the service cannot change it); .env is readable by the service user only;
# $DATA_DIR is the service's own.
chown -R root:root "$PREFIX/backend"
chown root:transcoder "$PREFIX/backend/.env"
chmod 640 "$PREFIX/backend/.env"
chown -R transcoder:transcoder "$DATA_DIR"

run_as_service_user() { (cd "$PREFIX/backend" && runuser -u transcoder -- "$@"); }

# The application decides whether its configuration can work (python -m config check): the
# same code the service runs, so what passes here starts there. TRANSCODER_ENV=local needs no
# database server (sqlite in $DATA_DIR); dev/stg/prd need MySQL.
log "Checking the configuration"
CONFIG_OK=1
if ! run_as_service_user "$PREFIX/backend/.venv/bin/python" -m config check; then
  CONFIG_OK=0
fi
if [ "$NEW_ENV" -eq 1 ] && [ "$CONFIG_OK" -eq 0 ]; then
  note "$PREFIX/backend/.env was written from the template; fill in what is listed above."
fi

if [ "$CONFIG_OK" -eq 1 ]; then
  log "Applying database migrations"
  # config.py reads backend/.env itself, so nothing is passed on the command line.
  run_as_service_user "$PREFIX/backend/.venv/bin/python" -m migrations upgrade ||
    fail "Migrations did not run. Check the DB_* settings in $PREFIX/backend/.env and that the database is reachable."
fi

log "Installing the backend service"
sed -e "s|/opt/transcoder|${PREFIX}|g" -e "s|/var/lib/transcoder|${DATA_DIR}|g" \
  "$REPO_ROOT/deploy/transcoder-backend.service" > "$UNIT"
chmod 644 "$UNIT"
sed -e "s|/var/lib/transcoder|${DATA_DIR}|g" "$REPO_ROOT/deploy/transcoder.logrotate" > "$LOGROTATE"
chmod 644 "$LOGROTATE"
# Cap the journal (the backend's own log) on this instance: 500 MB, 14 days.
mkdir -p /etc/systemd/journald.conf.d
install -m 644 "$REPO_ROOT/deploy/transcoder-journald.conf" /etc/systemd/journald.conf.d/transcoder.conf
if [ "$HAVE_SYSTEMD" -eq 1 ]; then systemctl restart systemd-journald || true; fi
if [ "$HAVE_SYSTEMD" -eq 1 ]; then
  systemctl daemon-reload
  systemctl enable "$SERVICE" >/dev/null
  if [ "$CONFIG_OK" -eq 1 ]; then systemctl restart "$SERVICE"; else systemctl stop "$SERVICE" 2>/dev/null || true; fi
else
  note "systemd is not running here; start the backend with:"
  note "  cd $PREFIX/backend && runuser -u transcoder -- .venv/bin/gunicorn -c gunicorn.conf.py wsgi:app"
fi

# --- frontend ----------------------------------------------------------------------------------
log "Building the frontend for ${BASE_PATH}/"
mkdir -p "$PREFIX/frontend" "$WEBROOT${BASE_PATH}"
rsync -a --delete --exclude 'node_modules' --exclude 'dist' "$APP_ROOT/frontend/" "$PREFIX/frontend/"
(
  cd "$PREFIX/frontend"
  npm ci --no-audit --no-fund --loglevel=error && VITE_BASE_PATH="${BASE_PATH}/" npm run build
)
rsync -a --delete "$PREFIX/frontend/dist/" "$WEBROOT${BASE_PATH}/"
chmod -R a+rX "$WEBROOT"

log "Installing the nginx locations"
mkdir -p "$(dirname "$SNIPPET")"
sed -e "s|\${TRANSCODER_BASE_PATH}|${BASE_PATH}|g" \
    -e "s|\${TRANSCODER_BACKEND}|127.0.0.1:${BACKEND_PORT}|g" \
    -e "s|\${TRANSCODER_WEBROOT}|${WEBROOT}|g" \
    "$APP_ROOT/frontend/nginx/transcoder-locations.conf.template" > "$SNIPPET"
install -m 644 "$REPO_ROOT/deploy/transcoder-http.nginx.conf" /etc/nginx/conf.d/transcoder-http.conf
if [ "$SNIPPET_ONLY" -eq 0 ]; then
  sed -e "s|listen 8090;|listen ${FRONTEND_PORT};|" \
      -e "s|return 302 /transcoder/;|return 302 ${BASE_PATH}/;|" \
      -e "s|include /etc/nginx/snippets/transcoder.conf;|include ${SNIPPET};|" \
      "$REPO_ROOT/deploy/transcoder-frontend.nginx.conf" > "$SITE"
elif ! grep -rqs "include $SNIPPET;" /etc/nginx/conf.d /etc/nginx/sites-enabled; then
  note "add this line inside the server block that should serve the Transcoder, then run:"
  note "  sudo nginx -t && sudo systemctl reload nginx"
  note "    include $SNIPPET;"
fi
nginx -t || fail "nginx rejected its configuration; $SNIPPET is installed, see the error above."
if [ "$HAVE_SYSTEMD" -eq 1 ]; then systemctl reload nginx; else nginx -s reload 2>/dev/null || nginx; fi
sleep 2

# --- result --------------------------------------------------------------------------------------
site="$(curl -fsS "http://127.0.0.1:${FRONTEND_PORT}${BASE_PATH}/healthz" 2>/dev/null || echo 'not answering')"

if [ "$CONFIG_OK" -eq 0 ]; then
  log "Installed, but the backend was not started: fix the problems listed under 'Checking the configuration' in $PREFIX/backend/.env, then run: sudo deploy/install.sh"
  echo "    site     http://127.0.0.1:${FRONTEND_PORT}${BASE_PATH}/healthz -> ${site}"
  exit 1
fi

status="not answering"
if [ "$HAVE_SYSTEMD" -eq 1 ]; then
  log "Waiting for the backend"
  for _ in $(seq 1 30); do
    if body="$(curl -fsS "http://127.0.0.1:${BACKEND_PORT}/api/health" 2>/dev/null)"; then
      status="$(printf '%s' "$body" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(" ".join([d["status"], *d.get("degraded", [])]))' 2>/dev/null || echo unreadable)"
      break
    fi
    sleep 2
  done
  if [ "$status" = "not answering" ]; then
    echo
    journalctl -u "$SERVICE" -n 30 --no-pager 2>/dev/null || true
    fail "The backend did not start (its last log lines are above). Fix the cause, then: sudo systemctl restart $SERVICE"
  fi
fi

log "Done"
echo "    backend  http://127.0.0.1:${BACKEND_PORT}/api/health   -> ${status}"
echo "    site     http://127.0.0.1:${FRONTEND_PORT}${BASE_PATH}/healthz -> ${site}"
echo "    UI       https://<this environment's host>${BASE_PATH}/"
echo "    logs     journalctl -u ${SERVICE} -f   ·   ${DATA_DIR}/logs/<channel>.log"
