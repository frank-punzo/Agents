#!/usr/bin/env bash
# Install or upgrade the SnapPlate Review Nudge Agent on the Linux bastion host.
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

if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi

mkdir -p "$APP_DIR" "$CONFIG_DIR" /run/lock
cp -r "$SCRIPT_DIR/pyproject.toml" "$SCRIPT_DIR/src" "$SCRIPT_DIR/sql" "$APP_DIR/"

python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install --no-cache-dir "$APP_DIR"

if [[ ! -f "$CONFIG_DIR/agent.env" ]]; then
  cp "$SCRIPT_DIR/deploy/env.example" "$CONFIG_DIR/agent.env"
  echo "Created $CONFIG_DIR/agent.env — edit it with your RDS endpoint & Secrets Manager ID."
fi

chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR"
chown root:"$SERVICE_USER" "$CONFIG_DIR/agent.env"
chmod 640 "$CONFIG_DIR/agent.env"

cp "$SCRIPT_DIR/deploy/snapplate-review-nudge.service" /etc/systemd/system/
cp "$SCRIPT_DIR/deploy/snapplate-review-nudge.timer" /etc/systemd/system/
systemctl daemon-reload

echo ""
echo "Installed to $APP_DIR."
echo "Next steps:"
echo "  1. Edit $CONFIG_DIR/agent.env"
echo "  2. Run a safe dry-run:"
echo "     sudo -u $SERVICE_USER $APP_DIR/.venv/bin/review-nudge --env-file $CONFIG_DIR/agent.env run --dry-run"
echo "  3. Enable the 24-hour timer when ready:"
echo "     sudo systemctl enable --now snapplate-review-nudge.timer"
echo "     systemctl list-timers snapplate-review-nudge.timer"
