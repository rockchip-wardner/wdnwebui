"""System monitor endpoint.

Returns CPU/memory usage (via psutil), per-thermal-zone temperature read
from sysfs, and per-device NPU telemetry. NPU data is read through the
``wdnai.RknnSmi`` ctypes shim (``/usr/lib/librknnsmi.so``) — the same
C ABI the ``rknn-smi`` CLI uses, but in-process so we don't fork a
subprocess for every poll. The legacy `rknn-smi info` table parser is
kept for fallback (e.g. very old targets where the SO isn't shipped)
but is no longer the default.

Service must run as root (or with sudo) so the NPU driver's sysfs/BAR
interface and ``/sys/class/thermal/`` are readable, AND so the
``/tmp/rknnsmi.lock`` flock taken by ``librknnsmi.so``'s ``init`` can
be acquired (the lock file is created 0666 but ``flock`` against a
file the process can't write fails with EACCES on some kernels).
"""
from __future__ import annotations

import asyncio
import glob
import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from datetime import datetime, timezone
from pathlib import Path

import psutil
from fastapi import APIRouter

from app.core.compute import cards as cards_mod

router = APIRouter(tags=["system-monitor"])

# 旧 fallback 路径：``rknn-smi info`` 子进程。默认不再走，保留是因为
# 极少数目标（如 5.10 BSP 之前不带 librknnsmi.so 的镜像）仍然只能靠
# CLI 拿数。前端永远看到相同 shape 的 JSON。
_RKNNSMI_BIN = "rknn-smi"
_RKNNSMI_TIMEOUT_S = 5

# ---------------------------------------------------------------------------
# SMI 采集：专用线程池 + 超时
#
# ``librknnsmi.so`` 的设备级命令是**没有内部超时**的 ctypes 调用 —— 对不
# 响应的设备永久阻塞在 C 层。实测（2026-11-03）远程 ETH NPU 上
# ``rknnsmi_get_device_info(2)`` 永不返回；若它跑在 ``asyncio.to_thread``
# 里就会漏掉 event loop 的默认线程池（上限 12），几十秒内把全站的
# ``to_thread`` 一起堵死。所以：专用池（不占全站）+ 整体超时（端点照常
# 返回降级结果）。真正的修复是别对不响应的设备发命令 —— 见 _smi_is_remote。
# ---------------------------------------------------------------------------
_NPU_SMI_POOL_WORKERS = 2
_NPU_SMI_TIMEOUT_S = 8.0
_NPU_SMI_POOL: Optional[ThreadPoolExecutor] = None

#: 熔断时长（秒）：超时后这段时间内不再提交新的 SMI 采集。卡在 C 层的
#: 线程杀不掉，专用池的 worker 被占住后再提交只会排队白等一轮超时。
_NPU_SMI_TRIP_S = 30.0
_npu_smi_trip_until: float = 0.0


def _npu_smi_pool() -> ThreadPoolExecutor:
    """SMI 采集专用线程池（懒建，进程内单例）。

    不用 ``asyncio.to_thread``：那个走 event loop 的默认 executor，与全站
    共享，SMI 卡死会把默认池吃光。
    """
    global _NPU_SMI_POOL
    if _NPU_SMI_POOL is None:
        _NPU_SMI_POOL = ThreadPoolExecutor(
            max_workers=_NPU_SMI_POOL_WORKERS,
            thread_name_prefix="npu-smi",
        )
    return _NPU_SMI_POOL


def _smi_is_remote(mode: Optional[str]) -> bool:
    """SMI 设备是不是**远程**（ETH）设备。

    ``get_device_list()`` 的 ``mode`` 对应 ``NSMI_COMM_MODE``：pcie / usb /
    eth。ETH 是经网口（``ip:port``）接入的**另一台** RK 板的 NPU —— RKNN
    驱动侧照样能用它跑模型，但 SMI 的设备级命令要过通道问对端 EP 固件要
    遥测，对端不应答时永不返回。所以 ETH 设备一律不发 SMI 命令。
    """
    return (mode or "").strip().lower() == "eth"


def _local_pcie_ep_count() -> int:
    """本机 PCIe EP（RK1828）协卡数 = ``/dev/pcie-rkep-*`` 的节点数。

    NSMI 的 ``device_list`` 顺序是 **[PCIe × N] + [USB × M] + [ETH × K]**
    （C 库里 rk_nsmi 的 init 顺序就是 pcie → usb → eth）。本机实测：

        slot 0  mode=0x0      → 0001:11:00.0   （PCIe，本机）
        slot 1  mode=0x10001  → 0003:31:00.0   （PCIe，本机）
        slot 2  mode=0x20002  → 0004:41:00.0   （PCIe，本机）
        slot 3  mode=0x3      → ETH peer      ← **不是本机卡**

    那段 ETH 是 **mdns 发现的对端机器**（``/tmp/rk-mdns.ini`` 里的 IP），
    不是本机协卡。对它发 NSMI 命令有两个后果（2026-11-03 实测）：

    * 对端不应答时**永久阻塞**（``nsmi_eth.c`` 的 socket 没有超时）；
    * 对端应答时回的是**垃圾**（``received error status 344100``、
      ``Data size exceeds max allowed size: 28 > 4``）—— 之前把这种垃圾
      当温度读出来过（显示成 59℃）。

    所以：**只探前 N 个槽位**，N = 本机 rkep 字符设备数（N 和 NSMI 的
    PCIe 槽位数一致 —— 两者来自同一套 PCIe 枚举）。

    判据为什么不用 mode：``get_device_list()`` 的 mode 字段跟这个库的版本
    对不上（PCIe 设备填的是 ``0`` / ``0x10001`` / ``0x20002``，不是
    ``CommMode.PCIE == 0``；ETH 填 ``0x3``，而枚举里根本没有 3）——
    ``_smi_is_remote`` 按 ``mode == "eth"`` 判，**认不出 0x3 这一种**。
    """
    try:
        return len(glob.glob("/dev/pcie-rkep-*"))
    except Exception:  # noqa: BLE001
        return 0


# NPU 遥测是慢变量（温度/功耗/显存），而一轮 SMI 实测 3~5s —— 前端 3s
# 轮询不该每次都真采。10s TTL 缓存；降级结果也缓存，免得每轮再等超时。
_NPU_CACHE_TTL_S = 10.0
_npu_cache: Optional[dict] = None
_npu_cache_ts: float = 0.0
_npu_bg_refresh_running: bool = False


async def _bg_refresh_npu() -> None:
    global _npu_bg_refresh_running
    try:
        await _collect_npu()
    except Exception:  # noqa: BLE001
        pass
    finally:
        _npu_bg_refresh_running = False


def get_cluster_telemetry_nonblocking() -> dict:
    """Compact SoC memory + cached NPU telemetry for ``GET /api/cluster/state``.

    Never blocks on SMI probing: returns the last cached NPU snapshot
    immediately and schedules at most one background refresh when stale.
    """
    global _npu_bg_refresh_running
    mem = {}
    try:
        vm = psutil.virtual_memory()
        mem = {
            "total_mb": round(vm.total / 1024 / 1024, 1),
            "used_mb": round(vm.used / 1024 / 1024, 1),
            "percent": round(vm.percent, 1),
        }
    except Exception:  # noqa: BLE001
        pass

    stale = _npu_cache is None or (time.time() - _npu_cache_ts >= _NPU_CACHE_TTL_S)
    if stale and not _npu_bg_refresh_running:
        try:
            loop = asyncio.get_running_loop()
            _npu_bg_refresh_running = True
            loop.create_task(_bg_refresh_npu())
        except RuntimeError:
            pass

    npu_out: dict = {"available": False, "devices": []}
    if isinstance(_npu_cache, dict):
        devs = []
        for d in (_npu_cache.get("devices") or []):
            devs.append({
                "index": d.get("index"),
                "id": d.get("id"),
                "bus_id": d.get("bus_id"),
                "status": d.get("status"),
                "temp_c": d.get("temp_c"),
                "power_mw": d.get("power_mw"),
                "npu_percent": d.get("npu_percent"),
                "mem_used_mb": d.get("mem_used_mb"),
                "mem_total_mb": d.get("mem_total_mb"),
            })
        npu_out = {
            "available": bool(_npu_cache.get("available")),
            "reason": _npu_cache.get("reason") or "",
            "devices": devs,
        }
    return {
        "memory": mem,
        "npu": npu_out,
    }

#: 温度这条路通不通：index → (通吗, 记下时刻)。
#:
#: SDK 的回退（设备级 → chip 级）只在 **chip 级成功** 时才记住「设备级
#: 不通」；chip 级也失败（EP 完全不应答）时它每次都重发设备级温度命令
#: → C 层每轮每卡刷一行 ERROR。这层记忆必须宿主自己兜。
_TEMP_STATE: dict[int, tuple[bool, float]] = {}
_TEMP_STATE_TTL_S = 120.0

#: 「PCIe 相关命令全灭」时的静默期（秒）。
#:
#: EP 不应答时每条命令要等 ~110ms 超时，一轮探测下来 C 层会刷十几行
#: ERROR（每 10s 一轮 → ~100 行/分钟）。这段静默期里**一个命令都不发**
#: —— 没有调用 = 没有 C 层 ERROR（那行 ERROR 是 librknnsmi.so 直接写
#: stderr 的，宿主侧限流限不住）。
_SMI_QUIET_UNTIL: float = 0.0
_SMI_QUIET_TTL_S = 60.0

_BLOCK_SEP = re.compile(r"^\+[-=]+\+\s*$", re.MULTILINE)
_THERMAL_ROOT = Path("/sys/class/thermal")
_THERMAL_NAME_OVERRIDES = {
    "soc-thermal":      "SoC",
    "bigcore0-thermal": "大核 0",
    "bigcore1-thermal": "大核 1",
    "littlecore-thermal": "小核",
    "center-thermal":   "中心",
    "gpu-thermal":      "GPU",
    "npu-thermal":      "NPU",
    "cpu-thermal":      "CPU",
    "cpu0-thermal":     "CPU 0",
    "cpu1-thermal":     "CPU 1",
    "x86_pkg_temp":     "x86 整包",
}
_SKIP_THERMAL_TYPES = {"acpitz", "acpi"}

# ---------------------------------------------------------------------------
# NPU 温度 / 功耗读取
#
# RK1828（RK3588 + PCIe AI 协处理器板）上，**设备级** SMI 命令要过 PCIe
# 通道问 EP 固件要遥测，而这块固件**不应答** —— rknn-smi 先打
#   [ERROR] [nsmi_pcie.c:651] Receive error, command: 12   （温度）
#   [ERROR] [nsmi_pcie.c:651] Receive error, command: 7    （功耗）
# 然后 rknnsmi_get_device_temperature() 直接返回 -1（GENERIC）。
# 前端于是永远拿不到 NPU 温度（卡片上温度恒为空），journal 里每 3 秒
# 刷一屏 ERROR。
#
# 实测（2026-10-24，本机双 RK1828 板）：
#   rknnsmi_get_device_temperature(0) → 必失败（RknnSmiCallError GENERIC）
#   rknnsmi_get_chip_temperature(0,0)  → 成功，raw = 43 / 45
#   rknn-smi info CLI                   → Temp(C) 40 / 42（CLI 走的就是 chip 级）
#   rknnsmi_get_device_power(0)        → PCIe 失败，但**库内部**回退到板级
#                                        INA226（hwmon）→ 仍返回 ~5300 mW
#
# **设备级→chip 级的回退已经由 wdnai 承担**（RknnSmi.get_device_temperature
# 失败时自动回退，并记住该卡设备级不通 → 后续不再触发注定失败的 PCIe
# 命令）。所以本仓这里就是一次普通调用，不需要自己猜单位、不需要自己
# 实现「设备级 / chip 级」这层平台语义。
#
# 功耗那边 wdnai 没法兜：设备级功耗命令（cmd 7）同样过不去 PCIe，库内部
# 回退到板级 INA226（hwmon）——**值是对的**（两张卡读到的是同一路板级
# 传感器，本来就不是逐卡功率），但每次调用都会先打一行 C 层的
# "Receive error, command: 7"。功耗是慢变量，缓存几个轮询周期即可。
# ---------------------------------------------------------------------------
_POWER_CACHE: dict[int, tuple[float, float]] = {}   # index → (mW, 取值时刻)
_POWER_TTL_S = 30.0                           # 慢变量；tooltip 显示，30s 足够新鲜


def _read_temp_c(smi, idx: int) -> Optional[float]:
    """读 NPU 温度（°C），并记住「这条路通不通」。

    「不通」就在 :data:`_TEMP_STATE_TTL_S` 内**不再发温度命令**（返回 None，
    前端显示空即可）—— 这不是软件兜底，是「不查一条注定失败的命令」。
    """
    now = time.time()
    hit = _TEMP_STATE.get(idx)
    if hit is not None and now - hit[1] < _TEMP_STATE_TTL_S and not hit[0]:
        # 这条路不通 → TTL 内**不再发温度命令**（不发 = C 层不打 ERROR）
        return None
    try:
        val = smi.get_device_temperature(idx)
    except Exception as e:  # noqa: BLE001
        _smi_warn_once(
            f"device_temp:{idx}",
            "rknnsmi get_device_temperature(%d) failed: %s: %s",
            idx, type(e).__name__, e,
        )
        _TEMP_STATE[idx] = (False, now)
        return None
    _TEMP_STATE[idx] = (True, now)
    return float(val)


def _read_power_mw(smi, idx: int) -> Optional[float]:
    """读 NPU 功耗（mW），带短 TTL 缓存。

    设备级功耗命令（cmd 7）在这块固件上同样过不去 PCIe，rknn-smi 库内部
    会回退到板级 INA226（hwmon）——**值是对的**（注意两张卡读到的是同一路
    板级传感器，本来就不是逐卡功率），但每次调用都会先打一行 C 层的
    "Receive error, command: 7"。功耗是慢变量，缓存几个轮询周期即可。
    """
    import logging

    now = time.time()
    hit = _POWER_CACHE.get(idx)
    if hit is not None and now - hit[1] < _POWER_TTL_S:
        return hit[0]
    try:
        val = smi.get_device_power(idx)
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).debug(
            "rknnsmi get_device_power(%d) failed: %s: %s",
            idx, type(e).__name__, e)
        return None
    if val is None:
        return None
    val = float(val)
    _POWER_CACHE[idx] = (val, now)
    return val


# ---------------------------------------------------------------------------
# 失败日志限流
#
# PCIe 链路偶尔会进入一段坏状态（典型触发：NPU 被 SIGTERM 打断、卡复位），
# 此时一整轮 SMI 查询会集体失败（get_memory_info / get_chip_health /
# get_chip_list …，ret=-1 / -8）。这类失败**自己会恢复**，但前端每 3 秒
# 轮询一次，逐次记 WARNING 就是刷屏。
#
# 所以同一个 (操作, 设备) 的失败最多每 _SMI_WARN_TTL_S 记一条 WARNING，
# 其余降到 DEBUG —— 真要追时看 DEBUG 就够。
# ---------------------------------------------------------------------------
_SMI_WARN_AT: dict[str, float] = {}
_SMI_WARN_TTL_S = 60.0


def _smi_warn_once(key: str, msg: str, *args) -> None:
    """同一个 key 的失败最多每 60s 记一条 WARNING，其余记 DEBUG。"""
    import logging

    lg = logging.getLogger(__name__)
    now = time.time()
    if now - _SMI_WARN_AT.get(key, 0.0) >= _SMI_WARN_TTL_S:
        _SMI_WARN_AT[key] = now
        lg.warning(msg, *args)
    else:
        lg.debug(msg, *args)


async def _run_rknn_smi_info() -> tuple[str, str, int]:
    """Run ``rknn-smi info``; return (stdout, stderr, returncode)."""
    proc = await asyncio.create_subprocess_exec(
        _RKNNSMI_BIN, "info",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=_RKNNSMI_TIMEOUT_S
        )
    except asyncio.TimeoutError:
        # subprocess 可能在 wait_for 取消过程中已经退出 / 被 asyncio 关闭，
        # 直接 kill() / wait() 会抛 ProcessLookupError。需要 try/except 兜住
        # 否则 500 错误泄漏到 /api/system-monitor 整个 endpoint。
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except ProcessLookupError:
            pass
        return "", f"timeout after {_RKNNSMI_TIMEOUT_S}s", -1
    return (
        stdout.decode(errors="replace"),
        stderr.decode(errors="replace"),
        proc.returncode if proc.returncode is not None else -1,
    )


def _to_int(s: str) -> int | None:
    s = s.strip()
    if not s or s.upper() == "NA":
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _to_float(s: str) -> float | None:
    s = s.strip().rstrip("%")
    if not s or s.upper() == "NA":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_rknn_smi_table(text: str) -> list[dict]:
    """Parse ``rknn-smi info`` table output.

    Each device occupies one block delimited by ``+---+``. Within the
    block, the first pipe-delimited row carries
    ``[idx, status, health, power_mw, npu_pct]`` (idx+status share the
    first cell), and the second row carries
    ``[chip_name, bus_id, temp_c, memory]`` (chip_name is the second
    token of the first cell).

    Field names mirror what the table reports.
    """
    devices: list[dict] = []
    blocks = _BLOCK_SEP.split(text)

    for block in blocks:
        data_rows: list[list[str]] = []
        for line in block.splitlines():
            stripped = line.strip()
            if not stripped.startswith("|"):
                continue
            inner = stripped.strip("|")
            cells = [c.strip() for c in inner.split("|")]
            if not cells:
                continue
            first_token = cells[0].split()[0].lower() if cells[0] else ""
            if first_token in ("device", "chip", "rknn-smi"):
                continue
            try:
                int(cells[0].split()[0])
            except (ValueError, IndexError):
                continue
            data_rows.append(cells)

        i = 0
        while i < len(data_rows):
            top = data_rows[i]
            top_tokens = top[0].split()
            try:
                idx = int(top_tokens[0])
            except (ValueError, IndexError):
                i += 1
                continue
            status = " ".join(top_tokens[1:]) if len(top_tokens) > 1 else ""
            top_rest = [status] + top[1:]
            i += 1

            if i < len(data_rows):
                bot = data_rows[i]
                bot_tokens = bot[0].split()
                looks_like_new_device = (
                    bool(bot_tokens)
                    and bot_tokens[0].isdigit()
                    and len(bot_tokens) == 1
                )
                if looks_like_new_device:
                    chip_name = ""
                    bot_rest = bot[1:]
                    # don't consume: leave for next iteration
                else:
                    chip_name = " ".join(bot_tokens[1:]) if len(bot_tokens) > 1 else (bot_tokens[0] if bot_tokens else "")
                    bot_rest = bot[1:]
                    i += 1
            else:
                chip_name = ""
                bot_rest = []

            cols = top_rest + [chip_name] + bot_rest
            cols = (cols + [""] * 8)[:8]
            power_mw = _to_int(cols[2])
            npu_percent = _to_float(cols[3])
            temp_c = _to_float(cols[6])
            mem_str = cols[7] if len(cols) > 7 else ""
            mem_used, mem_total = _parse_memory(mem_str)
            devices.append({
                "index": idx,
                "id": chip_name or None,
                "type": None,
                "bus_id": cols[5] if len(cols) > 5 else None,
                "status": cols[0] or None,
                "health": cols[1] if len(cols) > 1 else None,
                "power_mw": power_mw,
                "temp_c": temp_c,
                "npu_percent": npu_percent,
                "mem_used_mb": mem_used,
                "mem_total_mb": mem_total,
                "mem_raw": mem_str,
            })
    return devices


def _parse_memory(s: str) -> tuple[float | None, float | None]:
    """Parse '32 / 5120' or '32/5120' into (used, total) in MB."""
    if not s:
        return None, None
    parts = re.split(r"\s*/\s*", s.strip())
    if len(parts) != 2:
        return None, None
    try:
        return float(parts[0]), float(parts[1])
    except ValueError:
        return None, None


def _wdnai_canonical_device_index(bus_id: str | None) -> int | None:
    """Resolve a ``bus_id`` (PCI BDF, e.g. ``0001:11:00.0``) to its
    **卡号**（= 本机 EP 协卡按 PCI BDF 排序后的序号）。

    算力配置页（registry）用的就是这套卡号（见
    :mod:`app.core.compute.cards`），而 SMI 驱动按它自己的内部顺序给设备
    编号，两者对不上。这个函数把两边桥接起来，让 系统信息 / 算力卡信息
    与 算力配置 对同一张物理卡标同一个 ``#K``。

    **为什么不是「驱动枚举下标」**：那个下标会被 mdns 发现的对端机器挤动
    （对端上线 → 本机卡整体后移 1），用它当卡号会跟算力配置页对不上。
    卡号只数本机 EP 卡，两边口径才一致。

    Returns ``None`` when wdnai is unavailable (non-RK dev box) or
    ``bus_id`` is missing/unmatched — callers fall back to the rknn-smi
    native idx in that case.

    Caches the ``RKNN3Lite`` probe and the resolved lookup map at
    module scope. ``/api/system-monitor`` calls this once per
    smi device per poll; without the cache each call instantiates
    a new ``RKNN3Lite`` (which opens ``/dev/rknn3`` and contends with
    the worker's inference on RK3588).
    """
    if not bus_id:
        return None
    global _wdnai_dev_ids
    if _wdnai_dev_ids is None:
        try:
            # wdnai ≥ 0.4: ``RKNN3Lite`` is the vendored ctypes shim;
            # the rknn3lite / rknn3-toolkit-lite wheel is no longer
            # installed.
            from wdnai._librknn import RKNN3Lite
            _wdnai_probe = RKNN3Lite()
            _wdnai_dev_ids = _wdnai_probe.get_devices_id()
        except Exception:
            return None
    for x in _wdnai_dev_ids:
        raw = x if isinstance(x, (bytes, bytearray)) else str(x).encode("utf-8")
        if raw.decode("utf-8", errors="replace") == bus_id:
            # 卡号 = 本机 EP 卡按 PCI BDF 排序后的序号（与 registry /
            # worker 同一套规则，见 app.core.compute.cards）。
            ep_ids = cards_mod.local_ep_device_ids(_wdnai_dev_ids)
            try:
                return ep_ids.index(bus_id)
            except ValueError:
                return None
    return None


_wdnai_probe = None
_wdnai_dev_ids: Optional[list] = None


def _align_npu_indices(devices: list[dict]) -> list[dict]:
    """Re-index each smi row to the wdnai-canonical ``npu_index``.

    Sorts the returned list by the canonical index (smi-only
    orphans come last, in their original order) so the UI sees
    ``#0, #1, #2, ...`` in the same order the 算力配置 page does. The
    rknn-smi native idx is preserved as ``rknn_smi_idx`` for debugging.
    Orphans (cards wdnai can't see, e.g. smi mis-scan) get a
    negative ``index`` and an ``orphan=True`` flag so they render
    after the canonical rows without colliding on the same ``#N``.
    """
    aligned: list[tuple[int, int, int, dict]] = []
    for smi_order, dev in enumerate(devices):
        canonical = _wdnai_canonical_device_index(dev.get("bus_id"))
        if canonical is None:
            dev["rknn_smi_idx"] = dev.get("index")
            dev["index"] = -(smi_order + 1)
            dev["orphan"] = True
            key = (1, 0, smi_order, dev)
            aligned.append(key)
            continue
        dev["rknn_smi_idx"] = dev.get("index")
        dev["index"] = canonical
        dev.pop("orphan", None)
        key = (0, canonical, smi_order, dev)
        aligned.append(key)
    aligned.sort(key=lambda t: (t[0], t[1], t[2]))
    return [t[3] for t in aligned]


async def _collect_npu_via_smi() -> list[dict]:
    """Read per-device NPU telemetry via :class:`wdnai.RknnSmi`.

    Returns a list of dicts in the same shape as
    :func:`_parse_rknn_smi_table` produced (so the downstream
    :func:`_align_npu_indices` reordering and the frontend rendering
    paths need no changes):

        {index, id, type, bus_id, status, health, power_mw, temp_c,
         npu_percent, mem_used_mb, mem_total_mb, mem_raw}

    Each per-device probe is wrapped in its own try/except so a
    single bad device (e.g. one that just rebooted and has no chip
    info yet) doesn't blank the whole card grid. Returns an empty
    list if the SO can't be opened at all; callers should fall back
    to the CLI parser.
    """
    global _npu_smi_trip_until

    from wdnai import RknnSmi  # local import: wdnai pulls cv2 + gguf

    def _probe() -> list[dict]:
        global _SMI_QUIET_UNTIL
        smi = RknnSmi()
        devs = smi.get_device_list()
        # 本机的 PCIe EP（RK1828）协卡数。NSMI 的 device_list 里前 N 个是
        # 本机卡，后面那些（USB / mdns 发现的对端机器）不是 —— 对它们发
        # NSMI 命令会挂死或读到垃圾（见 _local_pcie_ep_count 的说明）。
        n_local = _local_pcie_ep_count()
        out: list[dict] = []
        # PCIe 相关命令的成败统计 —— 用来判断「EP 整体不应答」。
        # 不算进去的两条：get_pcie_info（BDF 是本地读的，跟 EP 固件无关）、
        # get_device_power（库内部会回退到板级 hwmon，值是对的）。
        pcie_ok = 0
        pcie_fail = 0
        for d in devs:
            idx = int(d["index"])
            mode = d.get("mode")
            row: dict = {
                "index": idx,
                "id": None,
                "type": mode,
                "bus_id": None,
                "status": "Online",
                "health": None,
                "power_mw": None,
                "temp_c": None,
                "npu_percent": None,
                "mem_used_mb": None,
                "mem_total_mb": None,
                "mem_raw": None,
                "rknn_smi_idx": idx,
            }
            if _smi_is_remote(mode) or (n_local and idx >= n_local):
                # 远程设备：任何 SMI 命令都会永久阻塞在 C 层 —— 只留枚举信息。
                #
                # 判据两条、互相补位：
                #   a) mode 明确是 eth —— _smi_is_remote 的判据；
                #   b) 槽位号 ≥ 本机 EP 数 —— mode 不可靠时的兜底（本机那个
                #      ETH 槽位的 mode 是 0x3 → "unknown(3)"，a) 认不出来，
                #      而它回的是垃圾 → C 层每轮刷 10 行 ERROR）。
                row["status"] = "Remote"
                out.append(row)
                continue
            # device_info / chip_info — best-effort, log on failure
            try:
                info = smi.get_device_info(idx)
                pcie_ok += 1
                if info.get("product_name"):
                    row["id"] = info["product_name"]
            except Exception as e:  # noqa: BLE001
                pcie_fail += 1
                _smi_warn_once(
                    f"device_info:{idx}",
                    "rknnsmi get_device_info(%d) failed: %s: %s",
                    idx, type(e).__name__, e,
                )
            # chip 列表：**空 = 这块卡这条通道拿不到 chip**（EP 不应答时的
            # 典型表现）。此时所有 chip 级命令（npu 占用 / 显存 / health）
            # 都没有目标 —— 原来 fallback 到 chip_id=0 照发不误，每卡每轮
            # 白白发 3 条注定超时的命令，现在直接跳过。
            chip_id = None
            try:
                chips = smi.get_chip_list(idx)
                pcie_ok += 1
                chip_id = chips[0] if chips else None
            except Exception as e:  # noqa: BLE001
                pcie_fail += 1
                _smi_warn_once(
                    f"chip_list:{idx}",
                    "rknnsmi get_chip_list(%d) failed: %s: %s",
                    idx, type(e).__name__, e,
                )
            try:
                pcie = smi.get_pcie_info(idx, chip_id or 0)
                if pcie.get("bus_id"):
                    row["bus_id"] = pcie["bus_id"]
            except Exception:
                # USB / ETH devices don't expose PCIe BDF; leave None.
                pass
            # 温度：宿主这层记住「这条路通不通」，不通就不再发命令
            # （SDK 的回退只在 chip 级成功时才记住设备级不通；chip 级
            # 也不通时 SDK 每次都重发 cmd 12 → C 层每次刷一行 ERROR）。
            try:
                row["temp_c"] = _read_temp_c(smi, idx)
                if row["temp_c"] is not None:
                    pcie_ok += 1
                else:
                    pcie_fail += 1
            except Exception as e:  # noqa: BLE001
                pcie_fail += 1
                _smi_warn_once(
                    f"device_temp:{idx}",
                    "rknnsmi get_device_temperature(%d) failed: %s: %s",
                    idx, type(e).__name__, e,
                )
            # 功耗：值来自库内部的 hwmon 回退（PCIe 路径坏），带 TTL 缓存。
            row["power_mw"] = _read_power_mw(smi, idx)
            if chip_id is None:
                # 没有 chip → 下面三条 chip 级命令没有目标，跳过
                out.append(row)
                continue
            try:
                npu = smi.get_npu_info(idx, chip_id)
                pcie_ok += 1
                row["npu_percent"] = float(npu.get("util_rate_pct", 0) or 0)
            except Exception as e:  # noqa: BLE001
                pcie_fail += 1
                _smi_warn_once(
                    f"npu_info:{idx}:{chip_id}",
                    "rknnsmi get_npu_info(%d, %d) failed: %s: %s",
                    idx, chip_id, type(e).__name__, e,
                )
            try:
                mem = smi.get_memory_info(idx, chip_id)
                pcie_ok += 1
                total = int(mem.get("total_size", 0))
                free = int(mem.get("free_size", 0))
                if total > 0:
                    used = max(0, total - free)
                    row["mem_total_mb"] = round(total / (1024 * 1024), 1)
                    row["mem_used_mb"] = round(used / (1024 * 1024), 1)
                    row["mem_raw"] = (
                        f"{int(used / (1024 * 1024))} / "
                        f"{int(total / (1024 * 1024))}"
                    )
            except Exception as e:  # noqa: BLE001
                pcie_fail += 1
                _smi_warn_once(
                    f"memory_info:{idx}:{chip_id}",
                    "rknnsmi get_memory_info(%d, %d) failed: %s: %s",
                    idx, chip_id, type(e).__name__, e,
                )
            try:
                health = smi.get_chip_health(idx, chip_id)
                pcie_ok += 1
                row["health"] = health.name
            except Exception as e:  # noqa: BLE001
                pcie_fail += 1
                _smi_warn_once(
                    f"chip_health:{idx}:{chip_id}",
                    "rknnsmi get_chip_health(%d, %d) failed: %s: %s",
                    idx, chip_id, type(e).__name__, e,
                )
            out.append(row)
        # PCIe 相关命令全军覆没 → EP 固件整体不应答 → 静默一段时间，
        # 期间**一个 SMI 命令都不发**（刷屏的根治点）。
        if pcie_fail and not pcie_ok:
            _SMI_QUIET_UNTIL = time.monotonic() + _SMI_QUIET_TTL_S
        return out

    if time.monotonic() < _SMI_QUIET_UNTIL:
        # 静默期：EP 不应答时每条命令都要等 ~110ms 超时，一轮下来 C 层
        # 刷十几行 ERROR。期间不发任何命令，直接降级返回。
        left = max(0.0, _SMI_QUIET_UNTIL - time.monotonic())
        raise _SmiTimeout(
            f"PCIe 遥测链路无响应（EP 固件不应答 NSMI 命令），"
            f"已暂停探测，{left:.0f}s 后重试"
        )
    if time.monotonic() < _npu_smi_trip_until:
        # 熔断中：池的 worker 很可能已被卡死的调用占住，再提交只会排队。
        raise _SmiTimeout(
            f"SMI 采集熔断中（{_NPU_SMI_TRIP_S:.0f}s 内不再重试）"
        )
    try:
        # 专用线程池 + 整体超时：SMI 卡死时不拖垮全站的 to_thread，也不让
        # 端点无限期挂起。
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(_npu_smi_pool(), _probe)
        return await asyncio.wait_for(fut, timeout=_NPU_SMI_TIMEOUT_S)
    except asyncio.TimeoutError as e:
        # 超时 = 有设备不应答。**不要**再走 CLI fallback —— CLI 问的是
        # 同一批设备，只会再 fork 一个注定超时的子进程、白等 5s。
        _npu_smi_trip_until = time.monotonic() + _NPU_SMI_TRIP_S
        raise _SmiTimeout(
            f"SMI 采集超时（>{_NPU_SMI_TIMEOUT_S:.0f}s，设备无应答）"
        ) from e
    except Exception as e:  # noqa: BLE001
        # RknnSmi init failed (no SO, no root, no driver). Let caller
        # try the CLI fallback. We do NOT raise — the endpoint should
        # still return a valid (degraded) JSON shape.
        raise _SmiUnavailable(str(e))


class _SmiUnavailable(Exception):
    """Marker: in-process RknnSmi shim could not be initialized.

    Handled by :func:`_collect_npu` to decide between the
    wdnai RknnSmi path (preferred) and the ``rknn-smi info`` CLI
    fallback (legacy targets without ``librknnsmi.so``).
    """


class _SmiTimeout(Exception):
    """Marker: SMI 采集超时 —— 有设备不应答。

    与 :class:`_SmiUnavailable` 分开：后者是「库都起不来」（CLI 也许还有
    戏），本类是「设备本身不应答」（CLI 只会重复同样的失败）。
    """


async def _collect_npu() -> dict:
    """NPU 遥测，带 TTL 缓存（见 :data:`_NPU_CACHE_TTL_S`）。

    返回的是缓存本体 —— 调用方只读不改。
    """
    global _npu_cache, _npu_cache_ts

    if _npu_cache is not None and time.time() - _npu_cache_ts < _NPU_CACHE_TTL_S:
        return _npu_cache

    data = await _collect_npu_uncached()
    _npu_cache = data
    _npu_cache_ts = time.time()
    return data

async def _collect_npu_uncached() -> dict:
    """Aggregate NPU device telemetry, with graceful degradation.

    Tries the in-process :class:`wdnai.RknnSmi` ctypes shim first
    (no subprocess, no per-poll fork). If the shim can't load or
    ``rknnsmi_init`` fails (e.g. SO not present on very old images,
    or the process is missing the privileges to grab
    ``/tmp/rknnsmi.lock``), falls back to the legacy
    ``rknn-smi info`` subprocess + table parser so the UI keeps
    showing data instead of going dark.

    Either way the response shape is the same — frontend rendering
    doesn't care which path produced the data.
    """
    try:
        devices = _align_npu_indices(await _collect_npu_via_smi())
        return {
            "available": True,
            "source": "wdnai.RknnSmi",
            "devices": devices,
            "raw_output": "",
            "stderr": "",
        }
    except _SmiTimeout as e:
        # 设备不应答 → CLI fallback 只会再问一次同一批设备、白等一轮 5s
        # 超时。直接降级返回，端点不挂起。
        return {
            "available": False,
            "source": "wdnai.RknnSmi",
            "reason": str(e),
            "devices": [],
            "raw_output": "",
            "stderr": "",
        }
    except _SmiUnavailable as e:
        fallback_reason = f"wdnai.RknnSmi unavailable: {e}"
    except Exception as e:  # noqa: BLE001
        # Per-device errors we can't predict — also fall back to the
        # CLI rather than blanking the UI on a single broken probe.
        fallback_reason = f"wdnai.RknnSmi runtime error: {type(e).__name__}: {e}"

    # --- legacy CLI fallback (deprecated; kept for very old images
    # without librknnsmi.so). The legacy parser is still loaded because
    # the v0.4 dependency upgrade doesn't *guarantee* the SO is on
    # the target — only the typical wdnai install path does.
    if shutil.which(_RKNNSMI_BIN) is None:
        return {
            "available": False,
            "source": _RKNNSMI_BIN,
            "reason": (
                f"{fallback_reason}; and {_RKNNSMI_BIN} not in PATH"
            ),
            "devices": [],
            "raw_output": "",
            "stderr": "",
        }
    stdout, stderr, rc = await _run_rknn_smi_info()
    if rc != 0 or not stdout.strip():
        return {
            "available": False,
            "source": _RKNNSMI_BIN,
            "reason": (
                f"{fallback_reason}; CLI exit={rc}, empty output"
            ),
            "devices": [],
            "raw_output": stdout,
            "stderr": stderr,
        }
    devices = _align_npu_indices(_parse_rknn_smi_table(stdout))
    return {
        "available": True,
        "source": f"{_RKNNSMI_BIN} (fallback: {fallback_reason})",
        "devices": devices,
        "raw_output": stdout,
        "stderr": stderr,
    }


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (FileNotFoundError, PermissionError, ValueError, OSError):
        return None


def _collect_thermal() -> dict:
    if not _THERMAL_ROOT.is_dir():
        return {
            "available": False,
            "reason": f"{_THERMAL_ROOT} not found",
            "sensors": [],
        }
    sensors: list[dict] = []
    try:
        zone_dirs = sorted(
            (p for p in _THERMAL_ROOT.iterdir() if p.name.startswith("thermal_zone")),
            key=lambda p: int(p.name[len("thermal_zone"):]) if p.name[len("thermal_zone"):].isdigit() else p.name,
        )
    except OSError as exc:
        return {
            "available": False,
            "reason": f"enumerate {_THERMAL_ROOT}: {exc.strerror or exc}",
            "sensors": [],
        }
    for zone in zone_dirs:
        try:
            index = int(zone.name[len("thermal_zone"):])
        except ValueError:
            continue
        type_path = zone / "type"
        temp_path = zone / "temp"
        if not temp_path.is_file():
            continue
        raw_temp = _read_int(temp_path)
        if raw_temp is None:
            continue
        stype = type_path.read_text().strip() if type_path.is_file() else ""
        if stype in _SKIP_THERMAL_TYPES:
            continue
        sensors.append({
            "index": index,
            "name": stype or zone.name,
            "label": _THERMAL_NAME_OVERRIDES.get(stype, stype or zone.name),
            "temp_c": round(raw_temp / 1000.0, 1),
        })
    if not sensors:
        return {
            "available": False,
            "reason": "no thermal_zone sensors readable",
            "sensors": [],
        }
    return {
        "available": True,
        "source": str(_THERMAL_ROOT),
        "sensors": sensors,
    }


def _sample_cpu_mem() -> dict:
    cpu = psutil.cpu_percent(interval=0.1)
    per_core = psutil.cpu_percent(interval=None, percpu=True)
    vm = psutil.virtual_memory()
    load_avg = None
    if hasattr(os, "getloadavg"):
        try:
            la = os.getloadavg()
            load_avg = {"1": la[0], "5": la[1], "15": la[2]}
        except OSError:
            pass
    total_mb = vm.total / 1024 / 1024
    used_mb = vm.used / 1024 / 1024
    return {
        "cpu": {
            "percent": cpu,
            "per_core": per_core,
            "count": psutil.cpu_count(logical=True) or len(per_core),
            "load_avg": load_avg,
        },
        "memory": {
            "total_mb": round(total_mb, 1),
            "used_mb": round(used_mb, 1),
            "available_mb": round(total_mb - used_mb, 1),
            "percent": vm.percent,
        },
    }


def _sample_disk() -> dict:
    """Snapshot 根挂载点的磁盘用量。

    wdnwebui 在嵌入式板上模型权重、日志、uploads 全都往根盘或
    ``/userdata`` 写 —— 满盘会让 rknn 加载失败、demo 写文件失败、
    journald 卡死。系统信息页顶部给一个"磁盘剩余"卡，比事后看
    dmesg 里 "no space left" 强。
    """
    path = "/"
    try:
        du = psutil.disk_usage(path)
    except FileNotFoundError:
        return {
            "available": False,
            "reason": f"{path} not mounted",
            "path": path,
        }
    except OSError as exc:
        return {
            "available": False,
            "reason": f"disk_usage({path}): {exc.strerror or exc}",
            "path": path,
        }
    total_mb = du.total / 1024 / 1024
    free_mb = du.free / 1024 / 1024
    used_mb = du.used / 1024 / 1024
    return {
        "available": True,
        "path": path,
        "total_mb": round(total_mb, 1),
        "used_mb": round(used_mb, 1),
        "free_mb": round(free_mb, 1),
        "percent": du.percent,
    }


def _read_proc_field(pid: int, name: str) -> str | None:
    """Read a single field from ``/proc/<pid>/status`` (e.g. ``PPid``,
    ``State``, ``VmRSS``). Returns the raw value as a string, or
    ``None`` if the process vanished or the field is missing.
    """
    try:
        with open(f"/proc/{pid}/status", "rb") as f:
            data = f.read().decode("utf-8", errors="replace")
    except (OSError, FileNotFoundError):
        return None
    prefix = name + ":"
    for line in data.splitlines():
        if line.startswith(prefix):
            return line[len(prefix):].strip()
    return None


def _read_proc_comm(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/comm", "rb") as f:
            return f.read().rstrip(b"\x00").rstrip().decode("utf-8", errors="replace")
    except (OSError, FileNotFoundError):
        return ""


def _read_proc_cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().rstrip(b"\x00").decode("utf-8", errors="replace")
    except (OSError, FileNotFoundError):
        return ""


def _read_proc_start_time(pid: int) -> float | None:
    """Return process start time as Unix epoch (seconds)."""
    stat = _read_proc_field(pid, "Name")
    if stat is None:
        return None
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            raw = f.read().decode("utf-8", errors="replace")
    except (OSError, FileNotFoundError):
        return None
    # /proc/[pid]/stat 字段以空格分隔，但 comm 字段用括号包起来（可能含空格）。
    # 找最后一个 ')' 然后再 split。
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    rest = raw[rparen + 1:].strip()
    # rest 的字段 3 = starttime (clock ticks since boot)
    fields = rest.split()
    if len(fields) < 22:
        return None
    try:
        start_ticks = int(fields[20])  # 0-indexed within rest: field 21 - 1
    except (ValueError, IndexError):
        return None
    try:
        clk_tck = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError):
        clk_tck = 100
    try:
        with open("/proc/stat", "rb") as f:
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    btime = None
    for line in data.splitlines():
        if line.startswith("btime "):
            try:
                btime = float(line.split()[1])
            except (ValueError, IndexError):
                pass
            break
    if btime is None:
        return None
    return btime + start_ticks / clk_tck


def _parse_worker_model_id(cmdline: str) -> str | None:
    """Extract ``--model <id>`` from a ``compute_worker.py`` cmdline.

    Accepts the argv-style string (``compute_worker.py --model foo``
    joined by nulls) or a human-friendly form with spaces.
    """
    if not cmdline:
        return None
    parts = re.split(r"\x00|\s+", cmdline)
    for i, p in enumerate(parts):
        if p == "--model" and i + 1 < len(parts):
            return parts[i + 1] or None
    return None


def _collect_workers() -> dict:
    """Enumerate every ``compute_worker.py --model <id>`` process on
    the host (any user, any owner — we read ``/proc`` which the kernel
    exposes to all readers, see ``proc(5)``).

    这是「系统信息 → Worker 进程」表格的真相源：完全独立于
    ``ComputeRegistry`` 内部状态。注册中心看的是「我接管的实例」，
    这里看的是「OS 上实际在跑的所有 worker」—— 两边对不上 = 有
    孤儿泄漏；这就是我们要捕获的现场。
    """
    own_pid = os.getpid()
    workers: list[dict] = []
    try:
        entries = os.listdir("/proc")
    except OSError as exc:
        return {
            "available": False,
            "reason": f"listdir /proc: {exc.strerror or exc}",
            "workers": [],
        }
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == own_pid:
            continue
        cmdline = _read_proc_cmdline(pid)
        if "compute_worker.py" not in cmdline:
            continue
        model_id = _parse_worker_model_id(cmdline)
        if model_id is None:
            continue
        state_field = _read_proc_field(pid, "State") or ""
        ppid = _read_proc_field(pid, "PPid")
        rss_field = _read_proc_field(pid, "VmRSS")
        rss_mb = None
        if rss_field:
            m = re.match(r"(\d+)\s*kB", rss_field)
            if m:
                try:
                    rss_mb = round(int(m.group(1)) / 1024, 1)
                except ValueError:
                    pass
        started_at = _read_proc_start_time(pid)
        # cmdline 里把每个 argv 用空格拼起来就够了（用户可读形式），
        # 实际原始形式是 null 分隔。
        cmdline_human = cmdline.replace("\x00", " ").strip()
        workers.append({
            "pid": pid,
            "ppid": int(ppid) if ppid and ppid.isdigit() else None,
            "comm": _read_proc_comm(pid),
            "model_id": model_id,
            "state": state_field.split()[0] if state_field else "",
            "rss_mb": rss_mb,
            "started_at": started_at,
            "cmdline": cmdline_human,
        })
    workers.sort(key=lambda w: (w["model_id"] or "", w["pid"]))
    return {
        "available": True,
        "source": "/proc/*/cmdline",
        "workers": workers,
    }


def _collect_discovery() -> dict:
    """Snapshot the LAN cluster discovery state (``wdn-cluster``).

    Source of truth for the 「系统信息 → 在网设备」section.
    """
    try:
        from app.core.compute.cluster import get_cluster_manager
        return get_cluster_manager().discovery_snapshot()
    except Exception as e:  # noqa: BLE001
        return {
            "protocol": "wdn-cluster",
            "multicast_group": "239.255.77.88:18765",
            "own_guid": "",
            "peer_count": 0,
            "peers": [],
            "reason": f"cluster manager unavailable: {type(e).__name__}: {e}",
            "wdndds_initial_peers": [],
        }


@router.get("/system-monitor")
async def get_system_monitor() -> dict:
    base = await asyncio.to_thread(_sample_cpu_mem)
    base["disk"] = await asyncio.to_thread(_sample_disk)
    base["workers"] = await asyncio.to_thread(_collect_workers)
    base["discovery"] = await asyncio.to_thread(_collect_discovery)
    base["thermal"] = await asyncio.to_thread(_collect_thermal)
    base["npu"] = await _collect_npu()
    base["placeholder"] = False
    base["section"] = "system-monitor"
    base["collected_at"] = datetime.now(timezone.utc).isoformat()
    return base
    return {"running": False, "stopped": True}