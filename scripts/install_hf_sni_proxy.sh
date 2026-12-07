#!/usr/bin/env bash
# Install the HuggingFace SNI bypass proxy as a systemd service.
#
#   sudo bash scripts/install_hf_sni_proxy.sh [--uninstall]
#
# Why: the board cannot reach huggingface.co directly (DNS poisoned + SNI RST,
# see docs/HF_SNI_PROXY.md), so downloads go through the shared mirror
# hf-mirror.com — which answers 503 for *some* files when its resolve-cache
# fails to fetch upstream (2026-12-03, measured on wardner/Lite-Avatar).
# This proxy is the first-party route to the real Hub; hf_transfer.py
# switches to it automatically when the mirror keeps answering 5xx.
#
# Installs /etc/systemd/system/hf-sni-proxy.service (survives upgrades).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
SRC="$SCRIPT_DIR/hf-sni-proxy.service"
UNIT_PATH="/etc/systemd/system/hf-sni-proxy.service"
UNIT_NAME="hf-sni-proxy.service"
PORT=8787

UNINSTALL=false
for arg in "$@"; do
    case "$arg" in
        --uninstall) UNINSTALL=true ;;
        -h|--help)
            sed -n '2,5p' "$0"
            exit 0
            ;;
        *)
            echo "unknown argument: $arg" >&2
            exit 2
            ;;
    esac
done

if [ "$EUID" -ne 0 ]; then
    echo "root privileges are required: sudo bash scripts/install_hf_sni_proxy.sh" >&2
    exit 1
fi

if [ "$UNINSTALL" = true ]; then
    echo "== uninstalling =="
    systemctl stop "$UNIT_NAME" 2>/dev/null || true
    systemctl disable "$UNIT_NAME" 2>/dev/null || true
    rm -f "$UNIT_PATH"
    systemctl daemon-reload
    echo "done"
    exit 0
fi

# The unit hard-codes the repo path — rewrite it if the repo lives
# somewhere else (the unit is a template, not a symlink).
sed "s#/home/rockchip/.wardner/wdnwebui#${REPO_DIR}#g" "$SRC" > "$UNIT_PATH"
systemctl daemon-reload
systemctl enable "$UNIT_NAME" >/dev/null
systemctl restart "$UNIT_NAME"

# Wait for the listener to come up (the proxy binds in a moment).
for _ in $(seq 1 20); do
    if curl -sS -o /dev/null --max-time 10 \
        "http://127.0.0.1:${PORT}/wardner/Qwen3-ASR/resolve/main/README.md"; then
        echo "proxy is up: http://127.0.0.1:${PORT} -> huggingface.co"
        echo "active: $(systemctl is-active "$UNIT_NAME")"
        exit 0
    fi
    sleep 1
done

echo "proxy did NOT come up — check: journalctl -u $UNIT_NAME -n 50" >&2
systemctl status "$UNIT_NAME" >&2 || true
exit 1
