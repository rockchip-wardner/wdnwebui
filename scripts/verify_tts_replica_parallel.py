#!/usr/bin/env python3
"""回归：配音导出「同卡第 2 份 TTS ⇒ 并行合成」（O1，2026-12-01）。

背景
----
配音导出的 TTS 段实测 191 s（3 分钟含音轨视频的**大头**，占 72%）。
⇒ 提速的第一招是「**同一个模型跑多份**」：每份 = 一个独立 worker 进程 =
**独立的 NPU 上下文** ⇒ **真能并行**（一个 worker 的 RPC 执行器是
``ThreadPoolExecutor(max_workers=1)`` ⇒ 单个 worker 同时只能跑一个推理）。

⇒ 这套要打通，缺一不可：

1. **模型包 manifest** 声明 ``max_replicas_per_card: 2``
   （缺省是 1 ⇒ 后端会 400「每张卡最多 1 份」）；
2. **registry 能指名「同卡的第几份」**（``SessionHandle.replica`` +
   ``get_session(..., replica=N)``）—— 否则分不清谁是「第 2 份」；
3. **``list_sessions`` 的顺序稳定**（同卡多份时按副本号排）—— 否则
   「线程 i 拿第 i 份」的对应关系会漂移 ⇒ 两个线程可能抢同一个 worker；
4. **``tts_bridge`` 暴露「会话池」** + ``synthesize_pcm`` 能**指定用
   哪一份** —— 否则并行无从谈起。

⚠️ **显存要算得过来**：单卡 5120 MB，TTS 一份 1900 MB ⇒ 2 份 = 3800 ≤
5120 ✓（**npu0 塞不下三个**：ASR 1600 + 翻译 2200 + TTS 1900 = 5700 >
5120 ⇒ 第 2 份**必须**落在 TTS 那一张卡上）。

⚠️ **manifest 有两份**：运行时那份（``<模型目录>/<model_id>.json``）与
出厂副本（``tools/worker_manifests/``）—— **运行时读的是前者** ⇒ 两份
都得改，否则「重装模型包」或「换机器」就又变回 1 份。

本脚本断言：

1. 两份 manifest 都声明了 ``max_replicas_per_card == 2``；
2. 显存算得过来（2 份 ≤ 单卡容量）；
3. ``SessionHandle`` 有 ``replica`` 字段，``get_session`` 收 ``replica``；
4. ``list_sessions`` 的排序键**含** ``replica``（顺序稳定）；
5. ``tts_bridge`` 有 ``tts_sessions()``，``synthesize_pcm`` 有
   ``session`` 形参。

用法::

    .venv/bin/python scripts/verify_tts_replica_parallel.py
"""
from __future__ import annotations

import inspect
import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

#: 单张 RK182X 协卡的显存（MB）—— 真机实测值。
CARD_MEMORY_MB = 5120

#: TTS 模型包目录（运行时 manifest 在这里）。
TTS_MODEL_DIR = "/userdata/models/Qwen3-TTS"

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


def _load(path: str):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as exc:  # noqa: BLE001
        print(f"  （读不到 {path}: {exc}）")
        return None


def part_manifest() -> None:
    print("\n[1] 两份 manifest 都声明了「每卡 2 份」")
    paths = [
        ("运行时（模型包里那份，**真跑的就是它**）",
         os.path.join(TTS_MODEL_DIR, "qwen3-tts.json")),
        ("出厂副本（tools/worker_manifests/）",
         os.path.join(REPO, "tools", "worker_manifests", "qwen3-tts.json")),
    ]
    for label, path in paths:
        man = _load(path)
        if man is None:
            check(f"{label}：manifest 存在", False, path)
            continue
        check(f"{label}：max_replicas_per_card == 2",
              man.get("max_replicas_per_card") == 2,
              f"实际 {man.get('max_replicas_per_card')}")
        check(f"{label}：仍是合法 manifest（capability 没丢）",
              "swcap_text_to_speech" in (man.get("capability_types") or []),
              str(man.get("capability_types")))

    # ---- 显存算得过来吗？ --------------------------------------------------
    man = _load(os.path.join(TTS_MODEL_DIR, "qwen3-tts.json")) or {}
    per = int(man.get("memory_estimate_mb") or 0)
    check("TTS 一份的显存估算还在（1900 MB）", per == 1900, f"实际 {per}")
    check(f"同卡 2 份放得下（2×{per} ≤ {CARD_MEMORY_MB}）",
          per * 2 <= CARD_MEMORY_MB,
          f"2×{per} = {per * 2} MB")
    # ⇒ npu0 放不下第三个（ASR + 翻译 + TTS）。
    check("npu0 塞不下三个（⇒ 第 2 份必须落在 TTS 那张卡）",
          1600 + 2200 + per > CARD_MEMORY_MB,
          f"1600+2200+{per} = {1600 + 2200 + per} MB")


def part_registry() -> None:
    print("\n[2] registry 能指名「同卡的第几份」")
    from app.core.compute.registry import ComputeRegistry, SessionHandle

    check("SessionHandle 有 replica 字段",
          "replica" in getattr(SessionHandle, "__dataclass_fields__", {}),
          str(list(getattr(SessionHandle, "__dataclass_fields__", {}))))
    params = inspect.signature(ComputeRegistry.get_session).parameters
    check("get_session 收 replica 参数", "replica" in params, str(list(params)))
    params = inspect.signature(
        ComputeRegistry.ensure_worker_for_model).parameters
    check("ensure_worker_for_model 收 replica 参数",
          "replica" in params, str(list(params)))

    src = open(os.path.join(REPO, "app", "core", "compute", "registry.py"),
               encoding="utf-8").read()
    # ⇒ 排序键必须**含** replica ⇒ 同卡多份时「第 2 份」稳定排在后面。
    check("list_sessions 的排序键含 replica（顺序稳定）",
          "i.npu_index,\n                                       i.replica"
          in src or "i.replica" in src, "")


def part_bridge() -> None:
    print("\n[3] tts_bridge 暴露「会话池」+ 可指定用哪一份")
    import app.core.audio.tts_bridge as bridge

    check("tts_bridge 有 tts_sessions()",
          hasattr(bridge, "tts_sessions"), "")
    params = inspect.signature(bridge.synthesize_pcm).parameters
    check("synthesize_pcm 有 session 形参", "session" in params,
          str(list(params)))
    src = open(os.path.join(REPO, "app", "core", "audio", "tts_bridge.py"),
               encoding="utf-8").read()
    check("synthesize_pcm 真的用了传进来的 session",
          "session if session is not None else get_session()" in src, "")


def main() -> int:
    print("=" * 72)
    print("配音导出：同卡第 2 份 TTS ⇒ 并行合成（O1）")
    print("=" * 72)
    part_manifest()
    part_registry()
    part_bridge()
    print("\n" + "=" * 72)
    print(f"通过 {_PASS} / 失败 {_FAIL}")
    print("=" * 72)
    if _FAIL:
        print("❌ 有断言没过")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
