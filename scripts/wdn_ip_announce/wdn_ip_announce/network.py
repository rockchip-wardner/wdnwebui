"""Snapshot physical NIC IPv4 addresses and select one usable address per NIC."""

from __future__ import annotations

import fnmatch
import ipaddress
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

WIRED = "wired"
WIRELESS = "wireless"

DEFAULT_EXCLUDES = (
    "lo",
    "dummy*",
    "veth*",
    "docker*",
    "br-*",
    "br*",
    "virbr*",
    "tun*",
    "tap*",
    "wg*",
    "tailscale*",
    "p2p-dev-*",
)


class NetworkReadError(RuntimeError):
    pass


@dataclass(frozen=True)
class Endpoint:
    kind: str
    ifname: str
    ip: str


@dataclass(frozen=True)
class RawAddress:
    ip: str
    prefixlen: int
    dynamic: bool
    order: int

    @property
    def network(self) -> ipaddress.IPv4Network:
        return ipaddress.IPv4Network(f"{self.ip}/{self.prefixlen}", strict=False)


def _excluded(name: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


def _is_wireless(name: str, sysfs_root: Path) -> bool:
    base = sysfs_root / name
    return (base / "wireless").exists() or (base / "phy80211").exists()


def _eligible_kind(
    name: str,
    sysfs_root: Path,
    excludes: Sequence[str],
    extras: Sequence[str],
) -> str | None:
    explicitly_included = name in extras
    if not explicitly_included and _excluded(name, excludes):
        return None
    base = sysfs_root / name
    if not explicitly_included and not (base / "device").exists():
        return None
    return WIRELESS if _is_wireless(name, sysfs_root) else WIRED


def _usable_ipv4(local: str) -> ipaddress.IPv4Address | None:
    try:
        addr = ipaddress.IPv4Address(local)
    except ipaddress.AddressValueError:
        return None
    if (
        addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
    ):
        return None
    first = int(addr) >> 24
    if first == 0 or first >= 240:
        return None
    return addr


def _default_routes(
    routes: Sequence[Mapping[str, object]],
    ifname: str,
) -> tuple[str | None, list[str]]:
    """Return (preferred source address, gateways) for one NIC's defaults."""
    matching = [
        route
        for route in routes
        if route.get("dst") in ("default", "0.0.0.0/0")
        and route.get("dev") == ifname
    ]
    matching.sort(key=lambda route: int(route.get("metric", 0) or 0))
    prefsrc: str | None = None
    for route in matching:
        src = route.get("prefsrc")
        if isinstance(src, str) and src:
            prefsrc = src
            break
    gateways: list[str] = []
    for route in matching:
        gw = route.get("gateway")
        if isinstance(gw, str) and gw:
            gateways.append(gw)
    return prefsrc, gateways


def select_endpoints(
    addr_data: Sequence[Mapping[str, object]],
    route_data: Sequence[Mapping[str, object]],
    *,
    sysfs_root: Path = Path("/sys/class/net"),
    excludes: Sequence[str] = DEFAULT_EXCLUDES,
    extras: Sequence[str] = (),
) -> tuple[Endpoint, ...]:
    """Choose one primary IPv4 per physical NIC."""
    selected: list[tuple[int, str, str, str]] = []
    for item in addr_data:
        name = item.get("ifname")
        if not isinstance(name, str):
            continue
        kind = _eligible_kind(name, sysfs_root, excludes, extras)
        if kind is None:
            continue

        addresses: list[RawAddress] = []
        for order, info in enumerate(item.get("addr_info", [])):
            if not isinstance(info, Mapping):
                continue
            if info.get("family") != "inet" or info.get("scope") != "global":
                continue
            local = info.get("local")
            if not isinstance(local, str) or _usable_ipv4(local) is None:
                continue
            prefixlen = info.get("prefixlen")
            if not isinstance(prefixlen, int):
                continue
            lifetime = info.get("valid_life_time")
            dynamic = isinstance(lifetime, int) and lifetime != 4294967295
            addresses.append(RawAddress(local, prefixlen, dynamic, order))
        if not addresses:
            continue

        preferred_src, gateways = _default_routes(route_data, name)
        gw_objects: list[ipaddress.IPv4Address] = []
        for gw in gateways:
            try:
                gw_objects.append(ipaddress.IPv4Address(gw))
            except ipaddress.AddressValueError:
                pass

        def rank(addr: RawAddress) -> tuple[int, int]:
            if preferred_src is not None and addr.ip == preferred_src:
                return (0, addr.order)
            if any(gw in addr.network for gw in gw_objects):
                return (1, addr.order)
            if addr.dynamic:
                return (2, addr.order)
            return (3, addr.order)

        best = min(addresses, key=rank)
        selected.append((0 if kind == WIRED else 1, name, kind, best.ip))

    selected.sort(key=lambda row: (row[0], row[1]))
    return tuple(Endpoint(kind, name, ip) for _, name, kind, ip in selected)


def _run_json(args: Sequence[str]) -> object:
    try:
        proc = subprocess.run(
            list(args),
            check=False,
            capture_output=True,
            text=True,
            timeout=4,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NetworkReadError(f"{' '.join(args)} failed: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit {proc.returncode}"
        raise NetworkReadError(f"{' '.join(args)} failed: {detail}")
    try:
        return json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise NetworkReadError(f"{' '.join(args)} returned invalid JSON") from exc


def read_snapshot(
    *,
    sysfs_root: Path = Path("/sys/class/net"),
    excludes: Sequence[str] = DEFAULT_EXCLUDES,
    extras: Sequence[str] = (),
) -> tuple[Endpoint, ...]:
    addr_data = _run_json(("ip", "-j", "-4", "addr", "show"))
    route_data = _run_json(("ip", "-j", "-4", "route", "show", "default"))
    if not isinstance(addr_data, list) or not isinstance(route_data, list):
        raise NetworkReadError("ip JSON output was not a list")
    return select_endpoints(
        addr_data,
        route_data,
        sysfs_root=sysfs_root,
        excludes=excludes,
        extras=extras,
    )
