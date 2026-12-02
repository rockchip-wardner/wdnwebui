#!/usr/bin/env python3
"""只读探针：打印 RK1828 每张卡的 **8 个 NPU 节点池** 的 total/free/used。

为什么需要它
------------
``rknn-smi info -t memory`` 只给「整卡」的总/空闲（5120 MB / 3177 MB），
**会掩盖真正的约束**：RK1828 的 DDR 在 runtime 眼里是 **8 个互相独立的
「节点池」**（每个 NPU 核一个，每池 614.5~639.5 MiB），核与核之间
**不能互相借用**。

⇒ 「还剩多少显存」必须**逐池**看：同卡第 2 份实例起不来，多半不是
总量不够，而是**某一个核的池**不够（2026-12-01 实测：Qwen3-TTS 的
第 2 份卡在 **0 号核**，差 5.31 MiB，而 1~7 号核还空着 208~389 MiB）。

参考：``docs/TTS_TWO_INSTANCES_ON_RK1828_REPORT.md``

用法::

    .venv/bin/python scripts/probe_rk1828_node_mem.py
    .venv/bin/python scripts/probe_rk1828_node_mem.py 0003:31:00.0

**只读**：只做 ``rknn3_init`` + ``rknn3_query(DEVICE_MEM_INFO)`` +
``rknn3_destroy``，**不加载任何模型、不占显存**。
"""
from __future__ import annotations

import argparse
import ctypes as C
from ctypes import POINTER, Structure, c_char_p, c_int, c_uint32, c_uint64

MiB = 1024.0 * 1024.0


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


def _load_lib() -> C.CDLL:
    lib = C.CDLL("librknn3_api.so")
    lib.rknn3_init.argtypes = [POINTER(c_uint64), POINTER(_InitExtend)]
    lib.rknn3_init.restype = c_int
    lib.rknn3_query.argtypes = [c_uint64, c_int, C.c_void_p, c_uint64]
    lib.rknn3_query.restype = c_int
    lib.rknn3_destroy.argtypes = [c_uint64]
    lib.rknn3_destroy.restype = c_int
    return lib


def _print_device(lib: C.CDLL, device_id: str) -> None:
    ctx = c_uint64(0)
    ext = _InitExtend(device_id=device_id.encode())
    ret = lib.rknn3_init(C.byref(ctx), C.byref(ext))
    if ret != 0:
        print(f"[{device_id}] rknn3_init 失败 ret={ret}")
        return
    try:
        info = _DevMemInfo()
        # 12 = RKNN3_QUERY_DEVICE_MEM_INFO
        ret = lib.rknn3_query(ctx, 12, C.byref(info), C.sizeof(info))
        if ret != 0:
            print(f"[{device_id}] 查询 DEVICE_MEM_INFO 失败 ret={ret}")
            return
        print(f"\n===== device {device_id} =====")
        print(f"node_num={info.node_num}  "
              f"sys_total={info.sys_total / MiB:.1f} MiB  "
              f"sys_free={info.sys_free / MiB:.1f} MiB")
        print("  node   total(MiB)   free(MiB)   used(MiB)")
        total_sum = 0.0
        for n in range(info.node_num):
            node = info.node_mem_info[n]
            total = node.total / MiB
            free = node.free / MiB
            total_sum += total
            print(f"   [{n}]   {total:9.2f}   {free:9.2f}   {total - free:9.2f}")
        print(f"  合计池容量 = {total_sum:.1f} MiB")
    finally:
        lib.rknn3_destroy(ctx)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "device_id", nargs="*",
        help="PCIe BDF（如 0003:31:00.0）；省略则打印两块卡",
    )
    args = parser.parse_args()
    devices = args.device_id or ["0001:11:00.0", "0003:31:00.0"]
    lib = _load_lib()
    for dev in devices:
        _print_device(lib, dev)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
