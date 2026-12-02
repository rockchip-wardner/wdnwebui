#!/usr/bin/env python3
"""「流式语音识别（实况同传）」全链路的**分段耗时**实测。

⚠️ 为什么不用 ``tools/probes/interp/m19_latency_breakdown.py``：
那个探针走的是**文件源**，而 2026-11-26 起**同传只对麦克风开放**
（文件 / 视频来源的 ``/interp/start`` 一律 400 ⇒ 那条路已经改走
「配音导出」``/dub/start``）⇒ m19 探针已过期。

本探针走**当前真实链路**：

    麦克风 PCM ──▶ /live/chunk ──▶ ASR 切句
                                   └▶ 同传引擎：等 MT → 翻译 → 放行器攒批
                                                        └▶ TTS 队列：合成 → 首窗 → 出声
                                                                     └▶ aplay（1% 硬件音量）

喂音频的方式：把一段 16 kHz 单声道 s16le **按 1 秒一块、实时节奏**喂进去
（= 模拟真实麦克风）⇒ 端到端滞后才有意义。

⚠️ **音量**：出声走 ``plughw:1,0`` ⇒ **会真的出声** ⇒ 测试前必须先
``sudo bash scripts/test_volume.sh quiet``（硬件混音器 1%）。

用法::

    .venv/bin/python scripts/probe_interp_live_chain.py \\
        --wav /userdata/assets/uploads/asr_en.wav
"""

from __future__ import annotations

import argparse
import json
import ssl
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE = "https://127.0.0.1:8000"
_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE

SR = 16000          # 实况 ASR 只接受 16 kHz
CHUNK_SEC = 1.0     # 每块 1 秒


def _req(method: str, path: str, payload=None, headers=None, timeout: int = 120):
    url = BASE + path
    data = None
    hdrs = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
        raw = r.read()
    return json.loads(raw.decode()) if raw else {}


def _post_raw(path: str, blob: bytes, headers: dict, timeout: int = 60):
    req = urllib.request.Request(BASE + path, data=blob, headers=headers,
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
        raw = r.read()
    return json.loads(raw.decode()) if raw else {}


def to_pcm16k(wav: str, out_raw: str) -> int:
    """转成 16 kHz / 单声道 / s16le 裸 PCM，返回字节数。"""
    subprocess.run(
        ["sox", wav, "-r", str(SR), "-c", "1", "-b", "16",
         "-e", "signed-integer", "-t", "raw", out_raw],
        check=True, capture_output=True)
    return Path(out_raw).stat().st_size


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wav", default="/userdata/assets/uploads/asr_en.wav")
    ap.add_argument("--mode", default="steady", choices=("steady", "fast"))
    ap.add_argument("--gate", default="now", choices=("now", "follow"))
    ap.add_argument("--target-lang", default="zh-CN")
    ap.add_argument("--speed", type=float, default=1.0,
                    help="喂音频的速度倍率（1.0 = 实时）")
    args = ap.parse_args()

    raw_path = "/tmp/interp_probe_16k.raw"
    nbytes = to_pcm16k(args.wav, raw_path)
    total_sec = nbytes / 2.0 / SR
    print(f"[input] {args.wav} → {total_sec:.1f}s @ {SR} Hz s16le")

    # ---- 清理上一轮 ----
    try:
        _req("POST", "/api/qwen3-asr/interp/stop")
        _req("POST", "/api/tts/queue/clear")
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] stop/clear: {exc}")
    time.sleep(1.0)

    # ---- 起同传 ----
    st = _req("POST", "/api/qwen3-asr/interp/start", {
        "mode": args.mode, "gate": args.gate,
        "target_lang": args.target_lang, "source": "live",
    })
    print(f"[interp] started: running={st.get('running')} "
          f"gate={st.get('gate')} source={st.get('source')} "
          f"volume={st.get('volume')}")

    # ---- 起实时 ASR ----
    live = _req("POST", "/api/qwen3-asr/live/start", {
        "source": "browser", "sample_rate": SR, "n_channels": 1,
        "sample_width": 2, "chunk_ms": 500,
    })
    sid = live.get("stream_id")
    print(f"[live] stream_id={sid}")

    # ---- 按实时节奏喂音频 ----
    step = int(SR * CHUNK_SEC) * 2
    blob = Path(raw_path).read_bytes()
    t_feed0 = time.time()
    seq = 0
    with open(raw_path, "rb") as fh:
        while True:
            block = fh.read(step)
            if not block:
                break
            try:
                _post_raw("/api/qwen3-asr/live/chunk", block, {
                    "X-Asr-Stream-Id": sid, "X-Asr-Seq": str(seq),
                    "Content-Type": "application/octet-stream",
                })
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] chunk {seq}: {exc}")
                break
            seq += 1
            # 实时节奏（喂太快 ⇒ ASR 的端点判定会失真）
            target = t_feed0 + seq * CHUNK_SEC / max(args.speed, 0.01)
            delay = target - time.time()
            if delay > 0:
                time.sleep(delay)
    print(f"[live] fed {seq} chunks in {time.time() - t_feed0:.1f}s")

    try:
        _req("POST", "/api/qwen3-asr/live/finish", headers={
            "X-Asr-Stream-Id": sid})
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] finish: {exc}")

    # ---- 等队列排空 ----
    deadline = time.time() + 180
    while time.time() < deadline:
        time.sleep(1.0)
        q = _req("GET", "/api/tts/queue/status")
        if (int(q.get("depth") or 0) == 0 and not q.get("playing")
                and len(q.get("timings") or []) >= seq // 2):
            break
    time.sleep(2.0)

    interp = _req("GET", "/api/qwen3-asr/interp/status")
    queue = _req("GET", "/api/tts/queue/status")

    print("\n=== 同传侧（ASR 出句 → 翻译队列 → 等 MT → 推理 → 放行 → 入队）===")
    print(f"{'#':>3} {'翻译排队':>8} {'等MT':>7} {'推理':>7} {'放行等待':>8}  源文")
    for t in (interp.get("timings") or []):
        seg = t.get("t_seg") or 0
        deq = t.get("t_deq") or seg
        tr = t.get("t_tr") or 0
        sub = t.get("t_submit") or 0
        print(f"{t.get('index'):>3} {(deq - seg):>8.2f} "
              f"{(t.get('wait_mt') or 0):>7.2f} "
              f"{(t.get('infer') or 0):>7.2f} "
              f"{((sub - tr) if sub and tr else 0):>8.2f}  "
              f"{(t.get('text') or '')[:28]}")

    print("\n=== TTS 队列侧（入队 → 开始合成 → 首窗 → 出声 → 播完）===")
    print(f"{'seq':>4} {'排队':>6} {'首窗':>7} {'出声':>7} {'生产延迟':>8} "
          f"{'端到端':>7} {'可听滞后':>8} {'句间断':>7} {'饿死':>6} "
          f"{'存货':>6} {'音频s':>6} {'速率':>5}")
    for t in (queue.get("timings") or []):
        print(f"{t.get('seq'):>4} {(t.get('t_synth_start') or 0) - (t.get('t_submit') or 0):>6.2f} "
              f"{(t.get('t_first_pcm') or 0) - (t.get('t_synth_start') or 0):>7.2f} "
              f"{(t.get('t_play') or 0) - (t.get('t_first_pcm') or 0):>7.2f} "
              f"{(t.get('synth_lat') or 0):>8.2f} "
              f"{(t.get('pipe_lat') or 0):>7.2f} "
              f"{(t.get('a_lag') or 0):>8.2f} "
              f"{(t.get('gap') or 0):>7.2f} "
              f"{(t.get('starved') or 0):>6.2f} "
              f"{(t.get('stock') or 0):>6.2f} "
              f"{(t.get('audio_sec') or 0):>6.2f} "
              f"{(t.get('m_rate') or 0):>5.2f}")

    print("\n=== 汇总 ===")
    print(f"  segments={interp.get('segments')} translated={interp.get('translated')} "
          f"submitted={interp.get('submitted')} played={interp.get('played')} "
          f"failed={interp.get('failed')}")
    print(f"  面板滞后={interp.get('lag_sec')}s  可听滞后={interp.get('audible_lag_sec')}s")
    print(f"  队列: depth={queue.get('depth')} done={queue.get('done')} "
          f"merged={queue.get('merged')} dropped={queue.get('dropped')} "
          f"failed={queue.get('failed')}")
    print(f"  末句峰值(出声证据) out_peak={queue.get('last_out_peak')} "
          f"raw_peak={queue.get('last_raw_peak')}")

    # ---- 收尾 ----
    try:
        _req("POST", "/api/qwen3-asr/interp/stop")
        _req("POST", "/api/tts/queue/clear")
    except Exception:  # noqa: BLE001
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
