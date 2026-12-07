#!/bin/bash
# Install (or update) the CRM on a fresh Ubuntu 24.04 VM. Run as root from the
# checkout, after .env, crm.config.json and secrets/ are in place (docs/SETUP.md):
#
#     sudo git clone <your fork> /opt/crm
#     # copy .env, crm.config.json and secrets/ from your laptop into /opt/crm
#     sudo bash /opt/crm/deploy/install.sh
#
# Idempotent. To update later:
#     sudo -u crm git -C /opt/crm pull && sudo bash /opt/crm/deploy/install.sh
#
# Creates a dedicated `crm` system user that owns the checkout and runs every
# job; nothing runs as root. Opens no ports: the bots long-poll Telegram and poll
# IMAP, so the firewall allows SSH only. Installs `crm-run`, which runs a repo
# script as that user with the venv and config, e.g. `crm-run scripts/doctor.py`.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[ "$(id -u)" = 0 ] || { echo "run as root: sudo bash $ROOT/deploy/install.sh"; exit 1; }
[ -f "$ROOT/.env" ] || { echo "missing $ROOT/.env (copy .env.example and fill it in)"; exit 1; }
[ -f "$ROOT/crm.config.json" ] || { echo "missing $ROOT/crm.config.json (copy crm.config.example.json)"; exit 1; }
. "$ROOT/deploy/env.sh"
load_dotenv "$ROOT/.env"

echo "--- packages"
export DEBIAN_FRONTEND=noninteractive
apt-get -qq update
apt-get -qq install -y python3 python3-venv git curl ufw postgresql-client >/dev/null
# Node 20+ for the AgentCash CLI (Ubuntu's apt nodejs is too old).
if ! command -v node >/dev/null 2>&1 || [ "$(node -p 'process.versions.node.split(".")[0]')" -lt 20 ]; then
    snap install node --classic --channel=22/stable >/dev/null
fi

echo "--- service user + state"
CRM_HOME=/home/crm   # public-check: ok (the service user's home; snaps need it under /home)
id crm >/dev/null 2>&1 || useradd --system --create-home --home-dir "$CRM_HOME" \
    --shell /usr/sbin/nologin crm
usermod -aG systemd-journal crm        # so failure alerts can quote the unit's journal
install -d -o crm -g crm -m 750 /var/lib/crm "$ROOT/secrets"
chown -R crm:crm "$ROOT"
chmod 600 "$ROOT/.env" "$ROOT/crm.config.json"
chmod -R go-rwx "$ROOT/secrets"
git config --system --add safe.directory "$ROOT" 2>/dev/null || true

echo "--- python venv"
sudo -u crm python3 -m venv "$ROOT/venv"
sudo -u crm "$ROOT/venv/bin/pip" install -q --upgrade pip
sudo -u crm "$ROOT/venv/bin/pip" install -q -r "$ROOT/requirements.txt"

echo "--- crm-run helper"
cat > /usr/local/bin/crm-run <<WRAPPER
#!/bin/bash
# Run a repo script or module as the crm user, from the checkout, with the venv:
#   crm-run scripts/doctor.py        crm-run -m crm.person view jane@example.com
cd "$ROOT" && exec sudo -u crm env PYTHONPATH="$ROOT:$ROOT/scripts" "$ROOT/venv/bin/python" "\$@"
WRAPPER
chmod 755 /usr/local/bin/crm-run

echo "--- systemd units"
for f in "$ROOT"/deploy/systemd/*.service "$ROOT"/deploy/systemd/*.timer; do
    sed "s#@ROOT@#$ROOT#g" "$f" > "/etc/systemd/system/$(basename "$f")"
done
systemctl daemon-reload
for t in crm-pipeline crm-notion-sync crm-notion-upkeep crm-dedupe crm-reminders; do
    systemctl enable --now "$t.timer" >/dev/null
done
# Optional parts switch on only when their credentials exist; re-run this script
# after you add one.
if [ -n "${GRANOLA_API_KEY:-}" ]; then
    systemctl enable --now crm-granola-notion.timer >/dev/null
fi
if [ -n "${TELEGRAM_BOT_TOKEN:-}" ]; then
    systemctl enable crm-telegram.service >/dev/null
    systemctl restart crm-telegram.service
fi
if [ -n "${CRM_EMAIL_PASSWORD:-}" ] && [ -n "${GMAIL_REFRESH_TOKEN:-}" ]; then
    systemctl enable crm-email.service >/dev/null
    systemctl restart crm-email.service
fi
# crm-mcp.service is installed but never enabled here: put TLS and auth in front
# of it first (docs/SETUP.md, MCP server).

echo "--- firewall: ssh only"
ufw allow OpenSSH >/dev/null
ufw --force enable >/dev/null

echo
echo "installed. Next:"
echo "  crm-run scripts/doctor.py                      # what's left to set up"
echo "  sudo systemctl start --no-block crm-pipeline   # first ingest; log in /var/lib/crm/logs/"
echo "  systemctl list-timers 'crm-*'"
