#!/usr/bin/env python3
"""回归：数字人卡的向导（第一页 = 模型加载检查）。

背景
----
数字人卡原先**没有向导** —— 点进去直接跳功能页，用户要自己判断「嘴型模型
（lite-avatar）加载了没、TTS 模型（qwen3-tts）加载了没」，等点「开始说话」
才吃一句 503。

⇒ 补一个向导：第 1 页是 **env_check**（运行环境检查），第 2/3 页选形象 /
音色，最后完成配置。向导的 ``swcap_to_model`` 声明两个能力：

* ``swcap_avatar_render``  → ``lite-avatar``（**本机内置 NPU only**，
  ``requires_cards == 0`` ⇒ 不占 EP 协卡，卡位哨兵 -1）
* ``swcap_text_to_speech`` → ``qwen3-tts``（占 1 张协卡）

本脚本守住四条链：

1. **向导会挂载** —— 进 ``#digital-human`` 就弹，步骤是 env → 形象 → 音色 →
   完成配置；
2. **env 步的能力行三态** —— 两个模型都没起 = ✗✗；起了 = ✓✓；只起嘴型
   模型 = ✓✗；**peer（远端板子）的不算**；
3. **「一键开启所需模型」按钮** —— 缺模型时出现且可点（缺就禁掉是死路）；
4. **完成配置真的落到了功能页** —— 选的形象 / 音色 / 语种写回功能页的
   下拉（``applyWizardSnapshot``）。

⚠️ 全程 **mock** ``/api/compute`` / ``/api/compute/instances`` /
``/api/compute/active-app``：不启停任何模型、不占 NPU、不改生产配置。

跑法::

    .venv/bin/python scripts/verify_digital_human_wizard.py
"""
from __future__ import annotations

import json
import sys

from playwright.sync_api import sync_playwright

from active_app_guard import (
    install as install_active_app_guard,
    install_active_app_spoof,
)

BASE = "https://127.0.0.1:8000"
APP_ID = "digital-human"
NS = "wd-wizard-"

FAILED: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}")
    if not ok:
        if detail:
            print(f"       {detail}")
        FAILED.append(label)
    return ok


# --------------------------------------------------------------------------- #
# mock 数据
# --------------------------------------------------------------------------- #
MODELS = [
    {"id": "lite-avatar", "exists": True, "requires_cards": 0,
     "capability_types": ["swcap_avatar_render"]},
    {"id": "qwen3-tts", "exists": True, "requires_cards": 1,
     "capability_types": ["swcap_text_to_speech"]},
]


def scene(instances: list) -> dict:
    return {
        "instances": instances,
        "card_count": 2,
        "model_cards": [0, 1],
        "cards": [{"npu_index": 0}, {"npu_index": 1}],
        "preset_order": ["lite-avatar", "qwen3-tts"],
        "supported_models": MODELS,
    }


def inst(model_id, status="running", npu=None, source="spawned", caps=()):
    return {
        "model_id": model_id,
        "npu_index": npu,
        "npu_indices": [] if npu is None else [npu],
        "status": status,
        "_source": source,
        "capability_types": list(caps),
    }


AVATAR_RUNNING = inst("lite-avatar", npu=-1,
                      caps=["swcap_avatar_render"])
TTS_RUNNING = inst("qwen3-tts", npu=1,
                   caps=["swcap_text_to_speech"])


def run_scene(page, payload: dict, keep: bool = False) -> dict:
    """按给定 /api/compute 快照跑一遍 env 步，返回页面上的关键结论。

    ``keep=True`` → 跑完**不撤** mock（后面的步骤还要用同一份快照）。
    """
    state = {"payload": payload}

    def on_compute(route):
        route.fulfill(status=200, headers={"Content-Type": "application/json"},
                      body=json.dumps(state["payload"]))

    def on_instances(route):
        route.fulfill(status=200, headers={"Content-Type": "application/json"},
                      body=json.dumps({"ok": True, "instances": [], "errors": []}))

    page.route("**/api/compute/instances", on_instances)
    page.route("**/api/compute", on_compute)
    try:
        page.goto(f"{BASE}/#apps", wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(600)
        page.evaluate("() => localStorage.clear()")
        page.evaluate(f"() => {{ location.hash = '#{APP_ID}'; }}")
        page.wait_for_timeout(4000)
        return page.evaluate(
            """() => {
              const root = document.getElementById('wd-wizard-root-digital-human');
              const rows = Array.from(
                  document.querySelectorAll('.wd-wizard-env-row'))
                .map(r => ({text: r.innerText.trim(), cls: r.className}));
              const b = document.querySelector('#wd-wizard-env-bring-btn');
              const n = document.querySelector('#wd-wizard-next-btn');
              const titles = Array.from(
                  document.querySelectorAll('#wd-wizard-root-digital-human .wd-wizard-step-title'))
                .map(e => e.innerText.trim());
              const envCards = Array.from(
                  document.querySelectorAll('#wd-wizard-body h3'))
                .map(e => e.innerText.trim());
              const steps = Array.from(
                  document.querySelectorAll('#wd-wizard-root-digital-human .wd-wizard-step-dot'))
                .map(e => e.innerText.trim());
              return {
                mounted: !!root,
                titles: titles,
                envCards: envCards,
                steps: steps,
                capRows: rows.filter(r => r.text.indexOf("swcap_") >= 0),
                bring: b ? {present: true, disabled: b.disabled} : {present: false},
                next: n ? {disabled: n.disabled} : null,
              };
            }"""
        )
    finally:
        if not keep:
            page.unroute("**/api/compute")
            page.unroute("**/api/compute/instances")


def row_state(row: dict) -> str:
    cls = row.get("cls", "")
    if "wd-wizard-env-ok" in cls:
        return "ok"
    if "wd-wizard-env-warn" in cls:
        return "warn"
    if "wd-wizard-env-fail" in cls:
        return "fail"
    return "?"


def cap_state(rows: list, cap: str) -> str:
    for r in rows:
        if cap in r["text"]:
            return row_state(r)
    return "missing"


def main() -> int:
    errs: list[str] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox", "--mute-audio"])
        ctx = browser.new_context(viewport={"width": 1600, "height": 1200},
                                  ignore_https_errors=True)
        # ⚠️ 必须**在 new_page() 之前**装 —— 拦掉改生产配置的 active-app 写操作，
        # 并让 GET /api/compute/active-app 恒为空（否则 bootRestore 会把页面
        # 跳到上一张卡）。
        install_active_app_guard(ctx)
        install_active_app_spoof(ctx)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errs.append("pageerror: " + str(e)))
        page.on("console",
                lambda m: errs.append("console.error: " + m.text)
                if m.type == "error" else None)

        # ---- 场景 A：两个模型都没起 ------------------------------------- #
        print("\n=== A. 两个模型都没起（实机初始状态）===")
        res_a = run_scene(page, scene([]))
        print("    能力行 =", json.dumps(res_a["capRows"], ensure_ascii=False))
        check(res_a["mounted"] is True, "A：向导挂载了", str(res_a))
        check(len(res_a["capRows"]) == 2,
              "A：env 步列出两条能力（嘴型渲染 + 语音合成）",
              json.dumps(res_a["capRows"], ensure_ascii=False))
        check(cap_state(res_a["capRows"], "swcap_avatar_render") == "fail",
              "A：嘴型模型没加载 → ✗",
              json.dumps(res_a["capRows"], ensure_ascii=False))
        check(cap_state(res_a["capRows"], "swcap_text_to_speech") == "fail",
              "A：TTS 模型没加载 → ✗",
              json.dumps(res_a["capRows"], ensure_ascii=False))
        check(res_a["bring"].get("present") is True,
              "A：出现「一键开启所需模型」按钮", json.dumps(res_a["bring"]))
        check(res_a["bring"].get("disabled") is False,
              "A：按钮**可点**（模型装了就不该禁）", json.dumps(res_a["bring"]))
        check(res_a["next"] is not None and res_a["next"]["disabled"] is True,
              "A：「下一步」被挡住（缺模型必须先开启，或点「跳过向导」）",
              json.dumps(res_a["next"]))

        # ---- 场景 B：两个模型都在跑 ------------------------------------- #
        print("\n=== B. 两个模型都在跑（本机 NPU only 的嘴型模型 + 协卡上的 TTS）===")
        res_b = run_scene(page, scene([AVATAR_RUNNING, TTS_RUNNING]))
        print("    能力行 =", json.dumps(res_b["capRows"], ensure_ascii=False))
        check(cap_state(res_b["capRows"], "swcap_avatar_render") == "ok",
              "B：嘴型模型在跑 → ✓（本机 NPU only：卡号哨兵 -1 也要认）",
              json.dumps(res_b["capRows"], ensure_ascii=False))
        check(cap_state(res_b["capRows"], "swcap_text_to_speech") == "ok",
              "B：TTS 模型在跑 → ✓",
              json.dumps(res_b["capRows"], ensure_ascii=False))
        check(res_b["bring"].get("present") is False
              or res_b["bring"].get("disabled") is True,
              "B：都齐了就不该再催着开模型",
              json.dumps(res_b["bring"]))
        check(res_b["next"] is not None and res_b["next"]["disabled"] is False,
              "B：模型齐了 → 「下一步」可点", json.dumps(res_b["next"]))

        # ---- 场景 C：只起了嘴型模型 ------------------------------------- #
        print("\n=== C. 只起了嘴型模型 ===")
        res_c = run_scene(page, scene([AVATAR_RUNNING]))
        print("    能力行 =", json.dumps(res_c["capRows"], ensure_ascii=False))
        check(cap_state(res_c["capRows"], "swcap_avatar_render") == "ok",
              "C：嘴型模型 ✓",
              json.dumps(res_c["capRows"], ensure_ascii=False))
        check(cap_state(res_c["capRows"], "swcap_text_to_speech") == "fail",
              "C：TTS 没起 → ✗",
              json.dumps(res_c["capRows"], ensure_ascii=False))
        check(res_c["bring"].get("present") is True
              and res_c["bring"].get("disabled") is False,
              "C：还差 TTS → 「一键开启」按钮可点",
              json.dumps(res_c["bring"]))

        # ---- 场景 D：peer（远端板子）的实例不算 ------------------------- #
        print("\n=== D. 只有远端 peer 的实例（不算本机算力）===")
        peer = inst("lite-avatar", npu=-1, source="adopted",
                    caps=["swcap_avatar_render"])
        peer["_peer_name"] = "PeerX"
        res_d = run_scene(page, scene([peer]))
        print("    能力行 =", json.dumps(res_d["capRows"], ensure_ascii=False))
        check(cap_state(res_d["capRows"], "swcap_avatar_render") == "fail",
              "D：peer 的实例不算 → ✗",
              json.dumps(res_d["capRows"], ensure_ascii=False))

        # ---- 步骤 / 字段 / 完成配置 ------------------------------------- #
        print("\n=== E. 步骤、运行时选项、完成配置 ===")
        res_e = run_scene(page, scene([AVATAR_RUNNING, TTS_RUNNING]), keep=True)
        check(res_e["mounted"] is True, "E：向导挂载了", str(res_e))
        check(len(res_e["steps"]) == 4,
              "E：共 4 步（检查 / 形象 / 音色 / 完成）",
              json.dumps(res_e["steps"], ensure_ascii=False))
        check(res_e["envCards"] == ["硬件能力", "软件能力"],
              "E：第 1 页是「运行环境检查」（硬件能力 + 软件能力两张卡）",
              json.dumps(res_e["envCards"], ensure_ascii=False))

        def step_state():
            return page.evaluate(
                """() => {
                  const root = document.getElementById('wd-wizard-root-digital-human');
                  const title = root
                    ? (root.querySelector('.wd-wizard-step-title') || {}).textContent
                    : null;
                  const opts = (fid) => {
                    const s = root ? root.querySelector(
                      '[data-field-id="' + fid + '"]') : null;
                    return s ? Array.from(s.options).map(o => ({
                      value: o.value, text: o.textContent, disabled: o.disabled,
                    })) : null;
                  };
                  // 形象网格（缩略图选择器）—— 向导里要能**看见**形象
                  const grid = root ? root.querySelector('.dh-wiz-avatar-grid') : null;
                  const items = grid
                    ? Array.from(grid.querySelectorAll('.dh-avatar-item')) : [];
                  const sel = root ? root.querySelector(
                    '[data-field-id="dh-avatar"]') : null;
                  return {
                    title: title ? title.trim() : null,
                    avatar: opts('dh-avatar'),
                    voice: opts('dh-voice'),
                    language: opts('dh-language'),
                    stride: opts('dh-stride'),
                    grid: {
                      present: !!grid,
                      items: items.length,
                      withImg: items.filter(i => {
                        const im = i.querySelector('img');
                        return !!(im && im.getAttribute('src'));
                      }).length,
                      active: items.filter(i =>
                        i.classList.contains('is-active')).length,
                      unready: items.filter(i =>
                        i.classList.contains('is-unready')).length,
                    },
                    selectHidden: sel
                      ? sel.classList.contains('dh-wiz-hidden') : null,
                    selectValue: sel ? sel.value : null,
                  };
                }"""
            )

        def click_next():
            page.evaluate("""() => {
              const b = document.querySelector('#wd-wizard-next-btn');
              if (b) b.click();
            }""")
            page.wait_for_timeout(1500)

        # 第 2 步：形象
        click_next()
        st2 = step_state()
        print("    第 2 步 =", st2["title"],
              " 形象选项数 =", len(st2["avatar"] or []))
        check(st2["title"] == "选择形象",
              "E：第 2 页是「选择形象」", str(st2["title"]))
        check(st2["avatar"] is not None and len(st2["avatar"]) > 0,
              "E：形象下拉被卡片灌上了运行时选项（wizard.json 是空的）",
              json.dumps(st2["avatar"], ensure_ascii=False)[:200])
        # 形象网格（缩略图）—— 光有下拉看不见形象长什么样
        print("    形象网格 =", json.dumps(st2["grid"], ensure_ascii=False))
        check(st2["grid"]["present"] is True,
              "E：形象步有一块缩略图网格", json.dumps(st2["grid"], ensure_ascii=False))
        check(st2["grid"]["items"] > 0,
              "E：网格里有形象", json.dumps(st2["grid"], ensure_ascii=False))
        check(st2["grid"]["withImg"] == st2["grid"]["items"],
              "E：每个形象都带预览图",
              json.dumps(st2["grid"], ensure_ascii=False))
        check(st2["grid"]["active"] == 1,
              "E：当前形象在网格里高亮",
              json.dumps(st2["grid"], ensure_ascii=False))
        check(st2["selectHidden"] is True,
              "E：文字下拉藏起来了（值仍由框架从它取）",
              str(st2["selectHidden"]))
        # 点缩略图 = 选中（用户实际走的路）
        picked_avatar = page.evaluate(
            """() => {
              const grid = document.querySelector(
                '#wd-wizard-root-digital-human .dh-wiz-avatar-grid');
              if (!grid) return null;
              const btn = Array.from(grid.querySelectorAll('.dh-avatar-item'))
                .find(b => !b.disabled && !b.classList.contains('is-active'));
              if (!btn) return null;
              btn.click();
              const sel = document.querySelector(
                '#wd-wizard-root-digital-human [data-field-id="dh-avatar"]');
              return {
                label: btn.querySelector('.dh-avatar-label').textContent,
                selValue: sel ? sel.value : null,
                active: grid.querySelectorAll('.dh-avatar-item.is-active').length,
              };
            }"""
        )
        print("    点缩略图 =", json.dumps(picked_avatar, ensure_ascii=False))
        check(picked_avatar is not None and picked_avatar["selValue"],
              "E：点缩略图把值写回了下拉", str(picked_avatar))
        check(picked_avatar is not None and picked_avatar["active"] == 1,
              "E：点完只有一个高亮", str(picked_avatar))
        picked_avatar = picked_avatar["selValue"] if picked_avatar else None
        page.wait_for_timeout(400)

        # 第 3 步：音色 / 语种
        click_next()
        st3 = step_state()
        print("    第 3 步 =", st3["title"],
              " 音色选项数 =", len(st3["voice"] or []),
              " 语种 =", json.dumps([o["value"] for o in (st3["language"] or [])],
                                    ensure_ascii=False))
        check(st3["title"] == "选择音色",
              "E：第 3 页是「选择音色」", str(st3["title"]))
        check(st3["voice"] is not None and len(st3["voice"]) > 0,
              "E：音色下拉被灌上了运行时选项",
              json.dumps(st3["voice"], ensure_ascii=False)[:200])
        check(st3["language"] is not None and len(st3["language"]) > 0,
              "E：语种下拉被灌上了运行时选项",
              json.dumps(st3["language"], ensure_ascii=False)[:200])
        picked_voice = page.evaluate(
            """() => {
              const s = document.querySelector(
                '#wd-wizard-root-digital-human [data-field-id="dh-voice"]');
              if (!s) return null;
              const ok = Array.from(s.options).find(o => !o.disabled && o.value);
              if (!ok) return null;
              s.value = ok.value;
              s.dispatchEvent(new Event('change', {bubbles: true}));
              return ok.value;
            }"""
        )
        print("    选中音色 =", picked_voice)
        page.wait_for_timeout(400)

        # 第 4 步：完成配置
        click_next()
        st4 = step_state()
        print("    第 4 步 =", st4["title"])
        check(st4["title"] == "完成配置",
              "E：第 4 页是「完成配置」", str(st4["title"]))
        page.evaluate("""() => {
          const b = document.querySelector('#wd-wizard-finish-btn');
          if (b) b.click();
        }""")
        page.wait_for_timeout(2500)
        applied = page.evaluate(
            """() => {
              const app = window.ImApp_digital_human;
              const st = app ? app.getState() : null;
              return {
                hasApi: !!app,
                avatar: st ? st.avatar : null,
                voice: st ? st.voice : null,
                language: st ? st.language : null,
                pageVoice: (document.getElementById('dh-voice') || {}).value,
                wizardGone: !document.getElementById(
                  'wd-wizard-root-digital-human'),
              };
            }"""
        )
        print("    完成配置后 =", json.dumps(applied, ensure_ascii=False))
        check(applied["hasApi"] is True, "E：window.ImApp_digital_human 存在",
              str(applied))
        check(applied["avatar"] == picked_avatar if picked_avatar else True,
              "E：选的形象写回了功能页",
              json.dumps(applied, ensure_ascii=False))
        check(applied["voice"] == picked_voice if picked_voice else True,
              "E：选的音色写回了功能页",
              json.dumps(applied, ensure_ascii=False))
        check(applied["wizardGone"] is True,
              "E：完成后向导卸载了", json.dumps(applied, ensure_ascii=False))

        hard = [e for e in errs if not e.startswith("console.error:")]
        check(not hard, "页面无 pageerror", json.dumps(hard[:3], ensure_ascii=False))
        browser.close()

    print("\n" + "=" * 60)
    if FAILED:
        print(f"❌ {len(FAILED)} 条未通过：")
        for f in FAILED:
            print("   -", f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
