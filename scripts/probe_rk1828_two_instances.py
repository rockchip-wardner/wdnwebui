#!/usr/bin/env python3
"""复现「RK1828 同卡起第 2 份 Qwen3-TTS」并定位失败点。

背景
----
第 2 份 TTS 实例会在 **talker** 的 ``rknn3_model_init`` 阶段挂掉::

    E RKNNAPI: MODEL_SETUP fail, ack = ACK_FAIL, expect = ACK_SUCC!
    AssertionError: init talker runtime failed

本脚本按 **Qwen3TTSDriver 的真实加载顺序**（text_projection →
speech_decoder → code_predictor → talker，见
``wdnai/src/wdnai/backends/tts.py`` 的 ``init()``）在**同一个进程**里
依次加载 4 个模型，每步打印 8 个 NPU 节点池的剩余 ⇒ 直接看出
**是哪一步、哪个核**装不下。

**用 streaming 模式**（``rknn3_load_model_from_path(ctx, model, NULL)``）
⇒ **不需要 weight 文件** ⇒ 秒级完成；分配行为与真实加载一致
（已用 talker 真实 weight 交叉验证：逐核增量与 ``ALLOCATION_INFO`` 吻合）。

用法::

    # 现状复现（第 1 份在跑时，第 2 份在 talker 上失败）
    .venv/bin/python scripts/probe_rk1828_two_instances.py

    # 把 text_projection 挪到 3 号核 ⇒ 4 个模型全部加载成功
    .venv/bin/python scripts/probe_rk1828_two_instances.py 0x08,0xff,0xff,0xff

参考：``docs/TTS_TWO_INSTANCES_ON_RK1828_REPORT.md``

⚠️ 会**临时占用**卡上显存（跑完自动释放）⇒ 生产环境跑之前请确认
当前没有 TTS 任务在跑。
"""
from __future__ import annotations

import argparse
import ctypes as C
from ctypes import POINTER, Structure, c_char_p, c_int, c_int32, c_uint32, c_uint64, c_void_p

MiB = 1024.0 * 1024.0
MODEL_DIR = "/userdata/models/Qwen3-TTS"

#: 与 ``wdnai/src/wdnai/backends/tts.py`` 的 ``init()`` 顺序一致。
#: text_projection 的模型 core_number=1 ⇒ 掩码是**单核**（0x01~0x80）；
#: 其余三个模型必须跑满 8 核（runtime 拒绝子集掩码）。
DEFAULT_SEQ = [
    ("text_projection", 0x01),
    ("speech_decoder", 0xFF),
    ("code_predictor", 0xFF),
    ("talker", 0xFF),
]


class _NodeMem(Structure):
    _fields_ = [("total", c_uint64), ("free", c_uint64)]


class _DevMemInfo(Structure):
    _fields_ = [
        ("node_num", c_uint32),
        ("sys_total", c_uint64),
        ("sys_free", c_uint64),
        ("node_mem_info", _NodeMem * 128),
    ]


class _InitExtend(Structure):
    _fields_ = [("device_id", c_char_p), ("reserved", C.c_uint8 * 128)]


class _Config(Structure):
    _fields_ = [
        ("priority", c_int32),
        ("run_timeout", c_uint32),
        ("run_core_mask", c_uint32),
        ("user_mem_weight", C.c_uint8),
        ("user_mem_internal", C.c_uint8),
        ("user_sram", C.c_uint8),
        ("reserved", C.c_uint8 * 128),
    ]


def _load_lib() -> C.CDLL:
    lib = C.CDLL("librknn3_api.so")
    lib.rknn3_init.argtypes = [POINTER(c_uint64), POINTER(_InitExtend)]
    lib.rknn3_init.restype = c_int
    lib.rknn3_load_model_from_path.argtypes = [c_uint64, c_char_p, c_char_p]
    lib.rknn3_load_model_from_path.restype = c_int
    lib.rknn3_model_init.argtypes = [c_uint64, POINTER(_Config)]
    lib.rknn3_model_init.restype = c_int
    lib.rknn3_query.argtypes = [c_uint64, c_int, c_void_p, c_uint64]
    lib.rknn3_query.restype = c_int
    lib.rknn3_destroy.argtypes = [c_uint64]
    lib.rknn3_destroy.restype = c_int
    return lib


def _used_per_core(lib: C.CDLL, ctx: c_uint64) -> list[float]:
    info = _DevMemInfo()
    # 12 = RKNN3_QUERY_DEVICE_MEM_INFO
    if lib.rknn3_query(ctx, 12, C.byref(info), C.sizeof(info)) != 0:
        return []
    return [
        (info.node_mem_info[n].total - info.node_mem_info[n].free) / MiB
        for n in range(info.node_num)
    ]


def _show(lib: C.CDLL, ctx: c_uint64, tag: str) -> None:
    used = _used_per_core(lib, ctx)
    if not used:
        return
    print(f"  [{tag}] used/core = " + " ".join(f"{u:7.2f}" for u in used)
          + f"  | sum={sum(used):8.2f} MiB")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("device_id", nargs="?", default="0003:31:00.0",
                        help="PCIe BDF（默认 0003:31:00.0 = npu1）")
    parser.add_argument(
        "masks", nargs="?",
        help="4 个模型的 core_mask，逗号分隔（如 0x08,0xff,0xff,0xff）",
    )
    parser.add_argument("--model-dir", default=MODEL_DIR)
    args = parser.parse_args()

    seq = list(DEFAULT_SEQ)
    if args.masks:
        masks = [int(x, 0) for x in args.masks.split(",")]
        if len(masks) != len(seq):
            print(f"掩码数量应为 {len(seq)} 个")
            return 2
        seq = [(name, mask) for (name, _), mask in zip(seq, masks)]

    lib = _load_lib()
    print(f"device={args.device_id}  mode=streaming（不传 weight 文件）")
    print("masks: " + "  ".join(f"{n}=0x{m:x}" for n, m in seq))

    ctx = c_uint64(0)
    ext = _InitExtend(device_id=args.device_id.encode())
    if lib.rknn3_init(C.byref(ctx), C.byref(ext)) != 0:
        print("rknn3_init 失败")
        return 1

    alive: list[tuple[str, c_uint64]] = []
    failed = False
    try:
        _show(lib, ctx, "before")
        for name, mask in seq:
            model = f"{args.model_dir}/{name}.1828.rknn"
            mctx = c_uint64(0)
            mex = _InitExtend(device_id=args.device_id.encode())
            if lib.rknn3_init(C.byref(mctx), C.byref(mex)) != 0:
                print(f"[{name}] rknn3_init 失败")
                continue
            ret = lib.rknn3_load_model_from_path(mctx, model.encode(), None)
            if ret != 0:
                print(f"[{name}] load_model 失败 ret={ret}  <<<< FAIL")
                lib.rknn3_destroy(mctx)
                failed = True
                break
            cfg = _Config()
            cfg.run_core_mask = mask
            ret = lib.rknn3_model_init(mctx, C.byref(cfg))
            if ret != 0:
                print(f"[{name}] model_init 失败 ret={ret}  <<<< FAIL "
                      f"(core_mask=0x{mask:x})")
                _show(lib, ctx, f"after {name} FAIL")
                lib.rknn3_destroy(mctx)
                failed = True
                break
            alive.append((name, mctx))
            print(f"[{name}] model_init OK (core_mask=0x{mask:x})")
            _show(lib, ctx, f"after {name}")
    finally:
        print("\n-- teardown --")
        for name, mctx in alive:
            lib.rknn3_destroy(mctx)
            print(f"destroyed {name}")
        _show(lib, ctx, "after teardown")
        lib.rknn3_destroy(ctx)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
