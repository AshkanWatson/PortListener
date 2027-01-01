#!/usr/bin/env bash
set -Eeuo pipefail
IFS=$'\n\t'

# PortListener 2.0 uninstaller.
# Usage: sudo ./scripts/uninstall.sh [--purge]

INSTALL_ROOT="/usr/local/lib/portlistener"
BIN_LINK="/usr/local/bin/portlistener"
SERVICE_USER="portlistener"
PURGE=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --purge) PURGE=1; shift ;;
        -h|--help)
            echo "Usage: uninstall.sh [--purge]"
            echo "  --purge  Also remove config, logs, history database, and service user"
            exit 0
            ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
done

if [[ "$(id -u)" -ne 0 ]]; then
    echo "ERROR: run this uninstaller as root (sudo)" >&2
    exit 1
fi

echo "==> Stopping and disabling service"
if command -v systemctl >/dev/null 2>&1; then
    systemctl stop portlistener.service 2>/dev/null || true
    systemctl disable portlistener.service 2>/dev/null || true
fi

echo "==> Removing installed files"
rm -f /etc/systemd/system/portlistener.service
rm -f /etc/tmpfiles.d/portlistener.conf
rm -f /etc/sudoers.d/portlistener
rm -f "$BIN_LINK"
rm -rf "$INSTALL_ROOT"
if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload
fi

if [[ "$PURGE" -eq 1 ]]; then
    echo "==> Purging configuration, logs, history, and user"
    rm -rf /etc/portlistener /var/log/portlistener /var/lib/portlistener /run/portlistener
    if id -u "$SERVICE_USER" >/dev/null 2>&1; then
        userdel "$SERVICE_USER" 2>/dev/null || echo "WARNING: could not remove user $SERVICE_USER" >&2
    fi
else
    echo "==> Preserved configuration and data (use --purge to remove):"
    echo "    /etc/portlistener  /var/log/portlistener  /var/lib/portlistener"
fi
echo "==> Uninstallation complete"
