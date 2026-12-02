#!/usr/bin/env python3
"""诊断：<video> 能不能在**本机浏览器**里解码 + 定位 + 触发 seeked。

逐个素材报：error / readyState / duration / seekable / currentTime 变化 /
``seeked`` 次数 / 能不能真的播起来（``play()`` 后 currentTime 是否前进）。

⚠️ **这是「视频放不了」的根因探针** —— 浏览器解不了码 ⇒ 进度条拖不动 ⇒
``seeked`` 永远不来 ⇒ 「拖动进度条 → 重开识别」那条路整条失效。

用法：.venv/bin/python scripts/probe_asr_video_decode.py [--dir DIR]
"""
from __future__ import annotations

import argparse
import glob
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
os.environ.setdefault(
    "NODE_EXTRA_CA_CERTS",
    "/home/rockchip/.config/wdnwebui/tls/ca.pem")

from playwright.sync_api import sync_playwright  # noqa: E402

BASE = "https://127.0.0.1:8000"

PROBE = """
async (path) => {
  const url = '/api/qwen3-asr/media?path=' + encodeURIComponent(path);
  const v = document.createElement('video');
  v.muted = true; v.playsInline = true; v.preload = 'auto';
  v.controls = true;
  let seeked = 0, errored = 0;
  v.addEventListener('seeked', () => { seeked++; });
  v.addEventListener('error', () => { errored++; });
  document.body.appendChild(v);
  v.src = url;
  const how = await new Promise((res) => {
    const t = setTimeout(() => res('timeout'), 15000);
    v.addEventListener('loadedmetadata', () => { clearTimeout(t); res('loadedmetadata'); });
    v.addEventListener('error', () => { clearTimeout(t); res('error'); });
  });
  let playErr = '';
  try { await v.play(); } catch (e) { playErr = (e && e.name) || String(e); }
  const t0 = v.currentTime;
  await new Promise(r => setTimeout(r, 1500));
  const playing = v.currentTime > t0 + 0.2;
  let seekTarget = 0, seekErr = '';
  try {
    seekTarget = Math.min(30, (v.duration || 60) / 2);
    v.currentTime = seekTarget;
  } catch (e) { seekErr = String(e); }
  await new Promise(r => setTimeout(r, 1500));
  const out = {
    how: how, errCode: v.error ? v.error.code : null,
    errMsg: v.error ? String(v.error.message || '').slice(0, 140) : null,
    readyState: v.readyState, duration: v.duration,
    seekableLen: v.seekable.length,
    t0: t0, tAfterPlay: v.currentTime, playing: playing,
    seekTarget: seekTarget, tAfterSeek: v.currentTime,
    seekedEvents: seeked, errorEvents: errored,
    playErr: playErr, seekErr: seekErr,
  };
  v.remove();
  return out;
}
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="/userdata/assets/uploads")
    ap.add_argument("--glob", default="*.mp4")
    args = ap.parse_args()

    files = sorted(glob.glob(os.path.join(args.dir, args.glob)))
    if not files:
        print("没有素材")
        return 1

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"])
        ctx = browser.new_context(ignore_https_errors=True)
        page = ctx.new_page()
        page.goto(f"{BASE}/#qwen3-asr", wait_until="domcontentloaded")
        page.wait_for_timeout(1500)
        for f in files:
            name = os.path.basename(f)
            try:
                r = page.evaluate(PROBE, f)
            except Exception as e:  # noqa: BLE001
                print(f"  {name}\n    evaluate failed: {e}")
                continue
            ok = (r["errCode"] is None and r["playing"] and r["seekedEvents"] > 0)
            print(f"  [{'OK  ' if ok else 'FAIL'}] {name}")
            print(f"        load={r['how']} err={r['errCode']} "
                  f"ready={r['readyState']} dur={r['duration']} "
                  f"seekable={r['seekableLen']}")
            print(f"        play: {r['t0']:.2f} → {r['tAfterPlay']:.2f} "
                  f"playing={r['playing']} playErr={r['playErr']!r}")
            print(f"        seek: → {r['seekTarget']} t={r['tAfterSeek']:.2f} "
                  f"seekedEvents={r['seekedEvents']} seekErr={r['seekErr']!r}")
            if r["errMsg"]:
                print(f"        errMsg={r['errMsg']!r}")
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
