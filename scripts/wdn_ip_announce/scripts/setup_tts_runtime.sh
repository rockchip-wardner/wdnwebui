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
G2PW_DIR="$MODELS/g2pW"
ASSETS="$ROOT/assets"
HF_CACHE="$ROOT/hf-cache"
MIRROR="${HF_MIRROR:-https://hf-mirror.com}"
BASE="$MIRROR/rhasspy/piper-voices/resolve/main/zh/zh_CN/huayan/medium"
G2PW_URL="$MIRROR/datasets/rhasspy/piper-checkpoints/resolve/main/zh/zh_CN/_resources/g2pw.tar.gz"
PIP_INDEX="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"
# piper-tts 1.9+ 将中文拼音音素化依赖（unicode-rbnf / g2pW / transformers /
# sentence-stream）放在可选依赖组 [zh] 中；裸装 piper-tts 会在合成中文时缺包报错。
PIPER_SPEC="piper-tts[zh]>=1.9,<2"

install -d -m 0755 "$ROOT" "$MODELS" "$ASSETS" "$HF_CACHE"

if [[ ! -x "$ROOT/venv/bin/python" ]]; then
  python3 -m venv "$ROOT/venv"
fi

# 同时校验 piper 可执行文件与中文音素化依赖是否齐全，避免旧/残缺 venv 跳过补装。
# 用 find_spec("g2pw") 而非 import g2pw：piper_tts.g2pw_onnx 只读 g2pw 词典文件，
# 不需要 torch（直接 import g2pw 会触发 g2pw.api 导入 torch）。
if [[ ! -x "$ROOT/venv/bin/piper" ]] || ! "$ROOT/venv/bin/python" -c '
import importlib.util
import piper_tts
import sentence_stream
import transformers
import unicode_rbnf
assert importlib.util.find_spec("g2pw") is not None
' >/dev/null 2>&1; then
  "$ROOT/venv/bin/pip" install -q -i "$PIP_INDEX" "$PIPER_SPEC"
fi

for file in zh_CN-huayan-medium.onnx zh_CN-huayan-medium.onnx.json; do
  if [[ ! -s "$MODELS/$file" ]]; then
    curl -fsSL --retry 3 --retry-delay 2 -o "$MODELS/$file" "$BASE/$file"
  fi
done
if [[ ! -s "$MODELS/MODEL_CARD" ]]; then
  curl -fsSL --retry 3 --retry-delay 2 -o "$MODELS/MODEL_CARD" "$BASE/MODEL_CARD" || true
fi

# 预拉取 g2pW 模型：piper_tts.phonemize_chinese 写死了 huggingface.co 直连，
# 这里统一走 $MIRROR 下载并解压到 $MODELS/g2pW，保证运行时完全离线。
if [[ ! -s "$G2PW_DIR/g2pw.onnx" ]]; then
  tmp_tar="$(mktemp)"
  trap 'rm -f "${tmp_tar:-}"' EXIT
  curl -fsSL --retry 3 --retry-delay 2 -o "$tmp_tar" "$G2PW_URL"
  install -d -m 0755 "$G2PW_DIR"
  tar -xzf "$tmp_tar" -C "$G2PW_DIR"
  rm -f "$tmp_tar"
  trap - EXIT
  if [[ ! -s "$G2PW_DIR/g2pw.onnx" ]]; then
    echo "ERROR: 解压 g2pw.tar.gz 后未找到 $G2PW_DIR/g2pw.onnx" >&2
    exit 1
  fi
fi

# 预缓存 bert-base-chinese 分词器到 $HF_CACHE（而非 /root/.cache/huggingface）：
# wdn-ip-announce.service 以普通用户 rockchip 离线运行，无法读取 root 家目录缓存。
if ! HF_HOME="$HF_CACHE" HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
     "$ROOT/venv/bin/python" -c '
from transformers import BertTokenizer
BertTokenizer.from_pretrained("bert-base-chinese", local_files_only=True)
' >/dev/null 2>&1; then
  HF_ENDPOINT="$MIRROR" HF_HOME="$HF_CACHE" \
    "$ROOT/venv/bin/python" -c '
from transformers import BertTokenizer
BertTokenizer.from_pretrained("bert-base-chinese")
'
fi

if [[ ! -s "$ASSETS/nine_dot.wav" || ! -s "$ASSETS/dian.wav" ]]; then
  # 以离线模式生成词素材，同时在安装阶段验证离线合成链路完整可用。
  HF_HOME="$HF_CACHE" HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
    "$ROOT/venv/bin/python" "$SCRIPT_DIR/gen_word_assets.py" \
      --model "$MODELS/zh_CN-huayan-medium.onnx" \
      --model-config "$MODELS/zh_CN-huayan-medium.onnx.json" \
      --out-dir "$ASSETS" --pause 0.30
fi
chown -R root:root "$ROOT"
chmod -R u=rwX,go=rX "$ROOT"
echo "整句合成环境已安装: $ROOT"
