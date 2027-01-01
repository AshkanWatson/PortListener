#!/usr/bin/env bash
set -Eeuo pipefail
IFS=$'\n\t'

# PortListener 2.0 installer for systemd-based Linux distributions.
# Usage: sudo ./scripts/install.sh [--config PATH] [--no-start] [--refresh-allowlist]

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_TARGET="/etc/portlistener/config.yaml"
ENV_TARGET="/etc/portlistener/portlistener.env"
UNIT_TARGET="/etc/systemd/system/portlistener.service"
TMPFILES_TARGET="/etc/tmpfiles.d/portlistener.conf"
SUDOERS_TARGET="/etc/sudoers.d/portlistener"
INSTALL_ROOT="/usr/local/lib/portlistener"
VENV_DIR="${INSTALL_ROOT}/venv"
BIN_LINK="/usr/local/bin/portlistener"
SERVICE_USER="portlistener"
START_SERVICE=1
CUSTOM_CONFIG=""

usage() {
    cat <<'EOF'
Usage: install.sh [OPTIONS]

Options:
  --config PATH          Install/copy configuration from PATH instead of config/example.yaml
  --no-start             Do not start the systemd service after installation
  --refresh-allowlist    Only regenerate the sudoers allowlist from the current config
  -h, --help             Show this help
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --config) CUSTOM_CONFIG="${2:-}"; shift 2 ;;
        --no-start) START_SERVICE=0; shift ;;
        --refresh-allowlist)
            [[ -f "$CONFIG_TARGET" ]] || { echo "Missing $CONFIG_TARGET" >&2; exit 1; }
            python3 "${REPO_DIR}/scripts/generate_sudoers.py" "$CONFIG_TARGET" --user "$SERVICE_USER" > "${SUDOERS_TARGET}.tmp"
            chmod 0440 "${SUDOERS_TARGET}.tmp"
            if command -v visudo >/dev/null 2>&1; then
                visudo -cf "${SUDOERS_TARGET}.tmp" >/dev/null
            fi
            mv -f "${SUDOERS_TARGET}.tmp" "$SUDOERS_TARGET"
            echo "Sudoers allowlist refreshed: $SUDOERS_TARGET"
            exit 0
            ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
    esac
done

if [[ "$(id -u)" -ne 0 ]]; then
    echo "ERROR: run this installer as root (sudo)" >&2
    exit 1
fi
if [[ "$(uname -s)" != "Linux" ]]; then
    echo "ERROR: PortListener systemd integration requires Linux" >&2
    exit 1
fi
if ! command -v systemctl >/dev/null 2>&1; then
    echo "ERROR: systemd (systemctl) is required" >&2
    exit 1
fi

PYTHON="$(command -v python3 || true)"
if [[ -z "$PYTHON" ]]; then
    echo "ERROR: python3 is required" >&2
    exit 1
fi
if ! "$PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
    echo "ERROR: Python 3.11 or newer is required" >&2
    exit 1
fi
if ! "$PYTHON" -c 'import venv' 2>/dev/null; then
    echo "ERROR: python3-venv is required (e.g. apt install python3-venv)" >&2
    exit 1
fi

echo "==> Creating system user and directories"
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi
install -d -m 0750 -o root -g "$SERVICE_USER" /etc/portlistener
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" /var/log/portlistener
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" /var/lib/portlistener
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" /run/portlistener

echo "==> Installing configuration"
if [[ ! -f "$CONFIG_TARGET" ]]; then
    SRC="${CUSTOM_CONFIG:-${REPO_DIR}/config/example.yaml}"
    [[ -f "$SRC" ]] || { echo "ERROR: source config not found: $SRC" >&2; exit 1; }
    install -m 0640 -o root -g "$SERVICE_USER" "$SRC" "$CONFIG_TARGET"
    echo "    Created $CONFIG_TARGET from $SRC (edit before enabling recovery)"
else
    echo "    Preserved existing $CONFIG_TARGET"
fi
if [[ ! -f "$ENV_TARGET" ]]; then
    install -m 0640 -o root -g "$SERVICE_USER" /dev/null "$ENV_TARGET"
    echo "    Created empty $ENV_TARGET (add PORTLISTENER_TELEGRAM_* secrets there)"
fi
chmod 0640 "$CONFIG_TARGET" "$ENV_TARGET"
chown root:"$SERVICE_USER" "$CONFIG_TARGET" "$ENV_TARGET"

echo "==> Installing Python virtual environment"
"$PYTHON" -m venv --system-site-packages "$VENV_DIR"
"$VENV_DIR/bin/python" -m pip install --quiet --no-input setuptools wheel pyyaml
"$VENV_DIR/bin/python" -m pip install --quiet --no-input --no-deps --no-build-isolation "$REPO_DIR"
ln -sfn "${VENV_DIR}/bin/portlistener" "$BIN_LINK"

echo "==> Validating configuration"
"$BIN_LINK" validate-config

echo "==> Generating least-privilege sudoers allowlist"
sudoers_tmp="$(mktemp "${SUDOERS_TARGET}.XXXXXX")"
chmod 0440 "$sudoers_tmp"
"$VENV_DIR/bin/python" "${REPO_DIR}/scripts/generate_sudoers.py" "$CONFIG_TARGET" \
    --user "$SERVICE_USER" > "$sudoers_tmp"
if command -v visudo >/dev/null 2>&1; then
    visudo -cf "$sudoers_tmp" >/dev/null
    mv -f "$sudoers_tmp" "$SUDOERS_TARGET"
    echo "    Installed $SUDOERS_TARGET (0440 root:root)"
else
    rm -f "$sudoers_tmp"
    echo "WARNING: visudo not found; skipped $SUDOERS_TARGET (recovery commands will fail until installed manually)" >&2
fi

echo "==> Installing systemd integration"
install -m 0644 -o root -g root "${REPO_DIR}/systemd/portlistener.service" "$UNIT_TARGET"
install -m 0644 -o root -g root "${REPO_DIR}/systemd/portlistener.tmpfiles.conf" "$TMPFILES_TARGET"
if command -v systemd-tmpfiles >/dev/null 2>&1; then
    systemd-tmpfiles --create "$TMPFILES_TARGET" || true
fi
systemctl daemon-reload
systemctl enable portlistener.service
if [[ "$START_SERVICE" -eq 1 ]]; then
    systemctl restart portlistener.service
    systemctl --no-pager status portlistener.service || true
fi

echo "==> Installation complete"
echo "    Config:      $CONFIG_TARGET"
echo "    Secrets env: $ENV_TARGET"
echo "    CLI:         $BIN_LINK"
echo "    Allowlist:   $SUDOERS_TARGET"
echo "Next: review $CONFIG_TARGET and run 'portlistener validate-config && portlistener status'"
