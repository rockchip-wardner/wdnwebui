#!/usr/bin/env python3
"""回归：**不许**用远端实例算用户的数据（2026-12-01 用户定案 · 全仓适用）。

背景
----
用户定案：**不动、不用远端设备的服务** ⇒ 本机的功能**不许**把活甩给
对端板子（哪怕对端更快）。

起因是「视频目标定位」卡：它的 **frame infer 路径**原来调
``registry.get_session(capability)`` ⇒ 默认**会**回退到 LAN peer
⇒ **用户的摄像头画面被逐帧发到别的板子上算**。

⇒ 2026-12-01 起，**全仓**凡是「要把用户的数据送进模型」的地方都统一
``include_remote=False``。送出去的数据包括：**视频帧**（视觉定位 / 深度
估计 / 内容检索 / 视频目标检测 / 微信视频检索）、**麦克风音频**（ASR /
音频分析 / omni / 微信 / USB HID 助手）、**图片**（图像编辑 / 图像生成）、
**聊天与待审文本**（文本对话 / 内容审核 / 微信对话）、**译文**
（NPU 翻译）。

⇒ 本机没有**正在运行**的对应模型 ⇒ **报错**（文案会说清「本机没跑；
远端有，但按规则不用；本机已装 X，去算力页启用即可」——
见 ``registry._disabled_reason``）。

本脚本**不占 NPU**、不碰真机：

  A 注册表层 —— 只有远端实例时，只许本机 ⇒ 抛错 + 文案说清；
                默认行为（``include_remote=True``）**不变**；
                本机远端都没有时 ⇒ 文案**不许**提「远端」。
  B detector 层 —— 行为级：只有远端实例时 ``_infer_sync`` **返回 disabled
                事件**，且**从不**碰远端 session；三个分支都带着
                ``include_remote=False``。
  C 源码级护栏 —— ``detector_base`` 里每个 ``get_session*`` 都带
                ``include_remote=False``（防重构改回去）。
  D **全仓护栏** —— ``app/`` 与**所有**插件仓里，凡是 registry 的
                ``get_session`` / ``get_session_for_model`` /
                ``list_sessions`` 都**必须**显式带 ``include_remote=False``
                （只有 TTS 单例那几处例外，见 ``_ALLOWED_NO_FLAG``）。

用法::

    .venv/bin/python scripts/verify_local_only.py
"""
from __future__ import annotations

import inspect
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

#: 视觉定位用的 capability（``LocatorDoc`` ⇒ ``swcap_vision_grounding``）。
CAP_GROUNDING = "swcap_vision_grounding"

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


# --------------------------------------------------------------------------- #
# A. 注册表层
# --------------------------------------------------------------------------- #
def _fake_instance(model_id: str, source: str, caps: list[str]):
    """造一个 ``ModelInstance``（不 spawn 任何进程）。"""
    from app.core.compute.registry import ModelInstance

    return ModelInstance(
        key=(-1, model_id, source, 0),
        npu_index=1,
        model_id=model_id,
        capability_types=list(caps),
        status="running",
        rpc_session_proxy=object(),       # 非 None ⇒ list_sessions 认它
        _source=source,
        _peer_pid=4242,
    )


def _registry_with(instances):
    from app.core.compute.registry import ComputeRegistry

    reg = ComputeRegistry()
    for inst in instances:
        reg._instances[inst.key] = inst
    return reg


def part_registry() -> None:
    print("\n[A] 注册表层：只许本机 ⇒ 抛错 + 文案说清")
    from app.core.compute.registry import ComputeRegistry

    params = inspect.signature(ComputeRegistry.get_session).parameters
    check("get_session 收 include_remote 参数",
          "include_remote" in params, str(list(params)))
    params = inspect.signature(
        ComputeRegistry.get_session_for_model).parameters
    check("get_session_for_model 收 include_remote 参数",
          "include_remote" in params, str(list(params)))

    remote = _fake_instance("LocateAnything-3b", "adopted", [CAP_GROUNDING])
    reg = _registry_with([remote])

    # A1 —— 只许本机 ⇒ 必须抛错（**不许**返回远端句柄）。
    raised = None
    sess = None
    try:
        sess = reg.get_session(CAP_GROUNDING, include_remote=False)
    except RuntimeError as exc:
        raised = exc
    check("只许本机 ⇒ get_session 抛 RuntimeError",
          raised is not None, f"却返回了 {sess!r}")
    msg = str(raised or "")
    check("错误文案说清「本机没有」", "本机没有" in msg, msg)
    check("错误文案说清「远端有，但按规则不用」",
          "远端有" in msg and "不使用远端实例" in msg, msg)

    # A2 —— 默认行为**不变**：别的调用方仍然能拿到远端（老行为）。
    got = reg.get_session(CAP_GROUNDING)
    check("默认（include_remote=True）仍然返回远端（其它调用方行为不变）",
          got is not None, str(got))

    # A3 —— get_session_for_model 同样受开关约束。
    raised2 = None
    try:
        reg.get_session_for_model(CAP_GROUNDING, "LocateAnything-3b",
                                   include_remote=False)
    except RuntimeError as exc:
        raised2 = exc
    check("只许本机 ⇒ get_session_for_model 也抛 RuntimeError",
          raised2 is not None, "")
    check("get_session_for_model 的文案也提到远端",
          "远端有" in str(raised2 or ""), str(raised2))
    got2 = reg.get_session_for_model(CAP_GROUNDING, "LocateAnything-3b")
    check("默认（include_remote=True）仍然能指名远端模型",
          got2 is not None, str(got2))

    # A4 —— 本机远端都没有时 ⇒ 文案**不许**提「远端」（别误导人）。
    empty = _registry_with([])
    raised3 = None
    try:
        empty.get_session(CAP_GROUNDING, include_remote=False)
    except RuntimeError as exc:
        raised3 = exc
    msg3 = str(raised3 or "")
    check("本机也没有远端 ⇒ 文案只说「功能未启用」",
          "功能未启用" in msg3 and "远端有" not in msg3, msg3)


# --------------------------------------------------------------------------- #
# B. detector 层（行为级）
# --------------------------------------------------------------------------- #
class _FakeRemoteSession:
    """远端 session —— 一旦被 ``respond`` 调到就说明**帧发出去了**。"""

    def __init__(self) -> None:
        self.respond_calls = 0
        self.reset_calls = 0

    def respond(self, *a, **kw):  # pragma: no cover —— 不该被调到
        self.respond_calls += 1
        raise AssertionError("远端 session 被调用了 ⇒ 帧发到对端了！")

    def reset(self, *a, **kw):
        self.reset_calls += 1


class _FakeRegistry:
    """只认「本机」——模拟「本机没有、远端有」的真实情形。"""

    def __init__(self, remote_sess) -> None:
        self.remote = remote_sess
        self.calls: list[tuple] = []

    def get_session(self, capability_type, npu_index=None, replica=None,
                    include_remote=True):
        self.calls.append(("get_session", capability_type, include_remote))
        if include_remote:
            return self.remote
        raise RuntimeError(
            f"功能未启用: {capability_type}（本机没有该模型；远端有 1 个"
            f"（LocateAnything-3b），但按规则**不使用远端实例**）")

    def get_session_for_model(self, capability_type, model_id,
                              npu_index=None, include_remote=True):
        self.calls.append(("get_session_for_model", capability_type,
                           include_remote))
        if include_remote:
            return self.remote
        raise RuntimeError(
            f"功能未启用: {capability_type}（本机没有该模型；远端有 1 个"
            f"（{model_id}），但按规则**不使用远端实例**）")

    def pending_models_for_capability(self, capability_type):
        return []

    def list_with_source(self):
        return []


class LocatorDoc:
    """占位 schema —— 名字**必须**是 ``LocatorDoc`` ⇒ capability 才是
    ``swcap_vision_grounding``（``detector_base._required_capability``
    按类名分流）。"""


def _make_detector():
    from app.core.llm.detector_base import WdnaiDetector

    return WdnaiDetector(generating_cls=lambda: LocatorDoc)


def part_detector() -> None:
    print("\n[B] detector 层：只有远端实例 ⇒ 拒绝推理，帧不外发")
    import numpy as np

    import app.core.compute.registry as reg_mod
    from app.core.llm.detector_base import WdnaiDetector

    remote = _FakeRemoteSession()
    fake = _FakeRegistry(remote)
    orig_get_registry = reg_mod.get_registry
    reg_mod.get_registry = lambda: fake
    try:
        det = _make_detector()

        # B1 —— 默认分支（自动挑实例）。
        events = det._infer_sync(np.zeros((4, 4, 3), dtype=np.uint8),
                                 "找红色衣服的人")
        check("只有远端实例 ⇒ 返回了事件", bool(events), "")
        check("事件被标成 disabled（不是静默用远端）",
              bool(events) and events[0].level == "disabled",
              str(events[0].level) if events else "")
        check("事件文案说清了原因",
              bool(events) and "不使用远端实例" in (events[0].text or ""),
              events[0].text if events else "")
        check("**远端 session 一次都没被调用**（帧没发过去）",
              remote.respond_calls == 0, str(remote.respond_calls))

        # B2 —— 解析时必须带 include_remote=False。
        check("解析 session 时带了 include_remote=False",
              any(c[2] is False for c in fake.calls), str(fake.calls))

        # B3 —— 钉死实例（pin）分支。
        fake.calls.clear()
        det._infer_sync(np.zeros((4, 4, 3), dtype=np.uint8), "找蓝色的人",
                        pin=("LocateAnything-3b", 1))
        check("pin 分支也带 include_remote=False",
              any(c[0] == "get_session_for_model" and c[2] is False
                  for c in fake.calls), str(fake.calls))
        check("pin 分支也没碰到远端 session",
              remote.respond_calls == 0, str(remote.respond_calls))

        # B4 —— 钉死 model_id 分支。
        fake.calls.clear()
        det._chosen_model_id = "LocateAnything-3b"
        det._infer_sync(np.zeros((4, 4, 3), dtype=np.uint8), "找绿色的人")
        check("chosen_model_id 分支也带 include_remote=False",
              any(c[0] == "get_session_for_model" and c[2] is False
                  for c in fake.calls), str(fake.calls))
        det._chosen_model_id = ""

        # B5 —— snapshot() 的就绪探针也要只认本机（否则页面说「就绪」
        #      然后每帧失败）。
        snap = det.snapshot()
        check("snapshot 的 session_ready 为 False（本机没有）",
              snap.get("session_ready") is False, str(snap.get("session_ready")))
        check("snapshot 的 init_error 说清「远端有但不用」",
              "不使用远端实例" in (snap.get("init_error") or ""),
              str(snap.get("init_error")))
        check("snapshot 也没有去查远端",
              all(c[2] is False for c in fake.calls if c[0] == "get_session"),
              str(fake.calls))
    finally:
        reg_mod.get_registry = orig_get_registry


# --------------------------------------------------------------------------- #
# C. 源码级护栏
# --------------------------------------------------------------------------- #
def part_source() -> None:
    print("\n[C] 源码级护栏：三处都带着 include_remote=False")
    import ast

    path = os.path.join(REPO, "app", "core", "llm", "detector_base.py")
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)

    # 找出 WdnaiDetector 类
    cls = None
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "WdnaiDetector":
            cls = node
            break
    check("找得到 WdnaiDetector 类", cls is not None, "")
    if cls is None:
        return

    def _calls(fn):
        """这个函数里所有 ``get_session*`` 调用。

        ⚠️ **只认「方法调用」**（``registry.get_session(...)``）——
        ``detector_base`` 里还有一个 **裸函数** ``get_session()``
        （来自 ``app.core.audio.tts_bridge``，TTS 会话）⇒ 那是**另一个
        API**，跟本机/远端无关 ⇒ 不能混进来。
        """
        out = []
        for node in ast.walk(fn):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "attr", None)
            if name in ("get_session", "get_session_for_model"):
                out.append((name, node))
        return out

    def _has_local_only(node) -> bool:
        for kw in node.keywords:
            if kw.arg == "include_remote":
                return isinstance(kw.value, ast.Constant) and kw.value.value is False
        return False

    # 三处：真发帧的 / 就绪探针 / 点开始。
    for fname, why in (("_infer_sync", "frame infer（真发帧的地方）"),
                       ("snapshot", "就绪探针"),
                       ("start", "点「开始」时的校验")):
        fn = None
        for node in cls.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and node.name == fname:
                fn = node
                break
        if fn is None:
            check(f"{why}：找得到 {fname}()", False, "")
            continue
        calls = _calls(fn)
        check(f"{why}：{fname}() 里确实调了 get_session*",
              bool(calls), "")
        bad = [n for n, node in calls if not _has_local_only(node)]
        check(f"{why}：{fname}() 的**每个** get_session* 都带 "
              f"include_remote=False",
              not bad, f"{len(bad)} 个漏了")

    # 另外兜底：整个文件里 get_session* 的调用点都必须带开关（防止
    # 以后新增调用点忘了加）。
    all_calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "attr", None)
            if name in ("get_session", "get_session_for_model"):
                all_calls.append(node)
    bad_all = [n for n in all_calls if not _has_local_only(n)]
    check("detector_base 里**所有** get_session* 调用都带 "
          "include_remote=False",
          not bad_all,
          f"{len(bad_all)}/{len(all_calls)} 个漏了")


# --------------------------------------------------------------------------- #
# D. 全仓护栏
# --------------------------------------------------------------------------- #
#: 允许**不带** ``include_remote=False`` 的少数几处 —— 全都是
#: **TTS 单例**（``tts_bridge.get_session()`` / 插件的 ``mod.get_session()``），
#: 它们**不是** registry 的调用 ⇒ 解析在 ``TtsSession._resolve_session()``
#: 里 ⇒ 那里已经是 ``include_remote=False`` ⇒ 安全。
#:
#: ⇒ 这里用「精确的源码片段」匹配 ⇒ 新增调用点不会自动进白名单。
_ALLOWED_NO_FLAG = (
    ("app/core/audio/tts_bridge.py", "mod.get_session()"),
    ("app/apps/digital_human/service.py", "tts_bridge.get_session()"),
)


def _plugin_roots() -> list[str]:
    """所有插件仓的 ``src/`` 目录（``.venv/src/*/src``）。"""
    import glob
    roots = sorted(glob.glob(os.path.join(REPO, ".venv", "src", "*", "src")))
    return roots


def _scan_tree(root: str) -> list[tuple]:
    """扫一个目录树，返回「没带开关」的 registry session 解析点。"""
    import ast

    bad = []
    for dirpath, _, files in os.walk(root):
        if "__pycache__" in dirpath:
            continue
        for fn in sorted(files):
            if not fn.endswith(".py"):
                continue
            path = os.path.join(dirpath, fn)
            try:
                src = open(path, encoding="utf-8").read()
                tree = ast.parse(src)
            except Exception:  # noqa: BLE001 — 扫不到就跳过，不误伤
                continue
            rel = os.path.relpath(path, REPO)
            lines = src.splitlines()
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = getattr(func, "attr", None)
                if name not in ("get_session", "get_session_for_model",
                                "list_sessions"):
                    continue
                has_flag = False
                for kw in node.keywords:
                    if kw.arg == "include_remote":
                        has_flag = (isinstance(kw.value, ast.Constant)
                                    and kw.value.value is False)
                if has_flag:
                    continue
                # ⚠️ **registry 自己的实现**（``self.list_sessions(...)``）——
                # 那就是「开关」本身的实现处 ⇒ 内部当然要显式传
                # ``include_remote=...``（有的传变量、有的故意传 True 去
                # 找远端好写提示文案）⇒ 不算漏网。
                if rel.replace(os.sep, "/").endswith(
                        "app/core/compute/registry.py") \
                        and isinstance(func, ast.Attribute) \
                        and getattr(func.value, "id", None) == "self" \
                        and name == "list_sessions":
                    continue
                # 白名单：TTS 单例
                snippet = lines[node.lineno - 1].strip()
                if any(rel.endswith(ar[0]) and ar[1] in snippet
                       for ar in _ALLOWED_NO_FLAG):
                    continue
                bad.append((rel, node.lineno, name, snippet))
    return bad


def part_repo_guard() -> None:
    print("\n[D] 全仓护栏：registry 的 session 解析必须带 "
          "include_remote=False")
    roots = [os.path.join(REPO, "app")] + _plugin_roots()
    total_bad = []
    for root in roots:
        rel_root = os.path.relpath(root, REPO)
        bad = _scan_tree(root)
        total_bad.extend(bad)
        label = ("宿主 app/" if rel_root == "app"
                 else rel_root.replace(".venv/src/", "插件 "))
        check(f"{label}：没有「不带开关」的 session 解析",
              not bad,
              "\n".join(f"      {p}:{ln}  {n}\n        {t}"
                        for p, ln, n, t in bad[:8]))
    check(f"全仓合计 {len(total_bad)} 处漏网", not total_bad,
          str(len(total_bad)))

    # 白名单本身也别悄悄变多（新增例外必须有人想清楚）。
    check(f"白名单仍只有 {len(_ALLOWED_NO_FLAG)} 条（TTS 单例）",
          len(_ALLOWED_NO_FLAG) == 2, str(_ALLOWED_NO_FLAG))


def main() -> int:
    print("=" * 72)
    print("禁止使用远端实例算用户的数据（2026-12-01）")
    print("=" * 72)
    part_registry()
    part_detector()
    part_source()
    part_repo_guard()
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
