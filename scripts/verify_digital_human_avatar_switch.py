#!/usr/bin/env python3
"""回归：换形象后点「开始说话」，舞台必须跟着换。

背景
----
用户报：「我在功能页左边选择了新的形象后，点击开始说话，又跳回原来的图片」。

根因是**三处叠加**（都在 ``app/apps/digital_human/static/app.js``）：

1. **舞台不清场** —— 舞台上那帧是*上一个作业*渲染出来的。播过之后
   placeholder（里面是当前形象的首帧预览）被永久藏起，``dh-frame.src``
   一直指着旧作业的最后一帧 ⇒ 换形象后舞台纹丝不动。
2. **旧播放循环不停** —— ``speak()`` 起新作业前没停旧的。``state.playing``
   一直是 true ⇒ 新作业的 ``showLiveFrame`` 里 ``if (!state.playing)``
   不成立 ⇒ **新作业的帧永远上不了舞台**；旧循环拿着旧 job 的
   ``frame_url`` 继续换帧 ⇒ 看着就是「又跳回原来的形象」。
3. **帧缓存跨作业复用** —— ``frameCache`` 只按**帧号**做 key，不带 job id。
   新作业的第 0 帧会命中旧作业留下的 ``Image`` 对象 ⇒ 舞台上还是旧画面。

本脚本守住这三条。全程 **mock 数字人的作业接口**：不跑 TTS、不占 NPU。

跑法::

    .venv/bin/python scripts/verify_digital_human_avatar_switch.py
"""
from __future__ import annotations

import base64
import json
import sys
import time

from playwright.sync_api import sync_playwright

from active_app_guard import (
    install as install_active_app_guard,
    install_active_app_spoof,
)

BASE = "https://127.0.0.1:8000"
APP_ID = "digital-human"

#: 1×1 的 PNG —— mock 的帧图，只要能触发 img.onload 就行。
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def silent_wav(seconds: float = 0.5, rate: int = 8000) -> bytes:
    """一段**合法**的静音 WAV（8 bit / 单声道 / PCM）。

    mock 的音频必须能被浏览器正常播放并自然结束 —— 播放循环是靠
    ``<audio>`` 的 ``ended`` 事件收尾的，音频坏掉的话作业会一直卡在
    「播放中」，「开始说话」按钮也就一直 disabled。
    """
    import struct
    n = int(seconds * rate)
    data = bytes([128]) * n                     # 8 bit PCM 的静音 = 128
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate, 1, 8)
    header += b"data" + struct.pack("<I", len(data))
    return header + data


WAV = silent_wav()

FAILED: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}")
    if not ok:
        if detail:
            print(f"       {detail}")
        FAILED.append(label)
    return ok


# --------------------------------------------------------------------------- #
# mock：作业接口
# --------------------------------------------------------------------------- #
def make_job(job_id: str, avatar_id: str, frame_count: int = 3) -> dict:
    return {
        "id": job_id,
        "state": "running",
        "step": "render",
        "error": "",
        "avatar_id": avatar_id,
        "avatar_name": avatar_id,
        "stride": 1,
        "frame_count": frame_count,
        "expected_frames": frame_count,
        "playable_frames": frame_count,
        "duration_s": 1.0,
        "fps": 30,
        "width": 1024,
        "height": 1408,
        "timings": {},
        "streaming": True,
        "synth_done": False,
        "audio_rate": 16000,
        "pcm_bytes": 32000,
        "audio_url": "/api/digital-human/jobs/{}/audio".format(job_id),
        "frame_url": "/api/digital-human/jobs/{}/frame/".format(job_id),
    }


def run(page):
    """在页面里跑一遍「进卡片 → 跳过向导 → 选形象 → 点开始说话」。"""
    page.goto(f"{BASE}/#apps", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(800)
    page.evaluate("() => localStorage.clear()")
    page.evaluate(f"() => {{ location.hash = '#{APP_ID}'; }}")
    page.wait_for_timeout(4000)
    # 跳过向导（向导只探查 /api/compute，不会启停模型）
    page.evaluate(
        """() => {
          const b = Array.from(document.querySelectorAll(
              '#wd-wizard-root-digital-human button')).find(x => /跳过/.test(x.textContent));
          if (b) b.click();
        }""")
    page.wait_for_timeout(1200)


def stage(page) -> dict:
    return page.evaluate(
        """() => {
          const f = document.getElementById('dh-frame');
          const p = document.getElementById('dh-placeholder');
          const active = Array.from(document.querySelectorAll(
              '#dh-avatar-picker .dh-avatar-item'))
            .filter(b => b.classList.contains('is-active'))
            .map(b => b.querySelector('.dh-avatar-label').textContent.trim());
          return {
            frameSrc: f ? (f.getAttribute('src') || '') : '',
            frameVisible: f ? f.classList.contains('is-visible') : false,
            placeholderHidden: p ? p.classList.contains('is-hidden') : false,
            previewSrc: (document.getElementById('dh-stage-preview')||{}).getAttribute
                        ? (document.getElementById('dh-stage-preview').getAttribute('src') || '') : '',
            activeName: active[0] || '',
          };
        }"""
    )


def pick_avatar(page, index: int) -> str:
    name = page.evaluate(
        """(i) => {
          const list = Array.from(document.querySelectorAll(
              '#dh-avatar-picker .dh-avatar-item')).filter(b => !b.disabled);
          const b = list[i] || list[0];
          const n = b.querySelector('.dh-avatar-label').textContent.trim();
          b.click();
          return n;
        }""", index)
    page.wait_for_timeout(1000)
    return name


def click_speak(page, text: str = "换形象回归测试。"):
    page.evaluate(
        """(t) => { const e = document.getElementById('dh-text'); e.value = t;
                  e.dispatchEvent(new Event('input')); }""", text)
    page.click("#dh-speak-btn")


def main() -> int:
    errs: list[str] = []
    speak_bodies: list[str] = []
    jobs = {"n": 0}
    job_seen: dict[str, float] = {}

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox", "--mute-audio"])
        ctx = browser.new_context(viewport={"width": 1600, "height": 1200},
                                  ignore_https_errors=True)
        install_active_app_guard(ctx)
        install_active_app_spoof(ctx)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errs.append("pageerror: " + str(e)))

        # ---- mock 作业接口 ---- #
        def on_speak(route):
            speak_bodies.append(route.request.post_data or "")
            jobs["n"] += 1
            jid = "job%d" % jobs["n"]
            job = make_job(jid, "MOCK")
            route.fulfill(status=200, headers={"Content-Type": "application/json"},
                          body='{"job": %s}' % _json(job))

        def on_job(route):
            jid = route.request.url.rstrip("/").split("/")[-1]
            job = make_job(jid, "MOCK")
            # 流式作业的收摊条件是「音频放完 **且** 作业跑完」
            # （见 ``onAudioEnded``）—— 所以 mock 的作业得真的会跑完，
            # 否则播放不停、「开始说话」按钮一直 disabled。
            first = job_seen.setdefault(jid, time.time())
            if time.time() - first > 2.0:
                job["state"] = "done"
            route.fulfill(status=200, headers={"Content-Type": "application/json"},
                          body='{"job": %s}' % _json(job))

        def on_frame(route):
            route.fulfill(status=200, headers={"Content-Type": "image/png"},
                          body=PNG_1PX)

        def on_audio(route):
            route.fulfill(status=200, headers={"Content-Type": "audio/wav"}, body=WAV)

        page.route("**/api/digital-human/speak-text", on_speak)
        page.route("**/api/digital-human/jobs/*/frame/*", on_frame)
        page.route("**/api/digital-human/jobs/*/audio", on_audio)
        page.route("**/api/digital-human/jobs/*", on_job)

        run(page)

        # ---- 1. 第一个作业播起来，舞台上应该是 job1 的帧 ---- #
        pick_avatar(page, 0)
        click_speak(page)
        page.wait_for_timeout(3000)
        s1 = stage(page)
        check("job1" in s1["frameSrc"],
              "1. 第一个作业的帧上了舞台",
              "frame.src=%r" % s1["frameSrc"])
        check(s1["frameVisible"] and s1["placeholderHidden"],
              "1b. 播放时舞台显示帧、隐藏占位预览",
              json.dumps(s1, ensure_ascii=False))

        # ---- 2. 换形象 ⇒ 舞台清场，露出新形象的首帧预览 ---- #
        name_b = pick_avatar(page, 2)
        s2 = stage(page)
        check(s2["frameSrc"] == "",
              "2. 换形象后旧作业的帧被撤掉",
              "frame.src=%r" % s2["frameSrc"])
        check(not s2["placeholderHidden"],
              "2b. 换形象后占位预览重新露出来",
              json.dumps(s2, ensure_ascii=False))
        check(name_b in s2["previewSrc"],
              "2c. 占位预览指向新形象",
              "preview=%r 形象=%r" % (s2["previewSrc"], name_b))

        # ---- 3. 再点开始说话：请求带新形象，且新作业的帧上舞台 ---- #
        click_speak(page, "第二个作业。")
        page.wait_for_timeout(3500)
        s3 = stage(page)
        check(len(speak_bodies) >= 2, "3. 发起了第二个作业",
              "捕获 %d 个请求" % len(speak_bodies))
        check(name_b in (speak_bodies[-1] if speak_bodies else ""),
              "3b. 第二个作业的请求带了新形象",
              "body=%r" % (speak_bodies[-1][:300] if speak_bodies else ""))
        check("job2" in s3["frameSrc"],
              "3c. 舞台上换成了**新作业**的帧（帧缓存没跨作业复用）",
              "frame.src=%r" % s3["frameSrc"])

    print()
    if errs:
        print("页面错误：")
        for e in errs[:8]:
            print("   ", e)
    if FAILED:
        print("\n失败 %d 条：%s" % (len(FAILED), "; ".join(FAILED)))
        return 1
    print("全部通过")
    return 0


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


if __name__ == "__main__":
    sys.exit(main())
