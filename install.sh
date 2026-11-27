#!/usr/bin/env bash
# Install the Clash AI fail-closed guard as a systemd user service.
set -eu

PREFIX="${HOME}"
BIN_DIR="$PREFIX/.local/bin"
SERVICE_DIR="$PREFIX/.config/systemd/user"
STATE_DIR="${AI_GUARD_STATE_DIR:-$PREFIX/.local/state/ai-guard}"

echo "==> Checking dependencies"
for cmd in python3 systemctl notify-send; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "    missing: $cmd (notify-send is optional but recommended)" >&2
    if [ "$cmd" != "notify-send" ]; then exit 1; fi
  fi
done

echo "==> Installing files"
install -Dm755 ai-guard.py "$BIN_DIR/ai-guard.py"
install -Dm644 ai-guard.service "$SERVICE_DIR/ai-guard.service"

echo "==> Enabling service"
systemctl --user daemon-reload
systemctl --user enable --now ai-guard.service
sleep 2
systemctl --user --no-pager --lines=0 status ai-guard.service || true

echo
echo "Done. Logs: $STATE_DIR/guard.log"
echo "Status: python3 $BIN_DIR/ai-guard.py --status"
echo
echo "NOTE: make sure your Clash profile has a selector group named"
echo "      '🛡️ AI 守护' (or set AI_GUARD_GROUP) that routes your AI"
echo "      traffic, containing only real nodes plus REJECT. See README."
