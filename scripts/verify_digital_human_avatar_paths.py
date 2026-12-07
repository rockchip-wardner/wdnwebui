#!/usr/bin/env python3
"""回归：数字人形象库的**目录解析** + 下载前的**目录校验**。

2026-12-04 踩坑：``wdnwebui.service`` 以 **root** 跑（``$HOME=/root``），
而 ``default_model_dir()`` 用 ``Path.home() / "models" / "Lite-Avatar"`` ⇒
解析成不存在的 ``/root/models/Lite-Avatar``（模型实际在 ``base.model_path``
= ``/userdata/models``）⇒ 本地形象一个都列不出来；官方形象库点「下载」则直接
在 ``tempfile.mkdtemp(dir=<root>/avatars)`` 上抛 ``[Errno 2]``。

覆盖
----
1. 模型目录走**全仓统一的模型根**（``WDNAI_MODELS_DIR`` → ``default_models_root()``），
   跟 ``$HOME`` 无关 —— 假 ``HOME`` 里就算有 ``models/Lite-Avatar`` 也不选它。
2. ``WDNAI_LITE_AVATAR_DIR`` 显式覆盖最高优先。
3. 模型目录不存在 ⇒ ``pull()`` **同步**抛 ``AvatarError``，且**不碰网络**。
4. 模型目录在、``avatars/`` 不在 ⇒ 建得出来（``mkdtemp`` 不再炸）。
5. 源码护栏：``_pull_worker`` 里 ``_ensure_root()`` 排在 ``mkdtemp`` 之前。

不占 NPU、不联网、不出声。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_FAILED: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> bool:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {label}")
    if not ok:
        if detail:
            print(f"       {detail}")
        _FAILED.append(label)
    return ok


def _env(**kv: str | None) -> None:
    """设 / 清环境变量（``None`` = 删掉）。"""
    for key, value in kv.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


from app.apps.digital_human.avatars import AvatarError, AvatarRegistry  # noqa: E402
from app.apps.digital_human.service import default_model_dir  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="dh-avatar-paths-"))
_SAVED = {k: os.environ.get(k) for k in
          ("HOME", "WDNAI_MODELS_DIR", "WDNAI_LITE_AVATAR_DIR")}

try:
    _models = _TMP / "models"
    _model_dir = _models / "Lite-Avatar"
    _model_dir.mkdir(parents=True)
    _home = _TMP / "home"
    (_home / "models" / "Lite-Avatar").mkdir(parents=True)  # 故意放一个「老布局」
    _custom = _TMP / "custom-avatar-dir"

    print("=== 1. 走全仓统一的模型根，跟 $HOME 无关 ===")
    _env(HOME=str(_home), WDNAI_MODELS_DIR=str(_models),
         WDNAI_LITE_AVATAR_DIR=None)
    got = default_model_dir()
    check(got == _model_dir,
          "HOME 下有 models/Lite-Avatar 也照样用模型根",
          f"期望 {_model_dir}，实际 {got}")

    print("=== 2. WDNAI_LITE_AVATAR_DIR 显式覆盖最高优先 ===")
    _env(WDNAI_LITE_AVATAR_DIR=str(_custom))
    got = default_model_dir()
    check(got == _custom, "显式环境变量优先", f"期望 {_custom}，实际 {got}")

    print("=== 3. 模型目录不存在 ⇒ pull() 同步报清楚，且不碰网络 ===")
    reg = AvatarRegistry(_TMP / "no-such-model")

    def _boom(*_a, **_kw):  # noqa: ANN002,ANN003
        raise AssertionError("pull() 不该在模型目录缺失时去查远端清单")

    reg.gallery_entry = _boom  # type: ignore[method-assign]
    try:
        reg.pull("P1VDRC-n9_aNgEwnLhTiJ-1w")
        check(False, "模型目录缺失 ⇒ pull() 抛 AvatarError", "没有报错")
    except AvatarError as exc:
        check("模型目录不存在" in str(exc),
              "模型目录缺失 ⇒ pull() 同步抛 AvatarError（文案看得懂）", str(exc))
    except AssertionError as exc:
        check(False, "模型目录缺失 ⇒ pull() 抛 AvatarError", str(exc))

    print("=== 4. 模型目录在、avatars/ 不在 ⇒ 建出来 ===")
    reg2 = AvatarRegistry(_model_dir)
    check(not reg2.root.exists(), "前提：avatars/ 还不存在")
    try:
        root = reg2._ensure_root()
        check(root == reg2.root and root.is_dir(),
              "_ensure_root() 建出 <模型目录>/avatars/", f"实际 {root}")
    except AvatarError as exc:
        check(False, "_ensure_root() 建出 <模型目录>/avatars/", str(exc))

    print("=== 5. 源码护栏：_pull_worker 里 _ensure_root() 在 mkdtemp 之前 ===")
    src = (ROOT / "app" / "apps" / "digital_human" / "avatars.py").read_text("utf-8")
    head = src.find("def _pull_worker")
    body = src[head:] if head >= 0 else ""
    i_ensure = body.find("self._ensure_root()")
    i_mkdtemp = body.find("tempfile.mkdtemp")
    check(head >= 0 and 0 <= i_ensure < i_mkdtemp,
          "_pull_worker 先 _ensure_root() 再 mkdtemp",
          f"_ensure_root@{i_ensure} mkdtemp@{i_mkdtemp}")
finally:
    for key, value in _SAVED.items():
        _env(**{key: value})
    shutil.rmtree(_TMP, ignore_errors=True)

print()
if _FAILED:
    print(f"❌ {len(_FAILED)} 项失败：")
    for label in _FAILED:
        print(f"  - {label}")
    raise SystemExit(1)
print("✅ 全部通过")
