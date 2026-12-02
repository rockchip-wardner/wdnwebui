#!/usr/bin/env python3
"""证明「text_projection 多组合并投影」与「分组单独投影」数值等价。

背景
----
``Qwen3TTSDriver.build_prefill_embedding`` 过去要对 **4 组** token
分别调用 ``text_projection``（base 控制 token / role 头 / 首个内容
token / 尾部内容 token）。text_projection 的输入是**定长 512 行**
的 fp16 缓冲，所以哪怕这一组只有 1 个 token，跑的也是一整趟 512 行
前向（实测 ~31 ms）⇒ 每句固定白花 ~93 ms。

上游 ``text_projection_chunked_inference``（talker.cc:695-728）是
「按 512 分块 + 补零 + 只取有效行」—— 也就是说**输出第 i 行只依赖
输入第 i 行**。因此把 4 组拼成一次 512 行前向再切回来，数值上应当
完全一致。

本脚本用**真实的 text_projection 模型**在真机上验证这一点，并给出
两种写法的耗时对比。

用法::

    .venv/bin/python scripts/probe_tp_merge.py            # 默认文本
    .venv/bin/python scripts/probe_tp_merge.py --device-id 0003:31:00.0
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / ".venv" / "src" / "wdnai" / "src"))

from wdnai.backends.tts import (  # noqa: E402
    Qwen3TTSDriver,
    TTS_BOS_TOKEN_ID,
    TTS_EOS_TOKEN_ID,
    TTS_PAD_TOKEN_ID,
)

DEFAULT_MODEL_DIR = Path("/userdata/models/Qwen3-TTS")

ROLE_IDS = [151644, 77091, 198]  # <|im_start|> / assistant / \n


def build_groups(driver: Qwen3TTSDriver, text: str):
    """复刻 ``build_prefill_embedding``（streaming 模式）的 token 分组。"""
    assist_text = (
        "<|im_start|>assistant\n" + text + "<|im_end|>\n<|im_start|>assistant\n"
    )
    input_ids = driver._encode_text(assist_text)

    base_ids = [TTS_BOS_TOKEN_ID, TTS_EOS_TOKEN_ID, TTS_PAD_TOKEN_ID]
    first_id = input_ids[3] if len(input_ids) > 3 else 0
    trailing_ids = input_ids[4:max(4, len(input_ids) - 5)]

    groups = {
        "base": list(base_ids),
        "role": list(ROLE_IDS),
        "first": [first_id],
        "trailing": list(trailing_ids),
    }
    return groups, input_ids


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model-dir", default=str(DEFAULT_MODEL_DIR))
    ap.add_argument("--device-id", default="0003:31:00.0",
                    help="RK1828 PCIe 端点（npu1 = 0003:31:00.0）")
    ap.add_argument("--text", default="这是一段用来验证文本投影合并的中文测试句子。")
    ap.add_argument("--repeat", type=int, default=5)
    args = ap.parse_args()

    driver = Qwen3TTSDriver(
        model_dir=args.model_dir,
        target="rk1820",
        core_mask=0xff,
        device_id=args.device_id,
    )
    driver.load_resources()
    driver.init_text_projection()

    groups, input_ids = build_groups(driver, args.text)
    names = list(groups.keys())
    lists = [groups[n] for n in names]
    total = sum(len(g) for g in lists)
    print(f"\n[groups] {[(n, len(groups[n])) for n in names]} total={total}")
    print(f"[tokens] wrapped input_ids={len(input_ids)}")

    # ---- 1) 数值等价 ----
    merged = driver.text_projection_multi(lists)
    diffs = []
    for name, got in zip(names, merged):
        ref = driver.text_projection_chunked(groups[name])
        d = float(np.max(np.abs(ref.astype(np.float32) - got.astype(np.float32))))
        diffs.append((name, d, float(np.max(np.abs(ref.astype(np.float32))))))
    print("\n[equivalence] merged vs separate")
    for name, d, mag in diffs:
        print(f"  {name:9s} n={len(groups[name]):4d} "
              f"max_abs_diff={d:.6e}  max|ref|={mag:.4f}")

    # 顺序敏感吗？（把组打乱再比一次 ⇒ 若模型逐行独立，结果应不变）
    shuffled = [lists[i] for i in (1, 0, 3, 2)]
    merged2 = driver.text_projection_multi(shuffled)
    order_diff = max(
        float(np.max(np.abs(merged2[i].astype(np.float32)
                            - merged[j].astype(np.float32))))
        for i, j in ((0, 1), (1, 0), (2, 3), (3, 2))
    )
    print(f"  order-shuffle max_abs_diff={order_diff:.6e}")

    # ---- 2) 耗时对比 ----
    def time_separate():
        t0 = time.perf_counter()
        for g in lists:
            driver.text_projection_chunked(g)
        return time.perf_counter() - t0

    def time_merged():
        t0 = time.perf_counter()
        driver.text_projection_multi(lists)
        return time.perf_counter() - t0

    sep = [time_separate() for _ in range(args.repeat)]
    mrg = [time_merged() for _ in range(args.repeat)]
    sep.sort()
    mrg.sort()
    sep_med = sep[len(sep) // 2]
    mrg_med = mrg[len(mrg) // 2]
    print("\n[timing] median of %d" % args.repeat)
    print(f"  separate ({len(lists)} forwards): {sep_med * 1000:.1f} ms "
          f"(min {sep[0] * 1000:.1f} / max {sep[-1] * 1000:.1f})")
    print(f"  merged   (1 forward)         : {mrg_med * 1000:.1f} ms "
          f"(min {mrg[0] * 1000:.1f} / max {mrg[-1] * 1000:.1f})")
    print(f"  saved per sentence           : {(sep_med - mrg_med) * 1000:.1f} ms "
          f"({sep_med / mrg_med:.2f}x)")

    driver.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
