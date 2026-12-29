"""LAN cluster discovery (UDP beacon), HTTPS state sync, and remote compute control."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import socket
import struct
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import psutil
import requests
import urllib3
from requests.adapters import HTTPAdapter

# LAN peers use per-board self-signed TLS certificates on port 8000.
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

LOG = logging.getLogger("compute_cluster")

CLUSTER_PROTO = "wdn-cluster"
CLUSTER_VERSION = 1

DEFAULT_MCAST_GROUP = "239.255.77.88"
DEFAULT_UDP_PORT = 18765
DEFAULT_HTTP_PORT = 8000
DEFAULT_HTTP_SCHEME = "https"

HEARTBEAT_INTERVAL_S = 2.0
PEER_TTL_S = 7.0
RECONCILE_INTERVAL_S = 5.0
LOADING_RECONCILE_INTERVAL_S = 2.0
STATE_PUSH_DEBOUNCE_S = 0.08
IFACE_REFRESH_INTERVAL_S = 15.0


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_str(name: str, default: str) -> str:
    raw = (os.environ.get(name) or "").strip()
    return raw or default


def _detect_listen_port() -> int:
    """Resolve this board's web port (env override -> cmdline --port -> 8000)."""
    env = (os.environ.get("WDN_CLUSTER_HTTP_PORT") or "").strip()
    if env:
        try:
            return int(env)
        except ValueError:
            pass
    try:
        import sys
        argv = sys.argv or []
        for idx, arg in enumerate(argv):
            if arg == "--port" and idx + 1 < len(argv):
                return int(argv[idx + 1])
            if arg.startswith("--port="):
                return int(arg.split("=", 1)[1])
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_HTTP_PORT


def _detect_listen_scheme() -> str:
    env = (os.environ.get("WDN_CLUSTER_SCHEME") or "").strip().lower()
    if env in ("http", "https"):
        return env
    try:
        import sys
        argv = sys.argv or []
        if any(a == "--ssl-certfile" or a.startswith("--ssl-certfile=")
               for a in argv):
            return "https"
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_HTTP_SCHEME


def _collect_local_ipv4_ifaces() -> list[dict]:
    """Return active non-loopback IPv4 interfaces: [{name, ip, netmask, broadcast, network}]."""
    out: list[dict] = []
    try:
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
    except Exception:  # noqa: BLE001
        return out
    for ifname, addr_list in addrs.items():
        st = stats.get(ifname)
        if st is not None and not st.isup:
            continue
        if ifname == "lo" or ifname.startswith("docker") or ifname.startswith("veth"):
            continue
        for snic in addr_list:
            if snic.family != socket.AF_INET:
                continue
            ip = (snic.address or "").strip()
            if not ip or ip.startswith("127.") or ip.startswith("169.254."):
                continue
            netmask = (snic.netmask or "255.255.255.0").strip()
            try:
                iface = ipaddress.IPv4Interface(f"{ip}/{netmask}")
                net = iface.network
                bcast = (snic.broadcast or str(net.broadcast_address)).strip()
            except ValueError:
                net = None
                bcast = "255.255.255.255"
            out.append({
                "name": ifname,
                "ip": ip,
                "netmask": netmask,
                "broadcast": bcast,
                "network": net,
            })
    return out


def _collect_non_loopback_macs() -> list[str]:
    """Sorted hardware MAC addresses of non-loopback NICs for node_id uniqueness."""
    macs: set[str] = set()
    af_link = getattr(psutil, "AF_LINK", None)
    try:
        addrs = psutil.net_if_addrs()
        for ifname, addr_list in addrs.items():
            if ifname == "lo" or ifname.startswith("docker") or ifname.startswith("veth"):
                continue
            for snic in addr_list:
                if af_link is not None and snic.family == af_link:
                    val = (snic.address or "").strip().lower()
                    if val and val != "00:00:00:00:00:00":
                        macs.add(val)
    except Exception:  # noqa: BLE001
        pass
    if not macs:
        try:
            net_dir = Path("/sys/class/net")
            if net_dir.is_dir():
                for dev in sorted(net_dir.iterdir()):
                    if dev.name == "lo":
                        continue
                    addr_file = dev / "address"
                    if addr_file.is_file():
                        val = addr_file.read_text().strip().lower()
                        if val and val != "00:00:00:00:00:00":
                            macs.add(val)
        except Exception:  # noqa: BLE001
            pass
    return sorted(macs)


def _compute_node_id(port: int) -> str:
    """Stable unique board ID across reboots, distinct even on cloned OS images."""
    env_id = (os.environ.get("WDN_CLUSTER_NODE_ID") or "").strip()
    if env_id:
        return env_id
    machine_id = ""
    for p in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            val = Path(p).read_text().strip()
            if val:
                machine_id = val
                break
        except OSError:
            continue
    macs = _collect_non_loopback_macs()
    parts = [",".join(macs), machine_id, str(port)]
    seed = "|".join(parts)
    if not macs and not machine_id:
        seed = f"{socket.gethostname()}|{uuid.getnode()}|{port}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _get_outbound_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        ifaces = _collect_local_ipv4_ifaces()
        return ifaces[0]["ip"] if ifaces else ""


def _parse_static_peers(raw: str) -> list[tuple[str, str, int]]:
    """Parse ``WDN_CLUSTER_PEERS`` into ``[(scheme, ip, port), ...]``."""
    out: list[tuple[str, str, int]] = []
    if not raw:
        return out
    for item in raw.split(","):
        s = item.strip()
        if not s:
            continue
        scheme = DEFAULT_HTTP_SCHEME
        if "://" in s:
            scheme, s = s.split("://", 1)
            scheme = scheme.strip().lower() or DEFAULT_HTTP_SCHEME
        s = s.split("/", 1)[0].strip()
        if not s:
            continue
        if ":" in s:
            host, port_s = s.rsplit(":", 1)
            try:
                port = int(port_s)
            except ValueError:
                port = DEFAULT_HTTP_PORT
        else:
            host, port = s, DEFAULT_HTTP_PORT
        if host:
            out.append((scheme, host.strip(), port))
    return out


@dataclass
class PeerRecord:
    """Live view of one remote Wardner board on the LAN."""
    node_id: str
    boot_id: str = ""
    device_name: str = ""
    hostname: str = ""
    ip: str = ""
    ips: list[str] = field(default_factory=list)
    port: int = DEFAULT_HTTP_PORT
    scheme: str = DEFAULT_HTTP_SCHEME
    protocol_version: int = CLUSTER_VERSION
    announced_rev: int = 0
    synced_rev: int = -1
    announced_card_count: int = 0
    announced_running_count: int = 0
    announced_loading_count: int = 0
    first_seen_wall: float = field(default_factory=time.time)
    last_seen_wall: float = field(default_factory=time.time)
    last_seen_mono: float = field(default_factory=time.monotonic)
    last_sync_wall: float = 0.0
    last_sync_mono: float = 0.0
    last_sync_ok: bool = False
    sync_error: str = ""
    static: bool = False
    state: Optional[dict] = None
    _resync_needed: bool = False


class ClusterManager:
    """Manages LAN board auto-discovery, authoritative state sync, and remote control."""

    def __init__(
        self,
        *,
        mcast_group: Optional[str] = None,
        udp_port: Optional[int] = None,
        http_port: Optional[int] = None,
        http_scheme: Optional[str] = None,
        peer_ttl_s: float = PEER_TTL_S,
        heartbeat_s: float = HEARTBEAT_INTERVAL_S,
        reconcile_s: float = RECONCILE_INTERVAL_S,
        enabled: Optional[bool] = None,
    ) -> None:
        self._mcast_group = mcast_group or _env_str("WDN_CLUSTER_MCAST_GROUP", DEFAULT_MCAST_GROUP)
        self._udp_port = udp_port if udp_port is not None else _env_int("WDN_CLUSTER_UDP_PORT", DEFAULT_UDP_PORT)
        self._http_port = http_port if http_port is not None else _detect_listen_port()
        self._http_scheme = http_scheme or _detect_listen_scheme()
        self._peer_ttl_s = float(peer_ttl_s)
        self._heartbeat_s = float(heartbeat_s)
        self._reconcile_s = float(reconcile_s)

        if enabled is None:
            env_dis = (os.environ.get("WDN_CLUSTER_DISABLED") or "").strip().lower()
            self._enabled = env_dis not in ("1", "true", "yes", "on")
        else:
            self._enabled = bool(enabled)

        self.node_id: str = _compute_node_id(self._http_port)
        self.boot_id: str = uuid.uuid4().hex[:12]

        self._lock = threading.RLock()
        self._local_rev: int = 1
        self._peers: dict[str, PeerRecord] = {}
        self._sync_inflight: set[str] = set()
        self._registry: Any = None
        self._device_name_fn: Optional[Callable[[], str]] = None

        self._started = False
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._pending_push = False

        self._recv_sock: Optional[socket.socket] = None
        self._send_sock: Optional[socket.socket] = None
        self._joined_mcast_ips: set[str] = set()
        self._threads: list[threading.Thread] = []
        self._sync_pool: Optional[ThreadPoolExecutor] = None

        self._http = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        self._http.mount("https://", adapter)
        self._http.mount("http://", adapter)
        self._http.verify = False

        # Dedicated pooled session for cross-board inference traffic so long
        # inference calls never starve fast state-sync / control requests.
        self._infer_http = requests.Session()
        infer_adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
        self._infer_http.mount("https://", infer_adapter)
        self._infer_http.mount("http://", infer_adapter)
        self._infer_http.verify = False

        self._static_peers: list[tuple[str, str, int]] = _parse_static_peers(
            os.environ.get("WDN_CLUSTER_PEERS", "")
        )

    # Lifecycle
    def start(self, registry: Any = None,
              device_name_fn: Optional[Callable[[], str]] = None) -> None:
        with self._lock:
            if registry is not None:
                self._registry = registry
            if device_name_fn is not None:
                self._device_name_fn = device_name_fn
            if not self._enabled:
                LOG.info("ClusterManager disabled via config/env")
                return
            if self._started:
                return
            self._started = True
            self._stop_event.clear()
            self._sync_pool = ThreadPoolExecutor(
                max_workers=4, thread_name_prefix="wdn-cluster-sync"
            )

        self._setup_sockets()
        for name, target in (
            ("wdn-cluster-recv", self._recv_loop),
            ("wdn-cluster-beacon", self._beacon_loop),
            ("wdn-cluster-housekeep", self._housekeep_loop),
        ):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

        LOG.info(
            "ClusterManager started: node_id=%s boot_id=%s device=%s "
            "endpoint=%s://*:%d mcast=%s:%d static_peers=%s",
            self.node_id, self.boot_id, self.device_name(),
            self._http_scheme, self._http_port,
            self._mcast_group, self._udp_port,
            [f"{s}://{h}:{p}" for (s, h, p) in self._static_peers] or "[]",
        )

    def stop(self) -> None:
        with self._lock:
            if not self._started:
                return
            self._started = False
        # Emit two bye beacons spaced slightly apart so peers drop us immediately.
        try:
            self._send_beacon("bye")
            time.sleep(0.03)
            self._send_beacon("bye")
        except Exception:  # noqa: BLE001
            pass
        self._stop_event.set()
        self._wake_event.set()
        for sock in (self._recv_sock, self._send_sock):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self._recv_sock = None
        self._send_sock = None
        pool = self._sync_pool
        self._sync_pool = None
        if pool is not None:
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except Exception:  # noqa: BLE001
                pass
        for http_sess in (self._http, self._infer_http):
            try:
                http_sess.close()
            except Exception:  # noqa: BLE001
                pass
        LOG.info("ClusterManager stopped (node_id=%s)", self.node_id)

    # Identity & State Revision
    @property
    def state_rev(self) -> int:
        with self._lock:
            return self._local_rev

    @property
    def http_port(self) -> int:
        return self._http_port

    @property
    def http_scheme(self) -> str:
        return self._http_scheme

    def device_name(self) -> str:
        if self._device_name_fn is not None:
            try:
                v = (self._device_name_fn() or "").strip()
                if v:
                    return v
            except Exception:  # noqa: BLE001
                pass
        try:
            from app.core.config import get_config
            base = get_config().get_section("base") or {}
            v = (base.get("device_name") or "").strip()
            if v:
                return v
        except Exception:  # noqa: BLE001
            pass
        return socket.gethostname()

    def local_ip(self) -> str:
        return _get_outbound_ip()

    def notify_state_changed(self, reason: str = "") -> int:
        """Bump local ``state_rev`` and immediately broadcast a state_changed beacon."""
        with self._lock:
            self._local_rev += 1
            rev = self._local_rev
            self._pending_push = True
        self._wake_event.set()
        if reason:
            LOG.debug("cluster local state_rev -> %d (%s)", rev, reason)
        return rev

    # UDP Sockets (Multicast + Directed Subnet Broadcast)
    def _setup_sockets(self) -> None:
        # Receiver socket
        try:
            rs = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            rs.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    rs.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            rs.bind(("", self._udp_port))
            rs.settimeout(0.5)
            self._recv_sock = rs
            self._join_multicast_all_ifaces()
        except OSError as e:
            LOG.warning("ClusterManager recv socket bind :%d failed: %s",
                        self._udp_port, e)
            self._recv_sock = None

        # Sender socket
        try:
            ss = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            ss.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            ss.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack("b", 2))
            try:
                ss.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, struct.pack("b", 0))
            except OSError:
                pass
            self._send_sock = ss
        except OSError as e:
            LOG.warning("ClusterManager send socket init failed: %s", e)
            self._send_sock = None

    def _join_multicast_all_ifaces(self) -> None:
        rs = self._recv_sock
        if rs is None:
            return
        ifaces = _collect_local_ipv4_ifaces()
        ips = [i["ip"] for i in ifaces] or ["0.0.0.0"]
        mcast_bytes = socket.inet_aton(self._mcast_group)
        for ip in ips:
            if ip in self._joined_mcast_ips:
                continue
            try:
                mreq = struct.pack("4s4s", mcast_bytes, socket.inet_aton(ip))
                rs.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                self._joined_mcast_ips.add(ip)
            except OSError as e:
                LOG.debug("IP_ADD_MEMBERSHIP failed on %s: %s", ip, e)

    def _build_beacon_bytes(self, msg_type: str) -> bytes:
        card_count = 0
        running_count = 0
        loading_count = 0
        reg = self._registry
        if reg is not None:
            try:
                card_count = len(reg.model_cards())
                with reg._lock:
                    for inst in reg._instances.values():
                        if inst._source not in ("spawned", "adopted_local"):
                            continue
                        if inst.status == "running":
                            running_count += 1
                        elif inst.status == "loading":
                            loading_count += 1
            except Exception:  # noqa: BLE001
                pass
        ifaces = _collect_local_ipv4_ifaces()
        ips = [i["ip"] for i in ifaces]
        payload = {
            "proto": CLUSTER_PROTO,
            "v": CLUSTER_VERSION,
            "type": msg_type,
            "node_id": self.node_id,
            "boot_id": self.boot_id,
            "device_name": self.device_name(),
            "hostname": socket.gethostname(),
            "scheme": self._http_scheme,
            "port": self._http_port,
            "ips": ips,
            "state_rev": self.state_rev,
            "card_count": card_count,
            "running_count": running_count,
            "loading_count": loading_count,
            "ts": round(time.time(), 3),
        }
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    def _send_beacon(self, msg_type: str = "hello") -> None:
        ss = self._send_sock
        if ss is None:
            return
        data = self._build_beacon_bytes(msg_type)
        ifaces = _collect_local_ipv4_ifaces()
        sent_bcasts: set[str] = set()
        if not ifaces:
            try:
                ss.sendto(data, (self._mcast_group, self._udp_port))
            except OSError:
                pass
            return
        for info in ifaces:
            ip = info["ip"]
            # 1) Multicast out of this specific interface
            try:
                ss.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                ss.sendto(data, (self._mcast_group, self._udp_port))
            except OSError:
                pass
            # 2) Directed subnet broadcast fallback (e.g. 172.16.9.255)
            bcast = info.get("broadcast")
            if bcast and bcast not in sent_bcasts:
                sent_bcasts.add(bcast)
                try:
                    ss.sendto(data, (bcast, self._udp_port))
                except OSError:
                    pass

    # Beacon Handling & Reachable IP Selection
    def _choose_reachable_ip(
        self,
        src_ip: str,
        advertised_ips: list[str],
        existing_ip: str = "",
        existing_ok: bool = False,
    ) -> str:
        """Pick the peer IP reachable from one of our local IPv4 subnets.

        Multi-IP NICs (e.g. 172.16.9.117 + 192.168.100.20 on the same port)
        emit beacons from both addresses. Prefer an address inside our local
        subnet(s), and avoid flapping away from an already-working IP.
        """
        local_ifaces = _collect_local_ipv4_ifaces()
        local_ips = {i["ip"] for i in local_ifaces}
        local_nets = [i["network"] for i in local_ifaces if i.get("network") is not None]

        def _in_local_subnet(ip_s: str) -> bool:
            if not ip_s or ip_s in local_ips:
                return False
            try:
                addr = ipaddress.IPv4Address(ip_s)
            except ValueError:
                return False
            return any(addr in net for net in local_nets)

        candidates = [ip for ip in advertised_ips if isinstance(ip, str) and ip and ip not in local_ips]
        if existing_ok and existing_ip and existing_ip in candidates and _in_local_subnet(existing_ip):
            return existing_ip
        if _in_local_subnet(src_ip):
            return src_ip
        for ip in candidates:
            if _in_local_subnet(ip):
                return ip
        if existing_ok and existing_ip and existing_ip in candidates:
            return existing_ip
        return src_ip or (candidates[0] if candidates else existing_ip)

    def _handle_beacon(self, raw: bytes, src_ip: str) -> None:
        try:
            msg = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            return
        if not isinstance(msg, dict) or msg.get("proto") != CLUSTER_PROTO:
            return
        node_id = str(msg.get("node_id") or "").strip()
        if not node_id or node_id == self.node_id:
            return
        local_ips = {i["ip"] for i in _collect_local_ipv4_ifaces()}
        if src_ip in local_ips or src_ip.startswith("127."):
            return

        msg_type = str(msg.get("type") or "hello")
        boot_id = str(msg.get("boot_id") or "")
        if msg_type == "bye":
            with self._lock:
                prev = self._peers.get(node_id)
                if prev is not None and (not boot_id or not prev.boot_id or prev.boot_id == boot_id):
                    self._peers.pop(node_id, None)
                    LOG.info("cluster peer left (bye): %s (%s @ %s)",
                             prev.device_name or node_id, node_id, prev.ip)
            return

        advertised_ips = [str(x) for x in (msg.get("ips") or []) if isinstance(x, str)]
        port = int(msg.get("port") or DEFAULT_HTTP_PORT)
        scheme = str(msg.get("scheme") or DEFAULT_HTTP_SCHEME).lower()
        if scheme not in ("http", "https"):
            scheme = DEFAULT_HTTP_SCHEME
        rev = int(msg.get("state_rev") or 0)
        device_name = str(msg.get("device_name") or "").strip()
        hostname = str(msg.get("hostname") or "").strip()
        now_wall = time.time()
        now_mono = time.monotonic()

        need_sync = False
        is_new = False
        with self._lock:
            peer = self._peers.get(node_id)
            if peer is None:
                best_ip = self._choose_reachable_ip(src_ip, advertised_ips)
                peer = PeerRecord(
                    node_id=node_id,
                    boot_id=boot_id,
                    device_name=device_name or hostname or best_ip,
                    hostname=hostname,
                    ip=best_ip,
                    ips=advertised_ips or [best_ip],
                    port=port,
                    scheme=scheme,
                    protocol_version=int(msg.get("v") or CLUSTER_VERSION),
                    announced_rev=rev,
                    announced_card_count=int(msg.get("card_count") or 0),
                    announced_running_count=int(msg.get("running_count") or 0),
                    announced_loading_count=int(msg.get("loading_count") or 0),
                    first_seen_wall=now_wall,
                    last_seen_wall=now_wall,
                    last_seen_mono=now_mono,
                )
                self._peers[node_id] = peer
                is_new = True
                need_sync = True
            else:
                best_ip = self._choose_reachable_ip(
                    src_ip, advertised_ips,
                    existing_ip=peer.ip, existing_ok=peer.last_sync_ok,
                )
                restarted = bool(boot_id and peer.boot_id and boot_id != peer.boot_id)
                rev_changed = (rev != peer.synced_rev) or (rev != peer.announced_rev)
                if restarted:
                    peer.synced_rev = -1
                    need_sync = True
                elif rev_changed or msg_type == "state_changed" or peer.state is None:
                    need_sync = True
                peer.boot_id = boot_id or peer.boot_id
                if device_name:
                    peer.device_name = device_name
                if hostname:
                    peer.hostname = hostname
                if best_ip:
                    peer.ip = best_ip
                if advertised_ips:
                    peer.ips = advertised_ips
                peer.port = port
                peer.scheme = scheme
                peer.announced_rev = rev
                peer.announced_card_count = int(msg.get("card_count") or 0)
                peer.announced_running_count = int(msg.get("running_count") or 0)
                peer.announced_loading_count = int(msg.get("loading_count") or 0)
                peer.last_seen_wall = now_wall
                peer.last_seen_mono = now_mono

        if is_new:
            LOG.info("cluster peer discovered: %s (%s) at %s://%s:%d rev=%d",
                     peer.device_name, node_id, scheme, peer.ip, port, rev)
        if need_sync:
            self._schedule_sync(node_id)

    # Background Loops
    def _recv_loop(self) -> None:
        while not self._stop_event.is_set():
            rs = self._recv_sock
            if rs is None:
                self._stop_event.wait(1.0)
                continue
            try:
                data, addr = rs.recvfrom(8192)
                if data and addr:
                    self._handle_beacon(data, addr[0])
            except socket.timeout:
                continue
            except OSError:
                if self._stop_event.is_set():
                    break
                time.sleep(0.2)
            except Exception as e:  # noqa: BLE001
                LOG.debug("cluster recv error: %s", e)

    def _beacon_loop(self) -> None:
        # Initial burst on startup so peers see us immediately.
        try:
            self._send_beacon("hello")
        except Exception:  # noqa: BLE001
            pass
        last_heartbeat = time.monotonic()
        while not self._stop_event.is_set():
            # Wait until next heartbeat or an immediate state-change wake.
            remaining = max(0.05, self._heartbeat_s - (time.monotonic() - last_heartbeat))
            woke = self._wake_event.wait(timeout=remaining)
            if self._stop_event.is_set():
                break
            if woke:
                # Coalesce rapid state bursts (e.g. multi-card start/stop).
                time.sleep(STATE_PUSH_DEBOUNCE_S)
                self._wake_event.clear()
                with self._lock:
                    was_push = self._pending_push
                    self._pending_push = False
                if was_push:
                    try:
                        self._send_beacon("state_changed")
                    except Exception as e:  # noqa: BLE001
                        LOG.debug("state_changed beacon failed: %s", e)
                    last_heartbeat = time.monotonic()
                    continue
            now = time.monotonic()
            if now - last_heartbeat >= self._heartbeat_s - 0.05:
                try:
                    self._send_beacon("hello")
                except Exception as e:  # noqa: BLE001
                    LOG.debug("heartbeat beacon failed: %s", e)
                last_heartbeat = now

    def _housekeep_loop(self) -> None:
        last_iface_refresh = time.monotonic()
        last_static_poll = 0.0
        while not self._stop_event.is_set():
            self._stop_event.wait(1.0)
            if self._stop_event.is_set():
                break
            now = time.monotonic()

            if now - last_iface_refresh >= IFACE_REFRESH_INTERVAL_S:
                self._join_multicast_all_ifaces()
                last_iface_refresh = now

            to_sync: list[str] = []
            expired: list[tuple[str, str, str]] = []
            with self._lock:
                for nid, peer in list(self._peers.items()):
                    if not peer.static and (now - peer.last_seen_mono) > self._peer_ttl_s:
                        self._peers.pop(nid, None)
                        expired.append((nid, peer.device_name, peer.ip))
                        continue
                    has_loading = peer.announced_loading_count > 0 or bool(
                        peer.state and (peer.state.get("local_loading_count") or 0) > 0
                    )
                    has_active_usage = bool(
                        peer.state and any(
                            (i.get("in_flight") or 0) > 0
                            or (i.get("queue_depth") or 0) > 0
                            or (i.get("busy_pct") or 0) > 0
                            or bool(i.get("consumers"))
                            for i in (peer.state.get("instances") or [])
                            if isinstance(i, dict)
                        )
                    )
                    interval = (LOADING_RECONCILE_INTERVAL_S
                                if (has_loading or has_active_usage)
                                else self._reconcile_s)
                    stale_rev = peer.announced_rev != peer.synced_rev
                    if peer.state is None or stale_rev or (now - peer.last_sync_mono) >= interval:
                        to_sync.append(nid)

            for nid, name, ip in expired:
                LOG.info("cluster peer timed out (>%.1fs): %s (%s @ %s)",
                         self._peer_ttl_s, name, nid, ip)
            for nid in to_sync:
                self._schedule_sync(nid)

            if self._static_peers and (now - last_static_poll) >= self._reconcile_s:
                last_static_poll = now
                self._poll_static_peers()

    def _poll_static_peers(self) -> None:
        pool = self._sync_pool
        if pool is None:
            return
        for scheme, host, port in self._static_peers:
            pool.submit(self._fetch_static_peer, scheme, host, port)

    def _fetch_static_peer(self, scheme: str, host: str, port: int) -> None:
        url = f"{scheme}://{host}:{port}/api/cluster/state"
        try:
            r = self._http.get(url, timeout=(2.0, 4.0))
            if not r.ok:
                return
            data = r.json()
            nid = str(data.get("node_id") or "").strip()
            if not nid or nid == self.node_id:
                return
            now_wall = time.time()
            now_mono = time.monotonic()
            with self._lock:
                peer = self._peers.get(nid)
                if peer is None:
                    peer = PeerRecord(
                        node_id=nid,
                        ip=host,
                        ips=[host],
                        port=port,
                        scheme=scheme,
                        static=True,
                        first_seen_wall=now_wall,
                    )
                    self._peers[nid] = peer
                peer.static = True
                peer.ip = host
                peer.port = port
                peer.scheme = scheme
                self._ingest_peer_state_locked(peer, data, now_wall, now_mono)
        except Exception:  # noqa: BLE001
            pass

    # State Pulling
    def _schedule_sync(self, node_id: str) -> None:
        pool = self._sync_pool
        if pool is None or self._stop_event.is_set():
            return
        with self._lock:
            peer = self._peers.get(node_id)
            if peer is None:
                return
            if node_id in self._sync_inflight:
                peer._resync_needed = True
                return
            self._sync_inflight.add(node_id)
        try:
            pool.submit(self._sync_peer_worker, node_id)
        except RuntimeError:
            with self._lock:
                self._sync_inflight.discard(node_id)

    def _sync_peer_worker(self, node_id: str) -> None:
        try:
            self.sync_peer(node_id)
        finally:
            resync = False
            with self._lock:
                self._sync_inflight.discard(node_id)
                peer = self._peers.get(node_id)
                if peer is not None and peer._resync_needed:
                    peer._resync_needed = False
                    resync = True
            if resync and not self._stop_event.is_set():
                self._schedule_sync(node_id)

    def _ingest_peer_state_locked(
        self, peer: PeerRecord, data: dict, now_wall: float, now_mono: float
    ) -> None:
        peer.state = data
        rev = int(data.get("state_rev") or 0)
        peer.synced_rev = rev
        if rev > peer.announced_rev:
            peer.announced_rev = rev
        if data.get("boot_id"):
            peer.boot_id = str(data["boot_id"])
        if data.get("device_name"):
            peer.device_name = str(data["device_name"])
        if data.get("hostname"):
            peer.hostname = str(data["hostname"])
        peer.last_sync_wall = now_wall
        peer.last_sync_mono = now_mono
        peer.last_seen_wall = now_wall
        peer.last_seen_mono = now_mono
        peer.last_sync_ok = True
        peer.sync_error = ""

    def sync_peer(self, node_id: str, timeout: tuple[float, float] = (2.0, 4.0)) -> bool:
        """Synchronously fetch ``GET /api/cluster/state`` from ``node_id`` and update cache."""
        with self._lock:
            peer = self._peers.get(node_id)
            if peer is None:
                return False
            scheme = peer.scheme
            ip = peer.ip
            port = peer.port
            fallback_ips = [x for x in peer.ips if x and x != ip]

        candidates = [ip] + fallback_ips if ip else fallback_ips
        last_err = ""
        for cand_ip in candidates:
            url = f"{scheme}://{cand_ip}:{port}/api/cluster/state"
            try:
                resp = self._http.get(url, timeout=timeout)
                if not resp.ok:
                    last_err = f"HTTP {resp.status_code}"
                    continue
                data = resp.json()
                if not isinstance(data, dict):
                    last_err = "invalid JSON payload"
                    continue
                now_wall = time.time()
                now_mono = time.monotonic()
                with self._lock:
                    cur = self._peers.get(node_id)
                    if cur is None:
                        return False
                    cur.ip = cand_ip
                    self._ingest_peer_state_locked(cur, data, now_wall, now_mono)
                return True
            except Exception as e:  # noqa: BLE001
                last_err = f"{type(e).__name__}: {e}"

        with self._lock:
            cur = self._peers.get(node_id)
            if cur is not None:
                cur.last_sync_ok = False
                cur.sync_error = last_err
                cur.last_sync_mono = time.monotonic()
        LOG.debug("cluster sync_peer(%s @ %s) failed: %s", node_id, ip, last_err)
        return False

    # Remote Control Proxy
    @property
    def infer_http(self) -> requests.Session:
        return self._infer_http

    def get_peer_base_url(self, node_id: str) -> str:
        with self._lock:
            peer = self._peers.get(node_id)
            if peer is None:
                raise RuntimeError(f"远端设备 {node_id!r} 不在线或未被发现")
            return f"{peer.scheme}://{peer.ip}:{peer.port}"

    def get_peer(self, node_id: str) -> Optional[PeerRecord]:
        with self._lock:
            return self._peers.get(node_id)

    def proxy_request(
        self,
        node_id: str,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 135.0,
    ) -> tuple[int, Any]:
        """Forward a control request to peer ``node_id`` and refresh its cached state.

        Returns ``(status_code, parsed_json_or_text)``. Raises ``KeyError`` if
        the peer is unknown/offline, or ``RuntimeError`` on transport failure.
        """
        with self._lock:
            peer = self._peers.get(node_id)
            if peer is None:
                raise KeyError(f"远端设备 {node_id!r} 不在线或未被发现")
            url = f"{peer.scheme}://{peer.ip}:{peer.port}{path}"

        try:
            resp = self._http.request(
                method=method.upper(),
                url=url,
                json=json_body,
                headers=headers,
                timeout=(4.0, timeout),
            )
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"连接远端设备失败 ({url}): {e}") from e

        try:
            body: Any = resp.json()
        except Exception:  # noqa: BLE001
            body = resp.text

        # Immediately update our cached peer state so the caller's response
        # snapshot reflects the remote change without waiting for the next UDP tick.
        if isinstance(body, dict) and isinstance(body.get("state"), dict):
            now_wall = time.time()
            now_mono = time.monotonic()
            with self._lock:
                cur = self._peers.get(node_id)
                if cur is not None:
                    self._ingest_peer_state_locked(cur, body["state"], now_wall, now_mono)
        else:
            try:
                self.sync_peer(node_id, timeout=(2.0, 5.0))
            except Exception:  # noqa: BLE001
                pass

        return resp.status_code, body

    # Views for /api/compute and /api/system-monitor
    def list_peer_snapshots(self) -> list[dict]:
        """Return UI-ready list of all discovered online LAN boards."""
        out: list[dict] = []
        with self._lock:
            peers = list(self._peers.values())
        for p in peers:
            st = p.state or {}
            services = list(st.get("services") or [])
            instances = list(st.get("instances") or [])
            cards = list(st.get("cards") or [])
            model_cards = list(st.get("model_cards") or [c.get("npu_index") for c in cards if isinstance(c.get("npu_index"), int)])
            running_count = int(st.get("local_running_count") if st else p.announced_running_count)
            loading_count = int(st.get("local_loading_count") if st else p.announced_loading_count)
            error_count = int(st.get("local_error_count") or 0) if st else 0
            out.append({
                "node_id": p.node_id,
                "boot_id": p.boot_id,
                "device_name": st.get("device_name") or p.device_name or p.hostname or p.ip,
                "hostname": st.get("hostname") or p.hostname or "",
                "ip": p.ip,
                "port": p.port,
                "scheme": p.scheme,
                "online": True,
                "synced": p.state is not None,
                "last_sync_ok": p.last_sync_ok,
                "sync_error": p.sync_error,
                "state_rev": p.synced_rev if p.synced_rev >= 0 else p.announced_rev,
                "first_seen": p.first_seen_wall,
                "last_seen": p.last_seen_wall,
                "last_sync_at": p.last_sync_wall,
                "cards": cards,
                "model_cards": model_cards,
                "card_count": int(st.get("card_count") if st else p.announced_card_count),
                "cards_failed": st.get("cards_failed") or "",
                "services": services,
                "instances": instances,
                "preset_order": list(st.get("preset_order") or []),
                "estimated_init_seconds_per_model": dict(st.get("estimated_init_seconds_per_model") or {}),
                "default_estimated_init_seconds": int(st.get("default_estimated_init_seconds") or 10),
                "models_root": st.get("models_root") or "",
                "total_memory_mb": int(st.get("total_memory_mb") or 0),
                "per_card_memory_mb": dict(st.get("per_card_memory_mb") or {}),
                "running_count": running_count,
                "loading_count": loading_count,
                "error_count": error_count,
                "telemetry": st.get("telemetry") or {},
            })
        out.sort(key=lambda x: ((x.get("device_name") or "").lower(), x.get("ip") or "", x.get("node_id") or ""))
        return out

    def discovery_snapshot(self) -> dict:
        """Summary for ``/api/system-monitor`` → 「在网设备」."""
        peers_snap = self.list_peer_snapshots()
        peers_rows = [
            {
                "guid": p["node_id"],
                "node_id": p["node_id"],
                "name": p["device_name"],
                "hostname": p["hostname"],
                "ip": p["ip"],
                "port": p["port"],
                "card_count": p["card_count"],
                "running_count": p["running_count"],
                "loading_count": p["loading_count"],
                "state_rev": p["state_rev"],
                "synced": p["synced"],
                "discovered_at": p["first_seen"],
                "last_seen": p["last_seen"],
            }
            for p in peers_snap
        ]
        return {
            "protocol": CLUSTER_PROTO,
            "multicast_group": f"{self._mcast_group}:{self._udp_port}",
            "own_guid": self.node_id,
            "own_node_id": self.node_id,
            "device_name": self.device_name(),
            "local_ip": self.local_ip(),
            "state_rev": self.state_rev,
            "peer_count": len(peers_rows),
            "peers": peers_rows,
            "wdndds_initial_peers": [f"{s}://{h}:{p}" for (s, h, p) in self._static_peers],
            "cluster_static_peers": [f"{s}://{h}:{p}" for (s, h, p) in self._static_peers],
        }


# Process-wide singleton
_CLUSTER: Optional[ClusterManager] = None
_CLUSTER_LOCK = threading.Lock()


def get_cluster_manager() -> ClusterManager:
    global _CLUSTER
    if _CLUSTER is None:
        with _CLUSTER_LOCK:
            if _CLUSTER is None:
                _CLUSTER = ClusterManager()
    return _CLUSTER


def peek_cluster_manager() -> Optional[ClusterManager]:
    return _CLUSTER
