#!/usr/bin/env python3
# coding=utf-8
"""回归：**后端切的字幕行**必须与**前端画面字幕的行**一字不差。

问题
====

配音导出烧的字幕**要和卡片画面上的字幕分行一致**（用户报：导出里三行
中文被合成一句 ⇒ 导出与画面字幕对不上；而且合成后的大单元（41 字）
翻译模型容易「把原文微调一下吐回来」⇒ 那句**没译文**）。

⇒ 后端也得会切「行」⇒ 而前后端是**两份实现**（``static/app.js`` 的
``_splitWords`` + ``_epochLines`` vs ``service.py`` 的 ``_split_sub_words``
+ ``_split_sub_lines``）⇒ **两份实现迟早漂移**。

本脚本量的是**同一件事**
========================

给**同一段文本**和**同一张时间表** ⇒ 前端切出来的行与后端切出来的行
**逐行相等**（文本、词的切分、行的起止时间）。

⚠️ **时间差一处是故意的**：前端 ``_spaceOutLines`` 会把挨太近的行**往后
挪**（显示上不闪）⇒ 那��是**显示**的事；配音落位要跟**原声**走 ⇒ 后端
**不挪**。⇒ 本脚本把前端的挪动规则在 Python 里**复刻一遍**，两边都挪
之后再比 ⇒ 这样比的才是**同一件事**。

覆盖
====

1. **源码级护栏**：导出确实走「后端切行」模式；慢档兜底只给导出那一批。
2. **常量镜像**：两边的阈值 / 正则**逐字符**一致。
3. **逐行对齐**：十来个代表性文本（中文对谈、英文、中英混排、无标点、
   带引号、数字、��文、韩文、短句）⇒ 前后端**逐行相等**。

跑法
====

.. code-block:: text

    # 需要 Web 服务在跑（脚本要开真浏览器读**线上那份** app.js）
    .venv/bin/python -u scripts/verify_sub_line_split.py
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

from wdnapps_audio_chat.cards.qwen3_asr.service import (  # noqa: E402
    _AsrManager,
    _split_sub_sentences,
    _split_sub_words,
)

BASE = "https://127.0.0.1:8000"
CARD = "qwen3-asr"

#: 卡片的 ``static/app.js``（**线上跑的就是这一份**）。
APP_JS = (_ROOT / ".venv/src/wdnapps-audio-chat/src/wdnapps_audio_chat"
          / "cards/qwen3_asr/static/app.js")

#: 后端那几个文件（护栏用）。
PLUGIN = _ROOT / ".venv/src/wdnapps-audio-chat/src/wdnapps_audio_chat"
HOST = _ROOT / "app/core/translate"

_OK = 0
_FAIL: list = []


def check(name: str, cond: bool, extra: str = "") -> None:
    global _OK
    if cond:
        _OK += 1
        print("  \033[32mPASS\033[0m  {}".format(name))
    else:
        _FAIL.append(name)
        print("  \033[31mFAIL\033[0m  {}  {}".format(name, extra))


def section(title: str) -> None:
    print("\n" + "=" * 68)
    print(title)
    print("=" * 68)


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #
#: 代表性文本 —— 覆盖「用户报的那句」「英文」「中英混排」「无标点长句」
#: 「带引号」「数字」「日文」「韩文」「短句」「没有 chunk 时间戳」。
CASES = [
    {
        "name": "用户报的那句（切在「什|么」中间）",
        "text": "所以让我每次要问你们一个问题：你这一年来有什么新的见地？OK。",
        "dur": 9.0,
    },
    {
        "name": "全角标点成词（句末不再被吞）",
        "text": "财富黑卡。OK，所以人蚂蚁财富黑卡给咱们嘉宾有个呃要求。"
                "我觉得这要求挺好的，因为人家是富有见地，所见不同嘛。",
        "dur": 12.0,
    },
    {
        "name": "收尾引号跟着走（「。”」不拆两行）",
        "text": "他说：“这个方案（其实挺好的）我觉得可以试试看。”然后就走了。",
        "dur": 7.0,
    },
    {
        "name": "超长句：宁可超宽也不把句号甩下去",
        "text": "这是一句非常非常长的话，长到四十二列都装不下，"
                "所以它只能超出宽度，但是句末的标点必须留在这一行里面，"
                "不能单独甩到下一行去变成一行只有一个句号。",
        "dur": 16.0,
    },
    {
        "name": "用户报的那句（圆桌派版本）",
        "text": "比如说，为了像德国人喜欢说的时代精神呢，总有一个时代精神嘛，"
                "快短浓缩，那是一定的。",
        "dur": 9.0,
    },
    {
        "name": "同一句的另一个版本（爱说）",
        "text": "比如说，为了像德国人爱说的时代精神呢啊，总有一个时代精神嘛，"
                "快短浓缩，那是一定的。",
        "dur": 9.5,
    },
    {
        "name": "英文长句",
        "text": "For example, in order to embody the spirit of the times, "
                "as Germans like to say, there will always be a sense of "
                "the spirit of an era.",
        "dur": 12.0,
    },
    {
        "name": "中英混排",
        "text": "我们用 Qwen3-ASR 这个模型来做流式识别，速度很快，"
                "而且字幕是逐行烧的。",
        "dur": 8.0,
    },
    {
        "name": "没有标点的长句（靠 42 列硬切）",
        "text": "这是一段完全没有标点的很长的中文用来测试四十二列的硬切规则"
                "到底会落在哪里以及会不会把词劈开",
        "dur": 11.0,
    },
    {
        "name": "带引号和括号",
        "text": "他说：“这个方案（其实挺好的）我觉得可以试试看。”然后就走了。",
        "dur": 7.0,
    },
    {
        "name": "数字和符号",
        "text": "2026 年 11 月 30 日，第 3 次尝试，成功率 99.9%。",
        "dur": 6.0,
    },
    {
        "name": "日文",
        "text": "これは日本語のテストです。うまくできるか試しています。",
        "dur": 6.0,
    },
    {
        "name": "韩文",
        "text": "이것은 한국어 테스트입니다. 잘 되는지 확인합니다.",
        "dur": 6.0,
    },
    {
        "name": "短句",
        "text": "好的。",
        "dur": 2.0,
    },
    {
        "name": "逗号但不足 10 列（不该断行）",
        "text": "嗯，好吧，我看看。",
        "dur": 3.0,
    },
    {
        "name": "慢速长段（触发 7 秒断行）",
        "text": "这一段话说得很慢很慢，中间没有任何停顿，"
                "所以一行会跨过七秒钟，这时候必须断行不然字幕就会一直挂着。",
        "dur": 24.0,
    },
    {
        "name": "没有 chunk 时间戳（退化成整段一行）",
        "text": "没有时间戳的时候前后端都只能整段当一行，"
                "所以这一行必然很长。",
        "dur": 0.0,          # ⇐ 0 = 不给时间锚点
    },
]


def _anchors(text: str, dur: float) -> list:
    """给文本造一组「字数 → 时间」锚点（模拟 SDK 的 chunk 边界）。"""
    if dur <= 0:
        return []
    n = len(text)
    out = []
    for frac, tf in ((0.2, 0.15), (0.45, 0.4), (0.7, 0.7), (1.0, 1.0)):
        cnt = max(1, int(round(n * frac)))
        out.append((min(cnt, n), round(dur * tf, 3)))
    # 字数必须**严格递增**（时间表靠它插值）⇒ 去重。
    dedup = []
    for cnt, t in out:
        if dedup and cnt <= dedup[-1][0]:
            continue
        dedup.append((cnt, t))
    if not dedup or dedup[-1][0] != n:
        dedup.append((n, round(dur, 3)))
    return dedup


def _frames(text: str, dur: float) -> list:
    """给前端造 epoch 的一轮轮帧（``committed`` = 累计文本）。

    ⚠️ **没有 chunk 时间戳**的用例（``dur <= 0``）⇒ 给**一轮**没有
    时间戳的帧 ⇒ 前端走「退化」分支（整段当一行）。
    """
    anchors = _anchors(text, dur)
    if not anchors:
        return [{"c": text, "t": None}]
    return [{"c": text[:n], "t": t} for (n, t) in anchors]


# --------------------------------------------------------------------------- #
# 前端（真浏览器，读**线上那份** app.js）
# --------------------------------------------------------------------------- #
#: 在页面里造一个 epoch，然后调**前端自己的** ``_epochLines``。
#:
#: ⚠️ ``_epochLines(ep, epochIndex)`` 里：
#: * ``finalText`` = 最后一个非空 ``committed``；
#: * ``_epochTable(ep)`` = ``(committed + unfixed).length`` → chunk 终点；
#: * 末尾调 ``_spaceOutLines``（显示用的挪动）⇒ **显示**用的时间会往后挪。
#:
#: ⇒ 这里**另外**用前端自己的 ``_epochTable`` + ``_timeAt`` 算出每行的
#: **原始**时间（没挪动的）⇒ 两边就能**直接**比时间（后端**故意不挪**）。
PROBE = """
(payload) => {
  const A = window.Qwen3Asr;
  if (!A || typeof A._epochLines !== 'function') {
    return { error: 'window.Qwen3Asr._epochLines 不在（页面没加载？）' };
  }
  const out = [];
  for (const spec of payload) {
    const ep = spec.frames.map((f) => ({
      committed: f.c, unfixed: '', chunk_end_sec: f.t,
    }));
    const lines = A._epochLines(ep, 0);
    const table = A._epochTable(ep);
    // ⚠️ 每一行在整段文本里的**字符偏移** = 前面所有行的词长之和
    //    （词带上尾随空白 ⇒ 加起来正好是下一行的起点）。
    let off = 0;
    const rows = [];
    for (const l of lines) {
      const words = (l.words || []).map((w) => w.text);
      let wlen = 0;
      for (const w of words) wlen += w.length;
      const rawStart = A._timeAt(table, off);
      const rawEnd = A._timeAt(table, off + wlen);
      off += wlen;
      rows.push({
        text: words.join(''), words: words,
        start: l.start, end: l.end,
        rawStart: rawStart, rawEnd: rawEnd,
      });
    }
    out.push(rows);
  }
  return { out: out };
}
"""


def _frontend_lines(page, cases) -> list:
    payload = []
    for c in cases:
        payload.append({"frames": _frames(c["text"], c["dur"])})
    res = page.evaluate(PROBE, payload)
    if not isinstance(res, dict) or res.get("error"):
        raise RuntimeError(str((res or {}).get("error") or "前端探针没返回"))
    return res["out"]


# --------------------------------------------------------------------------- #
# 后端（Python）
# --------------------------------------------------------------------------- #
def _backend_lines(text: str, anchors: list) -> list:
    """后端切的**行** —— 先切句、句内折行（与前端 ``_epochLines`` 同口径）。"""
    mgr = _AsrManager()
    mgr._tr_epoch_rounds = [{"hyp": text[:n], "end": t} for (n, t) in anchors]
    mgr._tr_time_cache = []
    mgr._tr_time_key = None
    sents = _split_sub_sentences(text, mgr._tr_time_at)
    out = []
    for sent in sents:
        for ln in sent["lines"]:
            out.append({
                "text": ln["text"],
                "words": [w["text"] for w in _split_sub_words(ln["text"])],
                "start": ln["start"],
                "end": ln["end"],
            })
    return out


def _space_out_lines(lines: list, min_line_sec: float) -> list:
    """复刻前端 ``_spaceOutLines``（把挨太近的行往后挪）。

    ⚠️ **只用来让两边可比** —— 后端**故意不挪**（配音落位要跟原声走）。
    """
    out = []
    prev_start = None
    prev_end = None
    for ln in lines:
        start = ln["start"]
        end = ln["end"]
        if start is None or end is None:
            out.append({"text": ln["text"], "start": start, "end": end})
            prev_start, prev_end = None, None
            continue
        want = start
        if prev_start is not None:
            want = max(want, prev_end, prev_start + min_line_sec)
        if want > start + 1e-9:
            d = want - start
            start = want
            end = end + d
        out.append({"text": ln["text"], "start": start, "end": end})
        prev_start, prev_end = start, end
    return out


# --------------------------------------------------------------------------- #
# 静态护栏
# --------------------------------------------------------------------------- #
def part_a() -> None:
    section("A. 源码级护栏：导出走「后端切行」；慢档兜底只给导出那一批")

    dub = (PLUGIN / "cards/qwen3_asr/dub.py").read_text(encoding="utf-8")
    svc = (PLUGIN / "cards/qwen3_asr/service.py").read_text(encoding="utf-8")
    tr = (PLUGIN / "cards/qwen3_asr/translation.py").read_text(encoding="utf-8")
    prov = (HOST / "npu_provider.py").read_text(encoding="utf-8")
    mgr = (HOST / "npu_manager.py").read_text(encoding="utf-8")

    check("导出用的是「后端切句」模式（翻译 / 配音的单位 = 句）",
          'tr_mode="backend_sentence"' in dub and 'tr_mode="sentence"' not in dub,
          "dub.py 里没有 tr_mode=\"backend_sentence\"")
    check("流式句级模式没被留在导出链路上",
          "tr_mode=\"sentence\"" not in dub)
    check("服务把「后端切句」标进了翻译上下文",
          '"backend_sentences": tr_mode == "backend_sentence"' in svc)
    check("「后端切句」模式下**不**再走流式切句",
          "if not (self._tr_ctx or {}).get(\"backend_sentences\"):" in svc)
    check("段尾统一切句（``_emit_backend_sentences``）",
          "def _emit_backend_sentences(self)" in svc)
    check("后端有「整段切句」（句 = 翻译 / 配音单元）",
          "def _split_sub_sentences(" in svc)
    check("慢档兜底在翻译层（``_slow_retry``）",
          "def _slow_retry(self" in tr)
    check("慢档兜底只给**自带目标语言**的那一批（导出）",
          "if not item.strict_target:" in tr)
    check("慢档兜底**绕过负缓存**（force=True）",
          "force=True" in tr)
    check("provider 有慢档入口（``translate_one_slow``）",
          "def translate_one_slow(" in prov)
    check("provider 的慢档会**跳过负缓存检查**",
          "if not force and self._is_known_bad(key):" in prov)
    check("manager 有慢档入口（``translate_sentence_slow``）",
          "def translate_sentence_slow(" in mgr)


def part_b() -> None:
    section("B. 常量镜像：两边的阈值 / 正则逐字符一致")

    js = APP_JS.read_text(encoding="utf-8")

    def _js_const(name: str) -> str:
        m = re.search(r"const\s+%s\s*=\s*([^;]+);" % re.escape(name), js)
        return m.group(1).strip() if m else ""

    def _js_regex(name: str) -> str:
        """取前端那个**正则字面量**的**模式部分**（去掉 ``/`` 和标志）。

        ⚠️ **不能**用 ``[^;]+`` 截 —— ``SUB_SOFT_END`` 的字符类里**有分号**
        （``[,;:…]``）⇒ 会被截断。
        """
        m = re.search(r"const\s+%s\s*=\s*(/(?:[^/\\\n]|\\.)*/[a-z]*)"
                      % re.escape(name), js)
        if not m:
            return ""
        lit = m.group(1)
        return lit[1:lit.rindex("/")]

    def _py_const(name: str):
        from wdnapps_audio_chat.cards.qwen3_asr import service as _svc
        return getattr(_svc, name)

    check("前端 ``app.js`` 在（线上跑的那份）", APP_JS.is_file(), str(APP_JS))

    check("一行最多多少列：前端 42 == 后端 42",
          _js_const("SUB_MAX_LINE_COLS") == "42"
          and _py_const("_SUB_MAX_LINE_COLS") == 42,
          "前端 {} / 后端 {}".format(_js_const("SUB_MAX_LINE_COLS"),
                                     _py_const("_SUB_MAX_LINE_COLS")))
    check("逗号断行门槛：前端 10 == 后端 10",
          _js_const("SUB_MIN_SOFT_CHARS") == "10"
          and _py_const("_SUB_MIN_SOFT_CHARS") == 10,
          "前端 {} / 后端 {}".format(_js_const("SUB_MIN_SOFT_CHARS"),
                                     _py_const("_SUB_MIN_SOFT_CHARS")))
    check("一行最多跨多少秒：前端 7.0 == 后端 7.0",
          _js_const("SUB_MAX_LINE_SEC") == "7.0"
          and _py_const("_SUB_MAX_LINE_SEC") == 7.0,
          "前端 {} / 后端 {}".format(_js_const("SUB_MAX_LINE_SEC"),
                                     _py_const("_SUB_MAX_LINE_SEC")))

    # 正则：**行为**一致（比「源码长一样」稳）。
    js_hard = _js_regex("SUB_HARD_END")
    js_soft = _js_regex("SUB_SOFT_END")
    js_cjk = _js_regex("CJK_RE")
    check("前端的正则能取到（源码没被挪走）",
          bool(js_hard) and bool(js_soft) and bool(js_cjk),
          "hard={} soft={} cjk={}".format(js_hard, js_soft, js_cjk))

    from wdnapps_audio_chat.cards.qwen3_asr.service import (
        _SUB_CJK_RE,
        _SUB_HARD_END_RE,
        _SUB_SOFT_END_RE,
    )
    probes = list(".,!?;:\"'()[]{}") + list("。！？，；、：") + list("”’)]】」』") \
        + list("abc0123 ") + list("你好世界") + list("？！…—") + list("％＃１")
    hard_js = set(ch for ch in probes if re.search(js_hard, ch))
    soft_js = set(ch for ch in probes if re.search(js_soft, ch))
    hard_py = set(ch for ch in probes if _SUB_HARD_END_RE.search(ch))
    soft_py = set(ch for ch in probes if _SUB_SOFT_END_RE.search(ch))
    check("句末标点：前后端判定的字符集合一致",
          hard_js == hard_py,
          "前端 {} / 后端 {}".format(sorted(hard_js), sorted(hard_py)))
    check("句中标点：前后端判定的字符集合一致",
          soft_js == soft_py,
          "前端 {} / 后端 {}".format(sorted(soft_js), sorted(soft_py)))

    cjk_js = set(ch for ch in probes if re.search(js_cjk, ch))
    cjk_py = set(ch for ch in probes if _SUB_CJK_RE.search(ch))
    check("CJK 字符：前后端判定的字符集合一致",
          cjk_js == cjk_py,
          "前端 {} / 后端 {}".format(sorted(cjk_js), sorted(cjk_py)))


def part_c(page) -> None:
    section("C. 逐行对齐：前端画面字幕 == 后端切的行")

    min_line_sec = 0.5
    m = re.search(r"const\s+SUB_MIN_LINE_SEC\s*=\s*([0-9.]+)\s*;",
                  APP_JS.read_text(encoding="utf-8"))
    if m:
        min_line_sec = float(m.group(1))
    print("  前端最短显示时长: {} s（比对时两边都挪）".format(min_line_sec))

    fe = _frontend_lines(page, CASES)

    for idx, case in enumerate(CASES):
        text = case["text"]
        anchors = _anchors(text, case["dur"])
        be = _backend_lines(text, anchors)
        fr = fe[idx] if idx < len(fe) else []

        if not fr and not be:
            check("{}：前后端都没切出行".format(case["name"]), True)
            continue

        same_n = len(fr) == len(be)
        detail = "前端 {} 行 / 后端 {} 行".format(len(fr), len(be))
        check("{}：行数一致".format(case["name"]), same_n, detail)
        if not same_n:
            print("      前端: {}".format([l["text"] for l in fr]))
            print("      后端: {}".format([l["text"] for l in be]))
            continue

        be_spaced = _space_out_lines(be, min_line_sec)
        text_ok = all(fr[i]["text"] == be[i]["text"] for i in range(len(fr)))
        check("{}：逐行文本一致".format(case["name"]), text_ok,
              "前端 {} / 后端 {}".format([l["text"] for l in fr],
                                         [l["text"] for l in be]))
        words_ok = all(fr[i]["words"] == be[i]["words"] for i in range(len(fr)))
        check("{}：词的切分一致".format(case["name"]), words_ok,
              "前端 {} / 后端 {}".format([l["words"] for l in fr],
                                         [l["words"] for l in be]))

        # ⚠️ **原始时间**（没挪动的）必须一致 —— 这是「同一段音频、
        #    同一个字」⇒ 时间轴也要一样。
        raw_ok = True
        raw_detail = ""
        for i in range(len(fr)):
            if be[i]["start"] is None:
                continue          # 退化分支（没有时间戳）⇒ 没有时间可比
            if (fr[i].get("rawStart") is None
                    or abs(fr[i]["rawStart"] - be[i]["start"]) > 1e-6
                    or abs(fr[i]["rawEnd"] - be[i]["end"]) > 1e-6):
                raw_ok = False
                raw_detail = "第 {} 行 前端 ({}, {}) / 后端 ({}, {})".format(
                    i, fr[i].get("rawStart"), fr[i].get("rawEnd"),
                    be[i]["start"], be[i]["end"])
                break
        check("{}：行的**原始时间**一致".format(case["name"]), raw_ok,
              raw_detail)

        # ⚠️ **显示时间** = 原始时间 + 前端那个「最短显示时长」的挪动
        #    ⇒ 后端**故意不挪**（配音落位要跟原声走）⇒ 挪动后必须相等。
        shown_ok = True
        shown_detail = ""
        for i in range(len(fr)):
            if be_spaced[i]["start"] is None:
                continue
            if (abs(fr[i]["start"] - be_spaced[i]["start"]) > 1e-6
                    or abs(fr[i]["end"] - be_spaced[i]["end"]) > 1e-6):
                shown_ok = False
                shown_detail = "第 {} 行 前端 ({}, {}) / 后端 ({}, {})".format(
                    i, fr[i]["start"], fr[i]["end"],
                    be_spaced[i]["start"], be_spaced[i]["end"])
                break
        check("{}：显示时间 = 原始时间 + 前端的挪动规则".format(case["name"]),
              shown_ok, shown_detail)


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def _api_alive(base: str) -> bool:
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with urllib.request.urlopen(base + "/api/qwen3-asr/", timeout=10,
                                    context=ctx) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    global BASE
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    args = ap.parse_args()
    BASE = args.base

    print("=" * 68)
    print("回归：后端切的字幕行必须与前端画面字幕一字不差")
    print("=" * 68)

    part_a()
    part_b()

    if not _api_alive(BASE):
        print("\n❌ Web 服务没在跑（{}）⇒ 没法读线上那份 app.js".format(BASE))
        return 1

    errors: list = []
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"])
        ctx = browser.new_context(viewport={"width": 1280, "height": 900},
                                  ignore_https_errors=True)
        install_active_app_guard(ctx)
        install_active_app_spoof(ctx)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append("[pageerror] {}".format(e)))
        page.goto("{}#{}".format(BASE, CARD), wait_until="networkidle")
        page.wait_for_timeout(2500)
        skip = page.locator("#wd-wizard-root-qwen3-asr .wd-wizard-skip-btn").first
        if skip.count() and skip.is_visible():
            skip.click()
            page.wait_for_timeout(1200)
        page.wait_for_selector("#page-{}:not(.hidden)".format(CARD), timeout=15000)
        try:
            part_c(page)
        finally:
            browser.close()

    check("页面没有 JS 报错", not errors, "; ".join(errors[:3]))

    print("\n" + "=" * 68)
    if _FAIL:
        print("\033[31m{} 条失败\033[0m / 共 {} 条".format(len(_FAIL), _OK + len(_FAIL)))
        for name in _FAIL:
            print("  - {}".format(name))
        return 1
    print("\033[32m全部通过\033[0m  {} 条断言".format(_OK))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
