#!/usr/bin/env python3
"""探针：把「拖动进度条 → 重开识别」这条链的**每一环**都点上灯。

挂四个钩子：

* ``seeked``        —— 媒体真的 seek 了吗？
* ``_maybeFollowSeek`` —— 拖动的处理函数被调用了吗？它为什么没往下走？
* ``_followSeek``   —— 重开识别被发起了吗？
* ``fetch``         —— 前端真的发了 ``/stop`` / ``/transcribe`` 吗？状态码？

外加读一行 ``#asr-video-hint``（失败时那里会写原因）。

用法：.venv/bin/python scripts/probe_asr_seek_chain.py [--video PATH]
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import time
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
VIDEO = "/userdata/assets/uploads/asr_zh_seek_test.mp4"

HOOK = """
() => {
  const A = window.Qwen3Asr;
  if (!A) return 'no-app';
  if (A.__hooked) return 'already';
  A.__hooked = true;
  A.__ev = [];
  const push = (k, extra) => {
    A.__ev.push(Object.assign({t: Date.now(), k: k}, extra || {}));
    if (A.__ev.length > 300) A.__ev.shift();
  };
  // ① 媒体真的 seek 了吗？
  const v = document.getElementById('asr-video');
  if (v) {
    v.addEventListener('seeked', () => push('seeked', {ct: v.currentTime}));
    v.addEventListener('loadedmetadata', () => push('loadedmetadata', {}));
    v.addEventListener('error', () => push('video-error', {
      code: v.error ? v.error.code : null}));
  }
  // ② 拖动的处理函数
  const origMaybe = A._maybeFollowSeek.bind(A);
  A._maybeFollowSeek = function () {
    const v2 = document.getElementById('asr-video');
    const t = (v2 ? (v2.currentTime || 0) : 0) - (A._audioOriginSec || 0);
    const covered = A._subCovered ? A._subCovered(t) : null;
    push('maybeFollowSeek', {
      t: t, covered: covered, seekBusy: !!A._seekBusy,
      guardLeft: Math.max(0, Math.round((A._seekGuardUntil || 0) - Date.now())),
      target: A._seekTarget,
    });
    return origMaybe();
  };
  // ③ 重开识别
  const origFollow = A._followSeek.bind(A);
  A._followSeek = function (sec) {
    push('followSeek:start', {sec: sec});
    const p = origFollow(sec);
    return p.then((r) => { push('followSeek:end', {sec: sec}); return r; },
                  (e) => { push('followSeek:err', {sec: sec, err: String(e)});
                           throw e; });
  };
  // ④ fetch
  const of = window.fetch;
  window.fetch = function (u, o) {
    const url = String(u);
    const hit = url.indexOf('/qwen3-asr/stop') >= 0
             || url.indexOf('/qwen3-asr/transcribe') >= 0
             || url.indexOf('/qwen3-asr/') === url.length - 14;
    if (hit) push('fetch:' + url.split('/').pop().split('?')[0], {url: url});
    return of.apply(this, arguments).then((r) => {
      if (hit) push('resp:' + url.split('/').pop().split('?')[0],
                    {status: r.status});
      return r;
    }, (e) => { if (hit) push('fetcherr', {url: url, err: String(e)});
                 throw e; });
  };
  return 'ok';
}
"""

PROBE = """
() => {
  const A = window.Qwen3Asr;
  const v = document.getElementById('asr-video');
  const hint = document.getElementById('asr-video-hint');
  return {
    ev: (A && A.__ev) ? A.__ev.slice(-60) : [],
    ct: v ? v.currentTime : null,
    paused: v ? v.paused : null,
    ready: v ? v.readyState : null,
    hint: hint ? hint.textContent : '',
    seekBusy: !!(A && A._seekBusy),
    seekTarget: A ? A._seekTarget : null,
    seekPending: A ? A._seekPending : null,
    rid: (A && A.snapshot) ? A.snapshot.current_request_id : null,
    busy: (A && A.snapshot) ? !!A.snapshot.busy : null,
    source: A ? A._source : null,
    path: A ? A._path : null,
  };
}
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--video", default=VIDEO)
    args = ap.parse_args()

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"])
        ctx = browser.new_context(viewport={"width": 1440, "height": 1100},
                                  ignore_https_errors=True)
        install_active_app_guard(ctx)
        install_active_app_spoof(ctx)
        page = ctx.new_page()
        errs: list[str] = []
        page.on("pageerror", lambda e: errs.append(f"[pageerror] {e}"))
        page.on("console", lambda m: errs.append(f"[console.{m.type}] {m.text}")
                if m.type == "error" else None)

        page.goto(f"{args.base}/#qwen3-asr", wait_until="networkidle")
        page.wait_for_timeout(2500)
        skip = page.locator("#wd-wizard-root-qwen3-asr .wd-wizard-skip-btn").first
        if skip.count() and skip.is_visible():
            skip.click()
            page.wait_for_timeout(1500)
        page.wait_for_selector("#page-qwen3-asr:not(.hidden)", timeout=15000)
        print("hook:", page.evaluate(HOOK))

        page.locator('#asr-source-tabs .asr-source-tab[data-source="video"]').click()
        page.wait_for_timeout(500)
        page.evaluate(
            """(p) => { const el = document.getElementById('asr-source');
                      if (el) { el.value = p;
                        el.dispatchEvent(new Event('input', {bubbles:true})); } }""",
            args.video)
        page.wait_for_timeout(800)
        page.locator("#asr-start-btn").click()
        time.sleep(6)

        print("--- 拖动前 ---")
        print(json.dumps(page.evaluate(PROBE), ensure_ascii=False, indent=1))

        print("--- 来回拖动 ---")
        for rnd in range(4):
            base = page.evaluate("() => { const v=document.getElementById('asr-video');"
                                 " return v ? (v.currentTime||0) : 0; }")
            for off in (+45.0, -20.0, +30.0, -15.0):
                target = max(0.0, base + off)
                page.evaluate(
                    """(tt) => { const v = document.getElementById('asr-video');
                               if (v) v.currentTime = tt; }""", target)
                page.wait_for_timeout(250)
            page.wait_for_timeout(2500)
            d = page.evaluate(PROBE)
            print(f"  轮{rnd+1}: ct={d['ct']} paused={d['paused']} "
                  f"rid={d['rid']} busy={d['busy']} "
                  f"seekBusy={d['seekBusy']} target={d['seekTarget']} "
                  f"pend={d['seekPending']} hint={d['hint']!r}")

        print("--- 再观察 20 s ---")
        for i in range(7):
            page.wait_for_timeout(3000)
            d = page.evaluate(PROBE)
            print(f"  t+{(i+1)*3:4.1f}s ct={d['ct']} paused={d['paused']} "
                  f"rid={d['rid']} busy={d['busy']} "
                  f"seekBusy={d['seekBusy']} target={d['seekTarget']} "
                  f"pend={d['seekPending']} hint={d['hint']!r}")

        d = page.evaluate(PROBE)
        print("--- 事件流水 ---")
        for e in d["ev"]:
            extra = {k: v for k, v in e.items() if k not in ("t", "k")}
            print(f"  {e['k']:24s} {extra}")
        print("--- console ---")
        for e in errs[-15:]:
            print("   ", e)
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
