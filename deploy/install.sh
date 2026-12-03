#!/usr/bin/env bash
# Native install or upgrade of obsidian-memory-mcp with systemd. Idempotent.
#
#   sudo ./deploy/install.sh --user <owner of the vault> --vault <path of the vault> --url https://memory.example.com
#
# Upgrade later with:  git pull && sudo ./deploy/install.sh   (the options are remembered)
set -euo pipefail

APP_DIR=/opt/obsidian-memory-mcp
CONF_DIR=/etc/obsidian-memory-mcp
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="" VAULT="" URL=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --user) RUN_USER="$2"; shift 2 ;;
        --vault) VAULT="$2"; shift 2 ;;
        --url) URL="$2"; shift 2 ;;
        -h|--help) sed -n '2,7p' "$0"; exit 0 ;;
        *) echo "Unknown option: $1" >&2; exit 1 ;;
    esac
done

[[ $EUID -eq 0 ]] || { echo "Run as root: sudo $0 $*" >&2; exit 1; }
command -v systemctl >/dev/null || { echo "systemd is required (or use Docker, see README)." >&2; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null \
    || { echo "Python >= 3.11 is required (python3 --version)." >&2; exit 1; }
python3 -c 'import venv, ensurepip' 2>/dev/null \
    || { echo "The Python venv module is missing: apt install python3-venv (Debian/Ubuntu)." >&2; exit 1; }

# Options from a previous install.
if [[ -f "$CONF_DIR/install.conf" ]]; then
    # shellcheck disable=SC1091
    source "$CONF_DIR/install.conf"
    RUN_USER="${RUN_USER:-$SAVED_USER}" VAULT="${VAULT:-$SAVED_VAULT}" URL="${URL:-$SAVED_URL}"
fi
[[ -n "$RUN_USER" && -n "$VAULT" ]] || { echo "First install: give --user and --vault (and --url)." >&2; exit 1; }
id "$RUN_USER" >/dev/null 2>&1 || { echo "No such user: $RUN_USER" >&2; exit 1; }
VAULT="$(realpath -m "$VAULT")"
[[ -d "$VAULT" ]] || { echo "No such directory: $VAULT" >&2; exit 1; }
RUN_GROUP="$(id -gn "$RUN_USER")"

echo "==> Application in $APP_DIR"
mkdir -p "$APP_DIR"
rm -rf "$APP_DIR/src" "$APP_DIR/plugin"
cp -r "$REPO_DIR/src" "$REPO_DIR/pyproject.toml" "$REPO_DIR/README.md" "$APP_DIR/"
[[ -d "$APP_DIR/.venv" ]] || python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade "$APP_DIR"
chown -R root:root "$APP_DIR"
chmod -R go-w "$APP_DIR"
ln -sf "$APP_DIR/.venv/bin/obsidian-memory-mcp" /usr/local/bin/obsidian-memory-mcp

echo "==> Configuration in $CONF_DIR"
install -d -m 0700 "$CONF_DIR"
if [[ ! -f "$CONF_DIR/env" ]]; then
    sed -e "s|^OBSIDIAN_MEMORY_VAULT=.*|OBSIDIAN_MEMORY_VAULT=$VAULT|" \
        -e "s|^OBSIDIAN_MEMORY_PUBLIC_URL=.*|OBSIDIAN_MEMORY_PUBLIC_URL=${URL:-https://memory.example.com}|" \
        -e "/^OBSIDIAN_MEMORY_TOKEN_FILE=/d" -e "/^OBSIDIAN_MEMORY_PASSWORD_HASH_FILE=/d" \
        -e "s|^#OBSIDIAN_MEMORY_STATE_DIR=.*|OBSIDIAN_MEMORY_STATE_DIR=/var/lib/obsidian-memory-mcp|" \
        "$REPO_DIR/deploy/env.example" > "$CONF_DIR/env"
    chmod 0600 "$CONF_DIR/env"
    echo "    Created $CONF_DIR/env"
fi
if [[ ! -s "$CONF_DIR/token" ]]; then
    (umask 077; "$APP_DIR/.venv/bin/obsidian-memory-mcp" gen-token > "$CONF_DIR/token")
    echo "    Generated a bearer token in $CONF_DIR/token"
fi
[[ -f "$CONF_DIR/password-hash" ]] || install -m 0600 /dev/null "$CONF_DIR/password-hash"
cat > "$CONF_DIR/install.conf" <<EOF
SAVED_USER='$RUN_USER'
SAVED_VAULT='$VAULT'
SAVED_URL='$URL'
EOF

echo "==> systemd unit (runs as $RUN_USER, writes only to $VAULT)"
sed -e "s|@USER@|$RUN_USER|" -e "s|@GROUP@|$RUN_GROUP|" -e "s|@VAULT@|$VAULT|" \
    "$REPO_DIR/deploy/obsidian-memory-mcp.service" > /etc/systemd/system/obsidian-memory-mcp.service
systemctl daemon-reload
systemctl enable --quiet obsidian-memory-mcp
systemctl restart obsidian-memory-mcp
sleep 2
if systemctl is-active --quiet obsidian-memory-mcp; then
    echo "==> Running. Check: curl -s http://127.0.0.1:\${PORT:-8765}/healthz"
else
    echo "==> The service did not start. Logs: journalctl -u obsidian-memory-mcp -n 50" >&2
    exit 1
fi
if [[ ! -s "$CONF_DIR/password-hash" ]]; then
    echo
    echo "For claude.ai and the mobile apps, set a password:"
    echo "  obsidian-memory-mcp hash-password | sudo tee $CONF_DIR/password-hash >/dev/null"
    echo "  sudo systemctl restart obsidian-memory-mcp"
fi
