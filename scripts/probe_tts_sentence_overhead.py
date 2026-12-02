#!/usr/bin/env python3
"""TTS **句级固定开销** 实跑 A/B 探针。

对每条测试文本走**真实生产链路**（TTS 卡 → compute worker → SDK），
把 SDK 打出的 ``[tts-profile]`` 分段计时捞出来，外加：

* 输出 WAV 的 sha256（判断两次合成的音频是否逐字节相同）
* 硬件音量兜底：``play_to=browser`` + ``no_play=true`` + ``volume=0.01``
  ⇒ **不碰声卡**（不出声）。

用法::

    .venv/bin/python scripts/probe_tts_sentence_overhead.py --tag base
    # 改代码 + 重启 worker 后
    .venv/bin/python scripts/probe_tts_sentence_overhead.py --tag opt
"""

from __future__ import annotations

import argparse
import hashlib
import json
import ssl
import sys
import time
import urllib.request
from pathlib import Path

BASE = "https://127.0.0.1:8000"
WORKER_LOG = Path("/tmp/wdnwebui-worker/qwen3-tts.log")
OUT_DIR = Path("/tmp/tts_ab")

#: 三档长度（15 / 50 / 120 字）—— 用来分离「句级固定开销」与「按字数增长的部分」
TEXTS = {
    "C15": "今天天气真不错，适合出门散步。",
    "B50": (
        "大家好，欢迎收听今天的节目。今天我们聊一聊人工智能在边缘设备上的"
        "落地情况，尤其是语音合成这条线的工程实践与性能优化经验。"
    ),
    "A120": (
        "在嵌入式设备上部署语音合成模型，往往要在效果、延迟和内存之间做"
        "取舍。这里有一个真实项目的经验分享：团队先把整条链路拆成文本规"
        "范化、音素预测、声学建模和声码器四个阶段，逐段测量真实耗时，再"
        "决定把优化预算投在哪里。最终他们发现，真正拖慢首句响应的并不是"
        "声学模型本身，而是前置环节里几次重复的上下文重建。"
        "把这部分合并之后，首句延迟下降了近四分之一，而语音质量没有任何"
        "可感知的损失。"
    ),
}


def _req(path: str, payload: dict | None = None, timeout: int = 300) -> dict:
    url = BASE + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data else "GET")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return json.loads(r.read().decode())


def last_profile() -> str:
    try:
        lines = [ln for ln in WORKER_LOG.read_bytes().decode(
            "utf-8", "replace").splitlines() if "tts-profile" in ln]
    except OSError:
        return ""
    return lines[-1] if lines else ""


def sha256(path: Path) -> str:
    if not path.is_file():
        return "-"
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()[:16]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True, help="本次跑批的标签（base/opt）")
    ap.add_argument("--only", default="", help="只跑指定文本（逗号分隔）")
    ap.add_argument("--repeat", type=int, default=1)
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    names = [n for n in TEXTS if not args.only or n in args.only.split(",")]
    if not names:
        print("no text selected")
        return 1

    for name in names:
        for rep in range(args.repeat):
            out = OUT_DIR / f"{args.tag}_{name}_{rep}.wav"
            if out.exists():
                out.unlink()
            payload = {
                "text": TEXTS[name],
                "play_to": "browser",
                "no_play": True,
                "volume": 0.01,
                "output": str(out),
            }
            t0 = time.time()
            try:
                _req("/api/tts/start", payload)
            except Exception as exc:  # noqa: BLE001
                print(f"[{name}#{rep}] start failed: {exc}")
                continue
            # 等这一轮跑完（state 回到 idle）
            deadline = time.time() + 300
            done = False
            while time.time() < deadline:
                time.sleep(0.5)
                try:
                    snap = _req("/api/tts/", timeout=30)
                except Exception:  # noqa: BLE001
                    continue
                if snap.get("state") in ("done", "idle", "error", "stopped") \
                        and snap.get("elapsed", 0) > 0:
                    done = snap.get("state") == "done"
                    break
            wait = time.time() - t0
            prof = last_profile()
            print(f"\n[{args.tag}] {name}#{rep} "
                  f"(chars={len(TEXTS[name])}) wait={wait:.2f}s done={done}")
            print(f"  profile: {prof}")
            print(f"  wav    : {out} sha256={sha256(out)} "
                  f"size={out.stat().st_size if out.is_file() else 0}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
