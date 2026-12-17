#!/bin/bash
set -euo pipefail
if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "请用 sudo 运行卸载脚本" >&2
  exit 1
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP="/home/rockchip/wdn-ip-announce-backup/$STAMP-uninstall"
install -d -m 0755 "$BACKUP"
systemctl disable --now wdn-ip-announce.service 2>/dev/null || true
if [[ -e /etc/systemd/system/wdn-ip-announce.service ]]; then cp -a /etc/systemd/system/wdn-ip-announce.service "$BACKUP/"; fi
if [[ -e /etc/wdn-ip-announce.json ]]; then cp -a /etc/wdn-ip-announce.json "$BACKUP/"; fi
if [[ -e /opt/wdn-ip-announce ]]; then cp -a /opt/wdn-ip-announce "$BACKUP/"; fi
if [[ -e /opt/wdn-ip-announce-tts ]]; then cp -a /opt/wdn-ip-announce-tts "$BACKUP/"; fi
rm -f /etc/systemd/system/wdn-ip-announce.service /usr/local/bin/wdn-ip-announce
rm -rf /opt/wdn-ip-announce /opt/wdn-ip-announce-tts
systemctl daemon-reload
echo "已卸载，文件备份在 $BACKUP"
