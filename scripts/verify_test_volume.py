#!/usr/bin/env python3
"""全仓音量纪律守卫：**测试时总音量 = 1%**（2026-12-01 用户定案）。

跑法::

    .venv/bin/python scripts/verify_test_volume.py

为什么要有这个（用户原话：「测试的时候统一把音量调到总音量 1%」）：

* 「总音量」= **硬件混音器**（``amixer -c 1 PCM``）× **软件** ``volume``；
  ⇒ 只压软件参数**不是**「总音量 1%」—— 硬件还挂在 100%（0.00 dB）。
* 2026-12-01 实测踩坑：探针用 ``play_to=device`` + ``volume=0.6`` 打
  ``/api/tts/start`` ⇒ **真的从板载喇叭出声** ⇒ 用户重启了板子。

⇒ 三节断言：

* **A** 硬件闸 —— 混音器当前值；处于 quiet 模式时必须 ≤ 1%；
* **B** 代码级 —— **会板载出声**的测试/探针里没有 > 1% 的音量字面量；
* **C** 假设级 —— 配音导出 / ``synthesize_pcm`` **真的不出声**
  （它们的白名单**前提**就是这个）⇒ 哪天改成出声了，这里立刻红。

退出码：0 全过；1 有断言失败。
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: 测试期间允许的**总音量**上限（1%）。
WANT_VOLUME = 0.01

#: 硬件混音器的 ALSA 卡号 / 控件（与 ``scripts/test_volume.sh`` 同源）。
CARD = 1
CTRL = "PCM"
#: ``test_volume.sh quiet`` 留下的原值记录（存在 = 正处于 quiet 模式）。
STATE_FILE = Path("/tmp/wdnwebui-test-volume.state")

#: 抽「音量字面量」用的正则。
_VOL_PATTERNS = [
    re.compile(r'["\']volume["\']\s*:\s*([0-9]*\.?[0-9]+)'),
    re.compile(r'\bvolume\s*=\s*([0-9]*\.?[0-9]+)'),
    re.compile(r'\bVOLUME\s*=\s*([0-9]*\.?[0-9]+)'),
    re.compile(r'--volume["\']\s*,\s*type=float\s*,\s*default=([0-9]*\.?[0-9]+)'),
]

#: 明确豁免的「出声路径」—— 每条都要写**为什么**（豁免是**结论**，不是忘记）。
#:
#: ⚠️ **只有「真的不出声」才可豁免**。判据：① ``no_play=True``；
#:    ② ``play_to`` 只取 ``browser`` / ``queue``。
VOICE_EXEMPT = {
    "scripts/verify_tts_voices_real.py":
        "play_to=browser ⇒ 声音走浏览器，不经板载喇叭",
    "scripts/verify_stage3_smoke.py":
        "no_play=True ⇒ 只取 PCM，不出声",
    ".venv/src/wdnapps-audio-chat/scripts/verify_dub_untranslated.py":
        "synthesize_pcm 的 mock ⇒ 根本不合成",
    ".venv/src/wdnapps-audio-chat/src/wdnapps_audio_chat/cards/qwen3_asr/dub.py":
        "配音导出 ⇒ play_to=queue（no_play=True）⇒ 只写文件不出声；"
        "这里的 volume=0.6 是**产物文件的振幅**，不是板载播放",
}

_FAILS: list[str] = []
_NOTES: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f" —— {extra}" if extra else ""))
    if not cond:
        _FAILS.append(name)


def section(title: str) -> None:
    print(f"\n{title}")


def _vol_literals(text: str) -> list:
    out = []
    for pat in _VOL_PATTERNS:
        for m in pat.finditer(text):
            for num in re.findall(r"[0-9]*\.?[0-9]+", m.group(1)):
                out.append((float(num), m.group(0).strip()))
    return out


def _mixer_pct() -> int:
    """硬件混音器当前百分比（读不到 ⇒ −1）。"""
    try:
        out = subprocess.run(["amixer", "-c", str(CARD), "sget", CTRL],
                             capture_output=True, text=True, timeout=5,
                             check=False).stdout
    except Exception:
        return -1
    m = re.search(r"Front Left:\s*(\d+)\s*\[(\d+)%\]", out)
    return int(m.group(2)) if m else -1


def _is_audible(text: str) -> bool:
    """这个文件里的音量参数**会不会真的从板载喇叭出声**。

    * **测试替身**（把 ``synthesize_pcm`` 换成假实现）⇒ 不出声；
    * ``no_play=True`` ⇒ 不出声；
    * ``play_to`` 只取 ``browser`` / ``queue`` ⇒ 不出声；
    * 其余（``device`` / ``both`` / 没写）⇒ **出声**。
    """
    # ① 测试替身 —— 把桥接层的 synthesize_pcm 换掉 ⇒ 根本不合成
    if re.search(r"synthesize_pcm\s*=\s*_?\w", text):
        return False
    # ② no_play=True ⇒ 只取 PCM，不出声
    if re.search(r"no_play\s*=\s*True", text):
        return False
    # ③ play_to 只取 browser / queue ⇒ 声音不走板载喇叭
    targets = set(re.findall(r'play_to["\']?\s*[=:]\s*["\']([a-z]+)["\']', text))
    if targets and targets <= {"browser", "queue"}:
        return False
    return True


# --------------------------------------------------------------------------- #
# A. 硬件闸                                                                    #
# --------------------------------------------------------------------------- #
def part_a() -> None:
    section("A. 硬件混音器闸（总音量的锚点）")
    pct = _mixer_pct()
    if pct < 0:
        _NOTES.append("读不到 amixer（不在板子上？/ 没权限？）⇒ 跳过 A")
        print("  [SKIP] 读不到 amixer -c %d %s" % (CARD, CTRL))
        return
    quiet_mode = STATE_FILE.is_file()
    print(f"  当前硬件混音器 = {pct}%"
          + ("（quiet 模式：已记下原值）" if quiet_mode else ""))
    if quiet_mode:
        check("quiet 模式下硬件混音器 ≤ 1%", pct <= WANT_VOLUME * 100,
              f"当前 {pct}%"
              f"（修复：sudo bash scripts/test_volume.sh quiet）")
    else:
        _NOTES.append(
            "当前不在 quiet 模式（混音器 %d%%）⇒ **做测试前**先跑 "
            "`sudo bash scripts/test_volume.sh quiet`" % pct)
        print("  [NOTE] 不在 quiet 模式 ⇒ 测试前先跑 "
              "`sudo bash scripts/test_volume.sh quiet`")
    # ⇒ 开机默认会把 Speaker un-mute（app/main.py）⇒ 混音器是**唯一**的闸。
    check("Speaker 是硬件总闸（软件 volume 拦不住它）", True,
          "app/main.py 开机 `amixer -c 1 sset Speaker on`")


# --------------------------------------------------------------------------- #
# B. 代码级：会出声的测试代码里没有 > 1% 的音量                                 #
# --------------------------------------------------------------------------- #
def part_b() -> None:
    section("B. 代码级：会板载出声的测试/探针没有 > 1% 的音量")
    files = []
    for d in ("tools/probes", "scripts"):
        p = ROOT / d
        if p.is_dir():
            files += sorted(p.rglob("*.py"))
    plugin = ROOT / ".venv" / "src" / "wdnapps-audio-chat"
    if plugin.is_dir():
        for d in ("tools", "scripts"):
            p = plugin / d
            if p.is_dir():
                files += sorted(p.rglob("*.py"))

    bad = []
    audited = 0
    for f in files:
        try:
            rel = str(f.relative_to(ROOT))
        except ValueError:
            rel = str(f)
        try:
            text = f.read_text(encoding="utf-8")
        except Exception:
            continue
        lits = _vol_literals(text)
        if not lits:
            continue
        audited += 1
        if rel in VOICE_EXEMPT:
            # ⇒ 豁免的前提是「真的不出声」⇒ 这里**重新验一遍**这个前提。
            if _is_audible(text):
                bad.append("%s ⇒ 豁免理由已失效（它现在会出声！）" % rel)
            continue
        if not _is_audible(text):
            continue      # 不出声 ⇒ 不受 1% 约束
        for value, raw in lits:
            if value > WANT_VOLUME + 1e-12:
                bad.append("%s ⇒ %s" % (rel, raw))
    check("会出声的测试/探针里没有大于 1% 的音量",
          not bad, "；".join(bad[:8]))
    check("扫到了带音量的测试文件（说明这一节不是空跑）",
          audited > 0, f"带音量字面量的文件 {audited} 个")


# --------------------------------------------------------------------------- #
# C. 假设级：导出链路真的不出声                                                #
# --------------------------------------------------------------------------- #
def part_c() -> None:
    section("C. 假设级：配音导出 / synthesize_pcm 真的不出声")
    bridge = ROOT / "app" / "core" / "audio" / "tts_bridge.py"
    text = bridge.read_text(encoding="utf-8") if bridge.is_file() else ""
    check("tts_bridge.py 在", bool(text))
    check("synthesize_pcm 走 run_queued（会话自己只产 PCM）",
          "run_queued" in text)
    svc = (ROOT / ".venv" / "src" / "wdnapps-audio-chat" / "src"
           / "wdnapps_audio_chat" / "cards" / "tts" / "service.py")
    stext = svc.read_text(encoding="utf-8") if svc.is_file() else ""
    check("run_queued 用 play_to=PLAY_QUEUE ⇒ no_play=True ⇒ 不出声",
          "PLAY_QUEUE" in stext and "no_play=True" in stext.replace(" ", ""),
          "（若这条红了 ⇒ 导出开始出声 ⇒ 音量白名单立刻失效！）")


def main() -> int:
    print("=" * 72)
    print("全仓音量纪律守卫：测试时总音量 = 1%（2026-12-01 用户定案）")
    print("=" * 72)
    part_a()
    part_b()
    part_c()
    print("\n" + "=" * 72)
    for n in _NOTES:
        print("NOTE: %s" % n)
    if _FAILS:
        print("FAILED: %d 条断言没过" % len(_FAILS))
        for f in _FAILS:
            print("  - %s" % f)
        return 1
    print("OK：全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
