#!/usr/bin/env python3
"""回归：**所有板载播放的音量 = 全音量的 1%**（2026-11-30 用户定案）。

纪律
====

「流式语音识别」卡里**唯一**会从板载喇叭出声的链路是**同传**
（ASR 出句 → 翻译 → TTS 队列 → ``aplay``）⇒

* **产品默认** = 1%（``volume = 0.01``）；
* **测试代码**也 = 1%（回归脚本 + 探针脚本）⇒ **两条纪律是同一条**。

⚠️ 这条纪律**覆盖** 2026-11-25 的「5%」定案（当时的理由是「5% 听得见、
1% 听不见」；现在用户要的是**板子旁边不吵**）。

覆盖
====

A. **源码级** —— 产品**四处**默认值一致，且都是 1%
   （引擎默认 / 前端状态 / 前端滑块兜底 / 滑块初值）。
B. **浏览器级** —— 滑块初值 = 1%；点「开始同传」⇒ **发出去的请求带
   ``volume=0.01``** ⇒ 服务端状态里的音量也是 0.01。
C. **测试代码级** —— 回归脚本与探针脚本里**没有**大于 1% 的板载播放音量
   （谁改回 0.5 谁红）。

跑之前要满足：**服务在跑**（前端是静态文件 ⇒ 不用重启；后端改了要重启）。

跑法::

    .venv/bin/python scripts/verify_interp_volume.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_SCRIPT_DIR = Path(__file__).resolve().parent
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

#: **纪律值** —— 全音量的 1%。
WANT_VOLUME = 0.01
#: 滑块是**百分比** ⇒ 初值 1。
WANT_PCT = "1"

_PASS = 0
_FAIL = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  ok   {name}")
    else:
        _FAIL += 1
        print(f"  FAIL {name} {extra}")


def section(title: str) -> None:
    print()
    print("=" * 68)
    print(title)
    print("=" * 68)


# --------------------------------------------------------------------------- #
# 插件仓的路径（可编辑安装 ⇒ 用 importlib 找，比写死路径稳）                  #
# --------------------------------------------------------------------------- #
def _plugin_root() -> Path:
    spec = importlib.util.find_spec("wdnapps_audio_chat")
    if spec is None or not spec.origin:
        raise RuntimeError("找不到 wdnapps_audio_chat（插件没装？）")
    # …/wdnapps_audio_chat/__init__.py ⇒ 上两级是 ``src``
    return Path(spec.origin).resolve().parent.parent


def _card_dir() -> Path:
    return _plugin_root() / "wdnapps_audio_chat" / "cards" / "qwen3_asr"


def api(method: str, path: str, payload=None, timeout: int = 60):
    url = BASE + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            body = r.read().decode("utf-8") or "{}"
            try:
                return r.status, json.loads(body)
            except Exception:  # noqa: BLE001
                return r.status, {"raw": body}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(body or "{}")
        except Exception:  # noqa: BLE001
            return e.code, {"raw": body}
    except Exception as e:  # noqa: BLE001
        return 0, {"error": str(e)}


# --------------------------------------------------------------------------- #
# A. 源码级：四处默认值一致                                                  #
# --------------------------------------------------------------------------- #
def part_a() -> None:
    section("A. 源码级：产品的四处默认值都是 1%")
    card = _card_dir()
    interp = (card / "interp.py").read_text(encoding="utf-8")
    app_js = (card / "static" / "app.js").read_text(encoding="utf-8")
    tpl = (card / "static" / "template.html").read_text(encoding="utf-8")

    m = re.search(r"self\._volume\s*=\s*([0-9]*\.?[0-9]+)", interp)
    check("引擎默认 `self._volume` = 0.01",
          bool(m) and abs(float(m.group(1)) - WANT_VOLUME) < 1e-9,
          f"得到 {m.group(1) if m else '（没找到）'}")

    m = re.search(r"^\s*volume:\s*([0-9]*\.?[0-9]+),", app_js, re.M)
    check("前端状态 `volume` = 0.01",
          bool(m) and abs(float(m.group(1)) - WANT_VOLUME) < 1e-9,
          f"得到 {m.group(1) if m else '（没找到）'}")

    m = re.search(r"Number\.isFinite\(v\)\s*\?\s*v\s*/\s*100\s*:\s*([0-9]*\.?[0-9]+)",
                  app_js)
    check("前端滑块兜底值 = 0.01",
          bool(m) and abs(float(m.group(1)) - WANT_VOLUME) < 1e-9,
          f"得到 {m.group(1) if m else '（没找到）'}")

    m = re.search(r'id="asr-interp-volume"[^>]*value="([0-9]+)"', tpl)
    check("滑块初值 = 1（= 1%）",
          bool(m) and m.group(1) == WANT_PCT,
          f"得到 {m.group(1) if m else '（没找到）'}")

    # ⚠️ **电平探针的阈值必须跟着音量走** —— 1% ⇒ 归一化峰值 ≈ 0.009
    # ⇒ 死用 0.02 的阈值 ⇒ **每次同传都报「太小听不见」**。
    check("电平探针的阈值跟着音量走（不是写死的 0.02）",
          "lowThr" in app_js and "0.45 * curVol" in app_js,
          "前端 app.js 里没有找到跟随音量的阈值")


# --------------------------------------------------------------------------- #
# C. 测试代码级：没有大于 1% 的板载播放音量                                   #
# --------------------------------------------------------------------------- #
#: 这些文件里的音量**会真的从板载喇叭出声** ⇒ 一律 ≤ 1%。
#:
#: ⚠️ **故意不收进来的**（它们**不出声**）：
#: * ``verify_tts_voices_real.py`` —— ``play_to="browser"``（播在浏览器里）；
#: * ``verify_stage3_smoke.py``      —— ``no_play=True``；
#: * ``verify_dub_untranslated.py``  —— 假的 synth（替换了桥接层）；
#: * ``verify_interp_pause_sync.py`` / ``verify_interp_seek.py`` —— 假 writer；
#: * ``dub.py``（配音导出）—— 合成的是**文件**（导出视频的音轨），不是板载播放。
BOARD_PLAYING_FILES = [
    "scripts/verify_interp_api.py",
    "scripts/verify_interp_browser.py",
    "scripts/verify_interp_video_sync.py",
    "scripts/verify_prefetch_cache.py",
]

#: 抽「音量字面量」用的正则。
_VOL_PATTERNS = [
    re.compile(r'["\']volume["\']\s*:\s*([0-9]*\.?[0-9]+)'),
    re.compile(r'\bvolume\s*=\s*([0-9]*\.?[0-9]+)'),
    re.compile(r'\bVOLUMES\s*=\s*\[([^\]]*)\]'),
    re.compile(r'--volume["\']\s*,\s*type=float\s*,\s*default=([0-9]*\.?[0-9]+)'),
]


def _vol_literals(text: str) -> list:
    """把一个文件里的「音量字面量」全抽出来。"""
    out = []
    for pat in _VOL_PATTERNS:
        for m in pat.finditer(text):
            raw = m.group(1)
            for num in re.findall(r"[0-9]*\.?[0-9]+", raw):
                out.append((float(num), raw.strip()))
    return out


def part_c() -> None:
    section("C. 测试代码级：没有大于 1% 的板载播放音量")
    files = list(BOARD_PLAYING_FILES)
    probe_dir = _ROOT / "tools" / "probes" / "interp"
    if probe_dir.is_dir():
        files += [str(p.relative_to(_ROOT)) for p in sorted(probe_dir.glob("*.py"))]

    bad = []
    for rel in files:
        p = _ROOT / rel
        if not p.is_file():
            continue
        for value, raw in _vol_literals(p.read_text(encoding="utf-8")):
            if value > WANT_VOLUME + 1e-12:
                bad.append("%s ⇒ %s" % (rel, raw))
    check("回归脚本与探针里没有大于 1% 的板载播放音量",
          not bad, "；".join(bad[:8]))

    # ⚠️ **顺手盯住探针目录本身**：探针是「量指标」的工具，
    # 但它们**真的出声** ⇒ 它们的音量也必须 ≤ 1%。
    check("探针目录里有脚本（说明这一节不是空跑）",
          len(list(probe_dir.glob("*.py"))) > 10 if probe_dir.is_dir() else False,
          f"探针目录 = {probe_dir}")


# --------------------------------------------------------------------------- #
# B. 浏览器级：滑块初值 + 真的发出去的请求                                   #
# --------------------------------------------------------------------------- #
def part_b() -> None:
    section("B. 浏览器级：滑块初值 = 1%，发出去的请求带 volume=0.01")
    errors: list[str] = []
    captured: list[dict] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        ctx = browser.new_context(ignore_https_errors=True,
                                  viewport={"width": 1440, "height": 1000})
        # ⚠️ 必须 mock 掉 PUT/DELETE active-app（不改生产配置）。
        install_active_app_guard(ctx)
        install_active_app_spoof(ctx)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))

        def _on_request(req):
            if "/api/qwen3-asr/interp/start" not in req.url:
                return
            raw = req.post_data or ""
            try:
                captured.append(json.loads(raw))
            except Exception:  # noqa: BLE001
                captured.append({"_raw": raw})

        page.on("request", _on_request)

        page.goto(f"{BASE}/#{CARD}", wait_until="networkidle")
        page.wait_for_timeout(2500)
        # 向导会挡住卡片页 ⇒ 先跳过。
        skip = page.locator("#wd-wizard-root-qwen3-asr .wd-wizard-skip-btn").first
        if skip.count() and skip.is_visible():
            skip.click()
            page.wait_for_timeout(1500)
        page.wait_for_selector(f"#page-{CARD}:not(.hidden)", timeout=20000)

        # ⚠️ 同传只对**麦克风**来源开放 ⇒ 切到「浏览器麦」。
        page.click('#asr-source-tabs .asr-source-tab[data-source="browser"]')
        page.wait_for_timeout(800)
        page.wait_for_selector("#asr-interp-block:not(.hidden)", timeout=15000)

        slider = page.eval_on_selector(
            "#asr-interp-volume", "el => String(el.value)")
        check("滑块初值 = 1（= 全音量的 1%）", slider == WANT_PCT,
              f"得到 {slider!r}")

        state_vol = page.evaluate("() => (window.Qwen3Asr ? "
                                   "window.Qwen3Asr._interp.volume : null)")
        check("前端状态里的默认音量 = 0.01",
              state_vol is not None and abs(float(state_vol) - WANT_VOLUME) < 1e-9,
              f"得到 {state_vol!r}")

        # 点「开始同传」⇒ 抓它发出去的请求体。
        page.click("#asr-interp-start")
        page.wait_for_timeout(2000)
        check("点「开始同传」真的发出了 /interp/start",
              len(captured) >= 1, f"抓到 {len(captured)} 个请求")
        if captured:
            vol = captured[-1].get("volume")
            check("发出去的请求带 volume=0.01",
                  vol is not None and abs(float(vol) - WANT_VOLUME) < 1e-9,
                  f"得到 {vol!r}")

        st, data = api("GET", "/api/qwen3-asr/interp/status")
        check("服务端状态里的音量 = 0.01",
              st == 200 and abs(float(data.get("volume", -1)) - WANT_VOLUME) < 1e-9,
              f"得到 {data.get('volume')!r}（HTTP {st}）")

        check("页面没有 JS 报错", not errors, "；".join(errors[:3]))
        browser.close()

    # 收尾：停同传（别把引擎留在跑着的状态）。
    api("POST", "/api/qwen3-asr/interp/stop", {})


def main() -> int:
    print("== 同传板载播放音量 = 1% ==")
    part_a()
    part_c()
    part_b()

    print()
    print("=" * 68)
    if _FAIL:
        print(f"FAILED  {_PASS} 通过 / {_FAIL} 失败")
        return 1
    print(f"ALL PASS  {_PASS} 条断言全过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
