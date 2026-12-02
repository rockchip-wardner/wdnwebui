#!/usr/bin/env python3
"""复现并定位 **TTS 队列里「句间 ~1 秒空档」**。

现象（实况同传实测，2026-12-02）：一句话合成完 ⇒ 下一句的 SDK 调用
**隔了 ~1.03 s** 才开始 ⇒ 句间断 0.7~1.1 s ⇒ 听得出来。

本脚本只走 **TTS 队列 API**（不碰同传引擎）⇒ 用来把责任分给
「队列 / 服务层」还是「同传放行器」。

两组对照：

* **A 组（串行）**：等第 1 句**彻底播完**再提交第 2 句
  ⇒ 下一句是「事后才到」⇒ 触发最坏情况。
* **B 组（预排）**：第 1 句**还在合成**时就提交第 2 句
  ⇒ 下一句「早就排好了」。

然后用 **worker 日志里的 UDS 连接时间戳**（= worker 收到 RPC 的时刻）
对比 **SDK 的首窗时间**，量出两句之间的真实空档。

用法::

    .venv/bin/python scripts/probe_tts_queue_gap.py
"""

from __future__ import annotations

import json
import re
import ssl
import subprocess
import time
import urllib.request
from pathlib import Path

BASE = "https://127.0.0.1:8000"
WORKER_LOG = Path("/tmp/wdnwebui-worker/qwen3-tts.log")
_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE

TEXTS = [
    "第一句，用来测试队列的句间空档。",
    "第二句，同样用来测试队列的句间空档。",
    "第三句，还是用来测试队列的句间空档。",
]


def _req(method, path, payload=None, timeout=120):
    url = BASE + path
    data = json.dumps(payload).encode() if payload is not None else None
    hdrs = {"Content-Type": "application/json"} if data else {}
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
        raw = r.read()
    return json.loads(raw.decode()) if raw else {}


def worker_connect_times() -> list[float]:
    """worker 收到每次 TTS RPC 的时刻（UDS 连接日志，带毫秒）。"""
    out = []
    try:
        for ln in WORKER_LOG.read_bytes().decode("utf-8", "replace").splitlines():
            m = re.search(r"\[compute_worker:(\d+)\] (\d{4}-\d\d-\d\d "
                          r"\d\d:\d\d:\d\d),(\d{3}) INFO tts_pcm", ln)
            if m:
                t = time.mktime(time.strptime(m.group(2), "%Y-%m-%d %H:%M:%S"))
                out.append(t + int(m.group(3)) / 1000.0)
    except OSError:
        pass
    return out


def sdk_profiles() -> list[dict]:
    out = []
    try:
        for ln in WORKER_LOG.read_bytes().decode("utf-8", "replace").splitlines():
            if "[tts-profile]" not in ln:
                continue
            d = {}
            for k in ("sent", "embed", "talker", "cp", "decoder", "tail",
                      "first_pcm", "audio", "rtf", "frames"):
                m = re.search(rf"{k}=([0-9.]+)", ln)
                if m:
                    d[k] = float(m.group(1))
            out.append(d)
    except OSError:
        pass
    return out


def submit(text):
    return _req("POST", "/api/tts/queue/submit", {
        "text": text, "language": "chinese", "volume": 0.01,
        "play_to": "queue",
    })


def wait_idle(timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.4)
        q = _req("GET", "/api/tts/queue/status")
        if int(q.get("depth") or 0) == 0 and not q.get("playing"):
            return q
    return _req("GET", "/api/tts/queue/status")


def run_case(name: str, prepost: bool):
    """prepost=True ⇒ 第 2 句在第 1 句还在合成时就提交。"""
    _req("POST", "/api/tts/queue/clear")
    time.sleep(1.5)
    t0 = time.time()
    submit(TEXTS[0])
    if prepost:
        # 等第 1 句开始合成（首窗约 2 s）⇒ 第 2 句提前排好
        time.sleep(0.5)
        submit(TEXTS[1])
    q = wait_idle()
    if not prepost:
        time.sleep(0.3)
        submit(TEXTS[1])
        q = wait_idle()
    conns = worker_connect_times()
    profs = sdk_profiles()
    print(f"\n--- {name} ---")
    print(f"  worker UDS 连接时刻（后 3 个）: "
          f"{[round(c - t0, 3) for c in conns[-3:]]}")
    for p in profs[-2:]:
        print(f"  SDK profile: sent={p.get('sent')} talker={p.get('talker')} "
              f"tail={p.get('tail')} first_pcm={p.get('first_pcm')} "
              f"audio={p.get('audio')}")
    if len(conns) >= 2:
        gap = conns[-1] - conns[-2]
        print(f"  ⇒ 两句之间（worker 侧 RPC 到达间隔）: {gap:.3f}s")
    for t in (q.get("timings") or [])[-2:]:
        print(f"  队列 timing: seq={t.get('seq')} "
              f"t_submit={t.get('t_submit')} t_synth_start={t.get('t_synth_start')} "
              f"t_first_pcm={t.get('t_first_pcm')} t_play={t.get('t_play')} "
              f"gap={t.get('gap')} starved={t.get('starved')}")


def main() -> int:
    run_case("A 组：第 2 句在第 1 句播完后才提交", prepost=False)
    run_case("B 组：第 2 句在第 1 句还在合成时就提交", prepost=True)
    _req("POST", "/api/tts/queue/clear")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
