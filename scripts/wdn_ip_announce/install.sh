#!/bin/bash
set -euo pipefail

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "请用 sudo 运行安装脚本" >&2
  exit 1
fi

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP="/home/rockchip/wdn-ip-announce-backup/$STAMP"
DEST="/opt/wdn-ip-announce"
UNIT="/etc/systemd/system/wdn-ip-announce.service"
CONFIG="/etc/wdn-ip-announce.json"
BIN="/usr/local/bin/wdn-ip-announce"

install -d -m 0755 "$BACKUP"
if [[ -e "$DEST" ]]; then
  cp -a "$DEST" "$BACKUP/opt-wdn-ip-announce"
fi
if [[ -e "$UNIT" ]]; then cp -a "$UNIT" "$BACKUP/wdn-ip-announce.service"; fi
if [[ -e "$CONFIG" ]]; then cp -a "$CONFIG" "$BACKUP/wdn-ip-announce.json"; fi
if [[ -e "$BIN" ]]; then cp -a "$BIN" "$BACKUP/wdn-ip-announce.cli"; fi

# Stop only our service before replacing its program files.
systemctl stop wdn-ip-announce.service 2>/dev/null || true

NEW="$DEST.new.$$"
install -d -m 0755 "$NEW"
cp -a "$SRC/wdn_ip_announce" "$NEW/"
cp -a "$SRC/README.md" "$NEW/"
chown -R root:root "$NEW"
chmod -R u=rwX,go=rX "$NEW"

if [[ -e "$DEST" ]]; then
  mv "$DEST" "$DEST.old.$$"
  mv "$NEW" "$DEST"
  rm -rf "$DEST.old.$$"
else
  mv "$NEW" "$DEST"
fi

if [[ ! -e "$CONFIG" ]]; then
  install -m 0644 "$SRC/config.example.json" "$CONFIG"
fi
install -m 0644 "$SRC/systemd/wdn-ip-announce.service" "$UNIT"

cat >"$BIN" <<'PY'
#!/usr/bin/python3
import sys
sys.path.insert(0, "/opt/wdn-ip-announce")
from wdn_ip_announce.cli import main
raise SystemExit(main())
PY
chmod 0755 "$BIN"

systemctl daemon-reload
systemctl enable --now wdn-ip-announce.service

if [[ ! -x /opt/wdn-ip-announce-tts/venv/bin/piper ]]; then
  echo "提示：未发现语音合成环境，请先运行 sudo bash scripts/setup_tts_runtime.sh"
fi

echo "已安装。备份目录：$BACKUP"
echo "状态：systemctl status wdn-ip-announce.service --no-pager"
echo "日志：journalctl -u wdn-ip-announce.service -b --no-pager"
echo "重播：wdn-ip-announce replay"
