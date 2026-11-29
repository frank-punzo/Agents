#!/usr/bin/env bash
# Offline/zero-dependency installer for the SnapPlate Review Nudge Agent on Linux.
# Uses the system Python 3.9+ and /usr/bin/psql — requires NO internet or pip!
# Usage: sudo ./deploy/install_bastion.sh

set -euo pipefail

APP_DIR="/opt/snapplate-review-nudge"
CONFIG_DIR="/etc/snapplate-review-nudge"
SERVICE_USER="snapplate-agent"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ $EUID -ne 0 ]]; then
  echo "Please run as root (sudo $0)" >&2
  exit 1
fi

command -v python3 >/dev/null 2>&1 || { echo "python3 is required" >&2; exit 1; }
command -v psql >/dev/null 2>&1 || { echo "psql is required" >&2; exit 1; }

if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi

mkdir -p "$APP_DIR" "$CONFIG_DIR" /var/lib/snapplate-review-nudge
chown "$SERVICE_USER:$SERVICE_USER" /var/lib/snapplate-review-nudge
chmod 750 /var/lib/snapplate-review-nudge
rm -rf "$APP_DIR/src" "$APP_DIR/sql"
cp -r "$SCRIPT_DIR/src" "$SCRIPT_DIR/sql" "$APP_DIR/"

cat > /usr/local/bin/review-nudge <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="/opt/snapplate-review-nudge/src${PYTHONPATH:+:$PYTHONPATH}"
exec /usr/bin/python3 -m review_nudge "$@"
EOF
chmod 755 /usr/local/bin/review-nudge

if [[ ! -f "$CONFIG_DIR/agent.env" ]]; then
  cp "$SCRIPT_DIR/deploy/env.example" "$CONFIG_DIR/agent.env"
  echo "Created $CONFIG_DIR/agent.env — edit it before running."
fi

chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR"
chown root:"$SERVICE_USER" "$CONFIG_DIR/agent.env"
chmod 640 "$CONFIG_DIR/agent.env"

cp "$SCRIPT_DIR/deploy/snapplate-review-nudge.service" /etc/systemd/system/
cp "$SCRIPT_DIR/deploy/snapplate-review-nudge.timer" /etc/systemd/system/
systemctl daemon-reload

echo ""
echo "Installed to $APP_DIR (zero-dependency Python + psql mode)."
echo "Binary installed at /usr/local/bin/review-nudge"
echo "Next steps:"
echo "  1. Verify/edit $CONFIG_DIR/agent.env"
echo "  2. Run a safe dry-run:"
echo "     sudo -u $SERVICE_USER /usr/local/bin/review-nudge --env-file $CONFIG_DIR/agent.env run --dry-run"
echo "  3. Enable the 24-hour timer when ready:"
echo "     sudo systemctl enable --now snapplate-review-nudge.timer"
echo "     systemctl list-timers snapplate-review-nudge.timer"
