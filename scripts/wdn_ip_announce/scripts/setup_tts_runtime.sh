#!/bin/bash
# One-time offline TTS runtime setup for the board.
set -euo pipefail

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "请用 sudo 运行" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="/opt/wdn-ip-announce-tts"
MODELS="$ROOT/models"
ASSETS="$ROOT/assets"
MIRROR="${HF_MIRROR:-https://hf-mirror.com}"
BASE="$MIRROR/rhasspy/piper-voices/resolve/main/zh/zh_CN/huayan/medium"
PIP_INDEX="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"

install -d -m 0755 "$ROOT" "$MODELS" "$ASSETS"
if [[ ! -x "$ROOT/venv/bin/piper" ]]; then
  python3 -m venv "$ROOT/venv"
  "$ROOT/venv/bin/pip" install -q -i "$PIP_INDEX" piper-tts
fi
for file in zh_CN-huayan-medium.onnx zh_CN-huayan-medium.onnx.json; do
  if [[ ! -s "$MODELS/$file" ]]; then
    curl -fsSL --retry 3 -o "$MODELS/$file" "$BASE/$file"
  fi
done
if [[ ! -s "$MODELS/MODEL_CARD" ]]; then
  curl -fsSL --retry 3 -o "$MODELS/MODEL_CARD" "$BASE/MODEL_CARD" || true
fi
if [[ ! -s "$ASSETS/nine_dot.wav" || ! -s "$ASSETS/dian.wav" ]]; then
  "$ROOT/venv/bin/python" "$SCRIPT_DIR/gen_word_assets.py" \
    --model "$MODELS/zh_CN-huayan-medium.onnx" \
    --model-config "$MODELS/zh_CN-huayan-medium.onnx.json" \
    --out-dir "$ASSETS" --pause 0.30
fi
chown -R root:root "$ROOT"
chmod -R u=rwX,go=rX "$ROOT"
echo "整句合成环境已安装: $ROOT"
