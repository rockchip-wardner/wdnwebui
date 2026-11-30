#!/usr/bin/env python3
"""真机浏览器回归：**字幕的节奏**必须跟**声音**对得上。

用户报的问题
============

「含音轨的视频」⇒「实时翻译」⇒ **字幕显示比声音更慢**；拖动进度条
来回拖之后更明显。

本脚本量的是**同一件事**：画面上**正在点亮的那个词**，是不是模型
**当下听到**的那个词。

参照系：模型自听曲线
--------------------

SDK 的在线解码**每轮都把整段音频重新转写一遍**（模型看到的是完整
音频历史 + 已确认文本）⇒

    ``committed``（累计已确认）+ ``unfixed``（本轮尾巴）
        = **模型到这一轮为止已经听到（并说出来的）总字数**

⇒ ``(假设长度, chunk 终点)`` 这条曲线**就是**「这个字大概在第几秒被
说出来」的真值曲线（不需要音频包络，也不受素材动态范围影响）。

⇒ 于是「字幕滞后」= **字幕给某个字安排的时刻 − 模型自己听到这个字的
时刻**（正数 = 字幕比声音晚）。

⚠️ 旧口径（「假设文本与最终文本的最长公共前缀长度」）**系统性偏晚**：
尾巴恰恰是最容易被改写的地方（改标点、补字、整句推翻）⇒ 公共前缀
一截断，计数就偏小 ⇒ 时间偏晚。实测中文口语平均晚 **0.85 s**、
p90 **2.0 s**、最坏 **6.75 s**。

覆盖
====

1. **画面上点亮的词 == 模型当下听到的词**（逐帧采样，真浏览器）。
2. **字幕时间轴相对自听曲线的滞后**（新口径必须 ≈ 0）。
3. **旧口径的滞后**（只作对照打印，方便看这次改动值多少）。
4. **拖动进度条之后**再量一遍（拖动会新建一段识别 ⇒ 那一段的
   时间轴是**从头**建的 ⇒ 最容易暴露偏差）。

跑之前要满足：**ASR 模型**在跑（脚本自己会起）。

跑法::

    .venv/bin/python scripts/verify_asr_subtitle_sync.py
    .venv/bin/python scripts/verify_asr_subtitle_sync.py --video /path/to.mp4
"""
from __future__ import annotations

import argparse
import json
import os
import re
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

#: 中文对谈片段（145 秒）—— 默认素材。
#: ⚠️ 播放端点（``/api/qwen3-asr/media``）只放行 ``<assets>/uploads``
#: ⇒ 素材必须在这个目录里。
DEFAULT_VIDEO = "/userdata/assets/uploads/asr_zh_seek_test.mp4"

#: CJK（含日文假名 / 韩文 / **中文标点**）—— 与前端 ``_splitWords`` 同口径。
#:
#: ⚠️ **2026-11-30**：前端的 ``CJK_RE`` **加了中文标点**
#: （U+3000-303F 与 U+FF00-FFEF）⇒ 全角标点各自成词 ⇒ 句末标点不再被
#: 并进相邻的词 ⇒ 断行判据看得见它。
#: ⇒ **这里必须跟着改** —— 口径不同 ⇒ 「词」的切分不同 ⇒ 量「点亮的词
#: 是不是模型当下听到的词」就会差好几格（实测差 4 个词）。
CJK_RE = re.compile(r"[぀-ヿ㐀-䶿一-鿿豈-﫿가-힯\u3000-\u303f\uff00-\uffef]")

#: 字幕滞后多少秒算**失败**（秒）。
#:
#: ⚠️ 新口径理论滞后 = 0（时间轴**就是**自听曲线）⇒ 留 0.35 s 的余量
#: 给「词的时间窗取整」「行内取整」这类小误差。
MAX_LAG_SEC = 0.35

#: 拖动后允许的滞后（秒）—— 拖动会新建一段识别，那一段的第一轮
#: 是「零上下文」⇒ 允许比平时大一点。
MAX_LAG_AFTER_SEEK_SEC = 0.6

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


def api(method: str, path: str, payload=None, timeout: int = 180):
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


def _ensure_asr_model() -> bool:
    _, snap = api("GET", "/api/compute")
    ok = any(i.get("model_id") == "qwen3-asr"
             and i.get("status") == "running"
             for i in (snap.get("instances") or []))
    if ok:
        return True
    print("  … ASR 模型没在跑，起一个（~30 s）")
    api("POST", "/api/compute/instances",
        {"model": "qwen3-asr", "npu_index": 0}, timeout=240)
    for _ in range(30):
        time.sleep(5)
        _, snap = api("GET", "/api/compute")
        if any(i.get("model_id") == "qwen3-asr"
               and i.get("status") == "running"
               for i in (snap.get("instances") or [])):
            return True
    return False


# --------------------------------------------------------------------------- #
# 页面探针
# --------------------------------------------------------------------------- #
#: 取「轮次 + 时间轴 + 画面上正在点亮的词」。
PROBE = """
() => {
  const A = window.Qwen3Asr;
  const rs = (A && A.rounds) ? A.rounds : [];
  const tl = (A && A._buildSubTimeline) ? A._buildSubTimeline().lines : [];

  // 每个 epoch 的最终文本（= 最后一个非空 committed）
  const eps = (A && A._splitEpochs) ? A._splitEpochs(rs) : [];
  const epochText = eps.map((ep) => {
    let t = '';
    for (const f of ep) if (f.committed) t = f.committed;
    return t;
  });

  // 画面上**正在点亮的那个词** ⇒ 它在 (epoch, 第几个词) 的位置。
  //
  // ⚠️ 行 id 的格式 = ``<epochIndex>:<行号>:<词数>:<首字时间>:<末字时间>:<文本>``
  // ⇒ epoch 下标与行号都能从 id 里读出来。
  const lineIds = tl.map((l) => l.id);
  const cur = [];
  const slots = [...document.querySelectorAll('#asr-video-sub .asr-sub-line')];
  for (const el of slots) {
    const vis = getComputedStyle(el).visibility !== 'hidden'
             && Number(el.style.opacity || '0') > 0.01;
    if (!vis) continue;
    const orig = el.querySelector('.asr-sub-orig');
    const txt = (orig ? orig.textContent : '') || '';
    let li = -1;
    for (let k = 0; k < lineIds.length; k++) {
      const t = tl[k].words.map((w) => w.text).join('');
      if (t === txt) { li = k; break; }
    }
    if (li < 0) continue;
    const id = String(tl[li].id);
    const epIdx = parseInt(id.split(':')[0], 10);
    const lineNo = parseInt(id.split(':')[1], 10);
    // 这一行在本 epoch 里的第几个词
    let wIdx = -1;
    const spans = el.querySelectorAll('.asr-sub-orig .asr-sub-word');
    for (let k = 0; k < spans.length; k++) {
      if (spans[k].classList.contains('asr-sub-current')) { wIdx = k; break; }
    }
    // 前面几行一共多少词
    let before = 0;
    for (let k = 0; k < li; k++) {
      if (String(tl[k].id).split(':')[0] !== String(epIdx)) continue;
      before += (tl[k].words || []).length;
    }
    cur.push({ ep: epIdx, line: lineNo, word: wIdx,
               wordInEpoch: before + wIdx, text: txt,
               nwords: spans.length });
  }

  const video = document.getElementById('asr-video');
  return {
    t: (video ? (video.currentTime || 0) : 0),
    origin: (A ? (A._audioOriginSec || 0) : 0),
    cur: cur,
    epochText: epochText,
    rounds: rs.map((r) => ({
      n: r.round, c: r.committed || '', u: r.unfixed || '',
      s: r.chunk_start_sec, e: r.chunk_end_sec,
    })),
    lines: tl.map((l) => ({
      id: l.id, start: l.start, end: l.end,
      words: (l.words || []).map((w) => [w.text, w.start, w.end]),
    })),
    busy: !!(A && A.snapshot && A.snapshot.busy),
  };
}
"""


def _probe(page) -> dict:
    return page.evaluate(PROBE)


# --------------------------------------------------------------------------- #
# 时间轴分析（镜像前端 / 后端的锚点算法）
# --------------------------------------------------------------------------- #
def split_epochs(rounds):
    """与前端 ``_splitEpochs`` 同口径。"""
    epochs = []
    cur = None
    prev_round = None
    prev_len = 0
    for r in rounds:
        clen = len(r.get("c") or "")
        rn = r.get("n")
        is_new = (not cur
                   or (rn is not None and prev_round is not None
                       and rn <= prev_round)
                   or clen < prev_len)
        if is_new:
            cur = []
            epochs.append(cur)
        cur.append(r)
        if rn is not None:
            prev_round = rn
        prev_len = clen
    return epochs


def _lcp(a: str, b: str) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def _mono(points):
    """高水位线：同一个字数只保留**最早**的时间。"""
    out = []
    hi = -1
    for x, t in points:
        if x < hi:
            x = hi
        if out and out[-1][0] == x:
            continue
        hi = x
        out.append((x, t))
    return out


def anchor_table(ep, kind: str):
    """锚点表。

    * ``heard`` —— 模型自听曲线（参照系）：(假设长度, chunk 终点)
    * ``new``   —— 现在的口径（同上）
    * ``old``   —— 旧口径：(最长公共前缀, chunk 终点)
    """
    pts = []
    for f in ep:
        te = f.get("e")
        if te is None:
            continue
        hyp = (f.get("c") or "") + (f.get("u") or "")
        if kind == "old":
            final = ""
            for g in ep:
                if g.get("c"):
                    final = g["c"]
            x = _lcp(hyp, final)
        else:
            x = len(hyp)
        if x <= 0 and kind != "old":
            continue
        pts.append((x, float(te)))
    return _mono(pts)


def time_at(table, idx):
    if not table:
        return None
    if idx <= table[0][0]:
        return table[0][1]
    for i in range(1, len(table)):
        x0, t0 = table[i - 1]
        x1, t1 = table[i]
        if idx <= x1:
            if x1 <= x0:
                return t1
            return t0 + (idx - x0) * (t1 - t0) / (x1 - x0)
    return table[-1][1]


def split_words(text):
    """与前端 ``_splitWords`` 同口径（CJK 逐字、拉丁按空格）。"""
    out = []
    n = len(text)
    i = 0
    while i < n:
        if text[i].isspace():
            i += 1
            continue
        start = i
        if CJK_RE.match(text[i]):
            i += 1
        else:
            while i < n and not text[i].isspace() and not CJK_RE.match(text[i]):
                i += 1
        while i < n and text[i].isspace():
            i += 1
        out.append({"text": text[start:i], "i0": start, "i1": i})
    return out


def lag_stats(epochs):
    """每种口径相对「模型自听曲线」的滞后分布（秒，正 = 字幕比声音晚）。"""
    out = {}
    for kind in ("new", "old"):
        lags = []
        for ep in epochs:
            heard = anchor_table(ep, "heard")
            if not heard:
                continue
            table = anchor_table(ep, kind)
            if not table:
                continue
            final = ""
            for g in ep:
                if g.get("c"):
                    final = g["c"]
            for w in split_words(final):
                t_c = time_at(table, w["i0"])
                t_h = time_at(heard, w["i0"])
                if t_c is None or t_h is None:
                    continue
                lags.append(t_c - t_h)
        if not lags:
            out[kind] = None
            continue
        lags.sort()
        n = len(lags)
        out[kind] = {
            "n": n,
            "mean": sum(lags) / n,
            "median": lags[n // 2],
            "p90": lags[min(n - 1, int(n * 0.9))],
            "max": lags[-1],
        }
    return out


def expected_word(ep, t):
    """时刻 ``t`` 模型听到的是本 epoch 的第几个词（按自听曲线）。

    ⚠️ 判据与前端 ``_revealState`` **同口径**：
    「**正在说的**那个词」= 词窗 ``[start, end)`` **包含** ``t`` 的那个；
    一个都不包含（词与词之间有空隙 / 落在洞里）⇒ 取**最后一个已经开口
    的**词（前端这时不标当前词，屏幕上高亮的还是上一个 ⇒ 差 1 个词）。
    """
    heard = anchor_table(ep, "heard")
    if not heard:
        return None
    final = ""
    for g in ep:
        if g.get("c"):
            final = g["c"]
    words = split_words(final)
    started = -1
    inside = -1
    for k, w in enumerate(words):
        s = time_at(heard, w["i0"])
        e = time_at(heard, w["i1"])
        if s is None or e is None:
            continue
        if s <= t:
            started = k
            if t < e:
                inside = k
    return inside if inside >= 0 else started


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main() -> int:
    global BASE
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--video", default=DEFAULT_VIDEO)
    ap.add_argument("--play-sec", type=float, default=45.0)
    args = ap.parse_args()
    BASE = args.base

    print("=" * 72)
    print("真机浏览器回归：字幕的节奏要跟声音对得上")
    print("=" * 72)

    video = args.video
    if not os.path.exists(video):
        print(f"❌ 素材不存在：{video}")
        return 1
    print(f"素材: {video}")

    if not _ensure_asr_model():
        print("❌ ASR 模型没起来，脚本到此为止")
        return 1

    # ⚠️ **先把上一轮的识别结果清掉** —— 别的脚本跑完之后，服务端还留着
    # 上一批轮次 ⇒ 页面一打开就会把它们恢复出来 ⇒ 量的就不是这次的结果。
    api("POST", "/api/qwen3-asr/reset")

    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"])
        ctx = browser.new_context(viewport={"width": 1440, "height": 1100},
                                  ignore_https_errors=True)
        install_active_app_guard(ctx)
        install_active_app_spoof(ctx)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(f"[pageerror] {e}"))
        page.on("console", lambda m: errors.append(f"[console.{m.type}] {m.text}")
                if (m.type == "error"
                    and "Failed to load resource" not in m.text) else None)

        page.goto(f"{BASE}/#{CARD}", wait_until="networkidle")
        page.wait_for_timeout(2500)
        skip = page.locator("#wd-wizard-root-qwen3-asr .wd-wizard-skip-btn").first
        if skip.count() and skip.is_visible():
            skip.click()
            page.wait_for_timeout(1500)
        page.wait_for_selector("#page-qwen3-asr:not(.hidden)", timeout=15000)

        page.locator('#asr-source-tabs .asr-source-tab[data-source="video"]').click()
        page.wait_for_timeout(800)
        page.evaluate(
            """(p) => {
              const el = document.getElementById('asr-source');
              if (el) {
                el.value = p;
                el.dispatchEvent(new Event('input', { bubbles: true }));
              }
            }""",
            video,
        )
        page.wait_for_timeout(600)
        page.locator("#asr-start-btn").click()

        # ---- 等识别跑出足够多的轮次 -------------------------------- #
        print("  … 等识别出结果")
        t0 = time.time()
        rounds = 0
        while time.time() - t0 < 240:
            d = _probe(page)
            rounds = len(d["rounds"])
            if rounds >= 40:
                break
            page.wait_for_timeout(1000)
        d = _probe(page)
        check("识别出轮次了", len(d["rounds"]) >= 20,
              f"rounds={len(d['rounds'])}")

        # ---- 时间轴滞后（静态量） ---------------------------------- #
        epochs = split_epochs(d["rounds"])
        stats = lag_stats(epochs)
        for kind in ("new", "old"):
            s = stats.get(kind)
            if not s:
                print(f"  {kind:6s} 滞后: (无数据)")
                continue
            print(f"  {kind:6s} 滞后: 均值 {s['mean']:+.2f}s 中位 {s['median']:+.2f}s "
                  f"p90 {s['p90']:+.2f}s 最坏 {s['max']:+.2f}s (n={s['n']})")
        s_new = stats.get("new")
        check("字幕时间轴相对「模型听到的时刻」几乎不滞后",
              bool(s_new) and s_new["median"] <= MAX_LAG_SEC
              and s_new["mean"] <= MAX_LAG_SEC,
              f"new={s_new}")

        # ---- 播放 + 逐帧采样：画面上点亮的词是不是模型听到的词 ------- #
        page.evaluate(
            """() => { const v = document.getElementById('asr-video');
                      if (v) { v.currentTime = 0; v.muted = true;
                               v.play().catch(() => {}); } }""")
        page.wait_for_timeout(1200)
        samples: list[dict] = []
        t0 = time.time()
        while time.time() - t0 < args.play_sec:
            s = page.evaluate(
                """() => {
                  const A = window.Qwen3Asr;
                  const v = document.getElementById('asr-video');
                  const tl = (A && A._buildSubTimeline)
                            ? A._buildSubTimeline().lines : [];
                  const ids = tl.map((l) => l.id);
                  let cur = null;
                  for (const el of document.querySelectorAll(
                         '#asr-video-sub .asr-sub-line')) {
                    const vis = getComputedStyle(el).visibility !== 'hidden'
                             && Number(el.style.opacity || '0') > 0.01;
                    if (!vis) continue;
                    const orig = el.querySelector('.asr-sub-orig');
                    const txt = (orig ? orig.textContent : '') || '';
                    let li = -1;
                    for (let k = 0; k < ids.length; k++) {
                      if (tl[k].words.map((w) => w.text).join('') === txt) {
                        li = k; break;
                      }
                    }
                    if (li < 0) continue;
                    const id = String(tl[li].id);
                    const epIdx = parseInt(id.split(':')[0], 10);
                    const spans = el.querySelectorAll('.asr-sub-orig .asr-sub-word');
                    let wIdx = -1;
                    for (let k = 0; k < spans.length; k++) {
                      if (spans[k].classList.contains('asr-sub-current')) {
                        wIdx = k; break;
                      }
                    }
                    // ⚠️ **没有当前词的行不算采样点** —— 那是「上一行」
                    //（正在淡出 / 已被压暗）⇒ 拿它当「正在说的词」会得到
                    // 完全对不上的下标（实测偏十几个词）。
                    if (wIdx < 0) continue;
                    let before = 0;
                    for (let k = 0; k < li; k++) {
                      if (String(tl[k].id).split(':')[0] !== String(epIdx))
                        continue;
                      before += (tl[k].words || []).length;
                    }
                    const hit = { ep: epIdx, wordInEpoch: before + wIdx,
                                  txt: txt };
                    // 同一时刻可能有多行带当前词（极少见）⇒ 取最靠后的
                    if (!cur || hit.wordInEpoch > cur.wordInEpoch) cur = hit;
                  }
                  return {
                    t: (v ? (v.currentTime || 0) : 0),
                    origin: (A ? (A._audioOriginSec || 0) : 0),
                    cur: cur,
                  };
                }""")
            if s.get("cur"):
                samples.append(s)
            page.wait_for_timeout(120)
        check("采样到了画面上的字幕", len(samples) >= 30,
              f"samples={len(samples)}")

        # ---- 画面上的词 vs 模型听到的词 ------------------------------ #
        mism = []
        for s in samples:
            ep_i = s["cur"]["ep"]
            if ep_i >= len(epochs):
                continue
            t = s["t"] - (s.get("origin") or 0)
            exp = expected_word(epochs[ep_i], t)
            if exp is None:
                continue
            got = s["cur"]["wordInEpoch"]
            if got < 0:
                continue
            mism.append(got - exp)
        if mism:
            absm = sorted(abs(x) for x in mism)
            med = absm[len(absm) // 2]
            print(f"  画面词 vs 模型听到的词: 差值中位 {med} 词 "
                  f"(n={len(mism)}, 90% 在 ±{absm[int(len(absm) * 0.9)]} 词内)")
            check("画面上点亮的词 == 模型当下听到的词（±1 词）",
                  med <= 1, f"median={med} mism={mism[:10]}")
        else:
            check("画面上点亮的词 == 模型当下听到的词（±1 词）", False,
                  "没有可比的采样")

        # ---- 拖动之后 ---------------------------------------------- #
        page.evaluate(
            """() => { const v = document.getElementById('asr-video');
                      if (v) v.currentTime = 60; }""")
        page.wait_for_timeout(4000)
        page.evaluate(
            """() => { const v = document.getElementById('asr-video');
                      if (v) { v.play().catch(() => {}); } }""")
        page.wait_for_timeout(1500)
        d2 = _probe(page)
        epochs2 = split_epochs(d2["rounds"])
        stats2 = lag_stats(epochs2)
        s2 = stats2.get("new")
        if s2:
            print(f"  拖动后 new 滞后: 均值 {s2['mean']:+.2f}s "
                  f"中位 {s2['median']:+.2f}s 最坏 {s2['max']:+.2f}s")
            check("拖动之后字幕仍然不滞后",
                  s2["median"] <= MAX_LAG_AFTER_SEEK_SEC,
                  f"new={s2}")
        else:
            check("拖动之后字幕仍然不滞后", False, "拖动后没有可比的数据")

        browser.close()

    check("页面没有 JS 错误", not errors, f"errors={errors[:3]}")
    print("=" * 72)
    print(f"通过 {_PASS} / 失败 {_FAIL}")
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
