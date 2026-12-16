#!/bin/bash
# =====================================================================
#  start.sh  --  starts Catalyst on the server (Fly.io).
#  1. prepares the data volume (CATALYST_DATA_DIR, default /data)
#  2. clones your GitHub archive repo on first boot (ARCHIVE_REPO + ARCHIVE_TOKEN)
#  3. starts the scan schedule (7:00 and 17:00 Eastern) in the background
#  4. runs the dashboard on port 8501
#  Everything is printed to the log:  fly logs
# =====================================================================
set -u
APP="$(cd "$(dirname "$0")" && pwd)"
export CATALYST_DATA_DIR="${CATALYST_DATA_DIR:-/data}"
DATA="$CATALYST_DATA_DIR"
export TZ="${TZ:-America/New_York}"
export PYTHONUNBUFFERED=1
PY="${PYTHON:-python}"
say() { echo "[start] $*"; }

# --- refuse to start on a public server without a proper admin password (never fail open) ---
if [ -n "${FLY_APP_NAME:-}" ] || [ "${CATALYST_REQUIRE_LOGIN:-}" = "1" ]; then
  _pw="${ADMIN_PASSWORD:-}"
  _pw="$(printf '%s' "$_pw" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
  if [ "${#_pw}" -lt 16 ]; then
    say "STOPPING: ADMIN_PASSWORD is missing or shorter than 16 characters."
    say "Set it with:  fly secrets set ADMIN_PASSWORD='four or five random words'   (README, "Secrets")"
    unset _pw
    sleep 30          # keep the log readable instead of restarting in a tight loop
    exit 1
  fi
  unset _pw
  _gp="$(printf '%s' "${GUEST_PASSWORD:-}" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
  if [ -n "$_gp" ] && [ "${#_gp}" -lt 10 ]; then
    say "WARNING: GUEST_PASSWORD is shorter than 10 characters, so it is ignored (invite links still work)."
  fi
  unset _gp
  if [ -z "${SESSION_SECRET:-}" ]; then
    say "SESSION_SECRET is not set; using a random key saved in $DATA/auth/session_secret (fine, but set it so sign-ins survive a volume rebuild)"
  fi
fi

# --- data disk: create folders and give them to the unprivileged 'app' user, then stop being root ---
mkdir -p "$DATA/logs" "$DATA/briefings" "$DATA/backups" "$DATA/auth"
if [ "$(id -u)" = "0" ] && id app >/dev/null 2>&1; then
  find "$DATA" -xdev \( ! -user app -o ! -group app \) -exec chown -h app:app {} + 2>/dev/null || true
  chmod 700 "$DATA/auth" 2>/dev/null || true
  say "switching from root to the 'app' user"
  exec setpriv --reuid=app --regid=app --init-groups env HOME=/home/app USER=app LOGNAME=app /bin/bash "$APP/start.sh" "$@"
fi
chmod 700 "$DATA/auth" 2>/dev/null || true
rm -f "$DATA/scan.lock"                       # nothing can be scanning at boot
say "data disk: $(df -h "$DATA" 2>/dev/null | awk 'NR==2 {print $4 " free of " $2 " (" $5 " used)"}')"

# --- your editable settings live on the volume (copied once, then they're yours) ---
for f in settings.yaml sources.yaml; do
  if [ ! -f "$DATA/$f" ]; then cp "$APP/$f" "$DATA/$f"; say "created $DATA/$f (edit it there)"; fi
  cp "$APP/$f" "$DATA/${f%.yaml}.example.yaml"   # newest defaults, for reference only
done

# --- GitHub archive: clone on first boot; the token is never written to disk ---
ARCHIVE_SLUG="${ARCHIVE_REPO:-}"
if [ -n "$ARCHIVE_SLUG" ]; then
  case "$ARCHIVE_SLUG" in
    /*|~*|./*) ARCHIVE_DIR="$ARCHIVE_SLUG"; ARCHIVE_SLUG="" ;;   # already a folder path
    *)
      ARCHIVE_SLUG="${ARCHIVE_SLUG#https://github.com/}"; ARCHIVE_SLUG="${ARCHIVE_SLUG%.git}"
      if ! printf '%s' "$ARCHIVE_SLUG" | grep -Eq '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'; then
        say "ARCHIVE_REPO must look like owner/name; archive is off until it does."
        ARCHIVE_SLUG=""; ARCHIVE_DIR=""
      else
      ARCHIVE_DIR="$DATA/news-archive"
      git config --global user.name "${GIT_NAME:-Catalyst}"
      git config --global user.email "${GIT_EMAIL:-catalyst@users.noreply.github.com}"
      git config --global --unset-all credential.helper >/dev/null 2>&1 || true
      # git asks this helper for the password; it answers from the ARCHIVE_TOKEN secret in memory
      git config --global credential.https://github.com.helper \
        '!f() { test "$1" = get && echo username=x-access-token && echo "password=${ARCHIVE_TOKEN}"; }; f'
      if [ ! -d "$ARCHIVE_DIR/.git" ]; then
        if [ -z "${ARCHIVE_TOKEN:-}" ]; then
          say "ARCHIVE_REPO is set but ARCHIVE_TOKEN is not; archive is off until you set it."
        else
          say "cloning github.com/$ARCHIVE_SLUG into $ARCHIVE_DIR (first boot)"
          if GIT_TERMINAL_PROMPT=0 git clone -q "https://github.com/$ARCHIVE_SLUG.git" "$ARCHIVE_DIR"; then
            say "archive clone ready"
          else
            say "could not clone the archive (check ARCHIVE_REPO and ARCHIVE_TOKEN). Scans still run; will retry next boot."
            rm -rf "$ARCHIVE_DIR"
          fi
        fi
      else
        (cd "$ARCHIVE_DIR" && GIT_TERMINAL_PROMPT=0 git pull -q --rebase --autostash >/dev/null 2>&1) \
          && say "archive clone up to date" || say "archive pull failed (will try again at the next scan)"
      fi
      fi
      ;;
  esac
  export ARCHIVE_SLUG="${ARCHIVE_SLUG:-}"      # owner/name, used by the GitHub token check
  export ARCHIVE_REPO="$ARCHIVE_DIR"
fi

# --- scan schedule in the background (restarted automatically if it ever stops) ---
(
  while true; do
    "$PY" -u "$APP/scheduler.py"
    say "scheduler stopped (exit $?); restarting in 30 seconds"
    sleep 30
  done
) &

say "starting the dashboard on port ${CATALYST_PORT:-8501} (data in $DATA)"
cd "$APP"
exec "$PY" -m streamlit run app.py \
  --server.address 0.0.0.0 --server.port "${CATALYST_PORT:-8501}" --server.headless true \
  --browser.gatherUsageStats false --server.fileWatcherType none
