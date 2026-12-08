#!/usr/bin/env python3
"""回归：ASR 卡的向导「配音导出」步 —— 「是否导出配音」开关 + 单卡降级。

覆盖
====

1. **向导第 4 步有「是否导出配音」下拉** —— 默认「不导出配音」（哨兵值
   ``off``，与「实时翻译」的「不翻译」**同构**）⇒ 默认**不**加载语音合成
   模型（1.9 GB）。
2. **选「导出配音」⇒ finish 阶段额外加载 TTS** —— 走卡片的
   ``preloadExtraModels`` 钩子（extra targets 通道）⇒ 与 ASR 模型同屏
   加载；**不选** ⇒ 根本不碰 TTS。
3. **只有一张 182X 卡 ⇒ 强制关闭 + 提示** —— 下拉被置灰、值回落成
   「不导出配音」、页面出现「配音导出需要两张 182X 卡」；**即使绕过 UI**
   直接把 ``dubExport`` 设成 ``on``，钩子也**不会**去拉 TTS（软失败 ⇒
   进度条那一行写明原因）。

跑法::

    .venv/bin/python scripts/verify_asr_wizard_dub.py

⚠️ **音量纪律** —— 本脚本**不发声**：只加载模型 + 跑识别（识别不播声音），
   导出产物也不生成 ⇒ 不需要把混音器调到 1%。
"""
from __future__ import annotations

import json
import os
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

# ⚠️ Playwright 的两套 TLS 栈不一样：页面走 Chromium（认板子 CA），
#    ctx.request 走 Node（不认）⇒ 必须在 Node 进程起来之前设 CA。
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
SOURCE = "/userdata/assets/uploads/asr_en.wav"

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


def api(method: str, path: str, payload=None, timeout: int = 30):
    url = BASE + path
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(body or "{}")
        except Exception:  # noqa: BLE001
            return e.code, {"raw": body}
    except Exception as e:  # noqa: BLE001
        return -1, {"error": repr(e)}


# --------------------------------------------------------------------------- #
# 向导操作
# --------------------------------------------------------------------------- #
def _next(page) -> None:
    page.locator(".wd-wizard-foot button", has_text="下一步").first.click()
    page.wait_for_timeout(900)


def _fill_source(page, path: str) -> None:
    page.evaluate(
        """(p) => {
          const root = document.getElementById('wd-wizard-root-qwen3-asr');
          const el = (root && root.querySelector('input[data-field-id="asr-source"]'))
                  || (root && root.querySelector('input[type="text"]'));
          if (el) { el.value = p; el.dispatchEvent(new Event('input', {bubbles:true})); }
        }""",
        path,
    )
    page.wait_for_timeout(400)


def _dub_dump(page) -> dict:
    """「配音导出」步的三个控件 + 提示块。"""
    return page.evaluate(
        """() => {
          const root = document.getElementById('wd-wizard-root-qwen3-asr');
          const sel = root && root.querySelector('[data-field-id="asr-dub-export"]');
          const voice = root && root.querySelector('[data-field-id="asr-dub-voice"]');
          const tgt = root && root.querySelector('[data-field-id="asr-dub-target"]');
          const notice = root && root.querySelector('.asr-wiz-dub-notice');
          return {
            exists: !!sel,
            value: sel ? sel.value : "",
            disabled: sel ? !!sel.disabled : false,
            options: sel ? [...sel.options].map(o => ({v: o.value, t: o.textContent})) : [],
            voiceDisabled: voice ? !!voice.disabled : null,
            voiceOptions: voice ? voice.options.length : 0,
            targetValue: tgt ? tgt.value : "",
            targetDisabled: tgt ? !!tgt.disabled : null,
            targetOptions: tgt
              ? [...tgt.options].map(o => ({v: o.value, t: o.textContent})) : [],
            notice: notice ? (notice.textContent || "").trim() : "",
          };
        }"""
    )


def _set_export(page, value: str) -> None:
    page.evaluate(
        """(v) => {
          const sel = document.querySelector(
            '#wd-wizard-root-qwen3-asr [data-field-id="asr-dub-export"]');
          if (!sel) return;
          sel.value = v;
          sel.dispatchEvent(new Event('change', {bubbles:true}));
        }""",
        value,
    )
    page.wait_for_timeout(400)


def _set_dub_target(page, value: str) -> None:
    """选「导出语言」。"""
    page.evaluate(
        """(v) => {
          const sel = document.querySelector(
            '#wd-wizard-root-qwen3-asr [data-field-id="asr-dub-target"]');
          if (!sel) return;
          sel.value = v;
          sel.dispatchEvent(new Event('change', {bubbles:true}));
        }""",
        value,
    )
    page.wait_for_timeout(400)


def _wait_calls(page, calls: list, needle: str, timeout_s: int = 90) -> bool:
    # 等某个请求出现。
    # ⚠️ 不能用 time.sleep() 轮询 —— Playwright 的 sync API 只在 API
    # 调用之间派发事件 ⇒ 纯 Python 的 sleep 循环不会 pump 连接 ⇒
    # page.on("request") 收到的事件会一直排队 ⇒ 会误判成「没调」。
    # ⇒ 用 page.wait_for_timeout()（它会 pump 连接）。
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if any(needle in c for c in calls):
            return True
        page.wait_for_timeout(300)
    return False

def _artifact_state() -> dict:
    # 当前产物清单（ids + 最新创建时间）
    st, data = api("GET", f"/api/{CARD}/dub/files")
    if st != 200:
        return {"ids": set(), "max_created": 0.0}
    items = data.get("items") or []
    ids = {str(it.get("id")) for it in items}
    mx = 0.0
    for it in items:
        try:
            mx = max(mx, float(it.get("created_at") or 0))
        except Exception:  # noqa: BLE001
            pass
    return {"ids": ids, "max_created": mx}


def _new_artifacts(before: dict, data: dict) -> list:
    # 清单里「这次新跑出来」的产物。
    # ⚠️ 产物文件名是**确定性**的（源名 + 语言 + 音色）⇒ 同一份输入重跑
    # 会得到**同一个 id** ⇒ 不能只比 ids ⇒ 也要比 created_at。
    out = []
    for it in (data.get("items") or []):
        try:
            newer = float(it.get("created_at") or 0) > float(before.get("max_created") or 0)
        except Exception:  # noqa: BLE001
            newer = False
        if str(it.get("id")) not in (before.get("ids") or set()) or newer:
            out.append(it)
    return out


def _wait_new_artifact(before: dict, timeout_s: int = 300) -> dict:
    # 等**新**产物出现（配音导出跑完 ⇒ 清单里多一个文件）。
    t0 = time.time()
    last: dict = {}
    while time.time() - t0 < timeout_s:
        st, data = api("GET", f"/api/{CARD}/dub/files")
        if st == 200:
            last = data
            if _new_artifacts(before, data):
                return data
        time.sleep(2)
    return last


def _delete_artifact(artifact_id: str) -> None:
    """删掉一个产物（回归别在板上留垃圾）。"""
    try:
        api("DELETE", f"/api/{CARD}/dub/files/{artifact_id}")
    except Exception:  # noqa: BLE001
        pass


def _tts_lang_ids() -> list[str]:
    """「导出语言」下拉**应该**列哪些语言 —— 取自后端（TTS 能出声的那些）。"""
    st, data = api("GET", f"/api/{CARD}/interp/languages")
    if st != 200:
        return []
    return [str(it.get("id")) for it in (data.get("items") or [])]


def _summary_rows(page) -> list[str]:
    return page.evaluate(
        "() => [...document.querySelectorAll('.wd-wizard-summary-row')]"
        ".map(r => (r.textContent || '').trim())"
    )


def _hook_call(page, opts: dict) -> dict:
    """直接调卡片的 ``preloadExtraModels`` 钩子（框架 finish 阶段调的就是它）。

    ⚠️ **直接调钩子而不是点「完成配置」** —— 断言要的是「钩子会不会去拉
    TTS」，与模型当前在不在跑无关 ⇒ 不用停模型、不用等加载 ⇒ 稳定且快。
    """
    return page.evaluate(
        """async (o) => {
          const api = window.ImApp_qwen3_asr;
          if (!api || !api.preloadExtraModels) return {error: "no hook"};
          // 盯住 notifyFailed ⇒ 单卡场景能断言「为什么没加载」
          window.__notified = [];
          if (window.WizardProgress && window.WizardProgress.notifyFailed) {
            const orig = window.WizardProgress.notifyFailed.bind(window.WizardProgress);
            window.WizardProgress.notifyFailed = (id, reason) => {
              window.__notified.push({id: id, reason: reason || ""});
              return orig(id, reason);
            };
          }
          const res = await api.preloadExtraModels(o);
          return {
            targets: (res && res.targets) || [],
            soft: (res && res.soft) || [],
            notified: window.__notified || [],
          };
        }""",
        opts,
    )


def _new_page(ctx):
    ctx.add_init_script("try { localStorage.clear(); } catch (e) {}\n")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(f"[pageerror] {e}"))
    page.on("console",
            lambda m: errors.append(f"[console.error] {m.text}")
            if m.type == "error" else None)
    return page, errors


def _fake_single_card(route):
    """把 ``GET /api/compute`` 的 ``card_count`` 改成 1（模拟单卡板）。

    ⚠️ **只改前端看到的那个数** —— 后端不动 ⇒ 板子的算力配置零影响。
    """
    try:
        resp = route.fetch()
        data = resp.json()
    except Exception:  # noqa: BLE001
        route.continue_()
        return
    if isinstance(data, dict):
        data["card_count"] = 1
        data["model_cards"] = [0]
    route.fulfill(status=200, content_type="application/json",
                  body=json.dumps(data))


def _ensure_asr_ready(timeout_s: int = 180) -> None:
    """确保 ASR 模型在跑 —— 否则向导的 env 步「下一步」是灰的，测试必假失败。"""
    st, snap = api("GET", f"/api/{CARD}/")
    if st == 200 and snap.get("model_id"):
        return
    print("  ASR 模型没在跑，拉起来…")
    api("POST", "/api/compute/instances",
        {"model": "qwen3-asr", "npu_index": 0}, timeout=60)
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        st, snap = api("GET", f"/api/{CARD}/")
        if st == 200 and snap.get("model_id"):
            print("  ASR 模型已就绪")
            return
        time.sleep(2)
    print(f"  [warn] ASR 模型 {timeout_s}s 内没就绪，继续（测试可能失败）")


def _tts_model_id() -> str:
    st, data = api("GET", f"/api/{CARD}/interp/status")
    if st != 200:
        return ""
    return str(data.get("tts_model_id") or "")


# --------------------------------------------------------------------------- #
def _walk_to_dub(page, tr_lang: str = "") -> None:
    """env → source → translate → dub（4 步）。

    ``tr_lang`` —— 在「实时翻译」步选一个语言（用来验证「导出语言」默认
    跟随翻译目标语言）。
    """
    page.goto(f"{BASE}/#{CARD}", wait_until="networkidle")
    page.wait_for_selector("#wd-wizard-root-qwen3-asr", timeout=20000)
    page.wait_for_timeout(1500)
    _next(page)          # env → source
    _fill_source(page, SOURCE)
    _next(page)          # source → translate
    if tr_lang:
        page.evaluate(
            """(lang) => {
              const sel = document.querySelector(
                '#wd-wizard-root-qwen3-asr [data-field-id="asr-tr-target"]');
              if (!sel) return;
              sel.value = lang;
              sel.dispatchEvent(new Event('change', {bubbles:true}));
            }""",
            tr_lang,
        )
        page.wait_for_timeout(500)
    _next(page)          # translate → dub
    page.wait_for_timeout(800)


def _case_two_cards(browser, tts_id: str) -> None:
    print("\n=== 用例 1：双卡板 —— 默认「不导出配音」，选了才加载 TTS ===")
    ctx = browser.new_context(viewport={"width": 1440, "height": 1000})
    install_active_app_guard(ctx)
    install_active_app_spoof(ctx)
    page, errors = _new_page(ctx)
    calls: list[str] = []
    page.on("request", lambda r: calls.append(f"{r.method} {r.url}")
            if r.method == "POST" else None)

    # ⚠️ 「实时翻译」选中文 ⇒ 「导出语言」默认应跟随它
    # ⚠️ 记录跑之前的产物清单（产物是全局的 ⇒ 要分辨「这次新出的」）
    before_art = _artifact_state()
    _walk_to_dub(page, tr_lang="zh-CN")

    dump = _dub_dump(page)
    print("  配音导出下拉:", json.dumps(dump, ensure_ascii=False)[:300])
    check("第 4 步有「是否导出配音」下拉", dump.get("exists") is True)
    opts = dump.get("options") or []
    check("下拉有两项（不导出配音 / 导出配音）", len(opts) == 2, f"实际 {opts}")
    check("第一项是「不导出配音」（value=off）",
          bool(opts) and opts[0].get("v") == "off"
          and "不导出配音" in (opts[0].get("t") or ""),
          f"实际 {opts[0] if opts else None}")
    check("默认值是「不导出配音」（默认不加载 TTS）",
          dump.get("value") == "off", f"实际 {dump.get('value')!r}")
    check("双卡板上下拉可点（没被置灰）", dump.get("disabled") is False)
    check("双卡板没有单卡提示", not dump.get("notice"),
          f"实际 {dump.get('notice')!r}")
    check("音色下拉有选项（音色表灌上了）",
          (dump.get("voiceOptions") or 0) > 0,
          f"实际 {dump.get('voiceOptions')}")

    # ---- 「导出语言」下拉 ----
    tgt_opts = dump.get("targetOptions") or []
    expect_ids = _tts_lang_ids()
    check("配音导出步有「导出语言」下拉", len(tgt_opts) > 0)
    check("「导出语言」列的是语音合成能出声的语言",
          [o.get("v") for o in tgt_opts] == expect_ids,
          f"实际 {[o.get('v') for o in tgt_opts]} 期望 {expect_ids}")
    check("「导出语言」默认跟随「实时翻译」的目标语言",
          dump.get("targetValue") == "zh-CN",
          f"实际 {dump.get('targetValue')!r}")
    check("导出没开时「导出语言」置灰", dump.get("targetDisabled") is True,
          f"实际 {dump.get('targetDisabled')!r}")

    # ---- 选一个导出语言 ⇒ 换步回来还在（换步会重建 body）----
    _set_dub_target(page, "ja")
    check("「导出语言」选中 ja", _dub_dump(page).get("targetValue") == "ja",
          f"实际 {_dub_dump(page).get('targetValue')!r}")
    page.locator(".wd-wizard-foot button", has_text="上一步").first.click()
    page.wait_for_timeout(900)
    _next(page)          # translate → dub（回来）
    check("换步回来「导出语言」还是 ja（没被冲回默认值）",
          _dub_dump(page).get("targetValue") == "ja",
          f"实际 {_dub_dump(page).get('targetValue')!r}")

    # ---- 选「导出配音」⇒ 音色下拉当场放开 ----
    _set_export(page, "on")
    dump2 = _dub_dump(page)
    check("选中「导出配音」后值是 on", dump2.get("value") == "on",
          f"实际 {dump2.get('value')!r}")
    check("选中后音色下拉不再置灰", dump2.get("voiceDisabled") is False,
          f"实际 {dump2.get('voiceDisabled')!r}")
    check("选中后「导出语言」下拉不再置灰", dump2.get("targetDisabled") is False,
          f"实际 {dump2.get('targetDisabled')!r}")

    # ---- 下一步 ⇒ 完成页摘要 + finish 的 opts ----
    _next(page)          # dub → finish
    rows = _summary_rows(page)
    print("  完成页摘要:", rows)
    dub_row = next((r for r in rows if "配音导出" in r), "")
    check("完成页摘要里有「配音导出」这一行", bool(dub_row), f"实际 {rows}")
    lang_row = next((r for r in rows if "导出语言" in r), "")
    check("完成页摘要里有「导出语言」这一行", bool(lang_row), f"实际 {rows}")
    ja_label = next((o.get("t") for o in tgt_opts if o.get("v") == "ja"), "")
    check("「导出语言」摘要显示的是语言名（不是机器码 ja）",
          bool(ja_label) and ja_label in lang_row,
          f"摘要={lang_row!r} 选项文字={ja_label!r}")
    check("摘要显示的是选项文字「导出配音」（不是机器码 on）",
          "导出配音" in dub_row and "on" not in dub_row.split("：")[-1],
          f"摘要={dub_row!r}")
    # ⚠️ ``window._wd_wizard_opts`` 是 **finish 阶段**才写的（框架的调试
    #    契约，见 core/wizard/state.js::_finish）⇒ 必须点「完成配置」。
    before = len(calls)
    page.locator(".wd-wizard-foot button", has_text="完成配置").first.click()
    page.wait_for_timeout(5000)
    opts_js = page.evaluate("() => window._wd_wizard_opts || {}")
    check("finish 的 opts 里 dubExport=on", opts_js.get("dubExport") == "on",
          f"实际 {opts_js}")
    check("finish 的 opts 里 dubTarget=ja", opts_js.get("dubTarget") == "ja",
          f"实际 {opts_js}")
    check("finish 阶段真的去拉起了 TTS（端到端）",
          any("ensure-tts" in c for c in calls[before:]),
          f"实际 {[c for c in calls[before:]]}")
    # 卡片页的「导出语言」下拉应被向导回填
    card_lang = page.evaluate(
        "() => { const el = document.getElementById('asr-dub-target');"
        " return el ? el.value : ''; }")
    check("卡片页的「导出语言」被向导回填成 ja", card_lang == "ja",
          f"实际 {card_lang!r}")

    # ---- 识别跑完 ⇒ **自动**生成配音版（2026-12-08 方案 B）----
    auto = _wait_calls(page, calls, "/api/qwen3-asr/dub/start", 180)
    check("识别跑完后**自动**发起了配音导出", auto,
          f"实际 {[c for c in calls if 'dub' in c]}")
    art = _wait_new_artifact(before_art, timeout_s=300)
    new_items = _new_artifacts(before_art, art)
    check("自动导出跑完 ⇒ 产物清单里多了一个文件", bool(new_items),
          f"实际 {json.dumps(art, ensure_ascii=False)[:220]}")
    st_dub, dub_status = api("GET", f"/api/{CARD}/dub/status")
    check("导出作业状态是完成", dub_status.get("state") == "done",
          f"state={dub_status.get('state')} err={dub_status.get('error')!r}")
    # 收尾：删掉回归生成的产物（别在板上留垃圾）
    for it in new_items:
        _delete_artifact(str(it.get("id")))

    # ---- 钩子：开 ⇒ 会拉 TTS；关 ⇒ 不碰 TTS ----
    before = len(calls)
    res_on = _hook_call(page, {"source": SOURCE, "trTarget": "off",
                               "dubExport": "on"})
    page.wait_for_timeout(1500)
    called_on = [c for c in calls[before:] if "ensure-tts" in c]
    ids_on = [str(t.get("model_id")) for t in (res_on.get("targets") or [])]
    print("  钩子(开) targets:", ids_on, "soft:", res_on.get("soft"))
    check("开启配音导出 ⇒ 钩子把 TTS 列为要加载的模型",
          tts_id and tts_id in ids_on, f"实际 {ids_on}（tts={tts_id!r}）")
    check("开启配音导出 ⇒ 真的去拉起了 TTS", bool(called_on),
          f"实际 {[c for c in calls[before:]]}")
    check("TTS 是软失败目标（起不来不拖垮识别）",
          any(str(s).startswith(str(tts_id)) for s in (res_on.get("soft") or [])),
          f"实际 {res_on.get('soft')}")

    before = len(calls)
    res_off = _hook_call(page, {"source": SOURCE, "trTarget": "off",
                                "dubExport": "off"})
    page.wait_for_timeout(1200)
    called_off = [c for c in calls[before:] if "ensure-tts" in c]
    ids_off = [str(t.get("model_id")) for t in (res_off.get("targets") or [])]
    print("  钩子(关) targets:", ids_off)
    check("不导出配音 ⇒ 钩子不列 TTS",
          not (tts_id and tts_id in ids_off), f"实际 {ids_off}")
    check("不导出配音 ⇒ 根本没去拉 TTS", not called_off,
          f"实际 {[c for c in calls[before:]]}")

    js_err = [e for e in errors if "favicon" not in e.lower()]
    check("无 JS 错误", not js_err, f"实际 {js_err[:3]}")
    ctx.close()
    # ⚠️ **收尾停掉识别** —— 「完成配置」会真的启动识别 ⇒ 别把板子留在
    #    「正在识别」状态（后面的用例会撞 busy）。
    api("POST", f"/api/{CARD}/stop")


def _case_single_card(browser, tts_id: str) -> None:
    print("\n=== 用例 2：单卡板 —— 强制关闭 + 提示「需要两张 182X 卡」 ===")
    ctx = browser.new_context(viewport={"width": 1440, "height": 1000})
    install_active_app_guard(ctx)
    install_active_app_spoof(ctx)
    # ⚠️ 模拟单卡：只改前端看到的 card_count ⇒ 板子算力配置零影响
    ctx.route("**/api/compute", _fake_single_card)
    page, errors = _new_page(ctx)
    calls: list[str] = []
    page.on("request", lambda r: calls.append(f"{r.method} {r.url}")
            if r.method == "POST" else None)

    _walk_to_dub(page)

    dump = _dub_dump(page)
    print("  配音导出下拉:", json.dumps(dump, ensure_ascii=False)[:300])
    check("单卡板下拉值被强制成「不导出配音」", dump.get("value") == "off",
          f"实际 {dump.get('value')!r}")
    check("单卡板下拉被置灰（不给选）", dump.get("disabled") is True)
    check("单卡板出现「需要两张 182X 卡」的提示",
          "两张 182X 卡" in (dump.get("notice") or ""),
          f"实际 {dump.get('notice')!r}")
    check("单卡板「导出语言」也置灰", dump.get("targetDisabled") is True,
          f"实际 {dump.get('targetDisabled')!r}")

    # ---- 绕过 UI（dubExport=on）⇒ 钩子也**不许**拉 TTS ----
    before = len(calls)
    res = _hook_call(page, {"source": SOURCE, "trTarget": "off",
                             "dubExport": "on"})
    page.wait_for_timeout(1500)
    called = [c for c in calls[before:] if "ensure-tts" in c]
    notified = res.get("notified") or []
    print("  钩子(单卡) notified:", json.dumps(notified, ensure_ascii=False))
    check("单卡板 ⇒ 钩子没有去拉 TTS", not called,
          f"实际 {[c for c in calls[before:]]}")
    check("单卡板 ⇒ 软失败里写明「需要两张 182X 卡」",
          any("两张 182X 卡" in (n.get("reason") or "") for n in notified),
          f"实际 {json.dumps(notified, ensure_ascii=False)}")

    js_err = [e for e in errors if "favicon" not in e.lower()]
    check("无 JS 错误", not js_err, f"实际 {js_err[:3]}")
    ctx.close()


def main() -> int:
    if not os.path.isfile(SOURCE):
        print(f"❌ 测试音频不存在: {SOURCE}")
        return 2

    _ensure_asr_ready()
    tts_id = _tts_model_id()
    print("TTS model_id:", repr(tts_id))
    if not tts_id:
        print("❌ 本机没有 TTS 模型 ⇒ 用例 1 没法断言「加载 TTS」")
        return 2

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True,
                                    args=["--no-sandbox", "--disable-gpu"])
        try:
            _case_two_cards(browser, tts_id)
            _case_single_card(browser, tts_id)
        finally:
            browser.close()

    print(f"\n=== 总结: {_PASS} 通过 / {_FAIL} 失败 ===")
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
