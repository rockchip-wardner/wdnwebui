#!/usr/bin/env python3
"""复现 v2：「含音轨的视频」+「实时翻译」⇒ 来回拖进度条 ⇒ 卡死。

比 v1 强在三点：

1. **同时盯前端和后端** —— 前端的 ``snapshot.busy`` 与后端的 ``busy``
   一旦**分叉** ⇒ 就是「状态一直亮着」的真相（前端拿着**陈旧的快照**）。
2. **装上 WS 帧钩子** —— 把每一帧（``state`` / ``stopped`` / ``round`` /
   ``translation``）连同 ``reason`` 记下来 ⇒ 能看到「谁喊的停」。
3. **像真人那样拖** —— 一次拖动连着发好几个 ``seeked``（真人拖进度条
   就是这样），而不是一次跳一下。

用法::

    sudo bash scripts/test_volume.sh quiet
    .venv/bin/python scripts/repro_asr_seek_wedge2.py
    sudo bash scripts/test_volume.sh restore
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

os.environ.setdefault(
    "NODE_EXTRA_CA_CERTS",
    "/home/rockchip/.config/wdnwebui/tls/ca.pem")

from playwright.sync_api import sync_playwright  # noqa: E402

from active_app_guard import (  # noqa: E402
    install as install_active_app_guard,
    install_active_app_spoof,
)

BASE = "https://127.0.0.1:8000"
CARD = "qwen3-asr"
VIDEO = "/userdata/assets/uploads/圆桌派_EP01_前10分钟_含音频.mp4"


def log(msg: str) -> None:
    print(msg, flush=True)


def api(method: str, path: str, payload=None, timeout: int = 60):
    url = BASE + path
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(body or "{}")
        except Exception:  # noqa: BLE001
            return e.code, {"raw": body}
    except Exception as e:  # noqa: BLE001
        return -1, {"error": repr(e)}


PROBE = """
() => {
  const A = window.Qwen3Asr;
  const v = document.getElementById('asr-video');
  const snap = (A && A.snapshot) ? A.snapshot : {};
  const line = document.getElementById('asr-status-line');
  const subs = [...document.querySelectorAll('#asr-video-sub .asr-sub-line')]
      .map(el => ((el.querySelector('.asr-sub-orig')||{}).textContent || '').trim())
      .filter(s => s.length);
  const trs = [...document.querySelectorAll('#asr-video-sub .asr-sub-line')]
      .map(el => ((el.querySelector('.asr-sub-tr')||{}).textContent || '').trim())
      .filter(s => s.length);
  return {
    status: line ? line.textContent : '',
    fe_busy: !!snap.busy,
    fe_state: snap.state || '',
    fe_rid: snap.current_request_id || 0,
    fe_rounds: snap.round_count || 0,
    rounds_len: (A && A.rounds) ? A.rounds.length : 0,
    v_paused: v ? !!v.paused : null,
    v_t: v ? (v.currentTime || 0) : null,
    v_err: v && v.error ? v.error.code : null,
    v_errMsg: v && v.error ? v.error.message : null,
    v_src: v ? (v.getAttribute('src') || '') : null,
    v_ready: v ? v.readyState : null,
    v_net: v ? v.networkState : null,
    v_dur: v ? v.duration : null,
    v_seekable: v && v.seekable ? v.seekable.length : null,
    v_wrapHidden: (document.getElementById('asr-video-wrap')||{}).className || '',
    seekBusy: !!(A && A._seekBusy),
    seekTarget: (A && A._seekTarget !== undefined) ? A._seekTarget : null,
    seekPending: (A && A._seekPending !== undefined) ? A._seekPending : null,
    tr_enabled: !!(A && A._tr && A._tr.enabled),
    tr_modelReady: !!(A && A._tr && A._tr.modelReady),
    tr_depth: (A && A._trQueueDepth) || 0,
    subs: subs.length, trs: trs.length,
    frames: (A && A.__frames) ? A.__frames.slice(-60) : [],
  };
}
"""

HOOK = """
() => {
  const A = window.Qwen3Asr;
  if (!A) return 'no-app';
  if (A.__hooked) return 'already';
  A.__hooked = true;
  A.__frames = [];
  const orig = A._onFrame.bind(A);
  A._onFrame = function (msg) {
    try {
      A.__frames.push({
        t: Date.now(),
        type: msg.type,
        reason: msg.reason || '',
        st: (msg.state && msg.state.state) || '',
        busy: !!(msg.state && msg.state.busy),
        rid: (msg.state && msg.state.current_request_id) || 0,
      });
      if (A.__frames.length > 400) A.__frames.shift();
    } catch (e) { /* noop */ }
    return orig(msg);
  };
  return 'ok';
}
"""


def _probe(page) -> dict:
    return page.evaluate(PROBE)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--video", default=VIDEO)
    ap.add_argument("--rounds", type=int, default=4)
    ap.add_argument("--watch", type=int, default=45)
    args = ap.parse_args()
    base = args.base

    log("=" * 74)
    log("复现 v2：视频 + 实时翻译 ⇒ 来回拖进度条 ⇒ 卡死？")
    log("=" * 74)
    log(f"素材: {args.video}")

    errors: list[str] = []
    http_log: list[tuple] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"])
        ctx = browser.new_context(viewport={"width": 1440, "height": 1100},
                                  ignore_https_errors=True)
        install_active_app_guard(ctx)
        install_active_app_spoof(ctx)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(f"[pageerror] {e}"))
        page.on("console", lambda m: errors.append(f"[console.{m.type}] {m.text}")
                if m.type == "error" else None)

        def on_resp(r):
            if "/api/qwen3-asr/" in r.url and any(
                    k in r.url for k in ("/stop", "/transcribe")):
                http_log.append((round(time.time(), 2), r.request.method,
                                 r.url.replace(base, ""), r.status))
        page.on("response", on_resp)

        page.goto(f"{base}/#{CARD}", wait_until="networkidle")
        page.wait_for_timeout(2500)
        skip = page.locator("#wd-wizard-root-qwen3-asr .wd-wizard-skip-btn").first
        if skip.count() and skip.is_visible():
            skip.click()
            page.wait_for_timeout(1500)
        page.wait_for_selector("#page-qwen3-asr:not(.hidden)", timeout=15000)
        page.evaluate(HOOK)

        page.locator('#asr-source-tabs .asr-source-tab[data-source="video"]').click()
        page.wait_for_timeout(600)
        page.evaluate(
            """(p) => { const el = document.getElementById('asr-source');
                      if (el) { el.value = p;
                        el.dispatchEvent(new Event('input', {bubbles:true})); } }""",
            args.video)
        page.wait_for_timeout(800)
        page.evaluate(
            """() => { const cb = document.getElementById('asr-tr-enabled');
                      if (cb && !cb.checked) { cb.checked = true;
                        cb.dispatchEvent(new Event('change', {bubbles:true})); } }""")
        page.wait_for_timeout(500)

        page.locator("#asr-start-btn").click()
        log("  点「开始识别」")

        # 等第一行字幕
        t0 = time.time()
        while time.time() - t0 < 120:
            d = _probe(page)
            if d["subs"]:
                break
            page.wait_for_timeout(500)
        log(f"  基线：字幕 {d['subs']} 行 / 译文 {d['trs']} 行 "
            f"status={d['status']!r}（{time.time()-t0:.1f}s）")

        page.evaluate("""() => { const v = document.getElementById('asr-video');
                                 if (v) { try { v.play(); } catch(e){} } }""")
        page.wait_for_timeout(1000)

        # ---- 像真人那样来回拖 ------------------------------------------- #
        log(f"  >>> 来回拖 {args.rounds} 轮（每轮 4 个 seeked）")
        for i in range(args.rounds):
            d = _probe(page)
            t = d["v_t"] or 0.0
            base_t = t
            # 一轮拖动：往前、往回、再往前 —— 真人来回拖就是这个形状
            for off in (+45.0, -20.0, +30.0, -15.0):
                target = max(0.0, base_t + off)
                page.evaluate(
                    """(tt) => { const v = document.getElementById('asr-video');
                               if (v) v.currentTime = tt; }""", target)
                page.wait_for_timeout(220)
            page.wait_for_timeout(1800)
            d = _probe(page)
            _, be = api("GET", "/api/qwen3-asr/")
            log(f"    轮{i+1}: 前端 busy={str(d['fe_busy']):5s} "
                f"state={d['fe_state']!r:10s} rid={d['fe_rid']} "
                f"后端 busy={str(be.get('busy')):5s} "
                f"state={be.get('state')!r:10s} "
                f"rid={be.get('current_request_id')} | "
                f"v_t={d['v_t']:.0f} paused={d['v_paused']} "
                f"subs={d['subs']} trs={d['trs']} "
                f"seekBusy={d['seekBusy']} pend={d['seekPending']} "
                f"q={d['tr_depth']} status={d['status']!r}")
            log(f"      video: src={str(d['v_src'])[:80]} ready={d['v_ready']} "
                f"net={d['v_net']} dur={d['v_dur']} seekable={d['v_seekable']} "
                f"err={d['v_err']}/{d['v_errMsg']!r} wrap={d['v_wrapHidden']!r}")
            if d["fe_busy"] != bool(be.get("busy")):
                log(f"      ⚠️⚠️ **前端与后端分叉**：前端 busy={d['fe_busy']} "
                    f"后端 busy={be.get('busy')} ⇒ 状态灯是**陈旧快照**")

        # ---- 观察 ------------------------------------------------------- #
        log(f"  >>> 观察 {args.watch}s")
        div = 0
        t0 = time.time()
        while time.time() - t0 < args.watch:
            d = _probe(page)
            _, be = api("GET", "/api/qwen3-asr/")
            bb = bool(be.get("busy"))
            if d["fe_busy"] != bb:
                div += 1
            log(f"    t+{time.time()-t0:5.1f}s 前端 busy={str(d['fe_busy']):5s} "
                f"{d['fe_state']!r:10s} rid={d['fe_rid']:3d} "
                f"| 后端 busy={str(bb):5s} {be.get('state')!r:10s} "
                f"rid={be.get('current_request_id'):3d} "
                f"| v_t={d['v_t']:.0f} paused={d['v_paused']} "
                f"subs={d['subs']} trs={d['trs']} q={d['tr_depth']} "
                f"status={d['status']!r}")
            page.wait_for_timeout(3000)

        log("")
        log(f"前后端分叉次数: {div}")
        log("")
        log("HTTP（stop / transcribe）:")
        for t, m, u, s in http_log[-30:]:
            log(f"    {t} {m} {u} → {s}")
        d = _probe(page)
        log("")
        log("WS 帧（最后一屏）:")
        for f in d["frames"][-40:]:
            log(f"    {f['type']:14s} st={f['st']!r:10s} busy={str(f['busy']):5s} "
                f"rid={f['rid']:3d} reason={f['reason']!r}")
        log("")
        log("console/pageerror:")
        for e in errors[-20:]:
            log(f"    {e}")
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
